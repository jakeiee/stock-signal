"""V2 动态置信加权 5 维信源信誉进化引擎（SRS）+ 每月 5% Canary 误杀抽检 + 月度治理报告。

架构红线（Fail-Closed & 人工审批治理）：
1. 严禁自动改写 `config/content_sources.json`、`config/signal_weights.json` 或任何受版本控制的配置；
   本引擎只生成月度升降级提案、Markdown 治理报告与飞书交互卡片，所有配置变更须经人类审批；
2. 解决冷启动锚定失真：对结果维度 M4/M5 采用动态置信激活权重 $w_k^{eff} = w_k \\cdot n_k / (n_k + n_0)$，
   未激活权重按比例重分配给过程质量 M1/M2/M3；科普/框架/L0 官方源或 180 天内无方向预测样本的信源自动切入
   过程质量配权（M1=0.40, M2=0.35, M3=0.25）；
3. 采集健康故障独立记录于 `collector_health` 告警，绝不扣除内容信誉分；
4. 严守全局统计红线：当总已结算样本 `global_n_settled < 20` 时，显式标注
   `OBSERVATION_ONLY_SMALL_SAMPLE`，提醒暂不做参数/权重修改。
"""

from __future__ import annotations

import hashlib
import math
import random
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from data_access.content.models import load_content_sources, utc_now_iso
from data_access.content.store import ResearchLoopStore
from data_access.paths import OUTPUTS_DIR
from decision_ops.alert_card import _build_card

HALF_LIFE_DAYS: float = 180.0
MIN_SETTLED_FOR_OUTCOME_CERT: int = 10
MIN_GLOBAL_SETTLED_FOR_TUNING: int = 20

# 五维基础权重与贝叶斯先验参数 (w_base, n0, mu0)
DIM_PARAMS: Dict[str, Tuple[float, float, float]] = {
    "M1_gate": (0.20, 8.0, 0.55),
    "M2_fact": (0.20, 6.0, 0.65),
    "M3_nov": (0.15, 8.0, 0.50),
    "M4_calib": (0.25, 10.0, 0.50),
    "M5_alpha": (0.20, 10.0, 0.50),
}

PROCESS_ONLY_WEIGHTS: Dict[str, float] = {
    "M1_gate": 0.40,
    "M2_fact": 0.35,
    "M3_nov": 0.25,
    "M4_calib": 0.0,
    "M5_alpha": 0.0,
}

_TIER_RANK: Dict[str, int] = {
    "S": 4,
    "A": 3,
    "B": 2,
    "C": 1,
    "ARCHIVED": 0,
}

_PROMO_REASON_MARKERS: Tuple[str, ...] = (
    "SPAM",
    "SOFT_PROMO",
    "CLICKBAIT",
    "DUPLICATE",
    "营销",
    "软文",
    "标题党",
    "近重复",
)


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _normalize_as_of_date(as_of_date: Optional[Union[str, date, datetime]]) -> date:
    if isinstance(as_of_date, datetime):
        return as_of_date.date()
    if isinstance(as_of_date, date):
        return as_of_date
    if isinstance(as_of_date, str) and as_of_date.strip():
        text = as_of_date.strip()
        try:
            if len(text) >= 10 and text[4] == "-" and text[7] == "-":
                return date.fromisoformat(text[:10])
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
        except ValueError:
            pass
    return datetime.now(timezone.utc).date()


def _parse_item_date(raw: Any) -> Optional[date]:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            return date.fromisoformat(text[:10])
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _pick_first_date(*candidates: Any) -> Optional[date]:
    for c in candidates:
        d = _parse_item_date(c)
        if d is not None:
            return d
    return None


def _to_opt_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def time_decay_weight(days_ago: float, *, half_life_days: float = HALF_LIFE_DAYS) -> float:
    """时间指数衰减权重：w_i = exp(-ln(2) * max(0, dt) / half_life_days)。"""
    dt = max(0.0, float(days_ago))
    hl = max(1.0, float(half_life_days))
    return math.exp(-math.log(2.0) * dt / hl)


def bayesian_shrink(obs: Optional[float], n_eff: float, n0: float, mu0: float) -> float:
    """贝叶斯平滑：M_shrunk = (n_eff * M_obs + n0 * mu0) / (n_eff + n0)。"""
    if obs is None or n_eff <= 0.0:
        return float(mu0)
    return (float(n_eff) * float(obs) + float(n0) * float(mu0)) / (float(n_eff) + float(n0))


def map_brier_to_calibration(mean_brier: float) -> float:
    """校准后的 Brier 映射：clip(1.0 - 2.0 * mean_brier, 0.0, 1.0)。

    随机猜测 0.25 -> 0.50，完美预测 0.0 -> 1.00，严重反指 >= 0.50 -> 0.00。
    """
    return _clip(1.0 - 2.0 * float(mean_brier), 0.0, 1.0)


def map_excess_to_alpha(mean_excess_pct: float) -> float:
    """超额收益 Sigmoid 映射：1 / (1 + exp(-mean_excess_pct / 5.0))。

    excess_pct 单位为百分点：0% -> 0.50，+5% -> 0.731，-5% -> 0.269。
    """
    z = _clip(-float(mean_excess_pct) / 5.0, -60.0, 60.0)
    return 1.0 / (1.0 + math.exp(z))


def compute_promo_penalty(promo_dup_rate_30d: float) -> float:
    """近 30 天软文/重复率惩罚因子：max(0.5, 1.0 - 1.5 * max(0.0, rate - 0.15))。"""
    rate = _clip(float(promo_dup_rate_30d), 0.0, 1.0)
    return max(0.5, 1.0 - 1.5 * max(0.0, rate - 0.15))


def _is_duplicate_article(article: Mapping[str, Any]) -> bool:
    if article.get("near_dup_of"):
        return True
    verdict = str(article.get("gate_verdict") or "").upper().strip()
    status = str(article.get("status") or "").upper().strip()
    if verdict == "DUPLICATE" or status == "DUPLICATE":
        return True
    reason = str(article.get("gate_reason") or "").upper()
    return "DUPLICATE" in reason or "近重复" in reason


