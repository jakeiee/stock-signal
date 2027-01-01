"""确定性求值引擎、Brier 评分、纸面 Alpha、月度双轨 KPI、Canary 抽样与季度 FNR 扫描。

所有市场/纸面数据经由 SeriesProviderProtocol（默认 data_access.market.settlement_series）读取，
本模块零第三方行情客户端 import。
"""

from __future__ import annotations

import calendar
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from data_access.market import qdii_screen
from data_access.market.settlement_series import (
    PointObservation,
    SeriesProviderProtocol,
    SettlementSeriesProvider,
)
from data_access.paths import CACHE_DIR, DATA_DIR, OUTPUTS_DIR
from decision_ops.spec_schema import RuleSpec, SpecV1, compare_value

PERCENT_MULTIPLIER = 100.0
DEFAULT_QDII_STALENESS_DAYS = 10
DEFAULT_MA_WINDOW_MONTHS = 10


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
    metadata: Dict[str, Any] = field(default_factory=dict)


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
    if rule.metric == "qdii_premium":
        low = raw.lower()
        if low.startswith("qdii:"):
            code = raw.split(":", 1)[1].strip()
        elif low.startswith("etf:"):
            code = raw.split(":", 1)[1].strip()
        elif ":" in raw:
            return raw
        else:
            code = raw
        if code.isdigit():
            code = code.zfill(6)
        return f"qdii:{code}"
    if rule.metric == "ma_ratio":
        if ":" in raw:
            return raw
        if raw.isdigit() and len(raw) == 6:
            return f"etf:{raw}"
        return raw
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


