"""Stage 2：纯确定性定量事实核验引擎 + R-001~R-009 护栏审计 + SpecV1 编译与探活。

核心原则（Fail-Closed & 零外部 LLM Key 依赖）：
1. 所有市场/宏观/估值/红利/黄金数据全部经 `data_access.market.settlement_series.SettlementSeriesProvider`
   读取，每条证据明确携带 `(series_id, value, as_of_date, source, currency)`；
2. 缺失或过期一律严格标记 `DATA_UNAVAILABLE`，严禁填 0 或估算；
3. 命中美股/QDII 标的时核查 `data_access.market.qdii_screen`（优先读本地缓存，可选联网且非阻塞）校验 R-002 溢价红线；
4. 逐条核对 `config/position_config.json` R-001~R-009 实证铁律，给出 `PASS` / `WARN` / `VETO`；
5. 对具备明确可度量标的与方向的论点，确定性编译候选 `SpecV1`（`eval_spec_json` / `kill_spec_json`），
   并用 `decision_ops.spec_schema.validate_spec_json()` 强校验 + `SettlementSeriesProvider` 干跑探活；
6. 原生支持 Agent 脱敏红队（`AGENT_NATIVE_REDTEAM`）：当调用方传入 `redteam_review`（或 `article.raw_meta["redteam_review"]`）
   时在简报 `## 5.` 完整渲染结构化脱敏红队审校；未传时 100% 向后兼容回退为 `LLM_DISABLED_BY_CONFIG`；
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
from research_loop.gating import EntityDictionary, load_entity_dictionary
from research_loop.stage1_triage import DEFAULT_POSITION_CONFIG_PATH, ThesisCard

DEFAULT_BRIEFS_OUTPUT_DIR: Path = OUTPUTS_DIR / "research_briefs"
DEFAULT_QDII_SHADOW_PATH: Path = DATA_DIR / "qdii_iopv_shadow.csv"
DEFAULT_QDII_MAX_STALENESS_DAYS: int = 10
DEFAULT_QDII_LIVE_REFRESH_DAYS: int = 3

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
    "etf:511090": ("macro:CN10Y",),
    "etf:511360": ("macro:CN10Y",),
    "etf:518880": ("gold:etf", "macro:US10Y"),
    "macro:US10Y": ("macro:CN10Y",),
    "macro:CN10Y": ("macro:US10Y",),
}

_QDII_CODES = frozenset({"513500", "513100", "159941", "513650", "159509", "513300"})
_BOND_ETFS = frozenset({"etf:511360", "etf:511010", "etf:511020", "etf:511090"})
_TECH_GROWTH_SERIES = frozenset({"etf:513180", "etf:513100", "etf:562500", "etf:588000"})
_REVISED_INDEX_SERIES = frozenset({"etf:512890", "dy:csindex:H30269", "etf:513180"})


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

    if not any((steelman_bear_case, base_rate_check, blind_spots, spot_check_targets, summary)):
        return None

    model_source = str(raw.get("model_source") or DEFAULT_REDTEAM_MODEL_SOURCE).strip() or DEFAULT_REDTEAM_MODEL_SOURCE
    blind_author = True if raw.get("blind_author") is None else bool(raw.get("blind_author"))
    return {
        "steelman_bear_case": steelman_bear_case,
        "base_rate_check": base_rate_check,
        "blind_spots": blind_spots,
        "spot_check_targets": spot_check_targets,
        "confidence_grade": confidence_grade,
        "summary": summary,
        "model_source": model_source,
        "blind_author": blind_author,
    }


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
                            reason=f"{win.start_date}~{win.end_date}",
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
                                reason=f"{win.start_date}~{win.end_date}",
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
) -> Tuple[Dict[str, Any], List[EvidenceItem]]:
    """当论点涉及美股/QDII 标的时核查 R-002 溢价红线（严格 as-of 防前视，失败标 DATA_UNAVAILABLE）。"""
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
        checks.append(GuardrailCheck("R-002", _name("R-002", "份额费率与QDII溢价铁律"), "WARN", "QDII 溢价处于 2%~5% 警戒区间或存在长持 C 类提示"))
    elif qdii_check.get("triggered") and qdii_status == "DATA_UNAVAILABLE":
        checks.append(GuardrailCheck("R-002", _name("R-002", "份额费率与QDII溢价铁律"), "WARN", "命中美股/QDII 标的但实时溢价 DATA_UNAVAILABLE，建仓前须人工核验 IOPV 溢价"))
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


def render_research_brief_markdown(brief: ResearchBrief, thesis: ThesisCard) -> str:
    """将 `ResearchBrief` 渲染为人类可读 Markdown 报告。"""
    lines = [
        f"# 投研核验简报：{brief.title}",
        "",
        f"- **brief_id**: `{brief.brief_id}`",
        f"- **article_id**: `{brief.article_id}` | **thesis_id**: `{brief.thesis_id}`",
        f"- **信源**: `{brief.source_key}` (Tier {thesis.source_tier}) | **主题**: `{thesis.topic}`",
        f"- **方向/周期**: `{brief.direction}` / `{brief.horizon}` | **主标的**: `{brief.primary_asset or '未映射'}`",
        f"- **核验截面 (as_of)**: `{brief.as_of}` | **综合判定**: **`{brief.verdict}`**",
        f"- **红队 LLM 状态**: `{brief.llm_redteam_status}`（{brief.llm_redteam_notes}）",
        "",
        "## 1. Stage 1 论点摘要与原文硬数字",
        "",
        f"> {thesis.core_summary}",
        "",
    ]

    if thesis.numeric_claims:
        lines.append("| 指标类型 | 原文抽取数值 | 原文片段 |")
        lines.append("| :--- | :--- | :--- |")
        for c in thesis.numeric_claims[:8]:
            snippet = str(c.get("snippet") or "").replace("|", "\\|")
            lines.append(f"| `{c.get('metric')}` | `{c.get('raw')}` | {snippet} |")
    else:
        lines.append("_正文未抽取到结构化硬数字主张。_")

    lines.extend(["", "## 2. 定量事实核验（SettlementSeriesProvider）", ""])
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

    lines.extend(["", "## 3. R-002 QDII 溢价核查", ""])
    if brief.qdii_check.get("triggered"):
        lines.append(f"- 综合状态: `{brief.qdii_check.get('status')}`")
        for item in brief.qdii_check.get("items") or []:
            prem = item.get("static_premium_pct")
            prem_s = f"{prem:+.2f}%" if prem is not None else "DATA_UNAVAILABLE"
            ptype = item.get("premium_type") or "static"
            label = "IOPV溢价" if ptype == "iopv" else "静态溢价"
            src_s = f" / 来源 `{item.get('source')}`" if item.get("source") else ""
            lines.append(
                f"- `{item.get('code')}`: {label} `{prem_s}` (基准日 `{item.get('as_of_date') or '-'}` / `{item.get('verdict')}`{src_s})"
            )
    else:
        lines.append("_未命中美股/QDII 标的，未触发 R-002 溢价检查。_")

    lines.extend(["", "## 4. R-001 ~ R-009 实证护栏审计", ""])
    lines.append("| 规则 | 名称 | 结论 | 说明 |")
    lines.append("| :--- | :--- | :--- | :--- |")
    for g in brief.guardrails:
        lines.append(f"| `{g.rule_id}` | {g.name} | **`{g.verdict}`** | {g.detail.replace('|', '/')} |")

    lines.extend(["", "## 5. 脱敏红队反方审查", ""])
    rt = normalize_redteam_review(brief.redteam_review)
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
            lines.append(f"- **红队综合结论**: {rt['summary']}")
        lines.extend(["", "### 最强反方论证（Steelman Bear Case）", ""])
        lines.append(rt["steelman_bear_case"] or "_未提供反方论证。_")
        lines.extend(["", "### 历史基准率检验（Base Rate Check）", ""])
        lines.append(rt["base_rate_check"] or "_未提供历史基准率检验。_")
        lines.extend(["", "### 核心盲区与口径陷阱", ""])
        if rt["blind_spots"]:
            for i, spot in enumerate(rt["blind_spots"], 1):
                lines.append(f"{i}. {spot}")
        else:
            lines.append("_未列示额外盲区。_")
        lines.extend(["", "### 一手源抽检靶点（1~2 项）", ""])
        if rt["spot_check_targets"]:
            for i, target in enumerate(rt["spot_check_targets"], 1):
                lines.append(f"{i}. {target}")
        else:
            lines.append("_未列示一手源抽检靶点。_")
    else:
        lines.append(
            f"- **红队模式**: `{brief.llm_redteam_status}`（{brief.llm_redteam_notes}）"
        )

    lines.extend(["", "## 6. 候选 SpecV1 编译与干跑探活", ""])
    sp = brief.spec_probe
    lines.append(
        f"- 适用性: `{sp.applicable}` | eval 校验: `{sp.eval_validation_status}` (探活 `{sp.eval_probe_status}`) | "
        f"kill 校验: `{sp.kill_validation_status}` (探活 `{sp.kill_probe_status}`)"
    )
    if sp.probe_note:
        lines.append(f"- 探活备注: {sp.probe_note}")
    if sp.eval_spec:
        lines.extend(["", "```json", json.dumps({"eval_spec": sp.eval_spec, "kill_spec": sp.kill_spec}, ensure_ascii=False, indent=2), "```"])

    lines.append("")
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
) -> ResearchBrief:
    """对单张 `ThesisCard` 执行 Stage 2 纯确定性定量核验、护栏检查、原生脱敏红队注入与 SpecV1 探活。"""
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
    )

    effective_redteam = redteam_review
    if effective_redteam is None and article is not None and isinstance(article.raw_meta, Mapping):
        cand_rt = article.raw_meta.get("redteam_review")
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
) -> ResearchBrief:
    """从 SQLite 读取已有 Stage 2 简报，注入原生脱敏红队审校，更新 DB 并重新渲染 Markdown（零网络、零写飞书）。"""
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
        created_at=str(stored_brief.get("created_at") or utc_now_iso()),
    )
    apply_redteam_review_to_brief(brief, norm)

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
