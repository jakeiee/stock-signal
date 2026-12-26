"""确定性求值引擎、Brier 评分、纸面 Alpha、月度双轨 KPI、Canary 抽样与季度 FNR 扫描。

所有市场/纸面数据经由 SeriesProviderProtocol（默认 data_access.market.settlement_series）读取，
本模块零第三方行情客户端 import。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from data_access.market.settlement_series import SeriesProviderProtocol
from decision_ops.spec_schema import RuleSpec, SpecV1, compare_value

PERCENT_MULTIPLIER = 100.0


@dataclass(frozen=True)
class RuleEvalDetail:
    metric: str
    status: str  # OK | DATA_UNAVAILABLE | DATA_STALE | CROSS_CURRENCY_FORBIDDEN
    passed: Optional[bool]
    actual_value: Optional[float] = None
    threshold: float = 0.0
    op: str = ""
    entry_snapshot: str = ""
    latest_snapshot: str = ""
    data_date: Optional[str] = None
    source: str = ""
    currency: str = ""
    reason: Optional[str] = None


@dataclass(frozen=True)
class EvalOutcome:
    status: str  # HIT | MISS | WATCHING | TRIGGERED | DATA_UNAVAILABLE | SPEC_ERROR
    triggered: Optional[bool]
    return_pct: Optional[float] = None  # 百分比数值，如 12.34 表示 12.34%
    excess_pct: Optional[float] = None  # 百分比数值
    entry_snapshot: str = ""
    latest_snapshot: str = ""
    data_date: Optional[str] = None
    data_source: str = ""
    reason: str = ""
    rule_details: Tuple[RuleEvalDetail, ...] = field(default_factory=tuple)


def _normalize_series_id(rule: RuleSpec) -> str:
    """根据算子将未带前缀的系列别名标准化为 settlement_series 命名空间。"""
    raw = (rule.series or rule.symbol or "").strip()
    if ":" in raw:
        return raw
    if rule.metric == "macro_rate":
        return f"macro:{raw}"
    if rule.metric == "dividend_yield":
        low = raw.lower()
        if low.endswith("_spread_cn10y"):
            base = low[: -len("_spread_cn10y")]
            return f"dy:csindex:{base}:spread_cn10y"
        if low.endswith("_dy"):
            base = low[: -len("_dy")]
            return f"dy:csindex:{base}"
        return f"dy:csindex:{raw}"
    if rule.metric == "valuation_pct":
        alias_map = {
            "wind_a_pe_pct": "val:wind_a:pe_pct",
            "wind_a_pe": "val:wind_a:pe",
            "hst_tech_pe_pct": "val:hk_tech:pe_pct",
            "hst_tech_pe": "val:hk_tech:pe",
            "sp500_cape": "val:shiller:cape",
            "csi300_pe_pct": "val:legulegu:csi300:pe_pct",
            "csi300_pe": "val:legulegu:csi300:pe",
        }
        return alias_map.get(raw.lower(), f"val:{raw}")
    return raw


def _eval_single_rule(
    rule: RuleSpec,
    *,
    default_entry_date: str,
    as_of: str,
    provider: SeriesProviderProtocol,
    cost_bps: float = 0.0,
) -> Tuple[RuleEvalDetail, Optional[float], Optional[float]]:
    """对单条 RuleSpec 求值，返回 (detail, primary_return_pct_decimal, primary_excess_pct_decimal)。"""
    entry_dt = rule.base_date or default_entry_date

    if rule.metric == "return_pct":
        assert rule.symbol is not None
        win = provider.get_window_as_of(
            rule.symbol,
            start_date=entry_dt,
            as_of=as_of,
            adjust=rule.adjust,
            max_staleness_days=rule.max_staleness_days,
        )
        if not win.available or win.start_value is None or win.end_value is None:
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status=win.status,
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    source=win.source,
                    currency=win.currency,
                    reason=win.reason or "DATA_UNAVAILABLE",
                ),
                None,
                None,
            )
        raw_ret = win.end_value / win.start_value - 1.0
        net_ret = raw_ret - (cost_bps / 10000.0)
        passed = compare_value(net_ret, rule.op, rule.threshold)
        return (
            RuleEvalDetail(
                metric=rule.metric,
                status="OK",
                passed=passed,
                actual_value=net_ret,
                threshold=rule.threshold,
                op=rule.op,
                entry_snapshot=f"{win.start_date} | {rule.symbol}={win.start_value:.4f}({win.currency}) | {win.source}",
                latest_snapshot=f"{win.end_date} | {rule.symbol}={win.end_value:.4f}({win.currency}, ret={net_ret*100:.2f}%) | {win.source}",
                data_date=win.end_date,
                source=win.source,
                currency=win.currency,
            ),
            net_ret,
            None,
        )

    if rule.metric == "excess_return_pct":
        assert rule.symbol is not None and rule.benchmark is not None
        win_a = provider.get_window_as_of(
            rule.symbol,
            start_date=entry_dt,
            as_of=as_of,
            adjust=rule.adjust,
            max_staleness_days=rule.max_staleness_days,
        )
        win_b = provider.get_window_as_of(
            rule.benchmark,
            start_date=entry_dt,
            as_of=as_of,
            adjust=rule.adjust,
            max_staleness_days=rule.max_staleness_days,
        )
        if not win_a.available or win_a.start_value is None or win_a.end_value is None:
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status=win_a.status,
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    source=win_a.source,
                    currency=win_a.currency,
                    reason=f"标的不可用: {win_a.reason}",
                ),
                None,
                None,
            )
        if not win_b.available or win_b.start_value is None or win_b.end_value is None:
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status=win_b.status,
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    source=win_b.source,
                    currency=win_b.currency,
                    reason=f"基准不可用: {win_b.reason}",
                ),
                None,
                None,
            )
        # 严格禁止跨币种裸减（落实红队 #16 Fix 4）
        if win_a.currency != win_b.currency:
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status="CROSS_CURRENCY_FORBIDDEN",
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    source=f"{win_a.source} vs {win_b.source}",
                    currency=f"{win_a.currency}/{win_b.currency}",
                    reason=f"DATA_UNAVAILABLE: 严禁跨币种裸减 ({rule.symbol}:{win_a.currency} vs {rule.benchmark}:{win_b.currency})",
                ),
                None,
                None,
            )
        ret_a = (win_a.end_value / win_a.start_value - 1.0) - (cost_bps / 10000.0)
        ret_b = win_b.end_value / win_b.start_value - 1.0
        excess = ret_a - ret_b
        passed = compare_value(excess, rule.op, rule.threshold)
        latest_date = min(win_a.end_date or as_of, win_b.end_date or as_of)
        return (
            RuleEvalDetail(
                metric=rule.metric,
                status="OK",
                passed=passed,
                actual_value=excess,
                threshold=rule.threshold,
                op=rule.op,
                entry_snapshot=(
                    f"{win_a.start_date}/{win_b.start_date} | "
                    f"{rule.symbol}={win_a.start_value:.4f}, {rule.benchmark}={win_b.start_value:.4f} ({win_a.currency})"
                ),
                latest_snapshot=(
                    f"{win_a.end_date}/{win_b.end_date} | "
                    f"{rule.symbol}={ret_a*100:.2f}%, {rule.benchmark}={ret_b*100:.2f}%, "
                    f"excess={excess*100:+.2f}% ({win_a.currency})"
                ),
                data_date=latest_date,
                source=f"{win_a.source} vs {win_b.source}",
                currency=win_a.currency,
            ),
            ret_a,
            excess,
        )

    if rule.metric == "drawdown":
        assert rule.symbol is not None
        win = provider.get_window_as_of(
            rule.symbol,
            start_date=entry_dt,
            as_of=as_of,
            adjust=rule.adjust,
            max_staleness_days=rule.max_staleness_days,
        )
        if not win.available or win.start_value is None or win.end_value is None:
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status=win.status,
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    source=win.source,
                    currency=win.currency,
                    reason=win.reason or "DATA_UNAVAILABLE",
                ),
                None,
                None,
            )
        dd_val = win.max_drawdown_from_entry if rule.mode == "from_entry" else win.max_drawdown_from_peak
        assert dd_val is not None
        passed = compare_value(dd_val, rule.op, rule.threshold)
        ret = (win.end_value / win.start_value - 1.0) - (cost_bps / 10000.0)
        return (
            RuleEvalDetail(
                metric=rule.metric,
                status="OK",
                passed=passed,
                actual_value=dd_val,
                threshold=rule.threshold,
                op=rule.op,
                entry_snapshot=f"{win.start_date} | {rule.symbol}={win.start_value:.4f}({win.currency}) | {win.source}",
                latest_snapshot=(
                    f"{win.end_date} | {rule.symbol}={win.end_value:.4f}, "
                    f"dd({rule.mode})={dd_val*100:.2f}% ({win.currency})"
                ),
                data_date=win.end_date,
                source=win.source,
                currency=win.currency,
            ),
            ret,
            None,
        )

    # 点值类算子：valuation_pct / dividend_yield / macro_rate / price_level
    series_id = _normalize_series_id(rule)
    pt = provider.get_point_as_of(
        series_id,
        as_of=as_of,
        adjust=rule.adjust,
        max_staleness_days=rule.max_staleness_days,
    )
    if not pt.available or pt.value is None:
        return (
            RuleEvalDetail(
                metric=rule.metric,
                status=pt.status,
                passed=None,
                threshold=rule.threshold,
                op=rule.op,
                source=pt.source,
                currency=pt.currency,
                reason=pt.reason or "DATA_UNAVAILABLE",
            ),
            None,
            None,
        )
    passed = compare_value(pt.value, rule.op, rule.threshold)
    # 若有观察起点，顺手取起点快照供溯源（起点缺失不阻断点值阈值判断，但显式标注）
    entry_pt = provider.get_point_as_of(
        series_id,
        as_of=entry_dt,
        adjust=rule.adjust,
        max_staleness_days=rule.max_staleness_days,
    )
    entry_snap = (
        f"{entry_pt.data_date} | {series_id}={entry_pt.value:.4f}({entry_pt.currency}) | {entry_pt.source}"
        if entry_pt.available and entry_pt.value is not None
        else f"{entry_dt} | {series_id}=DATA_UNAVAILABLE"
    )
    return (
        RuleEvalDetail(
            metric=rule.metric,
            status="OK",
            passed=passed,
            actual_value=pt.value,
            threshold=rule.threshold,
            op=rule.op,
            entry_snapshot=entry_snap,
            latest_snapshot=f"{pt.data_date} | {series_id}={pt.value:.4f}({pt.currency}) | {pt.source}",
            data_date=pt.data_date,
            source=pt.source,
            currency=pt.currency,
        ),
        None,
        None,
    )


def evaluate_spec(
    spec: SpecV1,
    *,
    entry_date: str,
    as_of: str,
    provider: SeriesProviderProtocol,
    mode: str = "settle",  # "settle" -> HIT/MISS, "kill" -> TRIGGERED/WATCHING
    cost_bps: float = 0.0,
) -> EvalOutcome:
    """确定性求值 SpecV1。任何子规则 DATA_UNAVAILABLE 即 fail-closed 返回 DATA_UNAVAILABLE。"""
    details: List[RuleEvalDetail] = []
    primary_return: Optional[float] = None
    primary_excess: Optional[float] = None

    for rule in spec.rules:
        detail, ret_dec, excess_dec = _eval_single_rule(
            rule,
            default_entry_date=entry_date,
            as_of=as_of,
            provider=provider,
            cost_bps=cost_bps,
        )
        details.append(detail)
        if primary_return is None and ret_dec is not None:
            primary_return = ret_dec
        if primary_excess is None and excess_dec is not None:
            primary_excess = excess_dec

    unavailable = [d for d in details if d.passed is None]
    entry_snaps = [d.entry_snapshot for d in details if d.entry_snapshot]
    latest_snaps = [d.latest_snapshot for d in details if d.latest_snapshot]
    sources = sorted({d.source for d in details if d.source})
    dates = [d.data_date for d in details if d.data_date]
    data_date = max(dates) if dates else None

    if unavailable:
        reasons = "; ".join(f"{d.metric}: {d.reason or d.status}" for d in unavailable)
        return EvalOutcome(
            status="DATA_UNAVAILABLE",
            triggered=None,
            return_pct=round(primary_return * PERCENT_MULTIPLIER, 2) if primary_return is not None else None,
            excess_pct=round(primary_excess * PERCENT_MULTIPLIER, 2) if primary_excess is not None else None,
            entry_snapshot=" ; ".join(entry_snaps),
            latest_snapshot=" ; ".join(latest_snaps) or f"DATA_UNAVAILABLE ({reasons})",
            data_date=data_date,
            data_source=", ".join(sources),
            reason=reasons,
            rule_details=tuple(details),
        )

    bools = [bool(d.passed) for d in details]
    triggered = all(bools) if spec.logic == "ALL" else any(bools)

    if mode == "kill":
        status = "TRIGGERED" if triggered else "WATCHING"
    else:
        status = "HIT" if triggered else "MISS"

    summary_reasons = [
        f"{d.metric}({d.actual_value:.4f} {d.op} {d.threshold} -> {d.passed})"
        for d in details
        if d.actual_value is not None
    ]

    return EvalOutcome(
        status=status,
        triggered=triggered,
        return_pct=round(primary_return * PERCENT_MULTIPLIER, 2) if primary_return is not None else None,
        excess_pct=round(primary_excess * PERCENT_MULTIPLIER, 2) if primary_excess is not None else None,
        entry_snapshot=" ; ".join(entry_snaps),
        latest_snapshot=" ; ".join(latest_snaps),
        data_date=data_date,
        data_source=", ".join(sources),
        reason="; ".join(summary_reasons),
        rule_details=tuple(details),
    )


def _unwrap_cell(value: Any) -> str:
    """将飞书单元格值（纯文本 / 数组型单选如 ['R2实盘决策'] / 富文本 dict）统一解包为字符串。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        parts: List[str] = []
        for item in value:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "".join(parts).strip()
    if isinstance(value, dict):
        if "text" in value:
            return str(value["text"]).strip()
        if "value" in value:
            return _unwrap_cell(value["value"])
    return str(value).strip()