def _parse_iso_date_safe(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _shift_month_end(base_dt: date, months_back: int) -> Tuple[int, int, str]:
    """返回相对 base_dt 向前平移 months_back 个自然月的 (year, month, month_end_iso)。"""
    total_months = base_dt.year * 12 + (base_dt.month - 1) - months_back
    year = total_months // 12
    month = total_months % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return year, month, date(year, month, last_day).isoformat()


def _extract_qdii_row_premium(
    row: Mapping[str, Any],
    premium_type: Optional[str],
    *,
    json_keys: bool = False,
) -> Tuple[Optional[float], str]:
    """按口径（auto / iopv / static）提取 QDII 溢价率（百分点）。"""
    mode = (premium_type or "auto").lower()
    if json_keys:
        iopv_candidates = ("iopv_premium_pct", "iopv_premium")
        static_candidates = ("static_premium_pct", "static_premium", "premium_pct")
    else:
        iopv_candidates = ("iopv_premium",)
        static_candidates = ("static_premium",)

    def _pick(keys: Sequence[str]) -> Optional[float]:
        for k in keys:
            val = row.get(k)
            if val is None or (isinstance(val, float) and not math.isfinite(val)):
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(num):
                return num
        return None

    if mode == "iopv":
        return _pick(iopv_candidates), "iopv"
    if mode == "static":
        return _pick(static_candidates), "static"

    val_iopv = _pick(iopv_candidates)
    if val_iopv is not None:
        return val_iopv, "iopv"
    val_static = _pick(static_candidates)
    if val_static is not None:
        return val_static, "static"
    return None, "auto"


def _read_qdii_from_shadow_csv(
    code: str,
    as_of: str,
    *,
    shadow_path: Path,
    staleness_limit: int,
    premium_type: Optional[str],
) -> Tuple[Optional[PointObservation], str]:
    """从本地 qdii_iopv_shadow.csv（经 data_access.market.qdii_screen._read_shadow）读取 as-of 溢价。"""
    if not shadow_path.is_file():
        return None, premium_type or "auto"
    as_of_dt = _parse_iso_date_safe(as_of)
    if as_of_dt is None:
        return None, premium_type or "auto"

    try:
        frame = qdii_screen._read_shadow(shadow_path)
    except Exception:  # noqa: BLE001 - fail-closed
        return None, premium_type or "auto"

    if frame is None or frame.empty:
        return None, premium_type or "auto"

    sub = frame[frame["code"].astype(str).str.zfill(6) == code]
    if sub.empty:
        return None, premium_type or "auto"

    candidates: List[Tuple[date, float, str]] = []
    for _, row in sub.iterrows():
        row_dt = _parse_iso_date_safe(row.get("run_date"))
        if row_dt is None or row_dt > as_of_dt:
            continue
        val, used_type = _extract_qdii_row_premium(row, premium_type, json_keys=False)
        if val is not None:
            candidates.append((row_dt, val, used_type))

    if not candidates:
        return None, premium_type or "auto"

    candidates.sort(key=lambda item: item[0])
    obs_date, obs_val, used_type = candidates[-1]
    gap_days = (as_of_dt - obs_date).days
    source = f"qdii_shadow:{shadow_path.name}"
    if gap_days > staleness_limit:
        return (
            PointObservation(
                available=False,
                status="DATA_STALE",
                value=obs_val,
                data_date=obs_date.isoformat(),
                currency="PCT",
                source=source,
                source_tier="auto",
                reason=(
                    f"数据过期: QDII溢价最新观测 {obs_date.isoformat()} "
                    f"距 as_of={as_of} 已 {gap_days} 天 (上限 {staleness_limit} 天)"
                ),
            ),
            used_type,
        )
    return (
        PointObservation(
            available=True,
            status="OK",
            value=obs_val,
            data_date=obs_date.isoformat(),
            currency="PCT",
            source=source,
            source_tier="auto",
        ),
        used_type,
    )


def _read_qdii_from_cache_json(
    code: str,
    as_of: str,
    *,
    cache_dirs: Sequence[Path],
    staleness_limit: int,
    premium_type: Optional[str],
) -> Tuple[Optional[PointObservation], str]:
    """从 cache_data / outputs 的 *qdii*.json 快照中按严格 as_of 门禁读取溢价率。"""
    as_of_dt = _parse_iso_date_safe(as_of)
    if as_of_dt is None:
        return None, premium_type or "auto"

    candidates: List[Tuple[date, float, str, str]] = []
    for base in cache_dirs:
        base_path = Path(base)
        if not base_path.is_dir():
            continue
        files = sorted(
            [p for p in base_path.rglob("*qdii*.json") if p.is_file()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for path in files[:5]:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, Mapping):
                continue
            rows = data.get("onshore") or data.get("etfs") or data.get("items") or []
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                row_code = str(row.get("code") or "").strip()
                if row_code.isdigit():
                    row_code = row_code.zfill(6)
                if row_code != code:
                    continue
                row_dt = _parse_iso_date_safe(
                    row.get("run_date")
                    or row.get("as_of")
                    or row.get("data_date")
                    or row.get("nav_date")
                    or data.get("as_of")
                    or data.get("run_date")
                )
                if row_dt is None or row_dt > as_of_dt:
                    continue
                val, used_type = _extract_qdii_row_premium(row, premium_type, json_keys=True)
                if val is not None:
                    candidates.append((row_dt, val, used_type, f"local_cache:{path.name}"))

    if not candidates:
        return None, premium_type or "auto"

    candidates.sort(key=lambda item: item[0])
    obs_date, obs_val, used_type, source = candidates[-1]
    gap_days = (as_of_dt - obs_date).days
    if gap_days > staleness_limit:
        return (
            PointObservation(
                available=False,
                status="DATA_STALE",
                value=obs_val,
                data_date=obs_date.isoformat(),
                currency="PCT",
                source=source,
                source_tier="auto",
                reason=(
                    f"数据过期: QDII缓存快照 {obs_date.isoformat()} "
                    f"距 as_of={as_of} 已 {gap_days} 天 (上限 {staleness_limit} 天)"
                ),
            ),
            used_type,
        )
    return (
        PointObservation(
            available=True,
            status="OK",
            value=obs_val,
            data_date=obs_date.isoformat(),
            currency="PCT",
            source=source,
            source_tier="auto",
        ),
        used_type,
    )


def _resolve_qdii_premium_as_of(
    *,
    code: str,
    series_id: str,
    as_of: str,
    provider: SeriesProviderProtocol,
    max_staleness_days: Optional[int],
    premium_type: Optional[str],
    qdii_shadow_path: Optional[Path],
    qdii_cache_dirs: Optional[Sequence[Path]],
    qdii_fetcher: Optional[Callable[[str, str], Any]],
    allow_live_qdii: bool,
) -> Tuple[PointObservation, str]:
    """按 fail-closed 顺序读取 QDII 溢价快照（零未来函数、默认全离线）。"""
    limit = max_staleness_days if max_staleness_days is not None else DEFAULT_QDII_STALENESS_DAYS
    as_of_dt = _parse_iso_date_safe(as_of)
    if as_of_dt is None:
        return (
            PointObservation(
                available=False,
                status="DATA_UNAVAILABLE",
                currency="PCT",
                source="qdii_screen",
                reason=f"DATA_UNAVAILABLE: 非法 as_of 日期 {as_of!r}",
            ),
            premium_type or "auto",
        )

    # 1. 显式注入的 qdii_fetcher（用于离线单测或外部快照供给）
    if qdii_fetcher is not None:
        try:
            fetched = qdii_fetcher(code, as_of)
        except Exception as exc:  # noqa: BLE001
            return (
                PointObservation(
                    available=False,
                    status="DATA_UNAVAILABLE",
                    currency="PCT",
                    source="qdii_fetcher",
                    reason=f"DATA_UNAVAILABLE: qdii_fetcher 异常: {exc}",
                ),
                premium_type or "auto",
            )
        if isinstance(fetched, PointObservation):
            if not fetched.available or fetched.value is None:
                return fetched, premium_type or "injected"
            obs_dt = _parse_iso_date_safe(fetched.data_date)
            if obs_dt is None:
                return (
                    PointObservation(
                        available=False,
                        status="DATA_UNAVAILABLE",
                        currency="PCT",
                        source=fetched.source or "qdii_fetcher",
                        reason="DATA_UNAVAILABLE: qdii_fetcher 缺少有效 data_date",
                    ),
                    premium_type or "injected",
                )
            if obs_dt > as_of_dt:
                return (
                    PointObservation(
                        available=False,
                        status="DATA_UNAVAILABLE",
                        currency="PCT",
                        source=fetched.source or "qdii_fetcher",
                        reason=f"DATA_UNAVAILABLE: 拒绝未来数据 ({obs_dt.isoformat()} > {as_of})",
                    ),
                    premium_type or "injected",
                )
            gap = (as_of_dt - obs_dt).days
            if gap > limit:
                return (
                    PointObservation(
                        available=False,
                        status="DATA_STALE",
                        value=fetched.value,
                        data_date=obs_dt.isoformat(),
                        currency=fetched.currency or "PCT",
                        source=fetched.source or "qdii_fetcher",
                        reason=f"数据过期: QDII观测 {obs_dt.isoformat()} 距 as_of={as_of} 已 {gap} 天 (上限 {limit} 天)",
                    ),
                    premium_type or "injected",
                )
            return fetched, premium_type or "injected"

        if isinstance(fetched, Mapping):
            val_raw = fetched.get("value")
            if val_raw is None:
                val_raw, used_t = _extract_qdii_row_premium(fetched, premium_type, json_keys=True)
            else:
                used_t = str(fetched.get("premium_type") or premium_type or "injected")
            obs_dt = _parse_iso_date_safe(fetched.get("data_date") or fetched.get("as_of_date") or fetched.get("run_date"))
            src = str(fetched.get("source") or "qdii_fetcher")
            if val_raw is None or obs_dt is None or not math.isfinite(float(val_raw)):
                return (
                    PointObservation(
                        available=False,
                        status="DATA_UNAVAILABLE",
                        currency="PCT",
                        source=src,
                        reason=f"DATA_UNAVAILABLE: qdii_fetcher 返回无效数据 ({code})",
                    ),
                    used_t,
                )
            if obs_dt > as_of_dt:
                return (
                    PointObservation(
                        available=False,
                        status="DATA_UNAVAILABLE",
                        currency="PCT",
                        source=src,
                        reason=f"DATA_UNAVAILABLE: 拒绝未来数据 ({obs_dt.isoformat()} > {as_of})",
                    ),
                    used_t,
                )
            gap = (as_of_dt - obs_dt).days
            if gap > limit:
                return (
                    PointObservation(
                        available=False,
                        status="DATA_STALE",
                        value=float(val_raw),
                        data_date=obs_dt.isoformat(),
                        currency="PCT",
                        source=src,
                        reason=f"数据过期: QDII观测 {obs_dt.isoformat()} 距 as_of={as_of} 已 {gap} 天 (上限 {limit} 天)",
                    ),
                    used_t,
                )
            return (
                PointObservation(
                    available=True,
                    status="OK",
                    value=float(val_raw),
                    data_date=obs_dt.isoformat(),
                    currency="PCT",
                    source=src,
                    source_tier="auto",
                ),
                used_t,
            )

        return (
            PointObservation(
                available=False,
                status="DATA_UNAVAILABLE",
                currency="PCT",
                source="qdii_fetcher",
                reason=f"DATA_UNAVAILABLE: qdii_fetcher 未返回 {series_id} 有效快照",
            ),
            premium_type or "auto",
        )

    # 2. 优先从 SeriesProviderProtocol（如注入的 FakeSeriesProvider 或支持 qdii: 的 provider）读取
    pt = provider.get_point_as_of(
        series_id,
        as_of=as_of,
        adjust="none",
        max_staleness_days=max_staleness_days,
    )
    if pt.available and pt.value is not None:
        return pt, premium_type or "provider"
    if pt.status == "DATA_STALE":
        return pt, premium_type or "provider"

    allow_local_fallback = (
        qdii_shadow_path is not None
        or qdii_cache_dirs is not None
        or allow_live_qdii
        or isinstance(provider, SettlementSeriesProvider)
        or "不支持的 series 命名空间" in (pt.reason or "")
    )
    if not allow_local_fallback:
        return pt, premium_type or "provider"

    # 3. 本地影子日志（data/qdii_iopv_shadow.csv，由 data_access.market.qdii_screen._read_shadow 读取）
    stale_obs: Optional[PointObservation] = None
    stale_type: str = premium_type or "auto"
    shadow_file = Path(qdii_shadow_path) if qdii_shadow_path is not None else (DATA_DIR / "qdii_iopv_shadow.csv")
    shadow_obs, shadow_type = _read_qdii_from_shadow_csv(
        code,
        as_of,
        shadow_path=shadow_file,
        staleness_limit=limit,
        premium_type=premium_type,
    )
    if shadow_obs is not None:
        if shadow_obs.available:
            return shadow_obs, shadow_type
        stale_obs, stale_type = shadow_obs, shadow_type

    # 4. 本地 cache_data / outputs 中的 *qdii*.json 快照
    cache_dirs = qdii_cache_dirs if qdii_cache_dirs is not None else (CACHE_DIR, OUTPUTS_DIR)
    cache_obs, cache_type = _read_qdii_from_cache_json(
        code,
        as_of,
        cache_dirs=cache_dirs,
        staleness_limit=limit,
        premium_type=premium_type,
    )
    if cache_obs is not None:
        if cache_obs.available:
            return cache_obs, cache_type
        if stale_obs is None or (cache_obs.data_date or "") > (stale_obs.data_date or ""):
            stale_obs, stale_type = cache_obs, cache_type

    # 5. 可选实时拉取（仅在显式开启 allow_live_qdii=True 且 as_of==今日时允许，杜绝历史回测未来函数与单测联网）
    if allow_live_qdii and as_of[:10] == date.today().isoformat():
        try:
            q_res = qdii_screen.fetch_onshore_quotes([code])
            n_res = qdii_screen.fetch_nav([code], page_size=5)
            if q_res.available and n_res.available:
                quote = (q_res.get("quotes") or {}).get(code)
                nav_item = (n_res.get("nav") or {}).get(code)
                if quote and nav_item and float(nav_item["nav"]) > 0:
                    nav_dt = _parse_iso_date_safe(nav_item.get("nav_date"))
                    if nav_dt is not None and nav_dt <= as_of_dt:
                        gap = (as_of_dt - nav_dt).days
                        prem_val = round((float(quote["price"]) / float(nav_item["nav"]) - 1.0) * 100.0, 4)
                        src = f"{q_res.source} / {n_res.source}"
                        if gap <= limit:
                            return (
                                PointObservation(
                                    available=True,
                                    status="OK",
                                    value=prem_val,
                                    data_date=as_of[:10],
                                    currency="PCT",
                                    source=src,
                                    source_tier="auto",
                                ),
                                "static",
                            )
                        stale_obs = PointObservation(
                            available=False,
                            status="DATA_STALE",
                            value=prem_val,
                            data_date=nav_dt.isoformat(),
                            currency="PCT",
                            source=src,
                            source_tier="auto",
                            reason=f"数据过期: QDII净值日期 {nav_dt.isoformat()} 距 as_of={as_of} 已 {gap} 天 (上限 {limit} 天)",
                        )
                        stale_type = "static"
        except Exception:  # noqa: BLE001
            pass

    if stale_obs is not None:
        return stale_obs, stale_type

    return (
        PointObservation(
            available=False,
            status="DATA_UNAVAILABLE",
            currency="PCT",
            source="qdii_screen",
            reason=f"DATA_UNAVAILABLE: 未找到 {series_id} 在 as_of={as_of} 的有效QDII溢价快照",
        ),
        premium_type or "auto",
    )


def _eval_qdii_premium(
    rule: RuleSpec,
    *,
    entry_dt: str,
    as_of: str,
    provider: SeriesProviderProtocol,
    qdii_shadow_path: Optional[Path] = None,
    qdii_cache_dirs: Optional[Sequence[Path]] = None,
    qdii_fetcher: Optional[Callable[[str, str], Any]] = None,
    allow_live_qdii: bool = False,
) -> Tuple[RuleEvalDetail, Optional[float], Optional[float]]:
    series_id = _normalize_series_id(rule)
    code = series_id.split(":", 1)[1] if ":" in series_id else series_id
    pt, resolved_type = _resolve_qdii_premium_as_of(
        code=code,
        series_id=series_id,
        as_of=as_of,
        provider=provider,
        max_staleness_days=rule.max_staleness_days,
        premium_type=rule.premium_type,
        qdii_shadow_path=qdii_shadow_path,
        qdii_cache_dirs=qdii_cache_dirs,
        qdii_fetcher=qdii_fetcher,
        allow_live_qdii=allow_live_qdii,
    )
    if not pt.available or pt.value is None:
        return (
            RuleEvalDetail(
                metric=rule.metric,
                status=pt.status,
                passed=None,
                threshold=rule.threshold,
                op=rule.op,
                data_date=pt.data_date,
                source=pt.source,
                currency=pt.currency or "PCT",
                reason=pt.reason or "DATA_UNAVAILABLE",
                metadata={
                    "series_id": series_id,
                    "code": code,
                    "premium_type": resolved_type,
                    "as_of_date": pt.data_date,
                    "requested_as_of": as_of,
                    "source": pt.source,
                },
            ),
            None,
            None,
        )

    prem_val = float(pt.value)
    passed = compare_value(prem_val, rule.op, rule.threshold)

    # 尝试顺手记录观察起点溢价快照（严格离线，缺失不阻断当前判断）
    entry_pt, entry_type = _resolve_qdii_premium_as_of(
        code=code,
        series_id=series_id,
        as_of=entry_dt,
        provider=provider,
        max_staleness_days=rule.max_staleness_days,
        premium_type=rule.premium_type,
        qdii_shadow_path=qdii_shadow_path,
        qdii_cache_dirs=qdii_cache_dirs,
        qdii_fetcher=qdii_fetcher,
        allow_live_qdii=False,
    )
    entry_snap = (
        f"{entry_pt.data_date} | {series_id}={entry_pt.value:+.2f}%({entry_type}) | {entry_pt.source}"
        if entry_pt.available and entry_pt.value is not None
        else f"{entry_dt} | {series_id}=DATA_UNAVAILABLE"
    )
    latest_snap = f"{pt.data_date} | {series_id}={prem_val:+.2f}%({resolved_type}) | {pt.source}"

    return (
        RuleEvalDetail(
            metric=rule.metric,
            status="OK",
            passed=passed,
            actual_value=prem_val,
            threshold=rule.threshold,
            op=rule.op,
            entry_snapshot=entry_snap,
            latest_snapshot=latest_snap,
            data_date=pt.data_date,
            source=pt.source,
            currency=pt.currency or "PCT",
            metadata={
                "series_id": series_id,
                "code": code,
                "premium_pct": round(prem_val, 4),
                "premium_type": resolved_type,
                "as_of_date": pt.data_date,
                "requested_as_of": as_of,
                "source": pt.source,
            },
        ),
        None,
        None,
    )


def _extract_provider_frame(
    provider: SeriesProviderProtocol,
    series_id: str,
    *,
    adjust: str,
) -> Optional[pd.DataFrame]:
    """从 SettlementSeriesProvider（load_series）或测试供给器提取标准 (date, value) 序列。"""
    load_fn = getattr(provider, "load_series", None)
    if callable(load_fn):
        res = load_fn(series_id, adjust=adjust)
        if getattr(res, "available", False):
            df = res.get("df")
            if isinstance(df, pd.DataFrame):
                return df
        return None
    series_map = getattr(provider, "series_map", None)
    if isinstance(series_map, Mapping):
        entry = series_map.get(series_id)
        if isinstance(entry, Mapping) and isinstance(entry.get("df"), pd.DataFrame):
            return entry["df"]
    return None


def _eval_ma_ratio(
    rule: RuleSpec,
    *,
    as_of: str,
    provider: SeriesProviderProtocol,
) -> Tuple[RuleEvalDetail, Optional[float], Optional[float]]:
    """计算 as_of 当日收盘价相对历史 N 月（或 N 交易日）均线比值 close / ma（零未来函数）。"""
    series_id = _normalize_series_id(rule)
    window_months = rule.window_months
    window_days = rule.window_days
    if window_months is None and window_days is None:
        window_months = DEFAULT_MA_WINDOW_MONTHS

    base_meta: Dict[str, Any] = {
        "series_id": series_id,
        "window_months": window_months,
        "window_days": window_days,
        "requested_as_of": as_of,
        "adjust": rule.adjust,
    }

    # 1. 先经 provider.get_point_as_of 走统一可用性与陈旧度门禁（尊重 source_tier / max_staleness_days）
    pt = provider.get_point_as_of(
        series_id,
        as_of=as_of,
        adjust=rule.adjust,
        max_staleness_days=rule.max_staleness_days,
    )
    if not pt.available or pt.value is None or not pt.data_date:
        return (
            RuleEvalDetail(
                metric=rule.metric,
                status=pt.status,
                passed=None,
                threshold=rule.threshold,
                op=rule.op,
                data_date=pt.data_date,
                source=pt.source,
                currency=pt.currency,
                reason=pt.reason or "DATA_UNAVAILABLE",
                metadata={**base_meta, "as_of_date": pt.data_date, "source": pt.source},
            ),
            None,
            None,
        )

    as_of_dt = _parse_iso_date_safe(as_of)
    if as_of_dt is None:
        return (
            RuleEvalDetail(
                metric=rule.metric,
                status="DATA_UNAVAILABLE",
                passed=None,
                threshold=rule.threshold,
                op=rule.op,
                source=pt.source,
                currency=pt.currency,
                reason=f"DATA_UNAVAILABLE: 非法 as_of 日期 {as_of!r}",
                metadata={**base_meta, "as_of_date": pt.data_date, "source": pt.source},
            ),
            None,
            None,
        )

    raw_df = _extract_provider_frame(provider, series_id, adjust=rule.adjust)
    close_val: float
    ma_val: float
    latest_date: str
    window_first_date: str
    sample_count: int

    if raw_df is not None:
        if raw_df.empty or not {"date", "value"}.issubset(raw_df.columns):
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status="DATA_UNAVAILABLE",
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    source=pt.source,
                    currency=pt.currency,
                    reason=f"DATA_UNAVAILABLE: {series_id} 历史序列为空或缺少 date/value 列",
                    metadata={**base_meta, "as_of_date": pt.data_date, "source": pt.source},
                ),
                None,
                None,
            )
        clean = raw_df[["date", "value"]].copy()
        clean["date"] = pd.to_datetime(clean["date"], errors="coerce")
        clean["value"] = pd.to_numeric(clean["value"], errors="coerce")
        clean = clean.dropna(subset=["date", "value"])
        clean = clean.sort_values("date").drop_duplicates("date", keep="last")
        # 严格 as-of 切片，彻底杜绝未来数据渗透
        clean = clean[clean["date"] <= pd.Timestamp(as_of_dt)].reset_index(drop=True)
        if clean.empty:
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status="DATA_UNAVAILABLE",
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    source=pt.source,
                    currency=pt.currency,
                    reason=f"DATA_UNAVAILABLE: {series_id} 截至 {as_of} 无有效收盘记录",
                    metadata={**base_meta, "as_of_date": pt.data_date, "source": pt.source},
                ),
                None,
                None,
            )

        close_val = float(clean["value"].iloc[-1])
        latest_date = str(clean["date"].iloc[-1].date())

        if window_days is not None:
            if len(clean) < window_days:
                return (
                    RuleEvalDetail(
                        metric=rule.metric,
                        status="DATA_UNAVAILABLE",
                        passed=None,
                        threshold=rule.threshold,
                        op=rule.op,
                        data_date=latest_date,
                        source=pt.source,
                        currency=pt.currency,
                        reason=(
                            f"DATA_UNAVAILABLE: {series_id} 交易日样本不足"
                            f"（需要 {window_days} 日，截至 {as_of} 仅 {len(clean)} 日）"
                        ),
                        metadata={
                            **base_meta,
                            "close": round(close_val, 6),
                            "sample_count": int(len(clean)),
                            "as_of_date": latest_date,
                            "source": pt.source,
                        },
                    ),
                    None,
                    None,
                )
            tail = clean.tail(window_days)
            ma_val = float(tail["value"].mean())
            window_first_date = str(tail["date"].iloc[0].date())
            sample_count = int(window_days)
        else:
            assert window_months is not None
            series = clean.set_index("date")["value"].astype(float)
            monthly = series.resample("ME").last().dropna()
            if len(monthly) < window_months:
                return (
                    RuleEvalDetail(
                        metric=rule.metric,
                        status="DATA_UNAVAILABLE",
                        passed=None,
                        threshold=rule.threshold,
                        op=rule.op,
                        data_date=latest_date,
                        source=pt.source,
                        currency=pt.currency,
                        reason=(
                            f"DATA_UNAVAILABLE: {series_id} 月度样本不足"
                            f"（需要 {window_months} 个月，截至 {as_of} 仅 {len(monthly)} 个月）"
                        ),
                        metadata={
                            **base_meta,
                            "close": round(close_val, 6),
                            "sample_count": int(len(monthly)),
                            "as_of_date": latest_date,
                            "source": pt.source,
                        },
                    ),
                    None,
                    None,
                )
            tail_m = monthly.tail(window_months)
            ma_val = float(tail_m.mean())
            window_first_date = str(tail_m.index[0].date())
            sample_count = int(window_months)
    else:
        # 兼容仅实现 SeriesProviderProtocol（无 load_series / series_map）的轻量 mock
        if window_days is not None:
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status="DATA_UNAVAILABLE",
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    data_date=pt.data_date,
                    source=pt.source,
                    currency=pt.currency,
                    reason=f"DATA_UNAVAILABLE: 当前 provider 不支持完整历史序列加载，无法计算 {window_days} 日均线",
                    metadata={**base_meta, "as_of_date": pt.data_date, "source": pt.source},
                ),
                None,
                None,
            )
        assert window_months is not None
        obs_dt = _parse_iso_date_safe(pt.data_date)
        if obs_dt is None:
            return (
                RuleEvalDetail(
                    metric=rule.metric,
                    status="DATA_UNAVAILABLE",
                    passed=None,
                    threshold=rule.threshold,
                    op=rule.op,
                    source=pt.source,
                    currency=pt.currency,
                    reason=f"DATA_UNAVAILABLE: 非法观测日期 {pt.data_date!r}",
                    metadata={**base_meta, "as_of_date": pt.data_date, "source": pt.source},
                ),
                None,
                None,
            )
        month_vals: List[float] = [float(pt.value)]
        month_dates: List[str] = [pt.data_date]
        for k in range(1, window_months):
            y, m, m_end_iso = _shift_month_end(obs_dt, k)
            expected_ym = f"{y:04d}-{m:02d}"
            m_pt = provider.get_point_as_of(
                series_id,
                as_of=m_end_iso,
                adjust=rule.adjust,
                max_staleness_days=31,
            )
            if (
                not m_pt.available
                or m_pt.value is None
                or not m_pt.data_date
                or m_pt.data_date[:7] != expected_ym
            ):
                return (
                    RuleEvalDetail(
                        metric=rule.metric,
                        status="DATA_UNAVAILABLE",
                        passed=None,
                        threshold=rule.threshold,
                        op=rule.op,
                        data_date=pt.data_date,
                        source=pt.source,
                        currency=pt.currency,
                        reason=(
                            f"DATA_UNAVAILABLE: {series_id} 缺少 {expected_ym} 月末样本，"
                            f"无法计算 {window_months}M 均线"
                        ),
                        metadata={
                            **base_meta,
                            "close": round(float(pt.value), 6),
                            "sample_count": len(month_vals),
                            "as_of_date": pt.data_date,
                            "source": pt.source,
                        },
                    ),
                    None,
                    None,
                )
            month_vals.append(float(m_pt.value))
            month_dates.append(m_pt.data_date)

        close_val = float(pt.value)
        latest_date = pt.data_date
        ma_val = sum(month_vals) / len(month_vals)
        window_first_date = month_dates[-1]
        sample_count = int(window_months)

    if not math.isfinite(close_val) or not math.isfinite(ma_val) or close_val <= 0 or ma_val <= 0:
        return (
            RuleEvalDetail(
                metric=rule.metric,
                status="DATA_UNAVAILABLE",
                passed=None,
                threshold=rule.threshold,
                op=rule.op,
                data_date=latest_date,
                source=pt.source,
                currency=pt.currency,
                reason=f"DATA_UNAVAILABLE: {series_id} 收盘价或均线非正 ({close_val}, {ma_val})",
                metadata={**base_meta, "as_of_date": latest_date, "source": pt.source},
            ),
            None,
            None,
        )

    ratio = close_val / ma_val
    passed = compare_value(ratio, rule.op, rule.threshold)
    win_tag = f"ma{window_days}d" if window_days is not None else f"ma{window_months}m"
    unit_tag = f"{sample_count}D" if window_days is not None else f"{sample_count}M"

    entry_snap = f"{window_first_date}..{latest_date} ({unit_tag}) | {series_id} {win_tag}={ma_val:.4f}({pt.currency}) | {pt.source}"
    latest_snap = (
        f"{latest_date} | {series_id} close={close_val:.4f}, {win_tag}={ma_val:.4f}, "
        f"ratio={ratio:.4f} ({pt.currency}) | {pt.source}"
    )

    return (
        RuleEvalDetail(
            metric=rule.metric,
            status="OK",
            passed=passed,
            actual_value=ratio,
            threshold=rule.threshold,
            op=rule.op,
            entry_snapshot=entry_snap,
            latest_snapshot=latest_snap,
            data_date=latest_date,
            source=pt.source,
            currency=pt.currency,
            metadata={
                "series_id": series_id,
                "close": round(close_val, 6),
                "ma": round(ma_val, 6),
                "ratio": round(ratio, 6),
                "window_months": window_months,
                "window_days": window_days,
                "sample_count": sample_count,
                "as_of_date": latest_date,
                "requested_as_of": as_of,
                "source": pt.source,
                "adjust": rule.adjust,
            },
        ),
        None,
        None,
    )