def _is_promo_or_dup_article(article: Mapping[str, Any]) -> bool:
    if _is_duplicate_article(article):
        return True
    reason = str(article.get("gate_reason") or "")
    reason_upper = reason.upper()
    if any(marker in reason_upper or marker in reason for marker in _PROMO_REASON_MARKERS):
        return True
    raw_meta = article.get("raw_meta") if isinstance(article.get("raw_meta"), Mapping) else {}
    if raw_meta.get("is_promo") or raw_meta.get("promo_flag") or raw_meta.get("is_spam"):
        return True
    flags = raw_meta.get("flags") or raw_meta.get("gate_flags") or []
    if isinstance(flags, (list, tuple)):
        for fl in flags:
            fl_s = str(fl).upper()
            if any(k in fl_s for k in ("SPAM", "PROMO", "CLICKBAIT", "DUPLICATE")):
                return True
    return False


def _assess_collector_health(runs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """独立评估采集健康状态（仅告警，绝不参与内容信誉分扣分）。"""
    total = len(runs)
    if total == 0:
        return {
            "status": "NO_RUNS",
            "alert": False,
            "total_runs": 0,
            "failed_runs": 0,
            "consecutive_failures": 0,
            "last_status": "",
            "last_error": "",
            "note": "近期无采集运行记录（不影响 SRS 内容信誉分）",
        }

    ok_statuses = {"OK", "SUCCESS", "SKIPPED", "PARTIAL_OK"}
    failed_runs = 0
    consecutive_failures = 0
    counting_streak = True
    last_status = str(runs[0].get("status") or "").upper()
    last_error = str(runs[0].get("error_summary") or "")

    for run in runs:
        st = str(run.get("status") or "").upper()
        is_fail = st not in ok_statuses
        if is_fail:
            failed_runs += 1
            if counting_streak:
                consecutive_failures += 1
        else:
            counting_streak = False

    fail_rate = failed_runs / total
    if consecutive_failures >= 3 or (total >= 3 and fail_rate >= 0.7):
        health_status = "FAILING"
        alert = True
    elif consecutive_failures >= 1 or fail_rate >= 0.4:
        health_status = "DEGRADED"
        alert = True
    else:
        health_status = "HEALTHY"
        alert = False

    note = (
        f"采集异常({health_status}，连续失败 {consecutive_failures} 次，失败率 {fail_rate*100:.0f}%；仅技术告警，绝不扣内容 SRS)"
        if alert
        else f"采集正常（近 {total} 次失败 {failed_runs} 次）"
    )
    return {
        "status": health_status,
        "alert": alert,
        "total_runs": total,
        "failed_runs": failed_runs,
        "consecutive_failures": consecutive_failures,
        "last_status": last_status,
        "last_error": last_error[:240],
        "note": note,
    }


def _normalize_tier(raw: Any) -> str:
    val = str(raw or "B").strip()
    upper = val.upper()
    if upper in ("S", "A", "B", "C"):
        return upper
    if upper == "ARCHIVED":
        return "Archived"
    return "B"


def _tier_rank(tier: str) -> int:
    return _TIER_RANK.get(tier.upper(), 2)


def _count_prior_consecutive_low_months(
    snapshots: Sequence[Mapping[str, Any]],
    current_period_month: str,
    threshold: float = 35.0,
) -> int:
    """统计严格早于 `current_period_month` 的连续低分（<35）月数。"""
    # 按 period_month 倒序去重（同月取最新）
    by_month: Dict[str, float] = {}
    for snap in snapshots:
        pm = str(snap.get("period_month") or "").strip()
        if not pm or pm >= current_period_month:
            continue
        comp = _to_opt_float(snap.get("srs_composite"))
        if comp is None:
            continue
        if pm not in by_month:
            by_month[pm] = comp

    streak = 0
    for pm in sorted(by_month.keys(), reverse=True):
        if by_month[pm] < threshold:
            streak += 1
        else:
            break
    return streak


def compute_source_srs(
    *,
    source_key: str,
    source_cfg: Optional[Mapping[str, Any]] = None,
    articles: Sequence[Mapping[str, Any]] = (),
    briefs: Sequence[Mapping[str, Any]] = (),
    converted_article_ids: Optional[Set[str]] = None,
    post_mortems: Sequence[Mapping[str, Any]] = (),
    source_runs: Sequence[Mapping[str, Any]] = (),
    prior_snapshots: Sequence[Mapping[str, Any]] = (),
    as_of_date: Optional[Union[str, date, datetime]] = None,
    global_n_settled: int = 0,
) -> Dict[str, Any]:
    """计算单一信源的动态置信加权 5 维 SRS、认证状态、采集健康与升降级提案。"""
    cfg = dict(source_cfg or {})
    as_of_d = _normalize_as_of_date(as_of_date)
    as_of_str = as_of_d.isoformat()
    period_month = as_of_str[:7]

    channel_type = str(cfg.get("channel_type") or (articles[0].get("channel_type") if articles else "") or "")
    source_style = str(cfg.get("source_style") or "").strip().lower()
    source_name = str(cfg.get("name") or source_key)
    current_tier = _normalize_tier(
        cfg.get("source_tier") or (articles[0].get("source_tier") if articles else "B")
    )
    is_official_filing = channel_type == "official_filing"
    is_framework_source = source_style == "framework"
    converted_ids = set(converted_article_ids or ())

    # ── M1: Gate 质量 Q_gate & M3: 新颖/首发与转化率 I_nov ──────────────────
    w1_sum = 0.0
    pass_deep_w = 0.0
    gate_score_w = 0.0

    w3_sum = 0.0
    non_dup_w = 0.0
    converted_w = 0.0

    n_articles = 0
    n_articles_30d = 0
    promo_dup_30d = 0
    article_dates: Dict[str, date] = {}

    for art in articles:
        item_d = _pick_first_date(art.get("published_at"), art.get("fetched_at"), art.get("created_at"))
        if item_d is not None and item_d > as_of_d:
            # 历史回放时严防未来函数泄漏
            continue
        delta_days = float((as_of_d - item_d).days) if item_d is not None else 0.0
        w_i = time_decay_weight(delta_days)
        aid = str(art.get("article_id") or "")
        if aid and item_d is not None:
            article_dates[aid] = item_d

        n_articles += 1
        if delta_days <= 30.0:
            n_articles_30d += 1
            if _is_promo_or_dup_article(art):
                promo_dup_30d += 1

        # M3 统计所有已采集文章的原创首发率与研究转化率
        w3_sum += w_i
        if not _is_duplicate_article(art):
            non_dup_w += w_i
        if aid and aid in converted_ids:
            converted_w += w_i

        # M1 统计已过门禁的文章（PASS_DEEP 占比 * 0.5 + gate_score/5.0 * 0.5）
        verdict = str(art.get("gate_verdict") or "").upper().strip()
        g_score = _to_opt_float(art.get("gate_score"))
        if verdict or g_score is not None:
            w1_sum += w_i
            is_deep = 1.0 if verdict == "PASS_DEEP" else 0.0
            if g_score is not None:
                norm_score = _clip(g_score / 5.0, 0.0, 1.0)
            elif verdict == "PASS_DEEP":
                norm_score = 0.80
            elif verdict == "PASS_DIGEST":
                norm_score = 0.52
            else:
                norm_score = 0.0
            pass_deep_w += w_i * is_deep
            gate_score_w += w_i * norm_score

    m1_obs: Optional[float] = None
    if w1_sum > 0.0:
        m1_obs = _clip(0.5 * (pass_deep_w / w1_sum) + 0.5 * (gate_score_w / w1_sum), 0.0, 1.0)
    m1_shrunk = bayesian_shrink(m1_obs, w1_sum, DIM_PARAMS["M1_gate"][1], DIM_PARAMS["M1_gate"][2])

    m3_obs: Optional[float] = None
    if w3_sum > 0.0:
        m3_obs = _clip(0.5 * (non_dup_w / w3_sum) + 0.5 * (converted_w / w3_sum), 0.0, 1.0)
    m3_shrunk = bayesian_shrink(m3_obs, w3_sum, DIM_PARAMS["M3_nov"][1], DIM_PARAMS["M3_nov"][2])

    # ── M2: Stage 2 事实核验通过率 F_fact ────────────────────────────────────
    w2_sum = 0.0
    m2_num = 0.0
    n_briefs = 0
    veto_article_ids: Set[str] = set()

    for br in briefs:
        aid = str(br.get("article_id") or "")
        item_d = _pick_first_date(br.get("created_at"), br.get("updated_at"), article_dates.get(aid))
        if item_d is not None and item_d > as_of_d:
            continue
        verdict = str(br.get("verdict") or "").upper().strip()
        if not verdict or verdict == "DATA_UNAVAILABLE":
            continue
        delta_days = float((as_of_d - item_d).days) if item_d is not None else 0.0
        w_j = time_decay_weight(delta_days)
        n_briefs += 1
        w2_sum += w_j
        if verdict in ("VERIFIED_PASS", "PASS"):
            m2_num += w_j * 1.0
        elif verdict in ("WARN", "VERIFIED_WARN"):
            m2_num += w_j * 0.85
        elif verdict == "VETO":
            m2_num += w_j * (-2.0)
            if aid:
                veto_article_ids.add(aid)
        else:
            m2_num += w_j * 0.5

    # Stage 5 复盘中发现的严重事实/口径造假（若未已在 Stage 2 记 VETO，同样按 -2 权重扣分）
    for pm in post_mortems:
        cause = str(pm.get("primary_cause") or "").upper().strip()
        if cause != "DATA_OR_FACT_ERROR":
            continue
        aid = str(pm.get("article_id") or "")
        if aid and aid in veto_article_ids:
            continue
        item_d = _pick_first_date(pm.get("settled_at"), pm.get("created_at"))
        if item_d is not None and item_d > as_of_d:
            continue
        delta_days = float((as_of_d - item_d).days) if item_d is not None else 0.0
        w_j = time_decay_weight(delta_days)
        w2_sum += w_j
        m2_num += w_j * (-2.0)

    m2_obs: Optional[float] = None
    if w2_sum > 0.0:
        m2_obs = _clip(m2_num / w2_sum, 0.0, 1.0)
    m2_shrunk = bayesian_shrink(m2_obs, w2_sum, DIM_PARAMS["M2_fact"][1], DIM_PARAMS["M2_fact"][2])

    # ── M4: 概率校准 R_calib & M5: 真实超额收益 alpha_real ───────────────────
    n_settled = 0
    n_settled_180d = 0
    w4_sum = 0.0
    brier_w = 0.0
    w5_sum = 0.0
    excess_w = 0.0

    for pm in post_mortems:
        item_d = _pick_first_date(pm.get("settled_at"), pm.get("created_at"))
        if item_d is not None and item_d > as_of_d:
            continue
        brier = _to_opt_float(pm.get("brier_score"))
        excess = _to_opt_float(pm.get("excess_pct"))
        if excess is None:
            excess = _to_opt_float(pm.get("paper_alpha"))
        outcome = str(pm.get("outcome") or "").upper().strip()
        if brier is None and excess is None and outcome not in ("HIT", "MISS"):
            continue

        delta_days = float((as_of_d - item_d).days) if item_d is not None else 0.0
        w_m = time_decay_weight(delta_days)
        n_settled += 1
        if delta_days <= HALF_LIFE_DAYS:
            n_settled_180d += 1

        if brier is not None:
            w4_sum += w_m
            brier_w += w_m * brier
        if excess is not None:
            w5_sum += w_m
            excess_w += w_m * excess

    m4_obs: Optional[float] = None
    mean_brier: Optional[float] = None
    if w4_sum > 0.0:
        mean_brier = brier_w / w4_sum
        m4_obs = map_brier_to_calibration(mean_brier)
    m4_shrunk = bayesian_shrink(m4_obs, w4_sum, DIM_PARAMS["M4_calib"][1], DIM_PARAMS["M4_calib"][2])

    m5_obs: Optional[float] = None
    mean_excess_pct: Optional[float] = None
    if w5_sum > 0.0:
        mean_excess_pct = excess_w / w5_sum
        m5_obs = map_excess_to_alpha(mean_excess_pct)
    m5_shrunk = bayesian_shrink(m5_obs, w5_sum, DIM_PARAMS["M5_alpha"][1], DIM_PARAMS["M5_alpha"][2])

    # ── 动态置信加权（解决冷启动锚定失真）────────────────────────────────────
    process_only_reasons: List[str] = []
    if is_official_filing:
        process_only_reasons.append("official_filing")
    if is_framework_source:
        process_only_reasons.append("framework_source")
    if n_settled_180d == 0:
        process_only_reasons.append("no_settled_180d")

    if process_only_reasons:
        weighting_mode = "PROCESS_ONLY"
        eff_weights = dict(PROCESS_ONLY_WEIGHTS)
    else:
        weighting_mode = "DYNAMIC_CONFIDENCE"
        w1_b, w2_b, w3_b = (
            DIM_PARAMS["M1_gate"][0],
            DIM_PARAMS["M2_fact"][0],
            DIM_PARAMS["M3_nov"][0],
        )
        w4_b, n0_4, _ = DIM_PARAMS["M4_calib"]
        w5_b, n0_5, _ = DIM_PARAMS["M5_alpha"]

        w4_eff = w4_b * (w4_sum / (w4_sum + n0_4)) if w4_sum > 0.0 else 0.0
        w5_eff = w5_b * (w5_sum / (w5_sum + n0_5)) if w5_sum > 0.0 else 0.0
        unused_outcome = (w4_b - w4_eff) + (w5_b - w5_eff)
        proc_base_total = w1_b + w2_b + w3_b  # 0.55

        eff_weights = {
            "M1_gate": w1_b + unused_outcome * (w1_b / proc_base_total),
            "M2_fact": w2_b + unused_outcome * (w2_b / proc_base_total),
            "M3_nov": w3_b + unused_outcome * (w3_b / proc_base_total),
            "M4_calib": w4_eff,
            "M5_alpha": w5_eff,
        }

    # ── 惩罚因子（仅针对内容软文/重复率，采集故障绝不扣分）────────────────────
    promo_dup_rate_30d = (promo_dup_30d / n_articles_30d) if n_articles_30d > 0 else 0.0
    pen_promo = compute_promo_penalty(promo_dup_rate_30d)

    # ── 三项输出分数（0 ~ 100）────────────────────────────────────────────────
    raw_process = (
        PROCESS_ONLY_WEIGHTS["M1_gate"] * m1_shrunk
        + PROCESS_ONLY_WEIGHTS["M2_fact"] * m2_shrunk
        + PROCESS_ONLY_WEIGHTS["M3_nov"] * m3_shrunk
    )
    srs_process = round(_clip(100.0 * pen_promo * raw_process, 0.0, 100.0), 2)

    outcome_certified = (
        n_settled >= MIN_SETTLED_FOR_OUTCOME_CERT
        and (w4_sum > 0.0 or w5_sum > 0.0)
        and not is_official_filing
        and not is_framework_source
    )
    srs_outcome: Optional[float] = None
    if outcome_certified:
        w4_b = DIM_PARAMS["M4_calib"][0]
        w5_b = DIM_PARAMS["M5_alpha"][0]
        raw_outcome = (w4_b * m4_shrunk + w5_b * m5_shrunk) / (w4_b + w5_b)
        srs_outcome = round(_clip(100.0 * raw_outcome, 0.0, 100.0), 2)

    raw_composite = (
        eff_weights["M1_gate"] * m1_shrunk
        + eff_weights["M2_fact"] * m2_shrunk
        + eff_weights["M3_nov"] * m3_shrunk
        + eff_weights["M4_calib"] * m4_shrunk
        + eff_weights["M5_alpha"] * m5_shrunk
    )
    srs_composite = round(_clip(100.0 * pen_promo * raw_composite, 0.0, 100.0), 2)

    # ── 采集健康状态（独立告警，绝不扣内容信誉分）──────────────────────────────
    collector_health = _assess_collector_health(source_runs)

    # ── 分级与升降级提案（只出提案，绝不改 config）─────────────────────────────
    n_eff_articles = w3_sum
    prior_low_streak = _count_prior_consecutive_low_months(prior_snapshots, period_month, threshold=35.0)
    consecutive_low_months = (prior_low_streak + 1) if srs_composite < 35.0 else 0

    governance_gate = (
        "OBSERVATION_ONLY_SMALL_SAMPLE"
        if global_n_settled < MIN_GLOBAL_SETTLED_FOR_TUNING
        else "PROPOSAL_READY"
    )

    if n_articles == 0 and n_settled == 0:
        proposed_tier = "S" if is_official_filing else current_tier
        proposal_action = "KEEP_NO_DATA"
        proposal_reason = "暂无文章与结算样本，维持现状观察"
    elif (not is_official_filing) and (promo_dup_rate_30d > 0.40 or consecutive_low_months >= 2):
        proposed_tier = "Archived"
        if promo_dup_rate_30d > 0.40:
            proposal_reason = f"近30天软文/重复率 {promo_dup_rate_30d*100:.1f}% > 40%，建议归档停用"
        else:
            proposal_reason = f"连续 {consecutive_low_months} 个月综合 SRS < 35（本期 {srs_composite:.2f}），建议归档停用"
        proposal_action = "KEEP" if current_tier == "Archived" else "PROPOSE_ARCHIVE"
    elif is_official_filing or (srs_composite >= 80.0 and n_eff_articles >= 10.0):
        proposed_tier = "S"
        if is_official_filing:
            proposal_reason = f"L0 官方披露源受保护定级 S（过程 SRS={srs_process:.2f}）"
        else:
            proposal_reason = f"综合 SRS={srs_composite:.2f} >= 80 且有效样本 n_eff={n_eff_articles:.1f} >= 10，达 S 级"
        proposal_action = (
            "PROPOSE_UPGRADE"
            if _tier_rank(proposed_tier) > _tier_rank(current_tier)
            else ("PROPOSE_DOWNGRADE" if _tier_rank(proposed_tier) < _tier_rank(current_tier) else "KEEP")
        )
    elif srs_composite >= 65.0:
        proposed_tier = "A"
        if srs_composite >= 80.0 and n_eff_articles < 10.0:
            proposal_reason = f"综合 SRS={srs_composite:.2f} >= 80 但有效样本 n_eff={n_eff_articles:.1f} < 10，暂列 A 级"
        else:
            proposal_reason = f"综合 SRS={srs_composite:.2f} 处于 [65, 80) 区间，建议 A 级"
        proposal_action = (
            "PROPOSE_UPGRADE"
            if _tier_rank(proposed_tier) > _tier_rank(current_tier)
            else ("PROPOSE_DOWNGRADE" if _tier_rank(proposed_tier) < _tier_rank(current_tier) else "KEEP")
        )
    elif srs_composite >= 50.0:
        proposed_tier = "B"
        proposal_reason = f"综合 SRS={srs_composite:.2f} 处于 [50, 65) 区间，建议 B 级"
        proposal_action = (
            "PROPOSE_UPGRADE"
            if _tier_rank(proposed_tier) > _tier_rank(current_tier)
            else ("PROPOSE_DOWNGRADE" if _tier_rank(proposed_tier) < _tier_rank(current_tier) else "KEEP")
        )
    else:
        proposed_tier = "C"
        if srs_composite < 35.0:
            proposal_reason = f"综合 SRS={srs_composite:.2f} < 35（首月触发低分观察，连续 2 月将建议归档）"
        else:
            proposal_reason = f"综合 SRS={srs_composite:.2f} 处于 [35, 50) 区间，建议 C 级"
        proposal_action = (
            "PROPOSE_UPGRADE"
            if _tier_rank(proposed_tier) > _tier_rank(current_tier)
            else ("PROPOSE_DOWNGRADE" if _tier_rank(proposed_tier) < _tier_rank(current_tier) else "KEEP")
        )

    if governance_gate == "OBSERVATION_ONLY_SMALL_SAMPLE" and proposal_action.startswith("PROPOSE_"):
        proposal_reason = f"[仅观察/全局已结算N={global_n_settled}<20暂不调参] {proposal_reason}"

    dimensions = {
        "M1_gate": {
            "obs": round(m1_obs, 4) if m1_obs is not None else None,
            "shrunk": round(m1_shrunk, 4),
            "n_eff": round(w1_sum, 3),
            "n0": DIM_PARAMS["M1_gate"][1],
            "mu0": DIM_PARAMS["M1_gate"][2],
            "base_weight": DIM_PARAMS["M1_gate"][0],
            "eff_weight": round(eff_weights["M1_gate"], 4),
        },
        "M2_fact": {
            "obs": round(m2_obs, 4) if m2_obs is not None else None,
            "shrunk": round(m2_shrunk, 4),
            "n_eff": round(w2_sum, 3),
            "n0": DIM_PARAMS["M2_fact"][1],
            "mu0": DIM_PARAMS["M2_fact"][2],
            "base_weight": DIM_PARAMS["M2_fact"][0],
            "eff_weight": round(eff_weights["M2_fact"], 4),
        },
        "M3_nov": {
            "obs": round(m3_obs, 4) if m3_obs is not None else None,
            "shrunk": round(m3_shrunk, 4),
            "n_eff": round(w3_sum, 3),
            "n0": DIM_PARAMS["M3_nov"][1],
            "mu0": DIM_PARAMS["M3_nov"][2],
            "base_weight": DIM_PARAMS["M3_nov"][0],
            "eff_weight": round(eff_weights["M3_nov"], 4),
        },
        "M4_calib": {
            "obs": round(m4_obs, 4) if m4_obs is not None else None,
            "mean_brier": round(mean_brier, 4) if mean_brier is not None else None,
            "shrunk": round(m4_shrunk, 4),
            "n_eff": round(w4_sum, 3),
            "n0": DIM_PARAMS["M4_calib"][1],
            "mu0": DIM_PARAMS["M4_calib"][2],
            "base_weight": DIM_PARAMS["M4_calib"][0],
            "eff_weight": round(eff_weights["M4_calib"], 4),
        },
        "M5_alpha": {
            "obs": round(m5_obs, 4) if m5_obs is not None else None,
            "mean_excess_pct": round(mean_excess_pct, 4) if mean_excess_pct is not None else None,
            "shrunk": round(m5_shrunk, 4),
            "n_eff": round(w5_sum, 3),
            "n0": DIM_PARAMS["M5_alpha"][1],
            "mu0": DIM_PARAMS["M5_alpha"][2],
            "base_weight": DIM_PARAMS["M5_alpha"][0],
            "eff_weight": round(eff_weights["M5_alpha"], 4),
        },
    }

    return {
        "snapshot_id": f"srs_{period_month}_{source_key}",
        "period_month": period_month,
        "as_of_date": as_of_str,
        "source_key": source_key,
        "source_name": source_name,
        "channel_type": channel_type,
        "source_style": source_style,
        "is_official_filing": is_official_filing,
        "weighting_mode": weighting_mode,
        "weighting_reasons": process_only_reasons,
        "srs_process": srs_process,
        "srs_outcome": srs_outcome,
        "srs_composite": srs_composite,
        "outcome_certified": outcome_certified,
        "current_tier": current_tier,
        "proposed_tier": proposed_tier,
        "proposal_action": proposal_action,
        "proposal_reason": proposal_reason,
        "governance_gate": governance_gate,
        "n_articles": n_articles,
        "n_articles_30d": n_articles_30d,
        "n_eff_articles": round(n_eff_articles, 3),
        "n_briefs": n_briefs,
        "n_settled": n_settled,
        "n_settled_180d": n_settled_180d,
        "promo_dup_rate_30d": round(promo_dup_rate_30d, 4),
        "pen_promo": round(pen_promo, 4),
        "consecutive_low_months": consecutive_low_months,
        "effective_weights": {k: round(v, 4) for k, v in eff_weights.items()},
        "dimensions": dimensions,
        "collector_health": collector_health,
    }


def sample_canary_mis_kills(
    store: ResearchLoopStore,
    *,
    period_month: str,
    as_of_date: Optional[Union[str, date, datetime]] = None,
    sample_rate: float = 0.05,
    max_samples: int = 10,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """每月确定性盲抽近 30 天 REJECT/PASS_DIGEST 文章的 5%（上限 10 篇，至少 1 篇）做 Canary 误杀抽检。"""
    as_of_d = _normalize_as_of_date(as_of_date)
    pm = (period_month or as_of_d.isoformat()[:7]).strip()

    existing_audits = store.list_canary_audits(period_month=pm, limit=500)
    existing_by_aid = {str(r.get("article_id") or ""): r for r in existing_audits if r.get("article_id")}

    all_articles = store.list_articles(limit=5000)
    candidates: List[Dict[str, Any]] = []
    for art in all_articles:
        verdict = str(art.get("gate_verdict") or "").upper().strip()
        if verdict not in ("REJECT", "PASS_DIGEST"):
            continue
        item_d = _pick_first_date(art.get("published_at"), art.get("fetched_at"), art.get("created_at"))
        if item_d is not None:
            delta_days = (as_of_d - item_d).days
            if delta_days < 0 or delta_days > 30:
                continue
        candidates.append(art)

    if not candidates:
        return existing_audits

    candidates.sort(key=lambda a: (str(a.get("article_id") or ""), str(a.get("source_key") or "")))
    rate = _clip(float(sample_rate), 0.0, 1.0)
    cap = max(1, int(max_samples))
    target_k = min(cap, max(1, int(math.ceil(len(candidates) * rate))))
    target_k = min(target_k, len(candidates))

    seed_hex = hashlib.sha256(f"canary_mis_kill:{pm}".encode("utf-8")).hexdigest()[:16]
    rng = random.Random(int(seed_hex, 16))
    sampled_articles = rng.sample(candidates, target_k)

    results: List[Dict[str, Any]] = []
    for art in sampled_articles:
        aid = str(art.get("article_id") or "")
        if aid in existing_by_aid:
            item = dict(existing_by_aid[aid])
            item["already_recorded"] = True
            results.append(item)
            continue

        digest = hashlib.sha256(f"{pm}|{aid}".encode("utf-8")).hexdigest()[:10]
        audit = {
            "audit_id": f"canary_{pm}_{digest}",
            "period_month": pm,
            "article_id": aid,
            "source_key": str(art.get("source_key") or ""),
            "title": str(art.get("title") or ""),
            "gate_verdict": str(art.get("gate_verdict") or ""),
            "gate_score": _to_opt_float(art.get("gate_score")),
            "status": "PENDING_AUDIT",
            "payload": {
                "gate_reason": str(art.get("gate_reason") or ""),
                "published_at": str(art.get("published_at") or ""),
                "fetched_at": str(art.get("fetched_at") or ""),
                "canonical_url": str(art.get("canonical_url") or ""),
                "sample_rate": rate,
                "candidate_pool_size": len(candidates),
                "as_of_date": as_of_d.isoformat(),
            },
            "created_at": utc_now_iso(),
        }
        if not dry_run:
            store.record_canary_audit(audit)
        audit["already_recorded"] = False
        results.append(audit)

    return results


def compute_all_source_srs(
    store: ResearchLoopStore,
    *,
    sources: Optional[Sequence[Mapping[str, Any]]] = None,
    post_mortems: Optional[Sequence[Mapping[str, Any]]] = None,
    as_of_date: Optional[Union[str, date, datetime]] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """汇总计算全量信源的动态置信加权 SRS、月度快照与 Canary 5% 误杀抽检。

    严禁修改 `config/content_sources.json` 或 `config/signal_weights.json`。
    """
    as_of_d = _normalize_as_of_date(as_of_date)
    as_of_str = as_of_d.isoformat()
    period_month = as_of_str[:7]

    all_articles = store.list_articles(limit=5000)
    all_theses = store.list_theses(limit=5000)
    all_briefs = store.list_research_briefs(limit=5000)
    all_proposals = store.list_action_proposals(limit=5000)
    all_post_mortems = (
        list(post_mortems)
        if post_mortems is not None
        else store.list_post_mortems(limit=5000)
    )

    # 构建 article_id -> source_key 索引及研究转化集合
    article_source_map: Dict[str, str] = {}
    articles_by_source: Dict[str, List[Dict[str, Any]]] = {}
    for art in all_articles:
        sk = str(art.get("source_key") or "").strip()
        aid = str(art.get("article_id") or "").strip()
        if aid and sk:
            article_source_map[aid] = sk
        if sk:
            articles_by_source.setdefault(sk, []).append(art)

    converted_article_ids: Set[str] = set()
    for t in all_theses:
        aid = str(t.get("article_id") or "").strip()
        if aid:
            converted_article_ids.add(aid)
    for b in all_briefs:
        aid = str(b.get("article_id") or "").strip()
        verdict = str(b.get("verdict") or "").upper().strip()
        if aid and verdict != "VETO":
            converted_article_ids.add(aid)
    for p in all_proposals:
        aid = str(p.get("article_id") or "").strip()
        if aid:
            converted_article_ids.add(aid)

    briefs_by_source: Dict[str, List[Dict[str, Any]]] = {}
    for br in all_briefs:
        aid = str(br.get("article_id") or "").strip()
        sk = str(br.get("source_key") or article_source_map.get(aid) or "").strip()
        if sk:
            briefs_by_source.setdefault(sk, []).append(br)

    pm_by_source: Dict[str, List[Mapping[str, Any]]] = {}
    global_n_settled = 0
    for pm in all_post_mortems:
        item_d = _pick_first_date(pm.get("settled_at"), pm.get("created_at"))
        if item_d is not None and item_d > as_of_d:
            continue
        brier = _to_opt_float(pm.get("brier_score"))
        excess = _to_opt_float(pm.get("excess_pct"))
        if excess is None:
            excess = _to_opt_float(pm.get("paper_alpha"))
        outcome = str(pm.get("outcome") or "").upper().strip()
        if brier is None and excess is None and outcome not in ("HIT", "MISS"):
            continue
        global_n_settled += 1
        sk = str(pm.get("source_key") or article_source_map.get(str(pm.get("article_id") or "")) or "").strip()
        if sk:
            pm_by_source.setdefault(sk, []).append(pm)

    # 确定待评估信源清单
    source_cfgs: Dict[str, Dict[str, Any]] = {}
    if sources is not None:
        for s in sources:
            sk = str(s.get("source_key") or "").strip()
            if sk:
                source_cfgs[sk] = dict(s)
    else:
        for s in load_content_sources(enabled_only=False):
            sk = str(s.get("source_key") or "").strip()
            if not sk:
                continue
            has_data = bool(articles_by_source.get(sk) or pm_by_source.get(sk))
            if s.get("enabled") or has_data:
                source_cfgs[sk] = dict(s)
        # 自动纳入临时库或外部注入的额外信源
        for sk in sorted(set(articles_by_source.keys()) | set(pm_by_source.keys())):
            if sk not in source_cfgs:
                source_cfgs[sk] = {"source_key": sk, "name": sk}

    governance_gate = (
        "OBSERVATION_ONLY_SMALL_SAMPLE"
        if global_n_settled < MIN_GLOBAL_SETTLED_FOR_TUNING
        else "PROPOSAL_READY"
    )
    small_sample_notice = (
        f"全局已结算样本 N={global_n_settled} < {MIN_GLOBAL_SETTLED_FOR_TUNING}（OBSERVATION_ONLY_SMALL_SAMPLE）："
        "严守统计红线，本月仅做过程观察与提案预演，暂不做任何参数/权重修改。"
        if governance_gate == "OBSERVATION_ONLY_SMALL_SAMPLE"
        else f"全局已结算样本 N={global_n_settled} >= {MIN_GLOBAL_SETTLED_FOR_TUNING}，可结合人工评审审批信源分级提案（仍禁止自动修改配置文件）。"
    )

    source_results: List[Dict[str, Any]] = []
    for sk, cfg in source_cfgs.items():
        runs = store.list_source_runs(source_key=sk, limit=20)
        prior_snaps = store.list_srs_snapshots(source_key=sk, limit=12)
        res = compute_source_srs(
            source_key=sk,
            source_cfg=cfg,
            articles=articles_by_source.get(sk, ()),
            briefs=briefs_by_source.get(sk, ()),
            converted_article_ids=converted_article_ids,
            post_mortems=pm_by_source.get(sk, ()),
            source_runs=runs,
            prior_snapshots=prior_snaps,
            as_of_date=as_of_d,
            global_n_settled=global_n_settled,
        )
        if not dry_run:
            store.upsert_srs_snapshot(
                {
                    "snapshot_id": res["snapshot_id"],
                    "period_month": res["period_month"],
                    "source_key": res["source_key"],
                    "srs_process": res["srs_process"],
                    "srs_outcome": res["srs_outcome"],
                    "srs_composite": res["srs_composite"],
                    "outcome_certified": res["outcome_certified"],
                    "current_tier": res["current_tier"],
                    "proposed_tier": res["proposed_tier"],
                    "proposal_action": res["proposal_action"],
                    "n_articles": res["n_articles"],
                    "n_settled": res["n_settled"],
                    "payload": res,
                }
            )
        source_results.append(res)

    source_results.sort(
        key=lambda x: (
            -float(x["srs_composite"]),
            -int(x["n_articles"]),
            str(x["source_key"]),
        )
    )

    proposals = [
        r
        for r in source_results
        if r["proposal_action"] in ("PROPOSE_UPGRADE", "PROPOSE_DOWNGRADE", "PROPOSE_ARCHIVE")
    ]
    collector_health_alerts = [
        {
            "source_key": r["source_key"],
            "source_name": r["source_name"],
            **r["collector_health"],
        }
        for r in source_results
        if r["collector_health"].get("alert")
    ]

    canary_audits = sample_canary_mis_kills(
        store,
        period_month=period_month,
        as_of_date=as_of_d,
        dry_run=dry_run,
    )

    summary = {
        "total_sources": len(source_results),
        "outcome_certified_count": sum(1 for r in source_results if r["outcome_certified"]),
        "upgrade_proposals": sum(1 for r in proposals if r["proposal_action"] == "PROPOSE_UPGRADE"),
        "downgrade_proposals": sum(1 for r in proposals if r["proposal_action"] == "PROPOSE_DOWNGRADE"),
        "archive_proposals": sum(1 for r in proposals if r["proposal_action"] == "PROPOSE_ARCHIVE"),
        "collector_health_alerts": len(collector_health_alerts),
        "canary_sample_count": len(canary_audits),
    }

    return {
        "as_of_date": as_of_str,
        "period_month": period_month,
        "half_life_days": HALF_LIFE_DAYS,
        "dry_run": bool(dry_run),
        "global_n_settled": global_n_settled,
        "min_global_settled_for_tuning": MIN_GLOBAL_SETTLED_FOR_TUNING,
        "governance_gate": governance_gate,
        "small_sample_notice": small_sample_notice,
        "config_mutated": False,
        "summary": summary,
        "sources": source_results,
        "proposals": proposals,
        "collector_health_alerts": collector_health_alerts,
        "canary_audits": canary_audits,
    }


def render_srs_monthly_report(
    result: Mapping[str, Any],
    *,
    output_dir: Optional[Union[str, Path]] = None,
    write_file: bool = True,
) -> str:
    """渲染月度信源进化 SRS 治理报告 Markdown，并落盘至 `outputs/srs_monthly_report_<YYYY-MM>.md`。"""
    period_month = str(result.get("period_month") or date.today().isoformat()[:7])
    as_of_date = str(result.get("as_of_date") or date.today().isoformat())
    global_n_settled = int(result.get("global_n_settled") or 0)
    governance_gate = str(result.get("governance_gate") or "OBSERVATION_ONLY_SMALL_SAMPLE")
    notice = str(result.get("small_sample_notice") or "")
    sources = list(result.get("sources") or [])
    proposals = list(result.get("proposals") or [])
    health_alerts = list(result.get("collector_health_alerts") or [])
    canary_audits = list(result.get("canary_audits") or [])
    summary = dict(result.get("summary") or {})

    lines: List[str] = [
        f"# 信源信誉进化月报（SRS）| {period_month}",
        "",
        f"- **统计截面 (`as_of_date`)**: `{as_of_date}` | **半衰期**: `{result.get('half_life_days', HALF_LIFE_DAYS):.0f}d`",
        f"- **治理闸门 (`governance_gate`)**: **`{governance_gate}`**（全局已结算样本 `N={global_n_settled}`）",
        f"- **配置保护红线**: 仅输出月度提案，**严禁自动改写** `config/content_sources.json` 与 `config/signal_weights.json`",
        f"- **概览**: 评估信源 `{summary.get('total_sources', len(sources))}` | 预测认证 `{summary.get('outcome_certified_count', 0)}` | "
        f"升级提案 `{summary.get('upgrade_proposals', 0)}` | 降级提案 `{summary.get('downgrade_proposals', 0)}` | "
        f"归档提案 `{summary.get('archive_proposals', 0)}` | Canary 抽检 `{len(canary_audits)}`",
        "",
    ]
    if notice:
        lines.extend([f"> ⚠️ {notice}", ""])

    lines.extend([
        "## 1. 信源综合 SRS 排行（动态置信加权）",
        "",
        "| 信源 (`source_key`) | 类型/模式 | 当前→建议 | 提案动作 | 过程 SRS | 结果 SRS | 综合 SRS | 文章数 | 已结算 | 30d 惩罚 |",
        "| :--- | :--- | :---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for r in sources:
        out_str = f"{r['srs_outcome']:.2f} ✅" if r.get("outcome_certified") and r.get("srs_outcome") is not None else "未认证"
        mode_tag = f"{r.get('channel_type') or '-'} / `{r.get('weighting_mode')}`"
        lines.append(
            f"| `{r['source_key']}` | {mode_tag} | `{r['current_tier']} -> {r['proposed_tier']}` | "
            f"`{r['proposal_action']}` | {float(r['srs_process']):.2f} | {out_str} | **{float(r['srs_composite']):.2f}** | "
            f"{int(r['n_articles'])} | {int(r['n_settled'])} | {float(r['pen_promo']):.2f} |"
        )
    if not sources:
        lines.append("| _暂无信源数据_ | - | - | - | - | - | - | 0 | 0 | 1.00 |")

    lines.extend([
        "",
        "## 2. 五维指标与动态生效权重明细",
        "",
        "| 信源 | M1 Gate (w) | M2 Fact (w) | M3 Nov (w) | M4 Calib (w) | M5 Alpha (w) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for r in sources:
        dims = r.get("dimensions") or {}
        cells: List[str] = []
        for key in ("M1_gate", "M2_fact", "M3_nov", "M4_calib", "M5_alpha"):
            d = dims.get(key) or {}
            sh = d.get("shrunk")
            ew = d.get("eff_weight")
            sh_s = f"{float(sh):.3f}" if sh is not None else "-"
            ew_s = f"{float(ew)*100:.0f}%" if ew is not None else "0%"
            cells.append(f"{sh_s} ({ew_s})")
        lines.append(f"| `{r['source_key']}` | " + " | ".join(cells) + " |")

    lines.extend(["", "## 3. 分级升降级与归档提案（须人工审批）", ""])
    if proposals:
        for p in proposals:
            lines.append(
                f"- **{p['source_key']}** (`{p['current_tier']} -> {p['proposed_tier']}` / `{p['proposal_action']}`): "
                f"{p.get('proposal_reason') or '-'}"
            )
    else:
        lines.append("_本月无信源分级调整提案。_")

    lines.extend(["", "## 4. 采集健康告警（与内容 SRS 物理隔离，绝不扣信誉分）", ""])
    if health_alerts:
        for h in health_alerts:
            err = f" | 最近错误：`{h['last_error']}`" if h.get("last_error") else ""
            lines.append(
                f"- `{h['source_key']}` [**{h['status']}**]: 连续失败 `{h['consecutive_failures']}` 次 "
                f"（近 {h['total_runs']} 次失败 {h['failed_runs']} 次）{err}"
            )
    else:
        lines.append("_各信源采集通道健康，无异常告警。_")

    lines.extend([
        "",
        "## 5. 每月 5% Canary 误杀抽检清单（近 30 天 REJECT / PASS_DIGEST）",
        "",
    ])
    if canary_audits:
        lines.append("| audit_id | 信源 | 原门禁判定 | 评分 | 标题 | 审计状态 |")
        lines.append("| :--- | :--- | :---: | ---: | :--- | :---: |")
        for c in canary_audits:
            sc = f"{float(c['gate_score']):.2f}" if c.get("gate_score") is not None else "-"
            title = str(c.get("title") or "").replace("|", "\\|")[:64]
            lines.append(
                f"| `{c['audit_id']}` | `{c['source_key']}` | `{c['gate_verdict']}` | {sc} | {title} | `{c['status']}` |"
            )
    else:
        lines.append("_近 30 天无 REJECT / PASS_DIGEST 样本进入 Canary 抽检池。_")

    lines.append("")
    report_md = "\n".join(lines)

    if write_file:
        base_dir = Path(output_dir) if output_dir is not None else OUTPUTS_DIR
        base_dir.mkdir(parents=True, exist_ok=True)
        out_path = base_dir / f"srs_monthly_report_{period_month}.md"
        out_path.write_text(report_md, encoding="utf-8")

    return report_md


def build_srs_monthly_card(result: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """构造月度信源进化 SRS 飞书交互卡片（复用 `decision_ops.alert_card` 风格）。"""
    sources = list(result.get("sources") or [])
    proposals = list(result.get("proposals") or [])
    health_alerts = list(result.get("collector_health_alerts") or [])
    canary_audits = list(result.get("canary_audits") or [])
    if not sources and not proposals and not health_alerts and not canary_audits:
        return None

    period_month = str(result.get("period_month") or date.today().isoformat()[:7])
    global_n_settled = int(result.get("global_n_settled") or 0)
    governance_gate = str(result.get("governance_gate") or "OBSERVATION_ONLY_SMALL_SAMPLE")
    summary = dict(result.get("summary") or {})

    has_archive_or_alert = bool(health_alerts) or any(
        p.get("proposal_action") == "PROPOSE_ARCHIVE" for p in proposals
    )
    if has_archive_or_alert:
        template = "orange"
    elif governance_gate == "OBSERVATION_ONLY_SMALL_SAMPLE":
        template = "blue"
    else:
        template = "green"

    lines: List[str] = [
        f"统计月份：**{period_month}** | 全局已结算样本：**N={global_n_settled}** | 治理闸门：`{governance_gate}`",
        f"- 信源总数：**{summary.get('total_sources', len(sources))}** | 预测认证：**{summary.get('outcome_certified_count', 0)}** | "
        f"升降级/归档提案：**{len(proposals)}** | Canary 误杀抽检：**{len(canary_audits)}**",
    ]
    if governance_gate == "OBSERVATION_ONLY_SMALL_SAMPLE":
        lines.append(
            f"- ⚠️ 全局已结算样本 `< {MIN_GLOBAL_SETTLED_FOR_TUNING}`：**仅观察不调参**，严禁自动修改配置权重。"
        )
    lines.append("")

    if sources:
        lines.append("**1. 信源 SRS 综合排行（Top 6）**")
        for r in sources[:6]:
            cert = f"结果={r['srs_outcome']:.1f}✅" if r.get("outcome_certified") and r.get("srs_outcome") is not None else "过程主权"
            lines.append(
                f"- `{r['source_key']}` (`{r['current_tier']}->{r['proposed_tier']}`): "
                f"综合 **{float(r['srs_composite']):.1f}**（过程={float(r['srs_process']):.1f} / {cert} / n={int(r['n_articles'])}）"
            )
        lines.append("")

    if proposals:
        lines.append("**2. 月度分级调整提案（仅提案，待人工审批）**")
        for p in proposals[:6]:
            lines.append(
                f"- `{p['source_key']}` `{p['proposal_action']}` (`{p['current_tier']} -> {p['proposed_tier']}`): "
                f"{str(p.get('proposal_reason') or '')[:90]}"
            )
        lines.append("")

    if health_alerts:
        lines.append("**3. 采集健康告警（不扣内容信誉分）**")
        for h in health_alerts[:5]:
            lines.append(
                f"- `{h['source_key']}` [{h['status']}] 连续失败 {h['consecutive_failures']} 次"
            )
        lines.append("")

    if canary_audits:
        lines.append(f"**4. 本月 5% Canary 误杀抽检（{len(canary_audits)} 篇）**")
        for c in canary_audits[:5]:
            lines.append(
                f"- `{c['source_key']}` [`{c['gate_verdict']}`] {str(c.get('title') or '')[:42]}"
            )

    return _build_card(
        title=f"📡 信源信誉进化月报 (SRS) | {period_month}",
        template=template,
        markdown_body="\n".join(lines).strip(),
    )