def parse_prob_bucket(raw: Any) -> Optional[float]:
    """将 5 档离散把握度（如 '70%' / ['70%'] / 70 / 0.7）解析为 [0, 1] 概率值。"""
    if raw is None or raw == "" or raw == []:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if 1.0 < val <= 100.0:
            return val / 100.0
        if 0.0 <= val <= 1.0:
            return val
        return None
    text = _unwrap_cell(raw)
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    if m:
        return float(m.group(1)) / 100.0
    try:
        val = float(text)
        return val / 100.0 if val > 1.0 else val
    except ValueError:
        return None


def compute_brier_score(prob_raw: Any, outcome_label: Optional[str]) -> Optional[float]:
    """计算单条行级 Brier 分 (p - y)^2，供脚本直接写入飞书数字列。"""
    p = parse_prob_bucket(prob_raw)
    if p is None or not outcome_label:
        return None
    upper = str(outcome_label).upper()
    if "HIT" in upper or outcome_label in {"符合", "1", 1}:
        y = 1.0
    elif "MISS" in upper or outcome_label in {"不符合", "0", 0}:
        y = 0.0
    else:
        return None
    return round((p - y) ** 2, 4)


def compute_paper_alpha(
    asset_return_pct: Optional[float],
    paper_benchmark_key: Optional[str],
    *,
    entry_date: str,
    as_of: str,
    provider: SeriesProviderProtocol,
) -> Tuple[Optional[float], str]:
    """计算标的相对本地 paper_portfolios 对应档位的超额 Alpha（百分比）。

    当本地 paper_portfolios.db 未初始化或起点不晚于冻结日 2026-12-12 时，
    优雅降级返回 (None, "DATA_UNAVAILABLE: ...")，绝不抛异常中断整批同步。
    """
    if asset_return_pct is None or not paper_benchmark_key:
        return None, "DATA_UNAVAILABLE: 缺少标的含息收益或对照纸面组合档位"
    series_id = (
        paper_benchmark_key
        if str(paper_benchmark_key).startswith("paper:")
        else f"paper:{str(paper_benchmark_key).strip()}"
    )
    win = provider.get_window_as_of(series_id, start_date=entry_date, as_of=as_of)
    if not win.available or win.start_value is None or win.end_value is None:
        return None, win.reason or "DATA_UNAVAILABLE"
    paper_ret_pct = (win.end_value / win.start_value - 1.0) * PERCENT_MULTIPLIER
    alpha = round(asset_return_pct - paper_ret_pct, 2)
    return alpha, f"OK ({series_id} ret={paper_ret_pct:.2f}%, {win.start_date}->{win.end_date})"