def _eval_single_rule(
    rule: RuleSpec,
    *,
    default_entry_date: str,
    as_of: str,
    provider: SeriesProviderProtocol,
    cost_bps: float = 0.0,
    qdii_shadow_path: Optional[Path] = None,
    qdii_cache_dirs: Optional[Sequence[Path]] = None,
    qdii_fetcher: Optional[Callable[[str, str], Any]] = None,
    allow_live_qdii: bool = False,
) -> Tuple[RuleEvalDetail, Optional[float], Optional[float]]:
    """对单条 RuleSpec 求值，返回 (detail, primary_return_pct_decimal, primary_excess_pct_decimal)。"""
    entry_dt = rule.base_date or default_entry_date

    if rule.metric == "qdii_premium":
        return _eval_qdii_premium(
            rule,
            entry_dt=entry_dt,
            as_of=as_of,
            provider=provider,
            qdii_shadow_path=qdii_shadow_path,
            qdii_cache_dirs=qdii_cache_dirs,
            qdii_fetcher=qdii_fetcher,
            allow_live_qdii=allow_live_qdii,
        )

    if rule.metric == "ma_ratio":
        return _eval_ma_ratio(
            rule,
            as_of=as_of,
            provider=provider,
        )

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
    qdii_shadow_path: Optional[Path] = None,
    qdii_cache_dirs: Optional[Sequence[Path]] = None,
    qdii_fetcher: Optional[Callable[[str, str], Any]] = None,
    allow_live_qdii: bool = False,
) -> EvalOutcome:
    """确定性求值 SpecV1（兼容 v1.0 & v1.1）。任何子规则 DATA_UNAVAILABLE 即 fail-closed 返回 DATA_UNAVAILABLE。"""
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
            qdii_shadow_path=qdii_shadow_path,
            qdii_cache_dirs=qdii_cache_dirs,
            qdii_fetcher=qdii_fetcher,
            allow_live_qdii=allow_live_qdii,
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


