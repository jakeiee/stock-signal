"""Stage 2：纯确定性定量事实核验引擎 + R-001~R-009 护栏审计 + 反方实测可视化 + SpecV1 编译与探活。

核心原则（Fail-Closed & 零外部 LLM Key 依赖）：
1. 所有市场/宏观/估值/红利/黄金数据全部经 `data_access.market.settlement_series.SettlementSeriesProvider`
   读取，每条证据明确携带 `(series_id, value, as_of_date, source, currency)`；
2. 缺失或过期一律严格标记 `DATA_UNAVAILABLE`，严禁填 0 或估算；
3. 命中美股/QDII 标的时核查 `data_access.market.qdii_screen`（优先读本地缓存，可选联网且非阻塞）校验 R-002 溢价红线；
4. 逐条核对 `config/position_config.json` R-001~R-009 实证铁律，给出 `PASS` / `WARN` / `VETO`；
5. 对具备明确可度量标的与方向的论点，确定性编译候选 `SpecV1`（`eval_spec_json` / `kill_spec_json`），
   并用 `decision_ops.spec_schema.validate_spec_json()` 强校验 + `SettlementSeriesProvider` 干跑探活；
6. 原生支持 Agent 脱敏红队（`AGENT_NATIVE_REDTEAM`）与反方历史实测对比图（`research_loop.brief_charts`），
   按“核心规则 -> 实盘对照 -> 合并护栏体检 -> 反方实测+对比图 -> 下一步人话动作 + 折叠附录”5+1 主线渲染简报；
7. 落盘 `var/research_loop.db`（`research_briefs` 表）并输出可读 Markdown 至 `outputs/research_briefs/<article_id>.md`。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from data_access.content.models import CanonicalArticle, utc_now_iso
from data_access.content.store import ResearchLoopStore
from data_access.market import qdii_screen
from data_access.market.settlement_series import (
    SeriesProviderProtocol,
    SettlementSeriesProvider,
)
from data_access.paths import CACHE_DIR, DATA_DIR, OUTPUTS_DIR, PROJECT_ROOT
from decision_ops.evaluator import evaluate_spec
from decision_ops.spec_schema import validate_spec_json
from research_loop.brief_charts import run_counterfactual_backtest_and_chart
from research_loop.gating import EntityDictionary, load_entity_dictionary
from research_loop.stage1_triage import DEFAULT_POSITION_CONFIG_PATH, ThesisCard

DEFAULT_BRIEFS_OUTPUT_DIR: Path = OUTPUTS_DIR / "research_briefs"
DEFAULT_QDII_SHADOW_PATH: Path = DATA_DIR / "qdii_iopv_shadow.csv"
DEFAULT_ACTIVE_GUARDRAILS_PATH: Path = CACHE_DIR / "active_guardrails.json"
DEFAULT_TARGET_PORTFOLIO_PATH: Path = PROJECT_ROOT / "config" / "target_portfolio.json"
DEFAULT_CLASSIC_BOOKS_PATH: Path = PROJECT_ROOT / "config" / "classic_books.json"
DEFAULT_QDII_MAX_STALENESS_DAYS: int = 10
DEFAULT_QDII_LIVE_REFRESH_DAYS: int = 3

_DEFAULT_PLAYBOOK_SLOTS: Dict[str, str] = {
    "SLOT-1": "大类股债痛感配比",
    "SLOT-2": "45% 真固收久期与禁令",
    "SLOT-3": "30% 永续权益选品与海外分散",
    "SLOT-4": "估值/周期分批买卖阈值",
    "SLOT-5": "25% 高波卫星止损与尾部保护",
    "SLOT-6": "费率、QDII 溢价与行为纪律",
}

_CANONICAL_DECISION_TIERS: Tuple[str, ...] = (
    "A-沉淀新规则并更新目标蓝图",
    "B-仅沉淀规则草案待审",
    "C-强化现有体系（不动仓、不改参）",
    "D-证伪或暂不采纳",
)

_CANONICAL_RELATION_TYPES: Tuple[str, ...] = (
    "强化验证",
    "参数细化",
    "修正冲突",
    "证伪淘汰",
)

# 标的 -> 伴随核验序列映射（用于补齐估值、股息率、宏观无风险利率上下文）
COMPANION_SERIES_MAP: Dict[str, Tuple[str, ...]] = {
    "etf:512890": ("dy:csindex:H30269", "val:csindex:H30269:pe2", "macro:CN10Y"),
    "etf:510880": ("dy:csindex:000922", "macro:CN10Y"),
    "etf:510300": ("val:csindex:000300:pe2", "macro:CN10Y"),
    "etf:513500": ("val:shiller:cape", "macro:US10Y"),
    "etf:513100": ("val:shiller:cape", "macro:US10Y"),
    "etf:513180": ("val:hk_tech:pe_pct", "macro:US10Y"),
    "etf:511010": ("macro:CN10Y",),
    "etf:511020": ("macro:CN10Y",),
    "etf:511260": ("macro:CN10Y",),
    "etf:511090": ("macro:CN10Y",),
    "etf:511360": ("macro:CN10Y",),
    "etf:518880": ("gold:etf", "macro:US10Y"),
    "macro:US10Y": ("macro:CN10Y",),
    "macro:CN10Y": ("macro:US10Y",),
}

_QDII_CODES = frozenset({"513500", "513100", "159941", "513650", "159509", "513300"})
_BOND_ETFS = frozenset({"etf:511360", "etf:511010", "etf:511020", "etf:511260", "etf:511090"})
_TECH_GROWTH_SERIES = frozenset({"etf:513180", "etf:513100", "etf:562500", "etf:588000"})
_REVISED_INDEX_SERIES = frozenset({"etf:512890", "dy:csindex:H30269", "etf:513180"})

_SERIES_DISPLAY_NAMES: Dict[str, str] = {
    "etf:513500": "标普500ETF (513500)",
    "etf:513180": "恒生科技ETF (513180)",
    "etf:159217": "港股创新药ETF (159217)",
    "etf:560860": "工业有色ETF (560860)",
    "etf:562500": "机器人ETF (562500)",
    "etf:511360": "短融ETF (511360)",
    "etf:511010": "5年国债ETF (511010)",
    "etf:511020": "国债ETF (511020)",
    "etf:511260": "10年国债ETF (511260)",
    "etf:511090": "30年国债ETF (511090)",
    "etf:512890": "红利低波ETF (512890)",
    "etf:510300": "沪深300ETF (510300)",
    "etf:510880": "红利ETF (510880)",
    "etf:159920": "恒生ETF (159920)",
    "etf:518880": "黄金ETF (518880)",
    "etf:513100": "纳指100ETF (513100)",
    "etf:159915": "创业板指ETF (159915)",
    "etf:588000": "科创50ETF (588000)",
    "etf:510500": "中证500ETF (510500)",
    "etf:512100": "中证1000ETF (512100)",
    "etf:563300": "中证2000ETF (563300)",
    "etf:513520": "日经225ETF (513520)",
    "etf:513030": "德国DAX ETF (513030)",
    "macro:CN10Y": "中国10年期国债收益率 (CN10Y)",
    "macro:US10Y": "美国10年期国债收益率 (US10Y)",
    "val:hk_tech:pe_pct": "恒生科技PE历史分位",
    "val:csindex:H30269:pe2": "红利低波调和PE2 (H30269)",
    "dy:csindex:H30269": "红利低波股息率 (H30269)",
    "dy:csindex:000922": "中证红利股息率 (000922)",
    "val:csindex:000300:pe2": "沪深300调和PE2 (000300)",
    "val:shiller:cape": "美股 Shiller CAPE",
    "gold:etf": "黄金ETF (518880)",
}

_VERDICT_LABELS: Dict[str, str] = {
    "VETO": "暂缓 / 红线拦截 (VETO)",
    "WARN": "谨慎观察 (WARN)",
    "VERIFIED_PASS": "实证支持 (VERIFIED_PASS)",
    "DATA_UNAVAILABLE": "数据缺失待补核 (DATA_UNAVAILABLE)",
}

_DIRECTION_LABELS: Dict[str, str] = {
    "BULLISH": "看多 / 增配",
    "BEARISH": "看空 / 防守减仓",
    "HEDGE": "对冲 / 尾部风控",
    "FRAMEWORK": "配置框架 / 纪律",
    "NEUTRAL": "中性观察",
}

_HORIZON_LABELS: Dict[str, str] = {
    "SHORT": "短期 (<1年)",
    "MEDIUM": "中期 (1–3年)",
    "LONG": "长期 (3–5年+)",
    "EVERGREEN": "常青原则",
}


@dataclass
class EvidenceItem:
    """标准化定量证据条目。"""

    series_id: str
    metric: str  # latest | return_1y | mdd_1y | return_5y | mdd_5y | qdii_static_premium
    value: Optional[float]
    as_of_date: Optional[str]
    source: str
    currency: str
    status: str  # OK | DATA_UNAVAILABLE
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GuardrailCheck:
    """单条 R-001~R-009 实证护栏核查结果。"""

    rule_id: str
    name: str
    verdict: str  # PASS | WARN | VETO
    detail: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SpecProbeResult:
    """候选 SpecV1 编译、强校验与干跑探活结果。"""

    applicable: bool
    eval_spec: Dict[str, Any] = field(default_factory=dict)
    kill_spec: Dict[str, Any] = field(default_factory=dict)
    eval_validation_status: str = "EMPTY"  # VALID | SPEC_ERROR | EMPTY | NOT_APPLICABLE
    kill_validation_status: str = "EMPTY"
    eval_validation_errors: List[str] = field(default_factory=list)
    kill_validation_errors: List[str] = field(default_factory=list)
    eval_probe_status: str = "SKIPPED"  # OK | WATCHING | TRIGGERED | HIT | MISS | DATA_UNAVAILABLE | SKIPPED
    kill_probe_status: str = "SKIPPED"
    probe_note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


DEFAULT_REDTEAM_MODEL_SOURCE = "AGENT_NATIVE_REDTEAM"


def _normalize_str_list(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip(" \t\r\n-•*") for p in re.split(r"[\r\n]+", raw) if p.strip()]
        return [p for p in parts if p]
    if isinstance(raw, Sequence):
        out: List[str] = []
        for item in raw:
            txt = str(item or "").strip()
            if txt:
                out.append(txt)
        return out
    txt = str(raw).strip()
    return [txt] if txt else []


def _normalize_system_delta(raw: Any) -> Optional[Dict[str, Any]]:
    """归一化可选的跨书体系合流覆盖字段（system_delta）。"""
    if not isinstance(raw, Mapping):
        return None
    target_slots = [
        str(s).strip().upper()
        for s in _normalize_str_list(raw.get("target_slots"))
        if str(s).strip().upper() in _DEFAULT_PLAYBOOK_SLOTS
    ]
    relation_type = str(raw.get("relation_type") or "").strip()
    if relation_type not in _CANONICAL_RELATION_TYPES:
        relation_type = ""
    cross_book_relation = str(raw.get("cross_book_relation") or "").strip()
    decision_tier = str(raw.get("decision_tier") or "").strip()
    if decision_tier not in _CANONICAL_DECISION_TIERS:
        decision_tier = ""
    related_rules = _normalize_str_list(raw.get("related_rules"))
    related_books = _normalize_str_list(raw.get("related_books"))
    writeback_checklist = _normalize_str_list(raw.get("writeback_checklist"))

    if not any(
        (
            target_slots,
            relation_type,
            cross_book_relation,
            decision_tier,
            related_rules,
            related_books,
            writeback_checklist,
        )
    ):
        return None
    return {
        "target_slots": target_slots,
        "relation_type": relation_type,
        "cross_book_relation": cross_book_relation,
        "decision_tier": decision_tier,
        "related_rules": related_rules,
        "related_books": related_books,
        "writeback_checklist": writeback_checklist,
    }


def normalize_redteam_review(raw: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """校验并归一化结构化脱敏红队审校对象；内容全空时返回 None（保持向后兼容）。"""
    if not isinstance(raw, Mapping):
        return None
    steelman_bear_case = str(raw.get("steelman_bear_case") or "").strip()
    base_rate_check = str(raw.get("base_rate_check") or "").strip()
    blind_spots = _normalize_str_list(raw.get("blind_spots"))
    spot_check_targets = _normalize_str_list(raw.get("spot_check_targets"))
    confidence_grade = str(raw.get("confidence_grade") or "").strip()
    summary = str(raw.get("summary") or "").strip()
    system_delta = _normalize_system_delta(raw.get("system_delta"))

    if not any((steelman_bear_case, base_rate_check, blind_spots, spot_check_targets, summary)):
        return None

    model_source = str(raw.get("model_source") or DEFAULT_REDTEAM_MODEL_SOURCE).strip() or DEFAULT_REDTEAM_MODEL_SOURCE
    blind_author = True if raw.get("blind_author") is None else bool(raw.get("blind_author"))
    out: Dict[str, Any] = {
        "steelman_bear_case": steelman_bear_case,
        "base_rate_check": base_rate_check,
        "blind_spots": blind_spots,
        "spot_check_targets": spot_check_targets,
        "confidence_grade": confidence_grade,
        "summary": summary,
        "model_source": model_source,
        "blind_author": blind_author,
    }
    if system_delta is not None:
        out["system_delta"] = system_delta
    return out


def apply_redteam_review_to_brief(
    brief: ResearchBrief,
    redteam_review: Optional[Mapping[str, Any]],
) -> ResearchBrief:
    """将归一化后的脱敏红队审校应用到 `ResearchBrief`；未提供时保持 `LLM_DISABLED_BY_CONFIG`。"""
    norm = normalize_redteam_review(redteam_review)
    if norm is None:
        return brief
    brief.redteam_review = norm
    brief.llm_redteam_status = norm["model_source"]
    if norm["summary"]:
        brief.llm_redteam_notes = norm["summary"]
    else:
        grade_s = norm["confidence_grade"] or "未评级"
        blind_s = "已脱敏" if norm["blind_author"] else "未脱敏"
        brief.llm_redteam_notes = f"Agent 原生脱敏红队已完成审校（{blind_s}，置信度={grade_s}）。"
    return brief


def normalize_executable_rules(raw: Any) -> List[str]:
    """归一化核心可执行规则列表（不看原文也能照做的具体步骤）。"""
    return _normalize_str_list(raw)


def normalize_claim_comparisons(raw: Any) -> List[Dict[str, str]]:
    """归一化原文观点 vs 本组合一手实盘数据的逐条对照表。"""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    rows: List[Dict[str, str]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        claim = str(item.get("claim") or item.get("thesis_claim") or "").strip()
        live_data = str(item.get("live_data") or item.get("evidence") or "").strip()
        verdict = str(item.get("verdict") or item.get("conclusion") or "").strip()
        implication = str(item.get("implication") or item.get("meaning") or "").strip()
        if not any((claim, live_data, verdict, implication)):
            continue
        rows.append(
            {
                "claim": claim or "-",
                "live_data": live_data or "-",
                "verdict": verdict or "-",
                "implication": implication or "-",
            }
        )
    return rows


@dataclass
class ResearchBrief:
    """Stage 2 定量事实核验简报。"""

    brief_id: str
    article_id: str
    thesis_id: str
    as_of: str
    title: str
    source_key: str
    direction: str
    horizon: str
    primary_asset: str
    verdict: str  # VERIFIED_PASS | WARN | VETO | DATA_UNAVAILABLE
    evidence: List[EvidenceItem] = field(default_factory=list)
    qdii_check: Dict[str, Any] = field(default_factory=dict)
    guardrails: List[GuardrailCheck] = field(default_factory=list)
    spec_probe: SpecProbeResult = field(default_factory=lambda: SpecProbeResult(applicable=False))
    llm_redteam_status: str = "LLM_DISABLED_BY_CONFIG"
    llm_redteam_notes: str = "未配置外部 LLM API Key，仅执行确定性定量核验与护栏审计。"
    redteam_review: Optional[Dict[str, Any]] = None
    executable_rules: List[str] = field(default_factory=list)
    claim_comparisons: List[Dict[str, Any]] = field(default_factory=list)
    book_reference_md: str = ""
    counterfactual_study: Optional[Dict[str, Any]] = None
    markdown_path: str = ""
    summary_md: str = ""
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "brief_id": self.brief_id,
            "article_id": self.article_id,
            "thesis_id": self.thesis_id,
            "as_of": self.as_of,
            "title": self.title,
            "source_key": self.source_key,
            "direction": self.direction,
            "horizon": self.horizon,
            "primary_asset": self.primary_asset,
            "verdict": self.verdict,
            "evidence": [e.to_dict() for e in self.evidence],
            "qdii_check": self.qdii_check,
            "guardrails": [g.to_dict() for g in self.guardrails],
            "spec_probe": self.spec_probe.to_dict(),
            "llm_redteam_status": self.llm_redteam_status,
            "llm_redteam_notes": self.llm_redteam_notes,
            "redteam_review": self.redteam_review,
            "executable_rules": list(self.executable_rules),
            "claim_comparisons": list(self.claim_comparisons),
            "book_reference_md": self.book_reference_md,
            "counterfactual_study": self.counterfactual_study,
            "markdown_path": self.markdown_path,
            "created_at": self.created_at,
        }

    def to_store_record(self, *, feishu_record_id: str = "") -> Dict[str, Any]:
        return {
            "brief_id": self.brief_id,
            "article_id": self.article_id,
            "thesis_id": self.thesis_id,
            "brief_type": "quant_verify",
            "verdict": self.verdict,
            "summary_md": self.summary_md,
            "metrics": {
                "as_of": self.as_of,
                "primary_asset": self.primary_asset,
                "evidence": [e.to_dict() for e in self.evidence],
                "qdii_check": self.qdii_check,
                "guardrails": [g.to_dict() for g in self.guardrails],
                "spec_probe": {
                    "applicable": self.spec_probe.applicable,
                    "eval_validation_status": self.spec_probe.eval_validation_status,
                    "kill_validation_status": self.spec_probe.kill_validation_status,
                    "eval_probe_status": self.spec_probe.eval_probe_status,
                    "kill_probe_status": self.spec_probe.kill_probe_status,
                    "probe_note": self.spec_probe.probe_note,
                },
                "llm_redteam_status": self.llm_redteam_status,
                "llm_redteam_notes": self.llm_redteam_notes,
                "redteam_review": self.redteam_review,
                "executable_rules": list(self.executable_rules),
                "claim_comparisons": list(self.claim_comparisons),
                "book_reference_md": self.book_reference_md,
                "counterfactual_study": self.counterfactual_study,
                "markdown_path": self.markdown_path,
            },
            "eval_spec": self.spec_probe.eval_spec,
            "kill_spec": self.spec_probe.kill_spec,
            "feishu_record_id": feishu_record_id,
            "created_at": self.created_at,
        }


def _safe_load_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _shift_date(iso_date: str, days: int) -> str:
    dt = datetime.strptime(iso_date[:10], "%Y-%m-%d").date()
    return (dt + timedelta(days=days)).isoformat()


def _collect_series_to_probe(thesis: ThesisCard, max_series: int = 8) -> List[str]:
    ordered: List[str] = []
    seen = set()

    def _add(sid: str) -> None:
        s = (sid or "").strip()
        if s and ":" in s and s not in seen and len(ordered) < max_series:
            seen.add(s)
            ordered.append(s)

    for sid in thesis.assets:
        _add(sid)
    for sid in list(thesis.assets)[:3]:
        for comp in COMPANION_SERIES_MAP.get(sid, ()):
            _add(comp)
    return ordered


def _probe_series_evidence(
    series_ids: Sequence[str],
    *,
    as_of: str,
    provider: SeriesProviderProtocol,
) -> List[EvidenceItem]:
    """用 `SettlementSeriesProvider` 确定性获取最新点位 + 1Y/5Y 收益与最大回撤。"""
    items: List[EvidenceItem] = []
    start_1y = _shift_date(as_of, -365)
    start_5y = _shift_date(as_of, -365 * 5)

    for sid in series_ids:
        # 1) 最新 as-of 点位
        try:
            pt = provider.get_point_as_of(sid, as_of=as_of, adjust="hfq")
        except Exception as exc:  # noqa: BLE001
            items.append(
                EvidenceItem(
                    series_id=sid,
                    metric="latest",
                    value=None,
                    as_of_date=None,
                    source="settlement_series",
                    currency="UNKNOWN",
                    status="DATA_UNAVAILABLE",
                    reason=f"{type(exc).__name__}: {exc}",
                )
            )
            continue

        if pt.available and pt.value is not None:
            items.append(
                EvidenceItem(
                    series_id=sid,
                    metric="latest",
                    value=round(float(pt.value), 6),
                    as_of_date=pt.data_date,
                    source=pt.source,
                    currency=pt.currency,
                    status="OK",
                )
            )
        else:
            items.append(
                EvidenceItem(
                    series_id=sid,
                    metric="latest",
                    value=None,
                    as_of_date=pt.data_date,
                    source=pt.source,
                    currency=pt.currency,
                    status="DATA_UNAVAILABLE",
                    reason=pt.reason or pt.status or "DATA_UNAVAILABLE",
                )
            )

        # 2) 价格型序列追加近 1Y 与 5Y 含息收益及回撤
        if sid.startswith(("etf:", "idx:", "gold:")):
            for label, start_dt in (("1y", start_1y), ("5y", start_5y)):
                try:
                    win = provider.get_window_as_of(sid, start_date=start_dt, as_of=as_of, adjust="hfq")
                except Exception as exc:  # noqa: BLE001
                    items.append(
                        EvidenceItem(
                            series_id=sid,
                            metric=f"return_{label}",
                            value=None,
                            as_of_date=None,
                            source="settlement_series",
                            currency="UNKNOWN",
                            status="DATA_UNAVAILABLE",
                            reason=f"{type(exc).__name__}: {exc}",
                        )
                    )
                    continue

                if win.available and win.start_value and win.end_value:
                    ret_pct = (win.end_value / win.start_value - 1.0) * 100.0
                    items.append(
                        EvidenceItem(
                            series_id=sid,
                            metric=f"return_{label}",
                            value=round(ret_pct, 2),
                            as_of_date=win.end_date,
                            source=win.source,
                            currency=win.currency,
                            status="OK",
                            reason=f"{win.start_date}–{win.end_date}",
                        )
                    )
                    if win.max_drawdown_from_peak is not None:
                        items.append(
                            EvidenceItem(
                                series_id=sid,
                                metric=f"mdd_{label}",
                                value=round(win.max_drawdown_from_peak * 100.0, 2),
                                as_of_date=win.end_date,
                                source=win.source,
                                currency=win.currency,
                                status="OK",
                                reason=f"{win.start_date}–{win.end_date}",
                            )
                        )
                else:
                    items.append(
                        EvidenceItem(
                            series_id=sid,
                            metric=f"return_{label}",
                            value=None,
                            as_of_date=win.end_date,
                            source=win.source,
                            currency=win.currency,
                            status="DATA_UNAVAILABLE",
                            reason=win.reason or win.status or "DATA_UNAVAILABLE",
                        )
                    )

    return items


def _parse_iso_date_safe(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _pick_shadow_premium(row: Mapping[str, Any]) -> Tuple[Optional[float], str]:
    """从影子 CSV 行提取溢价：优先 IOPV 溢价，回退静态溢价。"""
    for col, ptype in (
        ("iopv_premium", "iopv"),
        ("iopv_premium_pct", "iopv"),
        ("static_premium", "static"),
        ("static_premium_pct", "static"),
    ):
        val = row.get(col)
        if val is None or val == "":
            continue
        try:
            fval = float(val)
        except (TypeError, ValueError):
            continue
        if fval == fval:  # 排除 NaN
            return fval, ptype
    return None, "static"


_BOND_TOPIC_HINTS: Tuple[str, ...] = (
    "修正久期",
    "久期",
    "凸性",
    "收益率曲线",
    "子弹型",
    "哑铃型",
    "阶梯型",
    "债券市场",
    "债券策略",
    "国债策略",
)
_EQUITY_QDII_BUY_RE = re.compile(
    r"(?:买入|加仓|建仓|重仓|抄底|定投|追买|配置)\s*(?:标普\s*500|纳指|纳斯达克|513500|513100|美股\s*qdii)",
    re.IGNORECASE,
)
_NEGATION_IN_CLAUSE_RE = re.compile(r"(?:严禁|禁止|切忌|不要|避免|拒绝|不得|暂缓|勿|不可|绝不|不建议|不代表|而非|禁|不)")
_CLAUSE_SPLIT_RE = re.compile(r"[，。；;！!？?\n]")


def _is_bond_topic_context(thesis: ThesisCard, article_text: str, chart_mode: str = "") -> bool:
    """判定当前论点/文章是否属于债券主题（用于隔离权益类 QDII R-002 误伤与债券专属路由）。"""
    if str(chart_mode or "").strip().lower() == "bond_duration":
        return True
    topic = str(getattr(thesis, "topic", "") or "").strip()
    if topic == "债券":
        return True
    title_low = str(getattr(thesis, "title", "") or "").lower()
    if str(getattr(thesis, "primary_asset", "") or "") in _BOND_ETFS and any(
        k in title_low for k in _BOND_TOPIC_HINTS
    ):
        return True
    return False


def _advocates_buying_equity_qdii(thesis: ThesisCard, article_text: str) -> bool:
    """判定文章是否真正主张买入权益类 QDII（513500/513100 等）；明确排除同分句否定语境与控制变量对照。"""
    primary = str(getattr(thesis, "primary_asset", "") or "")
    primary_code = primary.split(":", 1)[1] if primary.startswith("etf:") else ""
    if primary_code in _QDII_CODES and str(getattr(thesis, "direction", "") or "").upper() == "BULLISH":
        return True
    blob = f"{thesis.title}\n{thesis.core_summary}\n{article_text or ''}"
    for m in _EQUITY_QDII_BUY_RE.finditer(blob):
        window = blob[max(0, m.start() - 18) : m.start()]
        # 仅取当前分句（最后一个分句标点之后）判断是否存在否定词
        clause_prefix = _CLAUSE_SPLIT_RE.split(window)[-1].strip()
        if not _NEGATION_IN_CLAUSE_RE.search(clause_prefix):
            return True
    return False


def _check_qdii_r002(
    thesis: ThesisCard,
    article_text: str,
    *,
    as_of: Optional[str] = None,
    allow_live_qdii: bool = False,
    cache_search_dirs: Sequence[Path] = (OUTPUTS_DIR, CACHE_DIR),
    shadow_path: Optional[Path] = DEFAULT_QDII_SHADOW_PATH,
    max_staleness_days: int = DEFAULT_QDII_MAX_STALENESS_DAYS,
    live_refresh_staleness_days: int = DEFAULT_QDII_LIVE_REFRESH_DAYS,
    chart_mode: str = "",
) -> Tuple[Dict[str, Any], List[EvidenceItem]]:
    """当论点涉及美股/QDII 标的时核查 R-002 溢价红线（严格 as-of 防前视，失败标 DATA_UNAVAILABLE）。

    主题隔离原则：当文章属债券主题且正文并未主张买入权益类 QDII（如标普500/纳指100）时，
    不以 513500/513100 权益溢价误伤债券策略触发 R-002 VETO。
    """
    if _is_bond_topic_context(thesis, article_text, chart_mode=chart_mode) and not _advocates_buying_equity_qdii(
        thesis, article_text
    ):
        return {
            "triggered": False,
            "status": "NOT_APPLICABLE",
            "items": [],
            "isolated_reason": "债券主题未主张买入权益类 QDII，已隔离 513500/513100 溢价误伤",
        }, []

    codes = [
        sid.split(":", 1)[1]
        for sid in thesis.assets
        if sid.startswith("etf:") and sid.split(":", 1)[1] in _QDII_CODES
    ]
    text_low = f"{thesis.title}\n{article_text}".lower()
    mentions_qdii = bool(codes) or any(k in text_low for k in ("qdii", "标普500", "纳指", "纳斯达克", "s&p 500", "nasdaq"))
    if not mentions_qdii:
        return {"triggered": False, "status": "NOT_APPLICABLE", "items": []}, []

    as_of_dt = _parse_iso_date_safe(as_of) or date.today()
    as_of_iso = as_of_dt.isoformat()

    target_codes = codes or ["513500", "513100"]
    evidence_items: List[EvidenceItem] = []
    results: List[Dict[str, Any]] = []

    cached_premiums: Dict[str, Dict[str, Any]] = {}
    stale_reasons: Dict[str, str] = {}

    # 1) 优先读取本地影子日志 data/qdii_iopv_shadow.csv（严格 date <= as_of 防未来函数，带陈旧度门禁）
    if shadow_path is not None:
        shadow_file = Path(shadow_path)
        if shadow_file.is_file():
            try:
                shadow_df = qdii_screen._read_shadow(shadow_file)
            except Exception:  # noqa: BLE001 - fail-closed
                shadow_df = None
            if shadow_df is not None and not shadow_df.empty:
                for c in target_codes:
                    sub = shadow_df[shadow_df["code"].astype(str).str.zfill(6) == c]
                    best_row: Optional[Tuple[date, float, str]] = None
                    for _, row in sub.iterrows():
                        obs_dt = _parse_iso_date_safe(row.get("run_date"))
                        if obs_dt is None or obs_dt > as_of_dt:
                            continue
                        prem_val, ptype = _pick_shadow_premium(row)
                        if prem_val is None:
                            continue
                        if best_row is None or obs_dt >= best_row[0]:
                            best_row = (obs_dt, prem_val, ptype)
                    if best_row is not None:
                        obs_dt, prem_val, ptype = best_row
                        gap_days = (as_of_dt - obs_dt).days
                        if gap_days <= max_staleness_days:
                            cached_premiums[c] = {
                                "code": c,
                                "premium_pct": float(prem_val),
                                "premium_type": ptype,
                                "as_of_date": obs_dt.isoformat(),
                                "gap_days": gap_days,
                                "source": f"qdii_shadow:{shadow_file.name}({ptype})",
                            }
                        else:
                            stale_reasons[c] = (
                                f"影子日志过期: 最新 {obs_dt.isoformat()} 距 as_of={as_of_iso} 已 {gap_days} 天"
                                f" (上限 {max_staleness_days} 天)"
                            )

    # 2) 读取本地 *qdii*.json 缓存（若影子缺失，或缓存观测日更新且 <= as_of 且未过期）
    for base in cache_search_dirs:
        if not base.is_dir():
            continue
        candidates = sorted(
            [p for p in base.rglob("*qdii*.json") if p.is_file()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for path in candidates[:3]:
            data = _safe_load_json(path)
            rows = data.get("onshore") or data.get("etfs") or data.get("items") or []
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    c = str(row.get("code") or "").zfill(6)
                    if c not in target_codes:
                        continue
                    prem_val = None
                    ptype = "static"
                    for key, kind in (
                        ("iopv_premium_pct", "iopv"),
                        ("iopv_premium", "iopv"),
                        ("static_premium_pct", "static"),
                        ("static_premium", "static"),
                        ("premium_pct", "static"),
                    ):
                        raw_v = row.get(key)
                        if raw_v is not None and raw_v != "":
                            try:
                                fv = float(raw_v)
                                if fv == fv:
                                    prem_val = fv
                                    ptype = kind
                                    break
                            except (TypeError, ValueError):
                                continue
                    if prem_val is None:
                        continue
                    raw_dt_str = str(row.get("run_date") or row.get("as_of") or row.get("nav_date") or data.get("as_of") or "")
                    obs_dt = _parse_iso_date_safe(raw_dt_str)
                    if obs_dt is not None:
                        if obs_dt > as_of_dt:
                            continue
                        gap_days = (as_of_dt - obs_dt).days
                        if gap_days > max_staleness_days:
                            stale_reasons.setdefault(
                                c,
                                f"本地QDII缓存过期: {obs_dt.isoformat()} 距 as_of={as_of_iso} 已 {gap_days} 天 (上限 {max_staleness_days} 天)",
                            )
                            continue
                        obs_iso = obs_dt.isoformat()
                    else:
                        gap_days = 0
                        obs_iso = raw_dt_str

                    prev = cached_premiums.get(c)
                    if prev is None or (obs_iso and str(prev.get("as_of_date") or "") < obs_iso):
                        cached_premiums[c] = {
                            "code": c,
                            "premium_pct": float(prem_val),
                            "premium_type": ptype,
                            "as_of_date": obs_iso,
                            "gap_days": gap_days,
                            "source": f"local_cache:{path.name}",
                        }

    # 3) 若允许联网且本地缓存/影子缺失或超过 live_refresh_staleness_days（默认 3 天），实时拉取最新静态溢价
    if allow_live_qdii:
        need_live_codes = [
            c
            for c in target_codes
            if (c not in cached_premiums) or (int(cached_premiums[c].get("gap_days", 0)) > live_refresh_staleness_days)
        ]
        if need_live_codes:
            try:
                q_res = qdii_screen.fetch_onshore_quotes(need_live_codes)
                n_res = qdii_screen.fetch_nav(need_live_codes, page_size=5)
                if q_res.available and n_res.available:
                    quotes = q_res.get("quotes") or {}
                    navs = n_res.get("nav") or {}
                    for c in need_live_codes:
                        q = quotes.get(c)
                        n = navs.get(c)
                        if q and n and float(n["nav"]) > 0:
                            prem_pct = (float(q["price"]) / float(n["nav"]) - 1.0) * 100.0
                            cached_premiums[c] = {
                                "code": c,
                                "premium_pct": round(prem_pct, 2),
                                "premium_type": "static",
                                "as_of_date": str(n.get("nav_date") or as_of_iso),
                                "gap_days": 0,
                                "source": f"{q_res.source} / {n_res.source}",
                            }
            except Exception:
                pass

    worst_verdict = "DATA_UNAVAILABLE"
    for c in target_codes:
        hit = cached_premiums.get(c)
        if hit is not None:
            prem_val = round(float(hit["premium_pct"]), 2)
            ptype = str(hit.get("premium_type") or "static")
            v = "VETO" if prem_val > 5.0 else ("WARN" if prem_val > 2.0 else "PASS")
            results.append(
                {
                    "code": c,
                    "static_premium_pct": prem_val,
                    "premium_pct": prem_val,
                    "premium_type": ptype,
                    "as_of_date": hit.get("as_of_date") or None,
                    "source": hit.get("source") or "qdii_screen",
                    "verdict": v,
                }
            )
            evidence_items.append(
                EvidenceItem(
                    series_id=f"etf:{c}",
                    metric="qdii_iopv_premium" if ptype == "iopv" else "qdii_static_premium",
                    value=prem_val,
                    as_of_date=hit.get("as_of_date") or None,
                    source=str(hit.get("source") or "qdii_screen"),
                    currency="PCT",
                    status="OK",
                    reason=f"R-002={v}",
                )
            )
            if worst_verdict == "DATA_UNAVAILABLE" or (v == "VETO") or (v == "WARN" and worst_verdict == "PASS"):
                worst_verdict = v
        else:
            fail_reason = stale_reasons.get(c) or "未命中本地QDII溢价缓存/影子且未启用或不可达实时行情"
            results.append(
                {
                    "code": c,
                    "static_premium_pct": None,
                    "premium_pct": None,
                    "premium_type": "static",
                    "as_of_date": None,
                    "source": "qdii_screen",
                    "verdict": "DATA_UNAVAILABLE",
                }
            )
            evidence_items.append(
                EvidenceItem(
                    series_id=f"etf:{c}",
                    metric="qdii_static_premium",
                    value=None,
                    as_of_date=None,
                    source="qdii_screen",
                    currency="PCT",
                    status="DATA_UNAVAILABLE",
                    reason=fail_reason,
                )
            )

    return {
        "triggered": True,
        "status": worst_verdict,
        "items": results,
    }, evidence_items


def evaluate_guardrails(
    thesis: ThesisCard,
    article_text: str,
    *,
    position_config: Mapping[str, Any],
    qdii_check: Mapping[str, Any],
    evidence: Sequence[EvidenceItem],
) -> List[GuardrailCheck]:
    """逐条核对 `config/position_config.json` R-001 ~ R-009 实证铁律，返回 PASS / WARN / VETO。"""
    raw_rules = (position_config.get("fund_selection_guardrails") or {}).get("rules") or []
    rule_names = {str(r.get("id")): str(r.get("name") or r.get("id")) for r in raw_rules if r.get("id")}

    text = f"{thesis.title}\n{article_text}"
    low = text.lower()
    asset_set = set(thesis.assets)
    checks: List[GuardrailCheck] = []

    def _name(rid: str, fallback: str) -> str:
        return rule_names.get(rid, fallback)

    # R-001: 全收益基准铁律
    if ("价格指数" in text or "不含分红" in text) and not any(k in text for k in ("全收益", "含息", "后复权", "total return")):
        checks.append(GuardrailCheck("R-001", _name("R-001", "全收益基准铁律"), "WARN", "引用价格指数且未见全收益/含息复权口径说明"))
    else:
        checks.append(GuardrailCheck("R-001", _name("R-001", "全收益基准铁律"), "PASS", "未发现价格指数裸比口径违背"))

    # R-002: 份额费率与 QDII 溢价铁律
    qdii_status = str(qdii_check.get("status") or "NOT_APPLICABLE")
    premium_claims = [c["value"] for c in thesis.numeric_claims if c["metric"] == "premium_pct"]
    if qdii_status == "VETO" or (any(v > 5.0 for v in premium_claims) and thesis.direction == "BULLISH"):
        checks.append(GuardrailCheck("R-002", _name("R-002", "份额费率与QDII溢价铁律"), "VETO", "场内 QDII 溢价 >5%，触发 R-002 一票否决"))
    elif qdii_status == "WARN" or re.search(r"(?:长期|长持|持有超过[6六]个月).{0,15}C类", text):
        checks.append(GuardrailCheck("R-002", _name("R-002", "份额费率与QDII溢价铁律"), "WARN", "QDII 溢价处于 2%–5% 警戒区间或存在长持 C 类提示"))
    elif qdii_check.get("triggered") and qdii_status == "DATA_UNAVAILABLE":
        checks.append(GuardrailCheck("R-002", _name("R-002", "份额费率与QDII溢价铁律"), "WARN", "命中美股/QDII 标的但实时溢价 DATA_UNAVAILABLE，建仓前须人工核验 IOPV 溢价"))
    elif qdii_check.get("isolated_reason"):
        checks.append(GuardrailCheck("R-002", _name("R-002", "份额费率与QDII溢价铁律"), "PASS", str(qdii_check["isolated_reason"])))
    else:
        checks.append(GuardrailCheck("R-002", _name("R-002", "份额费率与QDII溢价铁律"), "PASS", "未触碰 QDII 溢价或费率红线"))

    # R-003: 反新指数回测包装与编制修订核查铁律
    if (asset_set & _REVISED_INDEX_SERIES) and any(k in text for k in ("历史分位", "十年分位", "回测")) and not any(
        k in text for k in ("修订", "改规", "扩容", "折价参考")
    ):
        checks.append(GuardrailCheck("R-003", _name("R-003", "反新指数回测包装与编制修订核查铁律"), "WARN", "红利低波/恒生科技曾发生编制修订，历史分位与回测须折价参考"))
    else:
        checks.append(GuardrailCheck("R-003", _name("R-003", "反新指数回测包装与编制修订核查铁律"), "PASS", "未发现忽视编制修订的旧分位盲从"))

    # R-004: 调和平均加权 PE 估值铁律
    if any(k in text for k in ("算术平均PE", "算术平均市盈率", "等权PE")) and "调和平均" not in text:
        checks.append(GuardrailCheck("R-004", _name("R-004", "调和平均加权PE估值铁律"), "VETO", "使用算术平均 PE，违背 R-004 调和平均加权 PE（市盈率2）口径"))
    else:
        checks.append(GuardrailCheck("R-004", _name("R-004", "调和平均加权PE估值铁律"), "PASS", "未检测到算术平均 PE 口径错误"))

    # R-005: 实证数据前置铁律
    if thesis.direction in ("BULLISH", "BEARISH") and len(thesis.numeric_claims) == 0:
        checks.append(GuardrailCheck("R-005", _name("R-005", "实证数据前置铁律"), "WARN", "方向性观点缺少可核验数字或历史样本指标，须补充实证检验"))
    else:
        checks.append(GuardrailCheck("R-005", _name("R-005", "实证数据前置铁律"), "PASS", f"抽取到 {len(thesis.numeric_claims)} 项可核验数值指标"))

    # R-006: 估值工具分资产适用边界铁律
    if (asset_set & _TECH_GROWTH_SERIES) and thesis.direction == "BULLISH" and any(
        k in text for k in ("PE分位", "低估值抄底", "估值极低", "静态PE", "市盈率处于低位")
    ):
        checks.append(GuardrailCheck("R-006", _name("R-006", "估值工具分资产适用边界铁律"), "VETO", "科技成长赛道静态 PE/PB 预测力 R²<10%，严禁单凭低估值抄底"))
    elif thesis.horizon == "SHORT" and any(k in text for k in ("估值分位", "ERP", "市盈率")):
        checks.append(GuardrailCheck("R-006", _name("R-006", "估值工具分资产适用边界铁律"), "WARN", "1 年内短线估值择时 R²<6%，估值工具仅适用 3-5 年中长期持有"))
    else:
        checks.append(GuardrailCheck("R-006", _name("R-006", "估值工具分资产适用边界铁律"), "PASS", "估值工具适用资产与周期边界合规"))

    # R-007: 滚动窗口防中枢下漂与跨市场口径对齐铁律
    if ("cn10y" in low or "中国十年期" in text) and any(k in text for k in ("纳指", "标普500")) and ("erp" in low or "股债性价比" in text):
        checks.append(GuardrailCheck("R-007", _name("R-007", "滚动窗口防中枢下漂与跨市场口径对齐铁律"), "VETO", "疑似用 CN10Y 与美股盈利收益率跨币种计算 ERP，口径错配"))
    elif any(k in text for k in ("全历史分位", "成立以来分位")) and not any(k in text for k in ("5年滚动", "60M", "五年滚动")):
        checks.append(GuardrailCheck("R-007", _name("R-007", "滚动窗口防中枢下漂与跨市场口径对齐铁律"), "WARN", "使用全历史扩张分位，应优先核对 5 年(60M)滚动分位防中枢下漂"))
    else:
        checks.append(GuardrailCheck("R-007", _name("R-007", "滚动窗口防中枢下漂与跨市场口径对齐铁律"), "PASS", "滚动窗口与跨市场本币口径未见违背"))

    # R-008: 真假防守识别与相关性簇红线
    pe2_hlv = next(
        (e.value for e in evidence if e.series_id == "val:csindex:H30269:pe2" and e.status == "OK" and e.value is not None),
        None,
    )
    if any(k in text for k in ("黄金替代现金", "黄金当现金", "有色防守", "红利替代短融", "红利低波零回撤")):
        checks.append(GuardrailCheck("R-008", _name("R-008", "真假防守识别与相关性簇红线"), "VETO", "将高波商品或红利股票误当零波动现金防守垫"))
    elif "etf:512890" in asset_set and thesis.direction == "BULLISH" and pe2_hlv is not None and pe2_hlv > 8.5:
        checks.append(GuardrailCheck("R-008", _name("R-008", "真假防守识别与相关性簇红线"), "WARN", f"红利低波当前调和 PE2={pe2_hlv:.2f} 偏高，遵循 R-008 禁追高"))
    else:
        checks.append(GuardrailCheck("R-008", _name("R-008", "真假防守识别与相关性簇红线"), "PASS", "真固收与高波商品/权益风险簇边界清晰"))

    # R-009: 宏观利率实证红线
    if any(k in text for k in ("降息长债必涨", "首次降息必涨", "美联储降息美债必涨")):
        checks.append(GuardrailCheck("R-009", _name("R-009", "宏观利率实证红线与本地数据优先检索"), "VETO", "宣称美联储降息长端美债必涨，违背非衰退降息长端利率可反弹的实证"))
    elif ("美债利率" in text or "us10y" in low) and ("恒生科技" in text or "etf:513180" in asset_set) and any(
        k in text for k in ("决定", "必涨", "重仓抄底")
    ):
        checks.append(GuardrailCheck("R-009", _name("R-009", "宏观利率实证红线与本地数据优先检索"), "WARN", "美债利率对恒生科技月度解释度不显著(R²=3.7%)，禁作单一重仓依据"))
    else:
        checks.append(GuardrailCheck("R-009", _name("R-009", "宏观利率实证红线与本地数据优先检索"), "PASS", "未发现单一宏观利率叙事过度外推"))

    return checks


def compile_candidate_specs(
    thesis: ThesisCard,
    *,
    as_of: str,
    evidence: Sequence[EvidenceItem],
    provider: SeriesProviderProtocol,
) -> SpecProbeResult:
    """对有明确可度量标的与方向的论点编译候选 SpecV1，并用 validate_spec_json + 干跑探活。"""
    sid = thesis.primary_asset
    direction = thesis.direction
    if not sid or ":" not in sid or direction not in ("BULLISH", "BEARISH", "HEDGE"):
        return SpecProbeResult(
            applicable=False,
            eval_validation_status="NOT_APPLICABLE",
            kill_validation_status="NOT_APPLICABLE",
            probe_note=f"论点方向={direction} 或无明确可度量标的({sid!r})，跳过 SpecV1 编译",
        )

    latest_map = {
        e.series_id: e.value for e in evidence if e.metric == "latest" and e.status == "OK" and e.value is not None
    }
    latest_val = latest_map.get(sid)

    eval_spec: Dict[str, Any]
    kill_spec: Dict[str, Any]

    if sid.startswith(("etf:", "idx:", "gold:")):
        is_bond = sid in _BOND_ETFS
        if direction == "BULLISH":
            target_ret = 0.02 if is_bond else 0.05
            stop_dd = -0.03 if is_bond else -0.10
            eval_spec = {
                "version": "1.0",
                "logic": "ALL",
                "rules": [{"metric": "return_pct", "symbol": sid, "adjust": "hfq", "op": ">=", "threshold": target_ret}],
            }
            kill_spec = {
                "version": "1.0",
                "logic": "ANY",
                "rules": [
                    {
                        "metric": "drawdown",
                        "symbol": sid,
                        "mode": "from_entry",
                        "adjust": "hfq",
                        "op": "<=",
                        "threshold": stop_dd,
                    }
                ],
            }
        elif direction == "BEARISH":
            target_ret = -0.02 if is_bond else -0.05
            stop_ret = 0.03 if is_bond else 0.10
            eval_spec = {
                "version": "1.0",
                "logic": "ALL",
                "rules": [{"metric": "return_pct", "symbol": sid, "adjust": "hfq", "op": "<=", "threshold": target_ret}],
            }
            kill_spec = {
                "version": "1.0",
                "logic": "ANY",
                "rules": [{"metric": "return_pct", "symbol": sid, "adjust": "hfq", "op": ">=", "threshold": stop_ret}],
            }
        else:  # HEDGE
            max_dd = -0.03 if is_bond else -0.08
            eval_spec = {
                "version": "1.0",
                "logic": "ALL",
                "rules": [
                    {
                        "metric": "drawdown",
                        "symbol": sid,
                        "mode": "from_peak",
                        "adjust": "hfq",
                        "op": ">=",
                        "threshold": max_dd,
                    }
                ],
            }
            kill_spec = {
                "version": "1.0",
                "logic": "ANY",
                "rules": [
                    {
                        "metric": "drawdown",
                        "symbol": sid,
                        "mode": "from_peak",
                        "adjust": "hfq",
                        "op": "<=",
                        "threshold": round(max_dd * 1.5, 4),
                    }
                ],
            }
    elif sid.startswith("macro:"):
        base_rate = float(latest_val) if latest_val is not None else (2.0 if "CN10Y" in sid else 4.2)
        if direction == "BULLISH":
            # 利率下行利好债券价格
            eval_spec = {
                "version": "1.0",
                "logic": "ALL",
                "rules": [{"metric": "macro_rate", "series": sid, "op": "<=", "threshold": round(base_rate - 0.15, 2)}],
            }
            kill_spec = {
                "version": "1.0",
                "logic": "ANY",
                "rules": [{"metric": "macro_rate", "series": sid, "op": ">=", "threshold": round(base_rate + 0.25, 2)}],
            }
        else:
            eval_spec = {
                "version": "1.0",
                "logic": "ALL",
                "rules": [{"metric": "macro_rate", "series": sid, "op": ">=", "threshold": round(base_rate + 0.15, 2)}],
            }
            kill_spec = {
                "version": "1.0",
                "logic": "ANY",
                "rules": [{"metric": "macro_rate", "series": sid, "op": "<=", "threshold": round(base_rate - 0.25, 2)}],
            }
    elif sid.startswith("dy:"):
        base_dy = float(latest_val) if latest_val is not None else 5.0
        eval_spec = {
            "version": "1.0",
            "logic": "ALL",
            "rules": [{"metric": "dividend_yield", "series": sid, "op": ">=", "threshold": round(base_dy, 2)}],
        }
        kill_spec = {
            "version": "1.0",
            "logic": "ANY",
            "rules": [{"metric": "dividend_yield", "series": sid, "op": "<=", "threshold": round(max(1.0, base_dy - 1.0), 2)}],
        }
    elif sid.startswith("val:"):
        base_v = float(latest_val) if latest_val is not None else 12.0
        eval_spec = {
            "version": "1.0",
            "logic": "ALL",
            "rules": [{"metric": "valuation_pct", "series": sid, "op": "<=", "threshold": round(base_v, 2)}],
        }
        kill_spec = {
            "version": "1.0",
            "logic": "ANY",
            "rules": [{"metric": "valuation_pct", "series": sid, "op": ">=", "threshold": round(base_v * 1.25, 2)}],
        }
    else:
        return SpecProbeResult(
            applicable=False,
            eval_validation_status="NOT_APPLICABLE",
            kill_validation_status="NOT_APPLICABLE",
            probe_note=f"不支持为命名空间 {sid!r} 自动编译 SpecV1",
        )

    ev_val = validate_spec_json(eval_spec)
    kv_val = validate_spec_json(kill_spec)

    eval_probe_status = "SKIPPED"
    kill_probe_status = "SKIPPED"
    probe_notes: List[str] = []
    probe_entry = _shift_date(as_of, -30)

    if ev_val.valid and ev_val.spec is not None:
        ev_out = evaluate_spec(ev_val.spec, entry_date=probe_entry, as_of=as_of, provider=provider, mode="settle")
        eval_probe_status = ev_out.status
        probe_notes.append(f"eval_probe={ev_out.status}({ev_out.reason or ev_out.latest_snapshot})")
    if kv_val.valid and kv_val.spec is not None:
        kv_out = evaluate_spec(kv_val.spec, entry_date=probe_entry, as_of=as_of, provider=provider, mode="kill")
        kill_probe_status = kv_out.status
        probe_notes.append(f"kill_probe={kv_out.status}({kv_out.reason or kv_out.latest_snapshot})")

    return SpecProbeResult(
        applicable=True,
        eval_spec=eval_spec,
        kill_spec=kill_spec,
        eval_validation_status=ev_val.status,
        kill_validation_status=kv_val.status,
        eval_validation_errors=list(ev_val.errors),
        kill_validation_errors=list(kv_val.errors),
        eval_probe_status=eval_probe_status,
        kill_probe_status=kill_probe_status,
        probe_note=" ; ".join(probe_notes),
    )


def _display_series(series_id: str) -> str:
    sid = (series_id or "").strip()
    if not sid:
        return "未映射标的"
    return _SERIES_DISPLAY_NAMES.get(sid, sid)


def _escape_md_cell(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _infer_fallback_executable_rules(brief: ResearchBrief, thesis: ThesisCard) -> List[str]:
    """当调用方未显式提供 executable_rules 时，自动提炼可读的核心执行规则。"""
    joined = f"{brief.title}\n{thesis.core_summary}".lower()
    if any(k in joined for k in ("10个月均线", "10m均线", "10m 均线", "meb faber", "趋势跟踪")):
        return [
            "每月末收盘检查：若标的收盘价高于 10 个月移动平均线（10M MA），下月继续持有股票/卫星 ETF；若低于 10 个月均线，则下月无条件切换为现金/短融（511360）。",
            "组合分工定位：将该规则仅作为高波动卫星仓（总上限 ≤25%）的尾部崩盘安全带，而不用于替代长期核心宽基底仓。",
        ]
    summary = (thesis.core_summary or "").strip()
    if summary:
        clauses = [c.strip() for c in re.split(r"[。；;]+", summary) if c.strip()]
        if clauses:
            return [c + "。" for c in clauses[:2]]
    return ["按原文核心框架在目标资产池中对照估值/利率/风控护栏分步验证，未满足触发条件前资金停泊短融（511360）。"]


def _build_auto_claim_comparisons(brief: ResearchBrief, thesis: ThesisCard) -> List[Dict[str, str]]:
    """当调用方未传 claim_comparisons 时，基于论点、一手证据、QDII 溢价与反方实测生成紧扣论点的对照行。"""
    rows: List[Dict[str, str]] = []

    # 1) 若命中美股/QDII R-002 检查，优先置顶展示与海外原假设的直接落差
    if brief.qdii_check.get("triggered"):
        qdii_items = brief.qdii_check.get("items") or []
        parts: List[str] = []
        worst = str(brief.qdii_check.get("status") or "DATA_UNAVAILABLE")
        for it in qdii_items:
            code = str(it.get("code") or "")
            prem = it.get("static_premium_pct")
            ptype = "IOPV溢价" if (it.get("premium_type") or "static") == "iopv" else "静态溢价"
            dt_s = it.get("as_of_date") or "-"
            src_s = it.get("source") or "qdii_screen"
            if prem is not None:
                parts.append(f"`{code}` {ptype} **{prem:+.2f}%**（净值日 {dt_s}，{src_s}）")
            else:
                parts.append(f"`{code}` 溢价 `DATA_UNAVAILABLE`")
        if worst == "VETO":
            v_label = "🚫 拦截 (VETO)"
            imp = "触碰 R-002 >5% 红线：即使认同海外长期逻辑，当前严禁场内高溢价追买 QDII，须等溢价回落至 ≤2% 再议。"
        elif worst == "WARN":
            v_label = "⚠️ 修正 (WARN)"
            imp = "场内存在 2%–5% 溢价摩擦，需等待溢价收敛或改用低溢价替代标的。"
        elif worst == "PASS":
            v_label = "✅ 印证 (PASS)"
            imp = "场内 QDII 溢价可控（≤2%），未构成建仓摩擦障碍。"
        else:
            v_label = "⚠️ 待核验"
            imp = "实时溢价缺失，执行前须先人工核对场内 IOPV 溢价。"
        rows.append(
            {
                "claim": "海外宽基策略可直接按零溢价基准落地",
                "live_data": "；".join(parts) or "QDII 溢价数据缺失",
                "verdict": v_label,
                "implication": imp,
            }
        )

    # 2) 若有 10M 均线实测结果，提炼当前均线位置与短融避险锚点对照
    cf = brief.counterfactual_study if isinstance(brief.counterfactual_study, Mapping) else None
    if cf and cf.get("status") == "OK" and cf.get("mode") == "trend_10m" and cf.get("rows"):
        cf_rows = cf["rows"]
        below = [r for r in cf_rows if float(r.get("latest_ma_ratio") or 1.0) <= 1.0]
        above = [r for r in cf_rows if float(r.get("latest_ma_ratio") or 1.0) > 1.0]
        if below:
            below_s = "、".join(f"{r['name']}({r['code']}) 比值 {r['latest_ma_ratio']:.2f}" for r in below[:4])
            rows.append(
                {
                    "claim": "跌破 10 个月均线应切回现金避险以截断主跌浪",
                    "live_data": f"截至 `{brief.as_of}`，{len(below)} 只高波标的均位于 10M 均线下方：{below_s}",
                    "verdict": "✅ 印证",
                    "implication": "当前规则给出明确“空仓避险于短融 511360”信号，严禁逆势主观抄底。",
                }
            )
        if above:
            above_s = "、".join(f"{r['name']}({r['code']}) 比值 {r['latest_ma_ratio']:.2f}" for r in above[:3])
            rows.append(
                {
                    "claim": "站上 10 个月均线继续持有权益享受趋势",
                    "live_data": f"截至 `{brief.as_of}`，处于 10M 均线上方：{above_s}",
                    "verdict": "⚠️ 结合溢价修正",
                    "implication": "趋势虽在均线上方，但落地时须同时满足估值与 R-002 QDII 溢价门槛。",
                }
            )

    # 3) 按序列聚合一手证据（每只核心标的压缩为 1 行可读对照，杜绝 30 行原始流水账）
    grouped: Dict[str, Dict[str, EvidenceItem]] = {}
    order: List[str] = []
    for ev in brief.evidence:
        if ev.metric in ("qdii_static_premium", "qdii_iopv_premium"):
            continue
        if ev.series_id not in grouped:
            grouped[ev.series_id] = {}
            order.append(ev.series_id)
        grouped[ev.series_id][ev.metric] = ev

    for sid in order:
        if len(rows) >= 7:
            break
        metrics = grouped[sid]
        ok_items = [m for m in metrics.values() if m.status == "OK" and m.value is not None]
        if not ok_items:
            continue
        disp = _display_series(sid)
        latest = metrics.get("latest")
        r1 = metrics.get("return_1y")
        m1 = metrics.get("mdd_1y")
        r5 = metrics.get("return_5y")
        m5 = metrics.get("mdd_5y")
        dt_s = (latest.as_of_date if latest and latest.as_of_date else ok_items[0].as_of_date) or "-"
        src_s = (latest.source if latest else ok_items[0].source) or "settlement_series"

        if sid.startswith(("etf:", "idx:", "gold:")):
            segs: List[str] = []
            if latest and latest.status == "OK" and latest.value is not None:
                segs.append(f"后复权收 `{latest.value:.4f}`")
            if r1 and r1.status == "OK" and r1.value is not None:
                m1_s = f" / MDD `{m1.value:.1f}%`" if (m1 and m1.status == "OK" and m1.value is not None) else ""
                segs.append(f"近1Y `{r1.value:+.1f}%`{m1_s}")
            if r5 and r5.status == "OK" and r5.value is not None:
                m5_s = f" / MDD `{m5.value:.1f}%`" if (m5 and m5.status == "OK" and m5.value is not None) else ""
                segs.append(f"近5Y `{r5.value:+.1f}%`{m5_s}")
            live_str = f"{disp}：{'，'.join(segs)}（{dt_s}，{src_s}）"

            if sid in _BOND_ETFS:
                claim_s = "破位/避险时需零或极低回撤的真固收停泊仓"
                verdict_s = "✅ 印证"
                imp_s = "短融/国债近1Y波动极低，胜任组合唯一真固收防守垫角色。"
            elif m1 and m1.status == "OK" and m1.value is not None and m1.value <= -25.0:
                claim_s = f"{disp} 属于高波动风险资产，需严格仓位与风控约束"
                verdict_s = "✅ 印证（高波动警示）"
                imp_s = "近1年回撤超 -25%，验证高波资产只能放在 ≤25% 卫星桶且必须挂机械止损，绝不当防守底仓。"
            elif brief.direction == "BULLISH":
                claim_s = f"原文对 {disp} 偏多/建议关注配置机会"
                verdict_s = "⚠️ 结合估值与回撤复核"
                imp_s = "实盘收益与回撤已落表，建仓前须同步满足目标组合估值阈值与护栏要求。"
            else:
                claim_s = f"{disp} 作为组合核心对照标的"
                verdict_s = "✅ 已核验"
                imp_s = "可作当前组合收益与波动基准对照，按双轨权重上限纪律管理。"
            rows.append(
                {
                    "claim": claim_s,
                    "live_data": live_str,
                    "verdict": verdict_s,
                    "implication": imp_s,
                }
            )
        else:
            val_ev = latest or ok_items[0]
            unit = "%" if val_ev.currency == "PCT" else ""
            live_str = f"{disp} = **`{val_ev.value:.2f}{unit}`**（{dt_s}，{src_s}）"
            if sid == "val:hk_tech:pe_pct":
                claim_s = "科技赛道估值分位极低时是否应逆势抄底"
                verdict_s = "⚠️ 修正（R-006/R-003 警示）"
                imp_s = "虽处历史极低分位，但科技成长静态 PE 预测力 R²<10% 且指数改规，禁借低估值绕过趋势风控。"
            elif sid == "val:csindex:H30269:pe2":
                v_ok = val_ev.value <= 7.20
                claim_s = "红利低波估值具备安全边际才适合建仓（目标 PE2 ≤ 7.20）"
                verdict_s = "✅ 印证" if v_ok else "⚠️ 修正（高于建仓线）"
                imp_s = "已进入目标估值区间，可按批次计划推进。" if v_ok else "当前调和 PE2 高于 7.20 目标建仓线，遵循 R-008 不追高。"
            elif sid == "dy:csindex:H30269":
                v_ok = val_ev.value >= 5.10
                claim_s = "红利低波股息率应具备足够票息保护（目标 ≥ 5.10%）"
                verdict_s = "✅ 印证" if v_ok else "⚠️ 修正（低于目标线）"
                imp_s = "股息率达标，具备配置吸引力。" if v_ok else "股息率尚未回到 5.10% 舒适区，耐心等待更优赔率。"
            elif sid.startswith("macro:"):
                claim_s = "无风险利率水平决定固收久期与股债性价比"
                verdict_s = "✅ 已核验"
                imp_s = "结合 R-009 仅作利率赔率参考，不做单一宏观利率押注。"
            else:
                claim_s = f"原文提及关联指标 {disp}"
                verdict_s = "✅ 已核验"
                imp_s = "已留存最新一手截面数据供后续复盘对照。"
            rows.append(
                {
                    "claim": claim_s,
                    "live_data": live_str,
                    "verdict": verdict_s,
                    "implication": imp_s,
                }
            )

    if not rows:
        rows.append(
            {
                "claim": "原文论点对应的可量化资产/宏观指标",
                "live_data": "本次核验未命中可用一手数据（`DATA_UNAVAILABLE`）",
                "verdict": "⚠️ 数据缺失",
                "implication": "遵循 Fail-Closed 铁律，未补齐一手实证数据前不据此做任何调仓决策。",
            }
        )
    return rows


def _format_qdii_r002_detail(qdii_check: Mapping[str, Any], base_detail: str) -> str:
    """将 R-002 QDII 精确溢价数据直接内嵌进 R-002 护栏说明中（彻底消灭原第 3/4 节重复）。"""
    if not qdii_check.get("triggered"):
        return base_detail
    parts: List[str] = []
    for item in qdii_check.get("items") or []:
        code = str(item.get("code") or "")
        prem = item.get("static_premium_pct")
        ptype = "IOPV溢价" if (item.get("premium_type") or "static") == "iopv" else "静态溢价"
        dt_s = item.get("as_of_date") or "-"
        src_s = item.get("source") or "qdii_screen"
        if prem is not None:
            parts.append(f"`{code}` {ptype} **`{prem:+.2f}%`**（净值日 `{dt_s}`，来源 `{src_s}`）")
        else:
            parts.append(f"`{code}` 溢价 `DATA_UNAVAILABLE`")
    if parts:
        return f"{base_detail}；实测明细：{'；'.join(parts)}"
    return base_detail


def _translate_single_spec_rule(rule: Mapping[str, Any]) -> str:
    metric = str(rule.get("metric") or "")
    sym = _display_series(str(rule.get("symbol") or rule.get("series") or ""))
    op = str(rule.get("op") or "")
    thr = rule.get("threshold")
    op_cn = {">=": "达到或高于", ">": "高于", "<=": "回落至或低于", "<": "低于", "==": "等于"}.get(op, op)

    if metric == "drawdown":
        mode_s = "自高点最大回撤" if rule.get("mode") == "from_peak" else "相对入场最大回撤"
        pct = f"{float(thr) * 100:.1f}%" if thr is not None else str(thr)
        if op in (">=", ">"):
            return f"{sym} {mode_s}控制在 `{pct}` 以内（未出现深度破位）"
        return f"{sym} {mode_s}跌穿 `{pct}`（回撤超限触发撤退警报）"
    if metric == "return_pct":
        pct = f"{float(thr) * 100:+.1f}%" if thr is not None else str(thr)
        return f"{sym} 区间含息涨跌幅{op_cn} `{pct}`"
    if metric == "macro_rate":
        return f"{sym} {op_cn} `{float(thr):.2f}%`" if thr is not None else f"{sym} 触发阈值"
    if metric == "dividend_yield":
        return f"{sym} {op_cn} `{float(thr):.2f}%`" if thr is not None else f"{sym} 触发阈值"
    if metric == "valuation_pct":
        return f"{sym} {op_cn} `{float(thr):.2f}`" if thr is not None else f"{sym} 触发阈值"
    return f"{sym} `{metric}` {op} `{thr}`"


def _translate_spec_to_human(spec: Mapping[str, Any], probe_status: str) -> str:
    rules = spec.get("rules") if isinstance(spec, Mapping) else None
    if not isinstance(rules, list) or not rules:
        return "暂无自动监测阈值。"
    logic = str(spec.get("logic") or "ALL").upper()
    joiner = " 且 " if logic == "ALL" else " 或 "
    desc = joiner.join(_translate_single_spec_rule(r) for r in rules if isinstance(r, Mapping))
    status_cn = {
        "HIT": "当前探活：已满足条件",
        "TRIGGERED": "当前探活：已触发警报",
        "WATCHING": "当前探活：尚未触发，持续监测中",
        "MISS": "当前探活：暂未满足，持续观察中",
        "DATA_UNAVAILABLE": "当前探活：数据暂缺，待补数后评估",
        "SKIPPED": "当前探活：已跳过",
    }.get(probe_status, f"当前探活：{probe_status}")
    return f"{desc}（{status_cn}）"


def _build_tldr_action_hint(brief: ResearchBrief) -> str:
    """生成 TL;DR 决策卡中当下最直接的 1 条行动提示。"""
    veto_rules = [g for g in brief.guardrails if g.verdict == "VETO"]
    warn_rules = [g for g in brief.guardrails if g.verdict == "WARN"]
    as_of_dt = _parse_iso_date_safe(brief.as_of)
    in_obs = bool(as_of_dt and date(2026, 12, 27) <= as_of_dt <= date(2027, 1, 31))
    obs_suffix = "（且当前处于 2026-12-27 至 2027-01-31 观察期，实盘暂不新增左侧加仓）" if in_obs else ""
    cf = brief.counterfactual_study if isinstance(brief.counterfactual_study, Mapping) else None
    is_bond_mode = bool(cf and str(cf.get("mode") or "") == "bond_duration")

    if veto_rules:
        ids = "、".join(g.rule_id for g in veto_rules)
        if any(g.rule_id == "R-002" for g in veto_rules):
            return f"严禁现在场内追买高溢价 QDII（已触发 {ids} 一票否决）；高波卫星继续按规则避险停泊短融 `511360`{obs_suffix}。"
        return f"已触发 {ids} 红线一票否决，暂缓执行该方向加仓动作，保持资金停泊短融 `511360`{obs_suffix}。"
    if brief.verdict == "DATA_UNAVAILABLE":
        return f"关键一手数据缺失，遵循 Fail-Closed 铁律按兵不动，补齐数据后再评估{obs_suffix}。"
    if is_bond_mode:
        return (
            f"债券护栏全部通过，无红线一票否决；在当前低利率区将 45% 真固收内部按低息阶梯（60%短融+30%5Y+10%10Y）"
            f"或偏防哑铃（70%短融+30%10Y）控久期 <=2.6 年，严禁以 30Y 国债或美债 QDII 充当压舱石{obs_suffix}。"
        )
    if warn_rules:
        ids = "、".join(g.rule_id for g in warn_rules)
        return f"存在 {ids} 警戒提醒，先纳入观察清单按规则复核，不急于动手调仓{obs_suffix}。"
    return f"实证与护栏均已通过，可按目标组合纪律与既定触发线分批推进{obs_suffix}。"


def _is_multi_asset_framework_brief(brief: ResearchBrief, thesis: ThesisCard) -> bool:
    """判定简报是否属于多资产组合框架（避免 TL;DR 误将单只高波反例 ETF 显示为框架主标的）。"""
    cf = brief.counterfactual_study if isinstance(brief.counterfactual_study, Mapping) else None
    if cf and str(cf.get("mode") or "") == "rebalance_portfolio":
        return True
    topic = str(getattr(thesis, "topic", "") or "").strip()
    stance = str(brief.direction or getattr(thesis, "direction", "") or "").strip().upper()
    if topic == "资产配置" or stance == "FRAMEWORK":
        asset_set = {str(a).strip() for a in (getattr(thesis, "assets", None) or []) if str(a).strip()}
        for ev in (brief.evidence or []):
            sid = str(getattr(ev, "series_id", "") or "").strip()
            if sid:
                asset_set.add(sid)
        if len(asset_set) >= 3:
            return True
    return False


def _load_active_guardrail_ids(
    guardrails_path: Path = DEFAULT_ACTIVE_GUARDRAILS_PATH,
) -> List[str]:
    """从只读缓存 `cache_data/active_guardrails.json` 提取已生效规则 ID（缺失时优雅返回空列表）。"""
    data = _safe_load_json(guardrails_path)
    seen: Dict[str, None] = {}
    for bucket in (data.get("by_feedback_target"), data.get("by_root_cause")):
        if not isinstance(bucket, Mapping):
            continue
        for items in bucket.values():
            if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
                continue
            for it in items:
                if not isinstance(it, Mapping):
                    continue
                rname = str(it.get("rule_id_name") or "").strip()
                m = re.match(r"^(R-\d{3})\b", rname)
                if m:
                    seen[m.group(1)] = None
    return sorted(seen.keys())


def _load_playbook_slots_map(
    target_portfolio_path: Path = DEFAULT_TARGET_PORTFOLIO_PATH,
) -> Dict[str, str]:
    slots = dict(_DEFAULT_PLAYBOOK_SLOTS)
    tp_cfg = _safe_load_json(target_portfolio_path)
    anchor = tp_cfg.get("empirical_benchmark_anchor")
    if isinstance(anchor, Mapping) and isinstance(anchor.get("playbook_slots"), Mapping):
        for sid, default_lbl in _DEFAULT_PLAYBOOK_SLOTS.items():
            lbl = str(anchor["playbook_slots"].get(sid) or "").strip()
            if lbl:
                slots[sid] = lbl
    return slots


def _load_classic_books_context(
    classic_books_path: Path = DEFAULT_CLASSIC_BOOKS_PATH,
) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    cfg = _safe_load_json(classic_books_path)
    books = cfg.get("books") if isinstance(cfg.get("books"), list) else []
    valid_books = [b for b in books if isinstance(b, Mapping)]
    completed = [b for b in valid_books if str(b.get("status") or "").strip() == "completed"]
    return valid_books, completed


def _resolve_system_delta(
    brief: ResearchBrief,
    thesis: ThesisCard,
    rt: Optional[Mapping[str, Any]],
    *,
    guardrails_path: Path = DEFAULT_ACTIVE_GUARDRAILS_PATH,
    target_portfolio_path: Path = DEFAULT_TARGET_PORTFOLIO_PATH,
    classic_books_path: Path = DEFAULT_CLASSIC_BOOKS_PATH,
) -> Dict[str, Any]:
    """确定性构建简报第 5 节「④ 体系合流决策卡（跨书闭环落点）」结构化内容。

    优先尊重 `redteam_review.system_delta` 显式覆盖；缺省字段根据 `mode` / `topic` / 书籍台账与
    `cache_data/active_guardrails.json` 自动推导，严格禁用成对 ASCII `~`。
    """
    slots_map = _load_playbook_slots_map(target_portfolio_path)
    all_books, completed_books = _load_classic_books_context(classic_books_path)
    active_rule_ids = _load_active_guardrail_ids(guardrails_path)
    override = _normalize_system_delta(rt.get("system_delta")) if isinstance(rt, Mapping) else None

    cf = brief.counterfactual_study if isinstance(brief.counterfactual_study, Mapping) else None
    cf_mode = str(cf.get("mode") or "").strip() if cf else ""
    topic = str(getattr(thesis, "topic", "") or "").strip()
    title_s = str(brief.title or getattr(thesis, "title", "") or "")

    # 匹配权威书单中的书籍（若有）
    matched_book: Optional[Mapping[str, Any]] = None
    for bk in all_books:
        btitle = str(bk.get("title") or "").strip()
        if btitle and (btitle in title_s or btitle.replace("：", "") in title_s.replace("：", "")):
            matched_book = bk
            break

    # 1) 目标体系槽位（SLOT-1 至 SLOT-6）
    target_slots: List[str] = list(override["target_slots"]) if (override and override["target_slots"]) else []
    if not target_slots and matched_book is not None:
        raw_ts = matched_book.get("target_slots")
        if isinstance(raw_ts, Sequence) and not isinstance(raw_ts, (str, bytes)):
            target_slots = [str(s).strip() for s in raw_ts if str(s).strip() in slots_map]
    if not target_slots:
        if cf_mode == "bond_duration" or topic == "债券":
            target_slots = ["SLOT-2"]
        elif cf_mode == "rebalance_portfolio" or topic == "资产配置":
            target_slots = ["SLOT-1", "SLOT-3"]
        elif cf_mode == "trend_10m" or topic in ("港股", "科技", "量化"):
            target_slots = ["SLOT-5"]
        elif topic in ("红利", "宽基", "定投"):
            target_slots = ["SLOT-3", "SLOT-4"]
        elif topic == "海外投资":
            target_slots = ["SLOT-3", "SLOT-6"]
        elif topic == "黄金":
            target_slots = ["SLOT-1", "SLOT-6"]
        else:
            target_slots = ["SLOT-6"]

    slot_display = "、".join(f"`{sid}`（{slots_map.get(sid, sid)}）" for sid in target_slots)

    # 2) 跨书与护栏关系（严格标注 强化验证 / 参数细化 / 修正冲突 / 证伪淘汰）
    relation_type = override["relation_type"] if (override and override["relation_type"]) else ""
    if not relation_type:
        if brief.verdict == "DATA_UNAVAILABLE":
            relation_type = "证伪淘汰"
        elif brief.verdict == "VETO":
            relation_type = "修正冲突"
        elif brief.source_key == "classic_book_study" or cf_mode in ("bond_duration", "rebalance_portfolio"):
            relation_type = "参数细化"
        else:
            relation_type = "强化验证"

    if override and override["cross_book_relation"]:
        rel_text = override["cross_book_relation"].replace("~", "至")
        if relation_type not in rel_text:
            rel_text = f"【{relation_type}】{rel_text}"
    else:
        rule_pool = list(override["related_rules"]) if (override and override["related_rules"]) else []
        if not rule_pool:
            flagged_ids = [g.rule_id for g in brief.guardrails if g.verdict in ("VETO", "WARN")]
            if flagged_ids:
                rule_pool = flagged_ids
            elif active_rule_ids:
                rule_pool = [active_rule_ids[0], active_rule_ids[-1]]
            else:
                rule_pool = [g.rule_id for g in brief.guardrails[:3]] or ["R-001", "R-005"]
        if active_rule_ids and len(active_rule_ids) >= 2:
            active_span = f"`{active_rule_ids[0]}` 至 `{active_rule_ids[-1]}`（共 {len(active_rule_ids)} 条已生效护栏）"
        else:
            active_span = "、".join(f"`{r}`" for r in rule_pool)
        prior_books = list(override["related_books"]) if (override and override["related_books"]) else [
            f"《{b['title']}》（{'/'.join(b.get('rule_ids') or []) or '已归档'}）"
            for b in completed_books
            if b is not matched_book and b.get("title")
        ]
        prior_s = f"；联动前置已拆书籍：{'、'.join(prior_books[:3])}" if prior_books else ""
        matched_r_s = "、".join(f"`{r}`" for r in rule_pool[:5])
        rel_text = f"【{relation_type}】对照现行护栏库 {active_span}（核心锚定 {matched_r_s}）{prior_s}。"

    # 3) 明确结论定档（严格四选一）
    decision_tier = override["decision_tier"] if (override and override["decision_tier"]) else ""
    if not decision_tier:
        if brief.verdict == "DATA_UNAVAILABLE":
            decision_tier = "D-证伪或暂不采纳"
        elif brief.verdict == "VETO" and str(brief.direction or "").upper() != "FRAMEWORK":
            decision_tier = "D-证伪或暂不采纳"
        elif brief.source_key == "classic_book_study":
            decision_tier = "B-仅沉淀规则草案待审"
        else:
            decision_tier = "C-强化现有体系（不动仓、不改参）"

    # 4) 闭环回写清单
    if override and override["writeback_checklist"]:
        writeback_items = [item.replace("~", "至") for item in override["writeback_checklist"]]
    elif decision_tier.startswith("A-"):
        writeback_items = [
            "`config/classic_books.json`：回写本书 `status=completed` 及 `article_id` / `brief_id` / `feishu_record_id` / `decision_tier` / `rule_ids` 闭环元数据。",
            "`docs/investment-playbook.md`：更新目标槽位参数与已拆书籍闭环台账表。",
            "飞书表 3 规则库：经 `DecisionSyncService` 写防火墙提交新规则草案（`审批与生命周期=草案待审`），人工审批生效后同步至 `cache_data/active_guardrails.json`。",
            "`config/target_portfolio.json`：提交蓝图参数 diff 待人工确认（观察期锁定期间不动实盘仓位）。",
        ]
    elif decision_tier.startswith("B-"):
        writeback_items = [
            "`config/classic_books.json`：回写本书 `status=completed` 与结构化闭环元数据。",
            "`docs/investment-playbook.md`：登记至已拆书籍台账并更新对应槽位纪律说明。",
            "飞书表 3 规则库：经写防火墙提交 `草案待审` 候选规则补丁；`config/target_portfolio.json` 权重蓝图暂不变更。",
        ]
    elif decision_tier.startswith("C-"):
        writeback_items = [
            "`docs/investment-playbook.md`（及若属书单则同步 `config/classic_books.json`）：仅登记强化验证记录。",
            "无参数变更、不动实盘仓位、不重复提交飞书表 3 规则草案，也不修改 `config/target_portfolio.json`。",
        ]
    else:
        writeback_items = [
            "`docs/investment-playbook.md`（及若属书单则同步 `config/classic_books.json`）：记录证伪/暂不采纳原因与失效边界。",
            "无参数变更、不采纳入 `config/target_portfolio.json` 目标蓝图，也不提交新规则至飞书表 3。",
        ]

    return {
        "target_slots": target_slots,
        "slot_display": slot_display,
        "relation_type": relation_type,
        "cross_book_relation": rel_text,
        "decision_tier": decision_tier,
        "writeback_checklist": writeback_items,
    }


def render_research_brief_markdown(brief: ResearchBrief, thesis: ThesisCard) -> str:
    """按「一条完整投研推理主线」将 `ResearchBrief` 渲染为 5+1 结构的人类可读 Markdown 报告。"""
    verdict_cn = _VERDICT_LABELS.get(brief.verdict, brief.verdict)
    dir_cn = _DIRECTION_LABELS.get(brief.direction, brief.direction)
    hor_cn = _HORIZON_LABELS.get(brief.horizon, brief.horizon)
    primary_cn = _display_series(brief.primary_asset)
    cf_top = brief.counterfactual_study if isinstance(brief.counterfactual_study, Mapping) else None
    if cf_top and str(cf_top.get("mode") or "") == "bond_duration":
        target_scope_s = "适用范围：45% 真固收底仓与久期配置框架（短融 / 5Y / 10Y 国债）"
    elif _is_multi_asset_framework_brief(brief, thesis):
        target_scope_s = "适用范围：多资产组合框架（固收 + 跨市场权益 + 商品）"
    else:
        target_scope_s = f"主标的：{primary_cn}"
    rt = normalize_redteam_review(brief.redteam_review)

    one_liner = (
        rt["summary"]
        if (rt and rt.get("summary"))
        else (brief.llm_redteam_notes if brief.llm_redteam_status != "LLM_DISABLED_BY_CONFIG" else thesis.core_summary)
    )
    action_hint = _build_tldr_action_hint(brief)
    score_s = f" | 质量分 `{thesis.gate_score:.2f}/5.0`" if thesis.gate_score > 0 else ""

    lines: List[str] = [
        f"# 投研核验简报：{brief.title}",
        "",
        "> **TL;DR 决策卡**",
        f"> - **综合结论**：**{verdict_cn}** | **核验截面**：`{brief.as_of}`",
        f"> - **信源与定位**：`{brief.source_key}` (Tier {thesis.source_tier}){score_s} | 主题：`{thesis.topic}` | 方向/周期：{dir_cn} / {hor_cn} | {target_scope_s}",
        f"> - **一句话结论**：{one_liner}",
        f"> - **当下最直接行动**：{action_hint}",
        f"> - **追踪标识**：`brief_id={brief.brief_id}` | `article_id={brief.article_id}` | `thesis_id={brief.thesis_id}` | 红队模式：`{brief.llm_redteam_status}`",
        "",
    ]

    # ── 第 1 节：这篇文章到底讲了什么？（核心观点 + 可执行规则） ──────────────────
    lines.extend([
        "## 1. 这篇文章到底讲了什么？（核心观点 + 可执行规则）",
        "",
        f"**核心理念**：{thesis.core_summary or '未提取到核心摘要。'}",
        "",
        "**具体操作规则（不看原文也能照做）**：",
        "",
    ])
    rules = normalize_executable_rules(brief.executable_rules) or _infer_fallback_executable_rules(brief, thesis)
    for idx_r, r_text in enumerate(rules, 1):
        lines.append(f"> {idx_r}. {r_text}")
    lines.append("")

    if thesis.numeric_claims:
        lines.append("**原文核心案例与硬数字**：")
        lines.append("")
        for c in thesis.numeric_claims[:4]:
            raw_v = str(c.get("raw") or "").strip()
            snippet = str(c.get("snippet") or "").strip()
            metric_k = str(c.get("metric") or "").strip()
            if snippet:
                if snippet and snippet[-1] not in ("。", "！", "？", ".", "!", "?", "；", ";", "）", ")"):
                    # 去掉末尾截断残句，保留完整主句
                    last_sep = max(snippet.rfind("；"), snippet.rfind("。"), snippet.rfind("，"))
                    if last_sep >= 12:
                        snippet = snippet[:last_sep].rstrip("；，") + "。"
                    else:
                        snippet = snippet + "…"
                lines.append(f"- `{raw_v}`（{metric_k}）：{snippet}")
            else:
                lines.append(f"- `{raw_v}`（{metric_k}）")
        lines.append("")

    if str(brief.book_reference_md or "").strip():
        lines.append(str(brief.book_reference_md).strip())
        lines.append("")

    # ── 第 2 节：套到我的组合上，实盘数据支持吗？（原文观点 vs 一手实盘逐条核对） ──
    lines.extend([
        "## 2. 套到我的组合上，实盘数据支持吗？（原文观点 vs 一手实盘逐条核对）",
        "",
        "| 原文主张 / 规则预期 | 本组合一手实盘数据（含日期/来源） | 核验结论 | 对我的实际含义 |",
        "| :--- | :--- | :--- | :--- |",
    ])
    comparisons = normalize_claim_comparisons(brief.claim_comparisons) or _build_auto_claim_comparisons(brief, thesis)
    for row in comparisons:
        lines.append(
            f"| {_escape_md_cell(row['claim'])} | {_escape_md_cell(row['live_data'])} | "
            f"{_escape_md_cell(row['verdict'])} | {_escape_md_cell(row['implication'])} |"
        )
    lines.append("")
    lines.append("_注：完整底层逐项取数明细（含全部历史收益、回撤与缺失原因）已收纳至文末折叠附录，正文仅聚焦与论点直接相关的对照结论。_")
    lines.append("")

    # ── 第 3 节：撞上我的风控红线了吗？（R-001 至 R-009 合并体检） ─────────────────
    lines.extend([
        "## 3. 撞上我的风控红线了吗？（R-001 至 R-009 合并体检）",
        "",
    ])
    flagged = [g for g in brief.guardrails if g.verdict in ("VETO", "WARN")]
    passed = [g for g in brief.guardrails if g.verdict == "PASS"]

    if flagged:
        lines.append("| 护栏规则 | 名称 | 体检结论 | 触发详情与一手数据 |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for g in flagged:
            detail_s = (
                _format_qdii_r002_detail(brief.qdii_check, g.detail)
                if g.rule_id == "R-002"
                else g.detail
            )
            badge = "🚫 **`VETO`**" if g.verdict == "VETO" else "⚠️ **`WARN`**"
            lines.append(f"| `{g.rule_id}` | {_escape_md_cell(g.name)} | {badge} | {_escape_md_cell(detail_s)} |")
        lines.append("")

    if passed:
        passed_ids = "、".join(g.rule_id for g in passed)
        if flagged:
            lines.append(f"✅ 其余 {len(passed)} 条实证护栏（{passed_ids}）全部通过，未见口径或风控违背。")
        else:
            lines.append(f"✅ 全部 {len(passed)} 条实证护栏（{passed_ids}）均已通过，未触碰任何红线或警戒条款。")
    elif not flagged:
        lines.append("_未提供 R-001 至 R-009 护栏审计条目。_")
    lines.append("")

    # ── 第 4 节：反方红队实测：这套方法什么时候会“打脸”？（实测数据 + 对比图） ───
    lines.extend([
        "## 4. 反方红队实测：这套方法什么时候会“打脸”？（实测数据 + 对比图）",
        "",
    ])
    if rt is not None:
        blind_label = (
            "已脱敏（blind_author=True，不因作者名/机构背书）"
            if rt["blind_author"]
            else "未脱敏（blind_author=False）"
        )
        grade_label = rt["confidence_grade"] or "未评级"
        lines.append(
            f"- **红队模式**: `{rt['model_source']}` | **脱敏标识**: {blind_label} | **置信度评级**: **`{grade_label}`**"
        )
        if rt["summary"]:
            lines.append(f"- **红队核心判词**: {rt['summary']}")
        lines.extend(["", "### 最强反方论证（Steelman Bear Case）", ""])
        lines.append(rt["steelman_bear_case"] or "_未提供反方论证。_")
    else:
        lines.append(f"- **红队模式**: `{brief.llm_redteam_status}`（{brief.llm_redteam_notes}）")

    # 嵌入反方真实历史实测数据表（支持 bond_duration / trend_10m / rebalance_portfolio / asset_compare 四模式）
    cf = brief.counterfactual_study if isinstance(brief.counterfactual_study, Mapping) else None
    if cf and cf.get("status") == "OK":
        cf_mode = str(cf.get("mode") or "")
        cf_rows = cf.get("rows") or []
        bench_rows = cf.get("benchmark_pool_rows") or []
        discoveries = cf.get("discovery_candidates") or []
        chart_rel = str(cf.get("chart_rel_path") or "").strip()

        if cf_mode == "bond_duration":
            dur_rows = cf.get("duration_convexity_rows") or []
            curve_rows = cf.get("yield_curve_scenarios") or []
            cn_long_rows = cf.get("cn_bond_long_cycle_summary") or []
            bear_rows = cf.get("bond_bear_regimes") or []
            rolling_rows = cf.get("rolling_5y_stats") or []
            swap_rows = cf.get("bond_swap_portfolio_rows") or []
            swap_30y_rows = cf.get("bond_swap_30y_short_rows") or []
            us_bond_rows = cf.get("us_bond_comparison_rows") or []
            macro_r = cf.get("macro_rates") if isinstance(cf.get("macro_rates"), Mapping) else {}
            fx_st = cf.get("fx_usdcny_stats") if isinstance(cf.get("fx_usdcny_stats"), Mapping) else {}

            if cf.get("rule_description"):
                lines.extend(["", f"- **实测口径**：{cf['rule_description']}"])

            # ── 4.1 修正久期、凸性、回本年数通俗拆解与收益率曲线 4 种形态模拟 ──
            if dur_rows:
                cn_rate = macro_r.get("cn10y_anchor_pct")
                cn_dt = macro_r.get("cn10y_date") or brief.as_of
                cn_pctile = macro_r.get("cn10y_full_pctile")
                pctile_s = f"，24年 {cn_pctile:.1f}% 分位" if cn_pctile is not None else ""
                rate_s = f"{float(cn_rate):.4f}%" if cn_rate is not None else "实时基准"
                lines.extend(["", "### 4.1 修正久期、凸性、回本年数与收益率曲线 4 种形态模拟", ""])
                lines.append(
                    f"- **通俗释义**：修正久期 $D$ 近似等于“利率每涨 100bp 债券净值跌多少百分点”；凸性 $C$ 刻画“涨多跌少”的二阶弧度（$\\Delta P/P \\approx -D\\cdot\\Delta y + 0.5\\cdot C\\cdot(\\Delta y)^2$）；**回本年数** = 利率上行造成的资本利得亏损 ÷ 当前静态票息。锚定实时 `CN10Y = {rate_s}`（{cn_dt}{pctile_s}）："
                )
                lines.append("")
                lines.append(
                    "| 债基 / 固收组合结构 | 精确内部配比 | 久期 D / 凸性 C | 曲线估算 YTM | -100bp 涨幅 | -50bp 涨幅 | +50bp 跌幅 (回本) | +100bp 跌幅 (回本) | +150bp 跌幅 (回本) |"
                )
                lines.append("| :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: |")
                for dr in dur_rows:
                    lines.append(
                        f"| **{_escape_md_cell(dr['name'])}** | {_escape_md_cell(dr.get('weights_desc', '-'))} | "
                        f"`{float(dr['duration']):.2f}` / `{float(dr['convexity']):.1f}` | `{float(dr['est_ytm_pct']):.2f}%` | "
                        f"`{float(dr['shock_m100_pct']):+.2f}%` | `{float(dr['shock_m50_pct']):+.2f}%` | "
                        f"`{float(dr['shock_p50_pct']):+.2f}%` (`{float(dr['be_p50_years']):.2f}年`) | "
                        f"**`{float(dr['shock_p100_pct']):+.2f}%`** (`{float(dr['be_p100_years']):.2f}年`) | "
                        f"`{float(dr['shock_p150_pct']):+.2f}%` (`{float(dr['be_p150_years']):.2f}年`) |"
                    )
                if cf.get("duration_convexity_takeaway"):
                    lines.extend(["", f"> **核心结论（久期、凸性与回本年数）**：{cf['duration_convexity_takeaway']}"])

            if curve_rows:
                lines.extend(["", "**收益率曲线 4 种形态模拟（子弹 511010 vs 等久期哑铃 45/55 vs 偏防哑铃 70/30 vs 低息阶梯 60/30/10）**：", ""])
                lines.append(
                    "| 收益率曲线情景 | 短 / 中 / 长端利率变动 | 子弹 5Y (511010) | 等久期哑铃 (45/55) | 偏防哑铃 (70/30) | 低息阶梯 (60/30/10) | 等久期哑铃 vs 子弹 | 情景最优结构 |"
                )
                lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
                for sc in curve_rows:
                    lines.append(
                        f"| **{_escape_md_cell(sc['name'])}** | `{_escape_md_cell(sc['shift_desc'])}` | "
                        f"`{float(sc['bullet_5y_pct']):+.2f}%` | **`{float(sc['barbell_eq_pct']):+.2f}%`** | "
                        f"`{float(sc['barbell_def_pct']):+.2f}%` | **`{float(sc['ladder_low_pct']):+.2f}%`** | "
                        f"`{float(sc['barbell_vs_bullet_pp']):+.2f}pp` | {_escape_md_cell(sc['winner'])} |"
                    )
                if cf.get("curve_scenario_takeaway"):
                    lines.extend(["", f"> **核心结论（收益率曲线形态胜负）**：{cf['curve_scenario_takeaway']}"])

            # ── 4.2 24 年中国债市跨周期（H11001/H11006）与滚动 5Y 分布 ────────
            ok_cn_long = [r for r in cn_long_rows if r.get("status") == "OK"]
            if ok_cn_long or bear_rows or rolling_rows:
                lines.extend(["", "### 4.2 24 年中国债市跨周期实证（`idxtr:cn_bond` / `idxtr:cn_gov_bond`）与滚动 5Y 分布", ""])
                if ok_cn_long:
                    lines.append(
                        "| 全收益债指 | 样本区间 (月数) | 年化 CAGR | 年化波动率 | 月频 MDD / 日频 MDD | 夏普 | R-003 发布日与来源披露 |"
                    )
                    lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | :--- |")
                    for r in ok_cn_long:
                        lines.append(
                            f"| **{_escape_md_cell(r['name'])}** (`{r['code']}`) | `{r['sample_start']} 至 {r['sample_end']}` ({r['months']}月) | "
                            f"**`{float(r['cagr_pct']):+.2f}%`** | `{float(r['ann_vol_pct']):.2f}%` | "
                            f"`{float(r['monthly_mdd_pct']):.2f}%` / `{float(r['daily_mdd_pct']):.2f}%` | `{float(r['sharpe']):.2f}` | "
                            f"{_escape_md_cell(r.get('source', ''))}；{_escape_md_cell(r.get('r003_note', ''))} |"
                        )
                    lines.append("")

                if bear_rows:
                    lines.append("**分债熊周期切片（6 轮中国典型债市调整实测）**：")
                    lines.append("")
                    lines.append(
                        "| 债熊周期切片 | 区间 (月数) | CN10Y 真实跳升 | 中证全债 (H11001) 收益 / 日MDD | 中证国债 (H11006) 收益 / 日MDD | 历史实证启示 |"
                    )
                    lines.append("| :--- | :--- | ---: | ---: | ---: | :--- |")
                    for rg in bear_rows:
                        if rg.get("cn10y_jump_bp") is not None and rg.get("cn10y_low_pct") is not None:
                            jmp_s = f"`{float(rg['cn10y_low_pct']):.2f}% → {float(rg['cn10y_high_pct']):.2f}%` (**`+{int(rg['cn10y_jump_bp'])}bp`**)"
                        else:
                            jmp_s = "`DATA_UNAVAILABLE`"
                        h1_s = (
                            f"`{float(rg['h11001_ret_pct']):+.2f}%` / **`{float(rg['h11001_daily_mdd_pct']):.2f}%`**"
                            if rg.get("h11001_daily_mdd_pct") is not None
                            else "`DATA_UNAVAILABLE`"
                        )
                        h6_s = (
                            f"`{float(rg['h11006_ret_pct']):+.2f}%` / **`{float(rg['h11006_daily_mdd_pct']):.2f}%`**"
                            if rg.get("h11006_daily_mdd_pct") is not None
                            else "`DATA_UNAVAILABLE`"
                        )
                        lines.append(
                            f"| **{_escape_md_cell(rg['regime_name'])}** | `{rg['period_start']} 至 {rg['period_end']}` ({rg['months']}月) | "
                            f"{jmp_s} | {h1_s} | {h6_s} | {_escape_md_cell(rg.get('lesson', ''))} |"
                        )
                    lines.append("")

                if rolling_rows:
                    n_rw = int(rolling_rows[0].get("window_count") or 0)
                    lines.append(f"**滚动 5Y (60M) 年化收益分布（共 {n_rw} 个滚动窗口，校验跨周期确定性）**：")
                    lines.append("")
                    lines.append(
                        "| 全收益债指 | 样本窗 (滚动窗数) | 全期点对点 CAGR | 滚动 5Y 中位数 | 25% 至 75% 分位区间 | 最差 5 年年化 (区间) | 最好 5 年年化 (区间) | 5 年正收益胜率 |"
                    )
                    lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |")
                    for rr in rolling_rows:
                        if rr.get("status") != "OK":
                            continue
                        lines.append(
                            f"| **{_escape_md_cell(rr['short_name'])}** | `{rr['sample_start']} 至 {rr['sample_end']}` ({rr['window_count']}窗) | "
                            f"`{float(rr['full_period_cagr_pct']):+.2f}%` | **`{float(rr['median_cagr_pct']):+.2f}%`** | "
                            f"`{float(rr['p25_cagr_pct']):+.2f}% 至 {float(rr['p75_cagr_pct']):+.2f}%` | "
                            f"`{float(rr['min_cagr_pct']):+.2f}%` (`{rr['worst_window']}`) | "
                            f"`{float(rr['max_cagr_pct']):+.2f}%` (`{rr['best_window']}`) | "
                            f"**`{float(rr['positive_win_rate_pct']):.1f}%`** |"
                        )
                if cf.get("cn_bond_cycle_takeaway"):
                    lines.extend(["", f"> **核心结论（24 年中债周期与滚动 5Y）**：{cf['cn_bond_cycle_takeaway']}"])

            # ── 4.3 同跨市场核心权益底仓下「仅替换 45% 真固收策略」实盘组合对比 ─────────
            if swap_rows:
                eq_base = cf.get("bond_swap_equity_base") if isinstance(cf.get("bond_swap_equity_base"), Mapping) else {}
                eq_base_lbl = str(eq_base.get("short_label") or "5大跨市场核心权益")
                eq_desc_55 = str(
                    eq_base.get("desc_55")
                    or "11% 510300 沪深300 + 11% 512890 红利低波 + 11% 513500 标普500 + 11% 513030 德国DAX + 11% 513520 日经225"
                )
                eq_desc_50 = str(
                    eq_base.get("desc_50")
                    or "10% 510300 沪深300 + 10% 512890 红利低波 + 10% 513500 标普500 + 10% 513030 德国DAX + 10% 513520 日经225"
                )
                has_gold_ctrl = any(
                    bool(sr.get("is_gold_control") or sr.get("contains_commodity"))
                    for sr in swap_rows
                    if isinstance(sr, Mapping) and sr.get("status") == "OK"
                )
                gold_ctrl_note = (
                    f"；表末另附 1 行显式独立商品分桶对照（`真固收 45% + 纯权益 50%（{eq_desc_50}）+ 商品/黄金 5%（518880）= 100%`），"
                    "严守 `R-011` 绝不将黄金混入纯权益或真固收"
                    if has_gold_ctrl
                    else ""
                )
                lines.extend(["", f"### 4.3 固定 55% {eq_base_lbl}底仓下，仅替换 45% 真固收策略的实盘组合对比", ""])
                lines.append(
                    f"- **控制变量与大类透明声明**：以下 5 组固收替换全部锁定与上一篇《有效资产管理》一致的 **55% {eq_base_lbl}底仓**（`{eq_desc_55}`），严格满足 **`真固收 45% + 纯权益 55% + 商品/黄金 0% = 100%`**，仅替换 45% 真固收内部结构并在共同起止月严格对齐{gold_ctrl_note}（历史权益底仓仅作策略控制变量，绝不代表当前高溢价买入 513500）。"
                )
                lines.append("")
                lines.append(
                    "| 45% 真固收替换方案 | 大类配比 (加总=100%) | 共同窗口 | 固收腿久期 / +100bp | ±5%再平衡 年化 / MDD | 波动率 / Calmar | 较纯短融差 | 组合单标的精确权重明细 |"
                )
                lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |")
                for sr in swap_rows:
                    if sr.get("status") != "OK":
                        continue
                    ac_s = (sr.get("asset_class_breakdown") or {}).get("summary") or "真固收 45% + 纯权益 55% + 商品/黄金 0% = 100%"
                    warn_t = " `SHORT_SAMPLE_WARN`" if sr.get("short_sample_warn") else ""
                    delta_s = (
                        "`基准`"
                        if sr.get("portfolio_id") == "swap_pure_short"
                        else f"`{float(sr.get('delta_vs_short_cagr_pct') or 0.0):+.2f}%` / `{float(sr.get('delta_vs_short_mdd_pp') or 0.0):+.2f}pp`"
                    )
                    lines.append(
                        f"| **{_escape_md_cell(sr['name'])}** | {_escape_md_cell(ac_s)} | "
                        f"`{sr['sample_start']} 至 {sr['sample_end']}` ({sr['months']}月){warn_t} | "
                        f"`D={float(sr['bond_duration']):.2f}` / `{float(sr['bond_shock_p100_pct']):+.2f}%` | "
                        f"**`{float(sr['band_cagr_pct']):+.2f}%`** / `{float(sr['band_mdd_pct']):.2f}%` | "
                        f"`{float(sr['band_vol_pct']):.2f}%` / `{float(sr['band_calmar']):.2f}` | "
                        f"{delta_s} | {_escape_md_cell(sr.get('holdings_summary', '-'))} |"
                    )

                if swap_30y_rows:
                    lines.extend(["", f"**30Y 超长国债（511090）独立短窗隔离对照（同步锁定同一份 55% {eq_base_lbl}底仓，严格 `SHORT_SAMPLE_WARN`，绝不与上方 75 月主表混排）**：", ""])
                    lines.append(
                        "| 45% 固收替换方案 (42M 隔离窗) | 大类配比 | 隔离窗口 | 固收腿久期 / +100bp | ±5%再平衡 年化 / MDD | 波动率 / Calmar | 风险揭示 |"
                    )
                    lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | :--- |")
                    for s30 in swap_30y_rows:
                        ac30 = (s30.get("asset_class_breakdown") or {}).get("summary") or "真固收 45% + 纯权益 55% + 商品/黄金 0% = 100%"
                        lines.append(
                            f"| **{_escape_md_cell(s30['name'])}** | {_escape_md_cell(ac30)} | "
                            f"`{s30['sample_start']} 至 {s30['sample_end']}` ({s30['months']}月) `SHORT_SAMPLE_WARN` | "
                            f"`D={float(s30['bond_duration']):.2f}` / `{float(s30['bond_shock_p100_pct']):+.2f}%` | "
                            f"**`{float(s30['band_cagr_pct']):+.2f}%`** / `{float(s30['band_mdd_pct']):.2f}%` | "
                            f"`{float(s30['band_vol_pct']):.2f}%` / `{float(s30['band_calmar']):.2f}` | "
                            f"{_escape_md_cell(s30.get('note', ''))} |"
                        )

                if cf.get("bond_swap_takeaway"):
                    lines.extend(["", f"> **核心结论（45% 固收策略替换实证）**：{cf['bond_swap_takeaway']}"])

            # ── 4.4 中美债市对比 & 美债 QDII 实证评估 ──────────────────────────
            lines.extend(["", "### 4.4 中债 vs 美债 QDII 四重现实约束实证（SHY / IEF / TLT + USD/CNY）", ""])
            cn_r = macro_r.get("cn10y_anchor_pct")
            us_r = macro_r.get("us10y_pct")
            sp_bp = macro_r.get("us_cn_spread_bp")
            spread_line = (
                f"- **中美 10Y 利差与汇率底座**：实时 `CN10Y = {float(cn_r):.4f}%` vs `US10Y = {float(us_r):.4f}%`（中美 10Y 倒挂 `{float(sp_bp):+.0f}bp`）"
                if (cn_r is not None and us_r is not None and sp_bp is not None)
                else f"- **中美利率底座**：实时锚定 `CN10Y = {float(cn_r):.4f}%`"
            )
            if fx_st.get("status") == "OK":
                spread_line += (
                    f"；同期 `USD/CNY` (`fx:usdcny`，`{fx_st['sample_start']} 至 {fx_st['sample_end']}`) "
                    f"最新 `{fx_st['latest']:.4f}`，历史区间 `{fx_st['min']:.4f}` 至 `{fx_st['max']:.4f}`，年化波动 **`{fx_st['ann_vol_pct']:.2f}%`**。"
                )
            else:
                spread_line += "；汇率长序列当前 `DATA_UNAVAILABLE`。"
            lines.append(spread_line)
            lines.append("")

            if us_bond_rows:
                lines.append(
                    "| 中/美债长周期全收益代理 | 样本区间 (月数) | 原币年化 / 波动 | 原币日频 MDD | 2020–2023 熊市 MDD | 未锁汇 CNY 年化 / 波动 / 日MDD | 四重现实约束要点 |"
                )
                lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | :--- |")
                for ur in us_bond_rows:
                    if ur.get("status") != "OK":
                        lines.append(
                            f"| **{_escape_md_cell(ur['name'])}** | `DATA_UNAVAILABLE` | `-` | `-` | `-` | `-` | {_escape_md_cell(ur.get('note', 'DATA_UNAVAILABLE'))} |"
                        )
                        continue
                    m20_s = f"**`{float(ur['mdd_2020_2023_pct']):.2f}%`**" if ur.get("mdd_2020_2023_pct") is not None else "`-`"
                    if ur.get("unhedged_cny_cagr_pct") is not None:
                        cny_s = (
                            f"**`{float(ur['unhedged_cny_cagr_pct']):+.2f}%`** / `{float(ur['unhedged_cny_vol_pct']):.2f}%` / "
                            f"**`{float(ur['unhedged_cny_daily_mdd_pct']):.2f}%`**"
                        )
                    else:
                        cny_s = "`DATA_UNAVAILABLE`"
                    lines.append(
                        f"| **{_escape_md_cell(ur['name'])}** | `{ur['sample_start']} 至 {ur['sample_end']}` ({ur['months']}月) | "
                        f"`{float(ur['local_cagr_pct']):+.2f}%` / `{float(ur['local_vol_pct']):.2f}%` | "
                        f"`{float(ur['local_daily_mdd_pct']):.2f}%` | {m20_s} | {cny_s} | {_escape_md_cell(ur.get('note', ''))} |"
                    )
                lines.append("")

            lines.append("**美债 QDII 四重现实约束拆解**：")
            lines.append("1. **汇率波动风险**：未锁汇持仓直接暴露于 USD/CNY 年化约 3.7% 双向波动，足以吞噬短端美债全部票息并把短美债 `SHY` 日频回撤放大至 `-14.5%`；")
            lines.append("2. **抛补利率平价（CIP）锁汇成本**：做人民币锁汇需支付约等于中美短端利差（约 `2.5%–3.5%/年`）的远期点差成本，基本抵消美债相对中债的名义高票息；")
            lines.append("3. **QDII 实操摩擦**：叠加额度限购、T+3 至 T+5 赎回流动性延迟、`0.5%–0.8%/年` 综合费率（国内场内国债 ETF 仅 `0.15%–0.20%`）以及场内高溢价风险；")
            lines.append("4. **超长美债高波陷阱**：`TLT`（20Y+ 美债）年化波动率达 `13.6%`（股票级别），2020–2023 加息周期最大回撤深达 `-48.4%`，彻底违背真固收压舱石使命。")
            if cf.get("us_bond_qdii_takeaway"):
                lines.extend(["", f"> **核心结论（中债 vs 美债 QDII）**：{cf['us_bond_qdii_takeaway']}"])

            # ── 4.5 债券专属四联实测对比图 ────────────────────────────────────
            if chart_rel:
                lines.extend(["", "### 4.5 债券专属四联实测对比图", "", f"![债券专属四联实测对比图]({chart_rel})"])
        elif cf_mode == "rebalance_portfolio":
            idx20_meta = cf.get("index_20y_series_meta") or []
            idx20_pure_f = cf.get("index_20y_frontier_pure_equity_rows") or []
            idx20_gold_f = cf.get("index_20y_frontier_with_gold_rows") or []
            idx20_book = cf.get("index_20y_book_model_portfolios") or []
            regime_rows = cf.get("regime_breakdown_rows") or []
            rolling_rows = cf.get("rolling_5y_stats") or []
            frontier_rows = cf.get("allocation_frontier_rows") or []
            frontier_gold_rows = cf.get("allocation_frontier_with_gold_rows") or []
            book_rows = cf.get("book_model_portfolios") or []
            single_rows = cf.get("portfolio_single_index_rows") or bench_rows
            multi_rows = cf.get("short_window_supplement_rows") or cf.get("multi_asset_portfolio_rows") or cf_rows
            global_probe = cf.get("global_assets_probe") or []
            bond_lbl = str(cf.get("bond_label") or "固收")
            idx20_bond_lbl = str(cf.get("index_20y_bond_label") or "中证全债全收益(H11001)")

            if cf.get("rule_description"):
                lines.extend(["", f"- **实测口径**：{cf['rule_description']}"])

            # ── 4.0 20 年全收益指数层（idxtr:*）数据源元数据、币种与 R-003 发布日披露 ──
            ok_idx20_meta = [m for m in idx20_meta if isinstance(m, Mapping) and m.get("status") == "OK"]
            if ok_idx20_meta:
                lines.extend(["", "### 4.0 20 年全收益指数层（`idxtr:*`）数据源元数据、口径与 R-003 发布日披露", ""])
                lines.append(
                    "| 序列 ID | 指数名称 | 收益口径 (`return_basis`) | 币种 | R-003 发布日 | 实测样本区间 (月数) | 2008 危机 MDD | 上游数据源与披露备注 |"
                )
                lines.append("| :--- | :--- | :--- | :---: | :---: | :--- | ---: | :--- |")
                for m in idx20_meta:
                    if m.get("status") != "OK":
                        lines.append(
                            f"| `{m['series_id']}` | {_escape_md_cell(m.get('name', '-'))} | `DATA_UNAVAILABLE` | `{m.get('currency', '-')}` | `{m.get('launch_date', '-')}` | `DATA_UNAVAILABLE` | `-` | {_escape_md_cell(m.get('source', 'DATA_UNAVAILABLE'))} |"
                        )
                        continue
                    rb = str(m.get("return_basis") or "TOTAL_RETURN")
                    rb_md = "**`PRICE_ONLY_UNDERSTATED`**" if rb == "PRICE_ONLY_UNDERSTATED" else f"`{rb}`"
                    mdd08 = m.get("crisis_2008_mdd_pct")
                    mdd08_s = f"`{mdd08:.2f}%`" if mdd08 is not None else "`N/A`"
                    note_s = _escape_md_cell(f"{m.get('source', '')}（{m.get('r003_prelaunch_note', '')}）")
                    lines.append(
                        f"| `{m['series_id']}` | **{_escape_md_cell(m.get('name', '-'))}** | {rb_md} | `{m.get('currency', '-')}` | `{m.get('launch_date', '-')}` | "
                        f"`{m['sample_start']}–{m['sample_end']}` ({m['months']}月) | {mdd08_s} | {note_s} |"
                    )

            # ── 4.0A 20 年效率前沿：纯股票 5 市场（不含黄金）vs 含黄金多资产（100% 透明拆解） ──
            if idx20_pure_f:
                lines.extend(["", "### 4.0A 20 年全收益效率前沿：纯股票 5 市场（不含黄金）vs 含黄金多资产", ""])
                lines.append(
                    "- **大类透明声明**：以下严格拆开「纯股票 5 市场（中/港/美/欧/日，0% 商品/黄金）」与「含黄金多资产（5 市场纯股 + 黄金商品）」；绝不把含黄金组合标成“100% 权益”。"
                )
                lines.append("")
                g20_map = {int(r["bond_weight_pct"]): r for r in idx20_gold_f if r.get("status") == "OK"}
                lines.append(
                    "| 固收档位 | 纯股票前沿大类拆解（不含黄金） | 纯股票 ±5%年化 / 20Y MDD | 含黄金多资产大类拆解 | 含黄金 ±5%年化 / 20Y MDD | 伯恩斯坦压力MDD(权益-50%) | 单标的精确权重明细（纯股票前沿，加总=100%） |"
                )
                lines.append("| :---: | :--- | ---: | :--- | ---: | ---: | :--- |")
                for pr in idx20_pure_f:
                    if pr.get("status") != "OK":
                        continue
                    bw_p = int(pr["bond_weight_pct"])
                    p_ac = (pr.get("asset_class_breakdown") or {}).get("summary") or f"真固收 {bw_p}% + 纯权益 {100 - bw_p}% + 商品/黄金 0% = 100%"
                    gr = g20_map.get(bw_p)
                    if gr is not None:
                        g_ac = (gr.get("asset_class_breakdown") or {}).get("summary") or "-"
                        g_perf = f"**`{gr['band_cagr_pct']:+.2f}%`** / `{gr['band_mdd_pct']:.2f}%`"
                    else:
                        g_ac = "`DATA_UNAVAILABLE`"
                        g_perf = "`-`"
                    tier_lbl = f"**{bw_p}% 债**" if bw_p in (40, 45) else f"{bw_p}% 债"
                    hold_s = _escape_md_cell(pr.get("holdings_summary") or "-")
                    lines.append(
                        f"| {tier_lbl} | {_escape_md_cell(p_ac)} | **`{pr['band_cagr_pct']:+.2f}%`** / `{pr['band_mdd_pct']:.2f}%` | "
                        f"{_escape_md_cell(g_ac)} | {g_perf} | **`{pr['stress_bear_mdd_pct']:.1f}%`** | {hold_s} |"
                    )
                if cf.get("frontier_gold_vs_pure_takeaway"):
                    lines.extend(["", f"> **纯股票 vs 含黄金前沿对比结论**：{cf['frontier_gold_vs_pure_takeaway']}"])

            # ── 4.0B 20 年全收益指数层原书模型同窗 PK（含 2008 危机与 100% 透明大类/权重） ──
            if idx20_book:
                lines.extend(["", "### 4.0B 20 年全收益指数层原书模型同窗 PK（完整穿越 2008 全球危机）", ""])
                lines.append(
                    "| 20年全收益组合模型 | 大类透明配比（固收+纯权益+商品/黄金=100%） | 共同窗口 | 买入持有 年化/MDD | ±5%再平衡 年化 / 20Y MDD(次) | 2008 危机 MDD | 波动率 / Calmar / 夏普 | 单标的精确权重与口径说明 |"
                )
                lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |")
                for b20 in idx20_book:
                    if b20.get("status") != "OK":
                        lines.append(
                            f"| **{b20['name']}** | - | `DATA_UNAVAILABLE` | `-` | `-` | `-` | `-` | {_escape_md_cell(b20.get('reason') or 'DATA_UNAVAILABLE')} |"
                        )
                        continue
                    ac_s = (b20.get("asset_class_breakdown") or {}).get("summary") or "-"
                    m08 = b20.get("crisis_2008_mdd_pct")
                    m08_s = f"**`{m08:.2f}%`**" if m08 is not None else "`N/A`"
                    desc20 = _escape_md_cell(f"{b20.get('holdings_summary', '')}（{b20.get('note', '')}）")
                    lines.append(
                        f"| **{b20['name']}** | {_escape_md_cell(ac_s)} | `{b20['sample_start']}–{b20['sample_end']}` ({b20['months']}月) | "
                        f"`{b20['bh_cagr_pct']:+.2f}%` / `{b20['bh_mdd_pct']:.2f}%` | "
                        f"**`{b20['band_cagr_pct']:+.2f}%`** / `{b20['band_mdd_pct']:.2f}%` ({b20['band_reb_count']}次) | "
                        f"{m08_s} | `{b20['band_vol_pct']:.2f}%` / `{b20['band_calmar']:.2f}` / `{b20['band_sharpe']:+.2f}` | {desc20} |"
                    )
                if cf.get("index_20y_takeaway"):
                    lines.extend(["", f"> **20 年全收益跨周期核心结论**：{cf['index_20y_takeaway']}"])

            # ── 4.0C 分宏观周期切片（5 大真实周期段年化与最大回撤） ──
            if regime_rows:
                lines.extend(["", "### 4.0C 分宏观周期切片（5 大真实周期段：年化收益 / 段内 MDD）", ""])
                first_ports = regime_rows[0].get("portfolios") or []
                port_ids = [str(p["portfolio_id"]) for p in first_ports]
                port_names = [str(p["short_name"]) for p in first_ports]
                header_cells = ["宏观周期切片（区间 / 月数）"] + port_names
                lines.append("| " + " | ".join(header_cells) + " |")
                lines.append("| :--- | " + " | ".join(["---:"] * len(port_names)) + " |")
                for rg in regime_rows:
                    pmap = {str(p["portfolio_id"]): p for p in (rg.get("portfolios") or [])}
                    row_cells = [f"**{rg['regime_name']}** (`{rg['period_start']}–{rg['period_end']}`, {rg['months']}月)"]
                    for pid in port_ids:
                        p = pmap.get(pid)
                        if p is None:
                            row_cells.append("`-`")
                        else:
                            row_cells.append(f"`{p['cagr_pct']:+.1f}%` / `{p['mdd_pct']:.1f}%`")
                    lines.append("| " + " | ".join(row_cells) + " |")
                if cf.get("regime_takeaway"):
                    lines.extend(["", f"> **分宏观周期切片结论**：{cf['regime_takeaway']}"])

            # ── 4.0D 滚动 5Y (60M) 年化分布（戳破单一点对点起点幻觉） ──
            if rolling_rows:
                n_roll_w = int(rolling_rows[0].get("window_count") or 0)
                lines.extend(["", f"### 4.0D 滚动 5Y (60M) 年化收益分布（共 {n_roll_w} 个滚动窗口，戳破起点幻觉）", ""])
                lines.append(
                    "| 组合 / 基准 | 样本窗 (滚动窗数) | 全期点对点 CAGR | 滚动 5Y 中位数 | 25% 至 75% 分位区间 | 最差 5 年年化 (发生区间) | 最好 5 年年化 (发生区间) | 5 年正收益胜率 |"
                )
                lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |")
                for rr in rolling_rows:
                    if rr.get("status") != "OK":
                        continue
                    lines.append(
                        f"| **{rr['short_name']}** | `{rr['sample_start']}–{rr['sample_end']}` ({rr['window_count']}窗) | "
                        f"`{rr['full_period_cagr_pct']:+.2f}%` | **`{rr['median_cagr_pct']:+.2f}%`** | "
                        f"`{rr['p25_cagr_pct']:+.2f}% 至 {rr['p75_cagr_pct']:+.2f}%` | "
                        f"`{rr['min_cagr_pct']:+.2f}%` (`{rr['worst_window']}`) | "
                        f"`{rr['max_cagr_pct']:+.2f}%` (`{rr['best_window']}`) | "
                        f"**`{rr['positive_win_rate_pct']:.1f}%`** |"
                    )
                if cf.get("rolling_5y_takeaway"):
                    lines.extend(["", f"> **滚动 5Y 年化分布结论**：{cf['rolling_5y_takeaway']}"])

            # ── 4.1 12+ 年长周期股债配比效率前沿扫描（ETF 实盘落地摩擦对照层：纯股票不含黄金 vs 含黄金） ──
            if frontier_rows:
                lines.extend(["", "### 4.1 12+ 年长周期股债配比效率前沿扫描（ETF 落地摩擦对照层：纯股票不含黄金 vs 含黄金）", ""])
                g12_map = {int(r["bond_weight_pct"]): r for r in frontier_gold_rows if r.get("status") == "OK"}
                lines.append(
                    "| 固收档位 | 大类透明配比（纯股票5ETF，不含黄金） | 样本区间 (月数) | 买入持有 年化/MDD | ±5%再平衡 年化/MDD(次) | 含黄金对照 年化/MDD | 伯恩斯坦压力MDD(权益-50%) | 波动率 / 夏普 / Calmar | 单标的精确权重明细（加总=100%） |"
                )
                lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
                for fr in frontier_rows:
                    if fr.get("status") != "OK":
                        continue
                    warn_tag = " `SHORT_SAMPLE_WARN`" if fr.get("short_sample_warn") else ""
                    bw_p = int(fr["bond_weight_pct"])
                    eq_p = fr.get("equity_weight_pct", 100 - bw_p)
                    tier_label = f"**{bw_p}%债 / {eq_p:g}%纯股**" if bw_p in (40, 45) else f"{bw_p}%债 / {eq_p:g}%纯股"
                    ac_s = (fr.get("asset_class_breakdown") or {}).get("summary") or f"真固收 {bw_p}% + 纯权益 {eq_p:g}% + 商品/黄金 0% = 100%"
                    gr12 = g12_map.get(bw_p)
                    gold_cmp_s = f"`{gr12['band_cagr_pct']:+.2f}%` / `{gr12['band_mdd_pct']:.2f}%`" if gr12 else "`-`"
                    hold_s = _escape_md_cell(fr.get("holdings_summary") or "-")
                    lines.append(
                        f"| {tier_label} | {_escape_md_cell(ac_s)} | `{fr['sample_start']}–{fr['sample_end']}` ({fr['months']}月){warn_tag} | "
                        f"`{fr['bh_cagr_pct']:+.2f}%` / `{fr['bh_mdd_pct']:.2f}%` | "
                        f"**`{fr['band_cagr_pct']:+.2f}%`** / `{fr['band_mdd_pct']:.2f}%` ({fr['band_reb_count']}次) | "
                        f"{gold_cmp_s} | **`{fr['stress_bear_mdd_pct']:.1f}%`** | "
                        f"`{fr['band_vol_pct']:.2f}%` / `{fr['band_sharpe']:+.2f}` / `{fr['band_calmar']:.2f}` | "
                        f"{hold_s} |"
                    )
                if cf.get("frontier_takeaway"):
                    lines.extend(["", f"> **补测 A 核心结论（ETF 落地摩擦层效率前沿）**：{cf['frontier_takeaway']}"])

            # ── 4.2 12+ 年长周期原书模型本土复刻 PK（ETF 落地摩擦对照层） ──
            if book_rows:
                lines.extend(["", "### 4.2 12+ 年长周期原书模型本土复刻 PK（ETF 落地摩擦对照层：胆小鬼 / 懒人 / 中美等权 / 纯A / 纯美）", ""])
                lines.append(
                    "| 原书/对照组合模型 | 大类透明配比（固收+纯权益+商品/黄金=100%） | 共同长周期窗口 | 买入持有 年化/MDD | 年度再平衡 年化/MDD(次) | ±5%再平衡 年化/MDD(次) | 波动率 / Calmar / 夏普 | 较中美等权差(年化/MDD) | 单标的精确权重与实盘摩擦说明 |"
                )
                lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
                for br in book_rows:
                    ac_s = (br.get("asset_class_breakdown") or {}).get("summary") or "-"
                    if br.get("status") != "OK":
                        reason_s = _escape_md_cell(br.get("reason") or "DATA_UNAVAILABLE")
                        lines.append(
                            f"| **{br['name']}** | {_escape_md_cell(ac_s)} | `DATA_UNAVAILABLE` | `-` | `-` | `-` | `-` | `-` | {reason_s} |"
                        )
                        continue
                    warn_tag = " `SHORT_SAMPLE_WARN`" if br.get("short_sample_warn") else ""
                    if br.get("portfolio_id") == "simple_cn_us_45_55":
                        delta_s = "`基准`"
                    elif br.get("delta_vs_base_cagr_pct") is not None and br.get("delta_vs_base_mdd_pp") is not None:
                        delta_s = f"`{br['delta_vs_base_cagr_pct']:+.2f}%` / `{br['delta_vs_base_mdd_pp']:+.2f}pp`"
                    else:
                        delta_s = "`-`"
                    desc_s = _escape_md_cell(f"{br.get('holdings_summary') or br.get('composition', '')}（{br.get('qdii_friction_note', '')}）")
                    lines.append(
                        f"| **{br['name']}** | {_escape_md_cell(ac_s)} | `{br['sample_start']}–{br['sample_end']}` ({br['months']}月){warn_tag} | "
                        f"`{br['bh_cagr_pct']:+.2f}%` / `{br['bh_mdd_pct']:.2f}%` | "
                        f"`{br['ann_cagr_pct']:+.2f}%` / `{br['ann_mdd_pct']:.2f}%` ({br['ann_reb_count']}次) | "
                        f"**`{br['band_cagr_pct']:+.2f}%`** / `{br['band_mdd_pct']:.2f}%` ({br['band_reb_count']}次) | "
                        f"`{br['band_vol_pct']:.2f}%` / `{br['band_calmar']:.2f}` / `{br['band_sharpe']:+.2f}` | "
                        f"{delta_s} | {desc_s} |"
                    )
                if cf.get("book_model_takeaway"):
                    lines.extend(["", f"> **补测 B 核心结论（ETF 落地摩擦层原书模型复刻）**：{cf['book_model_takeaway']}"])

            # ── 4.3 11 大主流指数融入「45%固收+55%权益」长周期再平衡实测 ──
            if single_rows:
                lines.extend(["", f"### 4.3 11 大主流指数融入「45%{bond_lbl}+55%单指数」长周期再平衡实测", ""])
                lines.append(
                    "| 指数 (代码) | 市场 | 样本区间 (月数/周期标) | 买入持有 年化/MDD | 年度再平衡 年化/MDD(次) | ±5%再平衡 年化/MDD(次) | Calmar / 夏普 | ±5%超额 / 回撤变化 | 与固收相关 | 持仓状态 | 适配判定 |"
                )
                lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |")
                for sr in single_rows:
                    star = "★ " if sr.get("in_holdings") else ""
                    ptag = _escape_md_cell(sr.get("portfolio_tag") or ("现持仓" if sr.get("in_holdings") else "未持仓"))
                    if sr.get("status") != "OK":
                        reason_s = _escape_md_cell(sr.get("reason") or "DATA_UNAVAILABLE")
                        lines.append(
                            f"| {star}**{sr['name']}** (`{sr['code']}`) | {sr.get('market', '-')} | `DATA_UNAVAILABLE` | "
                            f"`-` | `-` | `-` | `-` | `-` | `-` | {ptag} | `DATA_UNAVAILABLE` ({reason_s}) |"
                        )
                        continue
                    rating_s = str(sr.get("fit_rating") or "-")
                    rating_md = (
                        f"**`{rating_s}`**"
                        if any(k in rating_s for k in ("核心压舱", "单边失血"))
                        else f"`{rating_s}`"
                    )
                    win_badge = " `SHORT_SAMPLE_WARN`" if sr.get("short_sample_warn") else " `10Y+`"
                    lines.append(
                        f"| {star}**{sr['name']}** (`{sr['code']}`) | {sr.get('market', '-')} | "
                        f"`{sr['sample_start']}–{sr['sample_end']}` ({sr['months']}月){win_badge} | "
                        f"`{sr['bh_cagr_pct']:+.2f}%` / `{sr['bh_mdd_pct']:.1f}%` | "
                        f"`{sr['ann_cagr_pct']:+.2f}%` / `{sr['ann_mdd_pct']:.1f}%` ({sr['ann_reb_count']}次) | "
                        f"**`{sr['band_cagr_pct']:+.2f}%`** / `{sr['band_mdd_pct']:.1f}%` ({sr['band_reb_count']}次) | "
                        f"`{sr['band_calmar']:.2f}` / `{sr['band_sharpe']:+.2f}` | "
                        f"`{sr['excess_cagr_pct']:+.2f}%` / `{sr['mdd_change_pp']:+.1f}pp` | "
                        f"`{sr['bond_corr']:+.2f}` | {ptag} | {rating_md} |"
                    )
                if cf.get("single_index_takeaway"):
                    lines.extend(["", f"> **11 指数长周期横评结论（45%{bond_lbl}+55%单指数）**：{cf['single_index_takeaway']}"])

            # ── 4.4 短上市标的补充对比窗（含红利低波/日经/恒生科技，SHORT_SAMPLE_WARN 隔离不截断主窗） ──
            if multi_rows:
                lines.extend(["", "### 4.4 短上市标的补充对比窗（含红利低波/日经/恒生科技，SHORT_SAMPLE_WARN 隔离）", ""])
                lines.append(
                    "- **短样本隔离声明**：本补充窗纳入晚上市标的（红利低波 `512890` 2019-01、日经225 `513520` 2019-06、恒生科技 `513180` 2021-05），受客观上市时间限制共同窗不足 120 月（标 `SHORT_SAMPLE_WARN`），严格与 4.1/4.2 长周期主窗物理隔离，绝不截断主回测历史。"
                )
                if global_probe:
                    probe_parts: List[str] = []
                    for gp in global_probe:
                        if gp.get("status") == "OK":
                            probe_parts.append(f"`{gp['code']}` {gp['name']}({gp['sample_start']}–{gp['sample_end']}，{gp['months']}月)")
                        else:
                            probe_parts.append(f"`{gp['code']}` {gp['name']}(`DATA_UNAVAILABLE`)")
                    lines.append(f"- **全球扩展标的实测可用性**：{'；'.join(probe_parts)}。")
                lines.append("")
                lines.append(
                    "| 补充对比组合 | 大类透明配比（固收+纯权益+商品/黄金=100%） | 补充短窗 (SHORT_SAMPLE_WARN) | 买入持有 年化/MDD | 年度再平衡 年化/MDD(次) | ±5%再平衡 年化/MDD(次) | 波动率 / Calmar / 夏普 | 较基准差(年化/MDD) | 单标的精确权重与 QDII 摩擦提示 |"
                )
                lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
                for mr in multi_rows:
                    ac_m_s = (mr.get("asset_class_breakdown") or {}).get("summary") or "-"
                    if mr.get("status") != "OK":
                        reason_s = _escape_md_cell(mr.get("reason") or "DATA_UNAVAILABLE")
                        lines.append(
                            f"| **{mr['name']}** | {_escape_md_cell(ac_m_s)} | `DATA_UNAVAILABLE` | `-` | `-` | `-` | `-` | `-` | {reason_s} |"
                        )
                        continue
                    if mr.get("portfolio_id") == "core_cn_us":
                        delta_s = "`基准`"
                    elif mr.get("delta_vs_base_cagr_pct") is not None and mr.get("delta_vs_base_mdd_pp") is not None:
                        delta_s = f"`{mr['delta_vs_base_cagr_pct']:+.2f}%` / `{mr['delta_vs_base_mdd_pp']:+.2f}pp`"
                    else:
                        delta_s = "`-`"
                    note_s = _escape_md_cell(
                        f"{mr.get('holdings_summary') or mr.get('composition', '')}（{mr.get('qdii_friction_note') or '-'}）"
                    )
                    short_badge = " `SHORT_SAMPLE_WARN`" if mr.get("short_sample_warn", True) else ""
                    lines.append(
                        f"| **{mr['name']}** | {_escape_md_cell(ac_m_s)} | `{mr['sample_start']}–{mr['sample_end']}` ({mr['months']}月){short_badge} | "
                        f"`{mr['bh_cagr_pct']:+.2f}%` / `{mr['bh_mdd_pct']:.2f}%` | "
                        f"`{mr['ann_cagr_pct']:+.2f}%` / `{mr['ann_mdd_pct']:.2f}%` ({mr['ann_reb_count']}次) | "
                        f"**`{mr['band_cagr_pct']:+.2f}%`** / `{mr['band_mdd_pct']:.2f}%` ({mr['band_reb_count']}次) | "
                        f"`{mr['band_vol_pct']:.2f}%` / `{mr['band_calmar']:.2f}` / `{mr['band_sharpe']:+.2f}` | "
                        f"{delta_s} | {note_s} |"
                    )
                if cf.get("multi_asset_takeaway"):
                    lines.extend(["", f"> **补充短窗结论（跨市场晚上市标的对照）**：{cf['multi_asset_takeaway']}"])

            # ── 4.5 12+ 年长周期效率前沿与原书模型复刻双联高清对比图 ──
            if chart_rel:
                lines.extend(["", "### 4.5 组合策略实测对比图", "", f"![组合策略实测对比图]({chart_rel})"])
        else:
            # ── 4.1 我的关联标的实测 ──
            if cf_rows:
                lines.extend(["", "### 4.1 我的关联标的实测（后复权 hfq，零未来函数）", ""])
                if cf_mode == "trend_10m":
                    if cf.get("rule_description"):
                        lines.append(f"- **实测口径**：{cf['rule_description']}")
                        lines.append("")
                    lines.append(
                        "| 标的 | 实测区间 | 买入持有 年化 / 最大回撤 | 10M均线+短融 年化 / 最大回撤 | 策略超额 (年化) | 切仓 / 鞭打次数（损耗） | 当前 10M 状态 |"
                    )
                    lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | :--- |")
                    for r in cf_rows:
                        whip_s = (
                            f"{r['switch_count']} 次 / {r['whipsaw_count']} 次 ({r['whipsaw_loss_pct']:+.1f}%)"
                            if r.get("whipsaw_count")
                            else f"{r['switch_count']} 次 / 0 次"
                        )
                        sig_s = f"{r['latest_signal']} (`{r['latest_ma_ratio']:.2f}x`)"
                        lines.append(
                            f"| **{r['name']}** (`{r['code']}`) | `{r['sample_start']}–{r['sample_end']}` ({r['months']}月) | "
                            f"`{r['bh_cagr_pct']:+.2f}%` / `{r['bh_mdd_pct']:.2f}%` | "
                            f"`{r['strat_cagr_pct']:+.2f}%` / `{r['strat_mdd_pct']:.2f}%` | "
                            f"**`{r['excess_cagr_pct']:+.2f}%`** | `{whip_s}` | {sig_s} |"
                        )
                else:
                    lines.append("| 标的 | 共同实测区间 | 累计收益 | 年化收益 | 最大回撤 | 年化波动率 |")
                    lines.append("| :--- | :--- | ---: | ---: | ---: | ---: |")
                    for r in cf_rows:
                        lines.append(
                            f"| **{r['name']}** | `{r['sample_start']}–{r['sample_end']}` | "
                            f"`{r['total_return_pct']:+.2f}%` | `{r['cagr_pct']:+.2f}%` | "
                            f"`{r['mdd_pct']:.2f}%` | `{r['ann_vol_pct']:.2f}%` |"
                        )
                if cf.get("takeaway"):
                    lines.extend(["", f"> **实测核心发现**：{cf['takeaway']}"])

            # ── 4.2 11 大中港美主流指数横评发现（含候选适配指数高亮） ──
            if bench_rows:
                lines.extend(["", "### 4.2 11 大中港美主流指数横评发现（全市场策略适配度对照）", ""])
                if cf_mode == "trend_10m":
                    lines.append(
                        "| 指数 (代码) | 市场 | 样本区间 (月数) | 买入持有 年化/MDD | 10M策略 年化/MDD | 年化超额 | 回撤压缩 | 切仓/鞭打 | 当前比值 | 持仓状态 | 适配度评级 |"
                    )
                    lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |")
                    for br in bench_rows:
                        star = "★ " if br.get("in_holdings") else ""
                        ptag = _escape_md_cell(br.get("portfolio_tag") or ("现持仓" if br.get("in_holdings") else "未持仓"))
                        if br.get("status") != "OK":
                            reason_s = _escape_md_cell(br.get("reason") or "DATA_UNAVAILABLE")
                            lines.append(
                                f"| {star}**{br['name']}** (`{br['code']}`) | {br.get('market', '-')} | `DATA_UNAVAILABLE` | "
                                f"`-` | `-` | `-` | `-` | `-` | `-` | {ptag} | `DATA_UNAVAILABLE` ({reason_s}) |"
                            )
                            continue
                        whip_s = f"{br['switch_count']}/{br['whipsaw_count']}"
                        rating_s = str(br.get("fit_rating") or "-")
                        rating_md = f"**`{rating_s}`**" if "高度适配" in rating_s else f"`{rating_s}`"
                        lines.append(
                            f"| {star}**{br['name']}** (`{br['code']}`) | {br.get('market', '-')} | "
                            f"`{br['sample_start']}–{br['sample_end']}` ({br['months']}月) | "
                            f"`{br['bh_cagr_pct']:+.2f}%` / `{br['bh_mdd_pct']:.1f}%` | "
                            f"`{br['strat_cagr_pct']:+.2f}%` / `{br['strat_mdd_pct']:.1f}%` | "
                            f"**`{br['excess_cagr_pct']:+.2f}%`** | `{br['mdd_reduction_pp']:+.1f}pp` | "
                            f"`{whip_s}` | `{br['latest_ma_ratio']:.2f}x` | {ptag} | {rating_md} |"
                        )
                    if discoveries:
                        lines.extend([
                            "",
                            "> **🔍 候选适配指数发现（未持仓 / 非卫星池，但 10M 策略高度适配）**：",
                        ])
                        for cand in discoveries[:5]:
                            lines.append(
                                f"> - **{cand['name']} (`{cand['code']}`，{cand.get('market', '')})**：{cand['reason']}"
                            )
                    if cf.get("benchmark_takeaway"):
                        lines.extend(["", f"> **11 指数横评总览**：{cf['benchmark_takeaway']}"])
                else:
                    lines.append(
                        "| 指数 (代码) | 市场 | 样本区间 (月数) | 近1Y 全收益 / MDD | 近5Y 全收益 / MDD | 持仓状态 | 口径说明 |"
                    )
                    lines.append("| :--- | :--- | :--- | ---: | ---: | :--- | :--- |")
                    for br in bench_rows:
                        star = "★ " if br.get("in_holdings") else ""
                        ptag = _escape_md_cell(br.get("portfolio_tag") or ("现持仓" if br.get("in_holdings") else "未持仓"))
                        if br.get("status") != "OK":
                            reason_s = _escape_md_cell(br.get("reason") or "DATA_UNAVAILABLE")
                            lines.append(
                                f"| {star}**{br['name']}** (`{br['code']}`) | {br.get('market', '-')} | `DATA_UNAVAILABLE` | "
                                f"`DATA_UNAVAILABLE` | `DATA_UNAVAILABLE` | {ptag} | {reason_s} |"
                            )
                            continue
                        r1_s = (
                            f"`{br['return_1y_pct']:+.2f}%` / `{br['mdd_1y_pct']:.1f}%`"
                            if br.get("return_1y_pct") is not None and br.get("mdd_1y_pct") is not None
                            else "`DATA_UNAVAILABLE`"
                        )
                        r5_s = (
                            f"`{br['return_5y_pct']:+.2f}%` / `{br['mdd_5y_pct']:.1f}%`"
                            if br.get("return_5y_pct") is not None and br.get("mdd_5y_pct") is not None
                            else f"`DATA_UNAVAILABLE` ({_escape_md_cell(br.get('note_5y') or '样本不足5年')})"
                        )
                        note_s = _escape_md_cell(br.get("source") or "hfq")
                        lines.append(
                            f"| {star}**{br['name']}** (`{br['code']}`) | {br.get('market', '-')} | "
                            f"`{br['sample_start']}–{br['sample_end']}` ({br['months']}月) | "
                            f"{r1_s} | {r5_s} | {ptag} | {note_s} |"
                        )
                    if cf.get("benchmark_takeaway"):
                        lines.extend(["", f"> **11 指数基准总览**：{cf['benchmark_takeaway']}"])

            # ── 4.3 对比图 ──
            if chart_rel:
                lines.extend(["", "### 4.3 对比图", "", f"![反方实测对比图]({chart_rel})"])

    if rt is not None:
        lines.extend(["", "### 历史基准率检验（Base Rate Check）", ""])
        lines.append(rt["base_rate_check"] or "_未提供历史基准率检验。_")
        lines.extend(["", "### 核心盲区与口径陷阱", ""])
        if rt["blind_spots"]:
            for i, spot in enumerate(rt["blind_spots"], 1):
                lines.append(f"{i}. {spot}")
        else:
            lines.append("_未列示额外盲区。_")
    lines.append("")

    # ── 第 5 节：结论与下一步：我现在该做什么？ ─────────────────────────────────
    lines.extend([
        "## 5. 结论与下一步：我现在该做什么？",
        "",
        f"### ① 当下动作",
        "",
        f"- {action_hint}",
        "",
        "### ② 后续盯哪两条线（人话版自动监测规则）",
        "",
    ])
    sp = brief.spec_probe
    if sp.applicable and (sp.eval_spec or sp.kill_spec):
        lines.append(f"- **验证成立线（满足说明策略/论点按预期运转）**：{_translate_spec_to_human(sp.eval_spec, sp.eval_probe_status)}")
        lines.append(f"- **失效撤退线（触及说明必须重新评估或止损撤退）**：{_translate_spec_to_human(sp.kill_spec, sp.kill_probe_status)}")
    else:
        lines.append(f"- 本篇属于框架/观察类论点，暂未自动绑定硬阈值监测规则（原因：{sp.probe_note or '无单一可量化标的/方向'}）。")

    lines.extend(["", "### ③ 给你的复核抓手（1–2 项）", ""])
    if rt and rt.get("spot_check_targets"):
        for i, target in enumerate(rt["spot_check_targets"], 1):
            lines.append(f"{i}. {target}")
    else:
        lines.append(f"1. 结合当前组合目标权重与观察期纪律，复核 {primary_cn} 是否触发既定建仓/减仓条件。")
        if brief.qdii_check.get("triggered"):
            lines.append("2. 持续复核美股 QDII 实时静态/IOPV 溢价率，未回落至 ≤2%（至少 <5%）前严禁场内追买。")
    lines.append("")

    # ── 第 5 节 ④：体系合流决策卡（跨书闭环落点，100% 简报必出，LINT-10 硬门禁）──
    sys_delta = _resolve_system_delta(brief, thesis, rt)
    lines.extend([
        "### ④ 体系合流决策卡（跨书闭环落点）",
        "",
        f"- **目标体系槽位**：{sys_delta['slot_display']}",
        f"- **跨书与护栏关系**：{sys_delta['cross_book_relation']}",
        f"- **明确结论定档**：**`{sys_delta['decision_tier']}`**",
        "- **闭环回写清单**：",
    ])
    for idx_wb, wb_item in enumerate(sys_delta["writeback_checklist"], 1):
        lines.append(f"  {idx_wb}. {wb_item}")
    lines.append("")

    # ── 折叠附录：底层原始取数明细 & 机器可读 SpecV1 JSON ────────────────────────
    lines.extend([
        "---",
        "",
        "<details>",
        "<summary>附录：底层一手取数明细 & 机器可读自动监测规则（SpecV1 JSON）</summary>",
        "",
        "### A. 底层一手定量证据明细（SettlementSeriesProvider）",
        "",
    ])
    if brief.evidence:
        lines.append("| 序列 ID | 指标 | 数值 | 数据日期 | 币种 | 来源 | 状态 | 说明 |")
        lines.append("| :--- | :--- | ---: | :--- | :--- | :--- | :--- | :--- |")
        for ev in brief.evidence:
            val_str = f"{ev.value:.4f}" if ev.value is not None else "DATA_UNAVAILABLE"
            lines.append(
                f"| `{ev.series_id}` | `{ev.metric}` | `{val_str}` | `{ev.as_of_date or '-'}` | "
                f"`{ev.currency}` | `{ev.source}` | `{ev.status}` | {ev.reason.replace('|', '/')} |"
            )
    else:
        lines.append("_无对应可映射金融序列，标注 `DATA_UNAVAILABLE`。_")

    lines.extend(["", "### B. 机器可读自动监测规则（SpecV1 编译与干跑探活）", ""])
    lines.append(
        f"- 适用性: `{sp.applicable}` | eval 校验: `{sp.eval_validation_status}` (探活 `{sp.eval_probe_status}`) | "
        f"kill 校验: `{sp.kill_validation_status}` (探活 `{sp.kill_probe_status}`)"
    )
    if sp.probe_note:
        lines.append(f"- 探活备注: {sp.probe_note}")
    if sp.eval_spec:
        lines.extend([
            "",
            "```json",
            json.dumps({"eval_spec": sp.eval_spec, "kill_spec": sp.kill_spec}, ensure_ascii=False, indent=2),
            "```",
        ])
    lines.extend(["", "</details>", ""])
    return "\n".join(lines)


def _generate_brief_id(article_id: str, thesis_id: str, as_of: str) -> str:
    digest = hashlib.sha256(f"{article_id}|{thesis_id}|{as_of}".encode("utf-8")).hexdigest()[:12]
    return f"br_{digest}"


def verify_thesis(
    thesis: ThesisCard,
    *,
    article: Optional[CanonicalArticle] = None,
    as_of: Optional[str] = None,
    provider: Optional[SeriesProviderProtocol] = None,
    position_config: Optional[Mapping[str, Any]] = None,
    allow_live_qdii: bool = False,
    qdii_shadow_path: Optional[Path] = None,
    store: Optional[ResearchLoopStore] = None,
    outputs_dir: Path = DEFAULT_BRIEFS_OUTPUT_DIR,
    write_markdown: bool = True,
    redteam_review: Optional[Mapping[str, Any]] = None,
    llm_redteam_hook: Optional[Callable[[ThesisCard, ResearchBrief], Optional[Dict[str, Any]]]] = None,
    executable_rules: Optional[Sequence[str]] = None,
    claim_comparisons: Optional[Sequence[Mapping[str, Any]]] = None,
    book_reference_md: Optional[str] = None,
    counterfactual_study: Optional[Mapping[str, Any]] = None,
    with_chart: bool = False,
    chart_mode: str = "auto",
) -> ResearchBrief:
    """对单张 `ThesisCard` 执行 Stage 2 纯确定性定量核验、护栏检查、反方实测与 SpecV1 探活。"""
    as_of_date = (as_of or date.today().isoformat())[:10]
    series_provider: SeriesProviderProtocol = provider or SettlementSeriesProvider()
    pos_cfg = position_config if position_config is not None else _safe_load_json(DEFAULT_POSITION_CONFIG_PATH)
    article_text = (article.plain_text or article.clean_markdown) if article is not None else thesis.core_summary

    series_ids = _collect_series_to_probe(thesis)
    evidence = _probe_series_evidence(series_ids, as_of=as_of_date, provider=series_provider)

    # 离线单测注入 FakeSeriesProvider 且未显式指定影子路径/联网时，不隐式泄漏仓库磁盘 CSV
    effective_shadow_path: Optional[Path]
    if qdii_shadow_path is not None:
        effective_shadow_path = Path(qdii_shadow_path)
    elif allow_live_qdii or isinstance(series_provider, SettlementSeriesProvider):
        effective_shadow_path = DEFAULT_QDII_SHADOW_PATH
    else:
        effective_shadow_path = None

    qdii_check, qdii_evidence = _check_qdii_r002(
        thesis,
        article_text,
        as_of=as_of_date,
        allow_live_qdii=allow_live_qdii,
        shadow_path=effective_shadow_path,
        chart_mode=chart_mode,
    )
    evidence.extend(qdii_evidence)

    guardrails = evaluate_guardrails(
        thesis,
        article_text,
        position_config=pos_cfg,
        qdii_check=qdii_check,
        evidence=evidence,
    )
    spec_probe = compile_candidate_specs(
        thesis,
        as_of=as_of_date,
        evidence=evidence,
        provider=series_provider,
    )

    # 综合判定（fail-closed）
    has_veto = any(g.verdict == "VETO" for g in guardrails)
    has_warn = any(g.verdict == "WARN" for g in guardrails)
    ok_evidence = [e for e in evidence if e.status == "OK"]
    unavailable_evidence = [e for e in evidence if e.status != "OK"]

    if has_veto:
        verdict = "VETO"
    elif series_ids and not ok_evidence:
        verdict = "DATA_UNAVAILABLE"
    elif has_warn or (unavailable_evidence and not ok_evidence):
        verdict = "WARN"
    elif unavailable_evidence:
        verdict = "WARN"
    else:
        verdict = "VERIFIED_PASS"

    raw_meta = article.raw_meta if (article is not None and isinstance(article.raw_meta, Mapping)) else {}
    eff_rules = normalize_executable_rules(
        executable_rules if executable_rules is not None else raw_meta.get("executable_rules")
    )
    eff_comparisons = normalize_claim_comparisons(
        claim_comparisons if claim_comparisons is not None else raw_meta.get("claim_comparisons")
    )
    eff_book_ref = str(
        book_reference_md if book_reference_md is not None else (raw_meta.get("book_reference_md") or "")
    ).strip()

    brief = ResearchBrief(
        brief_id=_generate_brief_id(thesis.article_id, thesis.thesis_id, as_of_date),
        article_id=thesis.article_id,
        thesis_id=thesis.thesis_id,
        as_of=as_of_date,
        title=thesis.title,
        source_key=thesis.source_key,
        direction=thesis.direction,
        horizon=thesis.horizon,
        primary_asset=thesis.primary_asset,
        verdict=verdict,
        evidence=evidence,
        qdii_check=qdii_check,
        guardrails=guardrails,
        spec_probe=spec_probe,
        llm_redteam_status="LLM_DISABLED_BY_CONFIG",
        executable_rules=eff_rules,
        claim_comparisons=eff_comparisons,
        book_reference_md=eff_book_ref,
        counterfactual_study=dict(counterfactual_study) if isinstance(counterfactual_study, Mapping) else None,
    )

    effective_redteam = redteam_review
    if effective_redteam is None and raw_meta:
        cand_rt = raw_meta.get("redteam_review")
        if isinstance(cand_rt, Mapping):
            effective_redteam = cand_rt
    if effective_redteam is not None:
        apply_redteam_review_to_brief(brief, effective_redteam)

    if llm_redteam_hook is not None:
        hook_out = llm_redteam_hook(thesis, brief)
        if isinstance(hook_out, dict):
            nested_rt = hook_out.get("redteam_review") if isinstance(hook_out.get("redteam_review"), Mapping) else hook_out
            if normalize_redteam_review(nested_rt) is not None:
                apply_redteam_review_to_brief(brief, nested_rt)
            else:
                brief.llm_redteam_status = str(hook_out.get("status") or "LLM_HOOK_APPLIED")
                if hook_out.get("notes"):
                    brief.llm_redteam_notes = str(hook_out["notes"])

    if brief.counterfactual_study is None and with_chart:
        study = run_counterfactual_backtest_and_chart(
            brief,
            series_provider,
            as_of=as_of_date,
            output_dir=Path(outputs_dir),
            chart_mode=chart_mode,
            generate_chart=write_markdown,
            thesis_summary=thesis.core_summary,
            topic=thesis.topic,
        )
        if study.get("status") == "OK":
            brief.counterfactual_study = study

    safe_aid = re.sub(r"[^a-zA-Z0-9_.-]+", "_", thesis.article_id).strip("_") or brief.brief_id
    md_path = Path(outputs_dir) / f"{safe_aid}.md"
    brief.markdown_path = str(md_path)
    brief.summary_md = render_research_brief_markdown(brief, thesis)

    if write_markdown:
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(brief.summary_md, encoding="utf-8")

    if store is not None:
        store.upsert_research_brief(brief.to_store_record())

    return brief


def _reconstruct_thesis_from_store(
    stored_thesis: Optional[Mapping[str, Any]],
    stored_brief: Mapping[str, Any],
    article: Optional[CanonicalArticle],
) -> ThesisCard:
    metrics = stored_brief.get("metrics") if isinstance(stored_brief.get("metrics"), Mapping) else {}
    ev_meta = (
        stored_thesis.get("evidence")
        if isinstance(stored_thesis, Mapping) and isinstance(stored_thesis.get("evidence"), Mapping)
        else {}
    )
    article_id = str(stored_brief.get("article_id") or (article.article_id if article else ""))
    thesis_id = str(
        (stored_thesis.get("thesis_id") if isinstance(stored_thesis, Mapping) else "")
        or stored_brief.get("thesis_id")
        or ""
    )
    assets_raw = ev_meta.get("assets")
    if isinstance(assets_raw, list):
        assets = [str(x) for x in assets_raw if str(x).strip()]
    else:
        scope_s = str(stored_thesis.get("asset_scope") or "") if isinstance(stored_thesis, Mapping) else ""
        assets = [s.strip() for s in scope_s.split(",") if s.strip()]
    primary_asset = str(ev_meta.get("primary_asset") or metrics.get("primary_asset") or (assets[0] if assets else ""))
    return ThesisCard(
        thesis_id=thesis_id,
        article_id=article_id,
        source_key=str(ev_meta.get("source_key") or (article.source_key if article else "")),
        source_tier=str(ev_meta.get("source_tier") or (article.source_tier if article else "A")),
        author_name=str(article.author_name if article else ""),
        title=str(ev_meta.get("title") or (article.title if article else article_id)),
        published_at=str(article.published_at if article else ""),
        canonical_url=str(article.canonical_url if article else ""),
        topic=str(ev_meta.get("topic") or "其他"),
        core_summary=str((stored_thesis.get("claim_text") if isinstance(stored_thesis, Mapping) else "") or ""),
        direction=str((stored_thesis.get("direction") if isinstance(stored_thesis, Mapping) else "") or "NEUTRAL"),
        horizon=str((stored_thesis.get("horizon") if isinstance(stored_thesis, Mapping) else "") or "MEDIUM"),
        primary_asset=primary_asset,
        assets=assets,
        related_etf_sectors=str(ev_meta.get("related_etf_sectors") or ""),
        numeric_claims=list(ev_meta.get("numeric_claims") or []),
        confidence=float((stored_thesis.get("confidence") if isinstance(stored_thesis, Mapping) else None) or 0.5),
        priority_tier=str(ev_meta.get("priority_tier") or "MEDIUM"),
        ai_gate_status=str(ev_meta.get("ai_gate_status") or "PASS"),
        gate_score=float(ev_meta.get("gate_score") or 0.0),
        gate_verdict=str(ev_meta.get("gate_verdict") or "PASS_DEEP"),
        conflict_flag=bool(stored_thesis.get("conflict_flag")) if isinstance(stored_thesis, Mapping) else False,
        conflicts=list(stored_thesis.get("conflict_with") or []) if isinstance(stored_thesis, Mapping) else [],
    )


def attach_redteam_review_to_stored_brief(
    store: ResearchLoopStore,
    article_id: str,
    redteam_review: Mapping[str, Any],
    *,
    outputs_dir: Path = DEFAULT_BRIEFS_OUTPUT_DIR,
    write_markdown: bool = True,
    persist_db: bool = True,
    executable_rules: Optional[Sequence[str]] = None,
    claim_comparisons: Optional[Sequence[Mapping[str, Any]]] = None,
    book_reference_md: Optional[str] = None,
    counterfactual_study: Optional[Mapping[str, Any]] = None,
    with_chart: bool = False,
    chart_mode: str = "auto",
    provider: Optional[SeriesProviderProtocol] = None,
) -> ResearchBrief:
    """从 SQLite 读取已有 Stage 2 简报，注入原生脱敏红队审校与可选反方实测图，更新 DB 并重渲染 Markdown（零写飞书）。"""
    norm = normalize_redteam_review(redteam_review)
    if norm is None:
        raise ValueError(f"article_id={article_id} 的 redteam_review 内容为空或格式无效")

    brief_rows = store.list_research_briefs(article_id=article_id, limit=1)
    if not brief_rows:
        raise LookupError(f"research_briefs 表中未找到 article_id={article_id!r} 的 Stage 2 简报")
    stored_brief = brief_rows[0]
    metrics = stored_brief.get("metrics") if isinstance(stored_brief.get("metrics"), Mapping) else {}

    article = store.load_article(article_id, include_body=False)
    theses_rows = store.list_theses(article_id=article_id, limit=5)
    target_tid = str(stored_brief.get("thesis_id") or "")
    matched_thesis = next((t for t in theses_rows if str(t.get("thesis_id") or "") == target_tid), None)
    if matched_thesis is None and theses_rows:
        matched_thesis = theses_rows[0]

    thesis = _reconstruct_thesis_from_store(matched_thesis, stored_brief, article)

    evidence_items: List[EvidenceItem] = []
    for raw_ev in metrics.get("evidence") or []:
        if not isinstance(raw_ev, Mapping):
            continue
        val = raw_ev.get("value")
        evidence_items.append(
            EvidenceItem(
                series_id=str(raw_ev.get("series_id") or ""),
                metric=str(raw_ev.get("metric") or "latest"),
                value=float(val) if val is not None else None,
                as_of_date=str(raw_ev["as_of_date"]) if raw_ev.get("as_of_date") is not None else None,
                source=str(raw_ev.get("source") or ""),
                currency=str(raw_ev.get("currency") or "UNKNOWN"),
                status=str(raw_ev.get("status") or "DATA_UNAVAILABLE"),
                reason=str(raw_ev.get("reason") or ""),
            )
        )

    guardrail_items: List[GuardrailCheck] = []
    for raw_g in metrics.get("guardrails") or []:
        if not isinstance(raw_g, Mapping):
            continue
        guardrail_items.append(
            GuardrailCheck(
                rule_id=str(raw_g.get("rule_id") or ""),
                name=str(raw_g.get("name") or ""),
                verdict=str(raw_g.get("verdict") or "PASS"),
                detail=str(raw_g.get("detail") or ""),
            )
        )

    sp_meta = metrics.get("spec_probe") if isinstance(metrics.get("spec_probe"), Mapping) else {}
    spec_probe = SpecProbeResult(
        applicable=bool(sp_meta.get("applicable")),
        eval_spec=dict(stored_brief.get("eval_spec") or {}),
        kill_spec=dict(stored_brief.get("kill_spec") or {}),
        eval_validation_status=str(sp_meta.get("eval_validation_status") or "EMPTY"),
        kill_validation_status=str(sp_meta.get("kill_validation_status") or "EMPTY"),
        eval_validation_errors=list(sp_meta.get("eval_validation_errors") or []),
        kill_validation_errors=list(sp_meta.get("kill_validation_errors") or []),
        eval_probe_status=str(sp_meta.get("eval_probe_status") or "SKIPPED"),
        kill_probe_status=str(sp_meta.get("kill_probe_status") or "SKIPPED"),
        probe_note=str(sp_meta.get("probe_note") or ""),
    )

    art_meta = article.raw_meta if (article is not None and isinstance(article.raw_meta, Mapping)) else {}
    eff_rules = normalize_executable_rules(
        executable_rules
        if executable_rules is not None
        else (metrics.get("executable_rules") or art_meta.get("executable_rules"))
    )
    eff_comparisons = normalize_claim_comparisons(
        claim_comparisons
        if claim_comparisons is not None
        else (metrics.get("claim_comparisons") or art_meta.get("claim_comparisons"))
    )
    eff_book_ref = str(
        book_reference_md
        if book_reference_md is not None
        else (metrics.get("book_reference_md") or art_meta.get("book_reference_md") or "")
    ).strip()
    eff_study: Optional[Dict[str, Any]] = None
    if isinstance(counterfactual_study, Mapping):
        eff_study = dict(counterfactual_study)
    elif isinstance(metrics.get("counterfactual_study"), Mapping):
        eff_study = dict(metrics["counterfactual_study"])

    brief = ResearchBrief(
        brief_id=str(stored_brief["brief_id"]),
        article_id=article_id,
        thesis_id=thesis.thesis_id,
        as_of=str(metrics.get("as_of") or date.today().isoformat()),
        title=thesis.title,
        source_key=thesis.source_key,
        direction=thesis.direction,
        horizon=thesis.horizon,
        primary_asset=str(metrics.get("primary_asset") or thesis.primary_asset),
        verdict=str(stored_brief.get("verdict") or "WARN"),
        evidence=evidence_items,
        qdii_check=dict(metrics.get("qdii_check") or {}),
        guardrails=guardrail_items,
        spec_probe=spec_probe,
        executable_rules=eff_rules,
        claim_comparisons=eff_comparisons,
        book_reference_md=eff_book_ref,
        counterfactual_study=eff_study,
        created_at=str(stored_brief.get("created_at") or utc_now_iso()),
    )
    apply_redteam_review_to_brief(brief, norm)

    if with_chart and counterfactual_study is None:
        series_provider: SeriesProviderProtocol = provider or SettlementSeriesProvider()
        study = run_counterfactual_backtest_and_chart(
            brief,
            series_provider,
            as_of=brief.as_of,
            output_dir=Path(outputs_dir),
            chart_mode=chart_mode,
            generate_chart=write_markdown,
            thesis_summary=thesis.core_summary,
            topic=thesis.topic,
        )
        if study.get("status") == "OK":
            brief.counterfactual_study = study

    safe_aid = re.sub(r"[^a-zA-Z0-9_.-]+", "_", article_id).strip("_") or brief.brief_id
    md_path = Path(outputs_dir) / f"{safe_aid}.md"
    brief.markdown_path = str(md_path)
    brief.summary_md = render_research_brief_markdown(brief, thesis)

    if write_markdown:
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(brief.summary_md, encoding="utf-8")

    if persist_db:
        store.upsert_research_brief(
            brief.to_store_record(feishu_record_id=str(stored_brief.get("feishu_record_id") or ""))
        )

    return brief


def _should_verify_thesis(thesis: ThesisCard, entity_dict: EntityDictionary) -> bool:
    """判定该论点是否进入 Stage 2 核验（命中持仓/核心债券或指数标的，或高分 PASS_DEEP）。"""
    if thesis.gate_verdict == "PASS_DEEP":
        return True
    if thesis.priority_tier == "HIGH":
        return True
    for sid in thesis.assets:
        if sid.startswith("macro:"):
            return True
        if sid.startswith("etf:"):
            code = sid.split(":", 1)[1]
            if code in entity_dict.holdings_codes or code in entity_dict.target_core_codes:
                return True
    return False


def verify_theses(
    store: ResearchLoopStore,
    theses_with_articles: Sequence[Tuple[ThesisCard, Optional[CanonicalArticle]]],
    *,
    as_of: Optional[str] = None,
    provider: Optional[SeriesProviderProtocol] = None,
    entity_dict: Optional[EntityDictionary] = None,
    position_config: Optional[Mapping[str, Any]] = None,
    allow_live_qdii: bool = False,
    outputs_dir: Path = DEFAULT_BRIEFS_OUTPUT_DIR,
    write_markdown: bool = True,
    force_all: bool = False,
    redteam_reviews_by_article: Optional[Mapping[str, Mapping[str, Any]]] = None,
    with_chart: bool = False,
    chart_mode: str = "auto",
) -> Dict[str, Any]:
    """批量执行 Stage 2 定量核验，落盘 SQLite 与 `outputs/research_briefs/<article_id>.md`。"""
    dic = entity_dict or load_entity_dictionary()
    pos_cfg = position_config if position_config is not None else _safe_load_json(DEFAULT_POSITION_CONFIG_PATH)
    series_provider: SeriesProviderProtocol = provider or SettlementSeriesProvider()

    briefs: List[ResearchBrief] = []
    skipped = 0
    for thesis, article in theses_with_articles:
        if not force_all and not _should_verify_thesis(thesis, dic):
            skipped += 1
            continue
        rt_override = (
            redteam_reviews_by_article.get(thesis.article_id)
            if isinstance(redteam_reviews_by_article, Mapping)
            else None
        )
        brief = verify_thesis(
            thesis,
            article=article,
            as_of=as_of,
            provider=series_provider,
            position_config=pos_cfg,
            allow_live_qdii=allow_live_qdii,
            store=store,
            outputs_dir=outputs_dir,
            write_markdown=write_markdown,
            redteam_review=rt_override,
            with_chart=with_chart,
            chart_mode=chart_mode,
        )
        briefs.append(brief)

    verdict_counts: Dict[str, int] = {}
    for b in briefs:
        verdict_counts[b.verdict] = verdict_counts.get(b.verdict, 0) + 1

    return {
        "verified_count": len(briefs),
        "skipped_count": skipped,
        "verdict_counts": verdict_counts,
        "briefs": [b.to_dict() for b in briefs],
    }