def select_canary_sample(
    records: Sequence[Mapping[str, Any]],
    *,
    already_sampled_ids: Sequence[str],
    month_key: str,
    risk_field: str,
    canary_field: str,
    eligible_risks: Sequence[str] = ("R1纯预测", "R2实盘决策", "R2+重仓或逆势", "R1", "R2", "R2+"),
) -> Optional[Mapping[str, Any]]:
    """每月确定性随机抽取 1 条 Canary 历史样本（仅挑 Canary 列为空且未抽过的记录）。"""
    sampled_set = set(already_sampled_ids)
    candidates: List[Mapping[str, Any]] = []
    for rec in records:
        rid = str(rec.get("record_id", ""))
        if not rid or rid in sampled_set:
            continue
        fields = rec.get("fields") or {}
        if _unwrap_cell(fields.get(risk_field)) not in eligible_risks:
            continue
        existing_canary = fields.get(canary_field)
        if _unwrap_cell(existing_canary) != "":
            continue
        candidates.append(rec)

    if not candidates:
        return None

    # 使用 month_key + record_id 哈希排序实现确定性伪随机（同月重跑完全幂等）
    candidates.sort(
        key=lambda r: hashlib.sha256(f"{month_key}:{r['record_id']}".encode("utf-8")).hexdigest()
    )
    return candidates[0]