def _parse_feishu_date_iso(value: Any) -> Optional[str]:
    """将飞书日期单元格（毫秒/秒时间戳或 YYYY-MM-DD 文本）标准化为 YYYY-MM-DD。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e11:
            ts /= 1000.0
        if ts <= 0:
            return None
        tz_cn = timezone(timedelta(hours=8))
        return datetime.fromtimestamp(ts, tz=tz_cn).date().isoformat()
    text = _unwrap_cell(value).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_feishu_date_iso(int(text))
    norm = text.replace("/", "-")
    dt = _parse_iso_date_safe(norm)
    return dt.isoformat() if dt else None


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
    unclassified_count = 0
    risk_col = field_names["risk_tier"]
    for rec in records:
        fields = rec.get("fields") or {}
        track = _classify_track(_unwrap_cell(fields.get(risk_col)))
        if track:
            tracks[track].append(fields)
        else:
            unclassified_count += 1

    summary: Dict[str, Any] = {"month": month_key, "unclassified_count": unclassified_count}

    for track_name, items in tracks.items():
        total = len(items)
        hygiene_ok = 0
        kill_filled = 0
        discipline_denom = 0
        discipline_ok = 0
        dissent_denom = 0
        dissent_cnt = 0
        watching_count = 0
        triggered_count = 0
        pending_due_dates: List[str] = []
        in_flight_return_count = 0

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

            kill_status = _unwrap_cell(f.get(field_names.get("auto_kill_status", ""))).upper()
            if "TRIGGERED" in kill_status:
                triggered_count += 1
            elif "WATCHING" in kill_status:
                watching_count += 1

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
            else:
                due_iso = _parse_feishu_date_iso(f.get(field_names.get("due_date", "")))
                if due_iso:
                    pending_due_dates.append(due_iso)
                ret_val = f.get(field_names.get("auto_return_pct", ""))
                if isinstance(ret_val, (int, float)):
                    in_flight_return_count += 1

            alpha_val = f.get(field_names.get("auto_alpha_vs_paper", ""))
            if isinstance(alpha_val, (int, float)):
                alphas.append(float(alpha_val))

        settled_n = len(settled_outcomes)
        pending_n = max(total - settled_n, 0)
        nearest_due = min(pending_due_dates) if pending_due_dates else None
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
            "pending_count": pending_n,
            "watching_count": watching_count,
            "triggered_count": triggered_count,
            "nearest_due_date": nearest_due,
            "in_flight_return_count": in_flight_return_count,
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
                f"| 总条目 / 在途待结算 / 已客观结算 | {s['total_count']} / {s['pending_count']} / {s['settled_count']} |",
                f"| 监控中 / 已触发失效线 | {s['watching_count']} / {s['triggered_count']} |",
                f"| 最近到期复盘日 | {s['nearest_due_date'] or '暂无'} |",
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