def scan_quarterly_fnr(
    as_of: str,
    core_etf_pool: Sequence[Mapping[str, str]],
    holdings_codes: Sequence[str],
    provider: SeriesProviderProtocol,
    *,
    lookback_days: int = 90,
    top_n: int = 5,
) -> List[Dict[str, Any]]:
    """扫描核心大类 ETF 池近季含息涨幅 Top N（剔除当前已持有标的），彻底消除对表 1 无代码列的依赖。"""
    end_dt = datetime.strptime(as_of[:10], "%Y-%m-%d").date()
    start_dt = (end_dt - timedelta(days=lookback_days)).isoformat()
    held = {str(c).strip() for c in holdings_codes}
    ranked: List[Dict[str, Any]] = []

    for item in core_etf_pool:
        code = str(item.get("code", "")).strip()
        if not code or code in held:
            continue
        win = provider.get_window_as_of(f"etf:{code}", start_date=start_dt, as_of=as_of, adjust="hfq")
        if not win.available or win.start_value is None or win.end_value is None:
            continue
        ret_pct = round((win.end_value / win.start_value - 1.0) * PERCENT_MULTIPLIER, 2)
        ranked.append(
            {
                "code": code,
                "name": item.get("name", code),
                "category": item.get("category", ""),
                "start_date": win.start_date,
                "data_date": win.end_date,
                "return_pct": ret_pct,
                "currency": win.currency,
            }
        )

    ranked.sort(key=lambda x: x["return_pct"], reverse=True)
    return ranked[:top_n]


def _classify_track(risk_value: str) -> Optional[str]:
    v = str(risk_value or "").strip()
    if v.startswith("R2"):
        return "R2"
    if v.startswith("R1"):
        return "R1"
    return None


def compute_monthly_kpi(
    records: Sequence[Mapping[str, Any]],
    *,
    month_key: str,
    field_names: Mapping[str, str],
) -> Tuple[Dict[str, Any], str]:
    """按 R2 实盘 vs R1 纯预测双轨聚合过程与校准 KPI，并渲染月度 Markdown 记分卡。"""
    tracks: Dict[str, List[Mapping[str, Any]]] = {"R2": [], "R1": []}
    risk_col = field_names["risk_tier"]
    for rec in records:
        fields = rec.get("fields") or {}
        track = _classify_track(_unwrap_cell(fields.get(risk_col)))
        if track:
            tracks[track].append(fields)

    summary: Dict[str, Any] = {"month": month_key}

    for track_name, items in tracks.items():
        total = len(items)
        hygiene_ok = 0
        kill_filled = 0
        discipline_denom = 0
        discipline_ok = 0
        dissent_denom = 0
        dissent_cnt = 0

        settled_outcomes: List[float] = []
        briers: List[float] = []
        alphas: List[float] = []
        quadrants: Dict[str, int] = {"Q1": 0, "Q2": 0, "Q3": 0, "Q4": 0}
        buckets: Dict[str, List[float]] = {}

        for f in items:
            thesis = _unwrap_cell(f.get(field_names.get("human_3line_thesis", "")))
            kill_text = _unwrap_cell(f.get(field_names.get("kill_condition_text", "")))
            kill_spec = _unwrap_cell(f.get(field_names.get("kill_spec_json", "")))
            prob_raw = f.get(field_names.get("prob_bucket", ""))
            prob_val = parse_prob_bucket(prob_raw)

            if kill_text or kill_spec:
                kill_filled += 1
            if (thesis if track_name == "R2" else True) and (kill_text or kill_spec) and prob_val is not None:
                hygiene_ok += 1

            disc = _unwrap_cell(f.get(field_names.get("discipline_status", "")))
            if "按约" in disc or "扛单" in disc or "违纪" in disc:
                discipline_denom += 1
                if "按约" in disc:
                    discipline_ok += 1

            dissent = _unwrap_cell(f.get(field_names.get("spot_check_dissent", "")))
            if "已抽检" in dissent:
                dissent_denom += 1
                if "修正" in dissent or "反驳" in dissent:
                    dissent_cnt += 1

            outcome_raw = _unwrap_cell(f.get(field_names.get("auto_actual_outcome", "")))
            y: Optional[float] = None
            if "HIT" in outcome_raw.upper() or outcome_raw == "符合":
                y = 1.0
            elif "MISS" in outcome_raw.upper() or outcome_raw == "不符合":
                y = 0.0

            if y is not None:
                settled_outcomes.append(y)
                b_val = f.get(field_names.get("auto_brier_score", ""))
                if isinstance(b_val, (int, float)):
                    briers.append(float(b_val))
                else:
                    calc_b = compute_brier_score(prob_raw, outcome_raw)
                    if calc_b is not None:
                        briers.append(calc_b)

                if prob_val is not None:
                    bkey = f"{int(round(prob_val * 100))}%"
                    buckets.setdefault(bkey, []).append(y)

                reason_grade = _unwrap_cell(f.get(field_names.get("human_reasoning_grade", "")))
                good_reason = any(k in reason_grade for k in ("有充分支持", "合理", "正确", "严谨", "扎实", "优"))
                bad_reason = any(k in reason_grade for k in ("推理有误", "证据不足", "有误", "偏差", "错误", "漏洞", "差"))
                if good_reason and y == 1.0:
                    quadrants["Q1"] += 1
                elif good_reason and y == 0.0:
                    quadrants["Q2"] += 1
                elif bad_reason and y == 1.0:
                    quadrants["Q3"] += 1
                elif bad_reason and y == 0.0:
                    quadrants["Q4"] += 1

            alpha_val = f.get(field_names.get("auto_alpha_vs_paper", ""))
            if isinstance(alpha_val, (int, float)):
                alphas.append(float(alpha_val))

        settled_n = len(settled_outcomes)
        small_sample = (
            f"小样本观察期（N={settled_n} < 20），Brier/Alpha 仅记录观察，严禁据此改规则或参数"
            if settled_n < 20
            else ""
        )

        bucket_stats = {
            k: {"n": len(vs), "actual_hit_rate": round(sum(vs) / len(vs) * 100, 1)}
            for k, vs in sorted(buckets.items())
        }

        summary[track_name] = {
            "total_count": total,
            "settled_count": settled_n,
            "hygiene_rate": f"{hygiene_ok / total * 100:.1f}%" if total else "N/A",
            "kill_fill_rate": f"{kill_filled / total * 100:.1f}%" if total else "N/A",
            "discipline_rate": f"{discipline_ok / discipline_denom * 100:.1f}%" if discipline_denom else "N/A",
            "dissent_rate": f"{dissent_cnt / dissent_denom * 100:.1f}%" if dissent_denom else "N/A",
            "hit_rate": f"{sum(settled_outcomes) / settled_n * 100:.1f}%" if settled_n else "N/A",
            "fpr": f"{(settled_n - sum(settled_outcomes)) / settled_n * 100:.1f}%" if settled_n else "N/A",
            "avg_brier": f"{sum(briers) / len(briers):.4f}" if briers else "N/A",
            "avg_alpha_vs_paper": f"{sum(alphas) / len(alphas):+.2f}%" if alphas else "N/A",
            "quadrants": quadrants,
            "calibration_buckets": bucket_stats,
            "small_sample_notice": small_sample,
        }

    md_lines = [
        f"# 月度双轨投资记分卡 ({month_key})",
        "",
        "> 自动生成：严格隔离 R2/R2+ 实盘决策与 R1 纯预测；样本量 N<20 时禁止按短期统计波动改规则。",
        "",
    ]
    for label, key in [("R2/R2+ 实盘决策轨道", "R2"), ("R1 纯预测与纸面轨道", "R1")]:
        s = summary[key]
        md_lines.extend(
            [
                f"## {label}",
                "",
                "| 指标 | 数值 |",
                "| :--- | :--- |",
                f"| 总条目 / 已客观结算 | {s['total_count']} / {s['settled_count']} |",
                f"| 决策卫生达标率 | {s['hygiene_rate']} |",
                f"| 客观失效线填写率 | {s['kill_fill_rate']} |",
                f"| 纪律执行率 | {s['discipline_rate']} |",
                f"| 人机抽检异议率 | {s['dissent_rate']} |",
                f"| 客观命中率 / 误报率(FPR) | {s['hit_rate']} / {s['fpr']} |",
                f"| 平均 Brier 分 (越低越好) | {s['avg_brier']} |",
                f"| 相对纸面组合平均 Alpha | {s['avg_alpha_vs_paper']} |",
                f"| 四象限 (Q1/Q2/Q3狗屎运/Q4盲区) | {s['quadrants']['Q1']} / {s['quadrants']['Q2']} / {s['quadrants']['Q3']} / {s['quadrants']['Q4']} |",
                "",
            ]
        )
        if s["small_sample_notice"]:
            md_lines.append(f"> ⚠️ {s['small_sample_notice']}")
            md_lines.append("")
        if s["calibration_buckets"]:
            md_lines.append("### 概率分桶校准")
            md_lines.append("| 事前把握度 | 样本数 | 实际命中率 |")
            md_lines.append("| :--- | :--- | :--- |")
            for bk, bv in s["calibration_buckets"].items():
                md_lines.append(f"| {bk} | {bv['n']} | {bv['actual_hit_rate']}% |")
            md_lines.append("")

    return summary, "\n".join(md_lines)
