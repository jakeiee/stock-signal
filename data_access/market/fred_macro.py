"""FRED 美联储官方公开宏观序列接入层（免 API Key CSV）。

遵循 `.codebuddy/rules/02-DATA-SOURCES.md` 与 `data_access/contracts.py`：
  - 仅做获取、字段校验、标准化、缓存与元数据封装，不做信号判断或投资建议；
  - 所有公开取数入口返回 `DataResult`；
  - 降级链：新鲜缓存 → FRED 官方源 → 明确标记的陈旧缓存 → DataResult.failed；
  - 严禁关闭 TLS 证书校验，严禁前向填充或用零值伪造缺失观测；
  - 所有缓存路径经 `data_access.paths.CACHE_DIR` 解析。

覆盖核心宏观锚（均实测可用至 2026-11/12）：
  - DGS10    : 美国 10 年期名义国债收益率（日频，1962 起，PCT）
  - DFII10   : 美国 10 年期 TIPS 实际利率（日频，2003 起，PCT，黄金核心定价锚）
  - T10YIE   : 美国 10 年期盈亏平衡通胀预期（日频，2003 起，PCT）
  - FEDFUNDS : 美国有效联邦基金利率（月频，1954 起，PCT）
  - CPIAUCSL : 美国季调 CPI 指数（月频，1947 起，INDEX）
  - UNRATE   : 美国失业率（月频，1948 起，PCT）
"""

import io
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

import pandas as pd
import requests

from data_access.cache import CachedSeries
from data_access.contracts import DataResult
from data_access.paths import CACHE_DIR

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_SOURCE = "fred_official_macro"
DEFAULT_FRED_CACHE_DIR = CACHE_DIR / "fred_macro"

_HTTP_HEADERS = {
    "Accept": "text/csv,text/plain,*/*",
}

FRED_SERIES_META: Dict[str, Dict[str, Any]] = {
    "DGS10": {
        "name": "美国10年期名义国债收益率",
        "frequency": "daily",
        "unit": "PCT",
        "allow_non_positive": False,
        "max_cache_age_days": 1,
    },
    "DFII10": {
        "name": "美国10年期TIPS实际利率",
        "frequency": "daily",
        "unit": "PCT",
        "allow_non_positive": True,
        "max_cache_age_days": 1,
    },
    "T10YIE": {
        "name": "美国10年期盈亏平衡通胀预期",
        "frequency": "daily",
        "unit": "PCT",
        "allow_non_positive": True,
        "max_cache_age_days": 1,
    },
    "FEDFUNDS": {
        "name": "美联储有效联邦基金利率",
        "frequency": "monthly",
        "unit": "PCT",
        "allow_non_positive": True,
        "max_cache_age_days": 7,
    },
    "CPIAUCSL": {
        "name": "美国季调CPI指数",
        "frequency": "monthly",
        "unit": "INDEX",
        "allow_non_positive": False,
        "max_cache_age_days": 7,
    },
    "UNRATE": {
        "name": "美国失业率",
        "frequency": "monthly",
        "unit": "PCT",
        "allow_non_positive": False,
        "max_cache_age_days": 7,
    },
}


def _validate_fred_frame(frame: pd.DataFrame, *, allow_non_positive: bool) -> pd.DataFrame:
    """校验并标准化 FRED 序列为升序、无时区 (date, value)。"""
    if frame is None or frame.empty:
        raise ValueError("FRED 序列为空")

    clean = frame.copy()
    if "date" not in clean.columns or "value" not in clean.columns:
        if len(clean.columns) < 2:
            raise ValueError("FRED CSV 列数不足 2 列")
        clean = clean.iloc[:, :2].copy()
        clean.columns = ["date", "value"]

    clean["date"] = pd.to_datetime(clean["date"], errors="coerce")
    if hasattr(clean["date"].dt, "tz") and clean["date"].dt.tz is not None:
        clean["date"] = clean["date"].dt.tz_localize(None)
    clean["date"] = clean["date"].dt.normalize()
    clean["value"] = pd.to_numeric(clean["value"], errors="coerce")
    if not allow_non_positive:
        clean["value"] = clean["value"].where(clean["value"] > 0)

    clean = clean.dropna(subset=["date", "value"])
    clean = clean.sort_values("date").drop_duplicates("date", keep="last")
    if clean.empty:
        raise ValueError("FRED 序列无有效数值观测")
    return clean[["date", "value"]].reset_index(drop=True)


def fetch_fred_series(
    series_id: str,
    *,
    cache_dir: Optional[Path] = None,
    max_cache_age_days: Optional[int] = None,
    force: bool = False,
    timeout: int = 15,
    http_get: Callable[..., Any] = requests.get,
) -> DataResult:
    """读取单条 FRED 官方宏观序列（带缓存与陈旧回退）。"""
    sid = str(series_id or "").strip().upper()
    if sid not in FRED_SERIES_META:
        return DataResult.failed(
            f"未登记的 FRED 序列: {sid}，支持 {sorted(FRED_SERIES_META)}",
            source=FRED_SOURCE,
        )

    meta = FRED_SERIES_META[sid]
    age_days = max_cache_age_days if max_cache_age_days is not None else int(meta["max_cache_age_days"])
    allow_non_pos = bool(meta["allow_non_positive"])

    cache = CachedSeries(
        cache_dir or DEFAULT_FRED_CACHE_DIR,
        max_cache_age_days=age_days,
        source=FRED_SOURCE,
        read_csv_kwargs={"parse_dates": ["date"]},
    )

    def _download() -> pd.DataFrame:
        resp = http_get(FRED_CSV_URL, params={"id": sid}, headers=_HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        text = resp.text or ""
        if "<html" in text[:300].lower():
            raise ValueError(f"FRED {sid} 返回 HTML 而非 CSV")
        return pd.read_csv(io.StringIO(text))

    def _validate(df: pd.DataFrame) -> pd.DataFrame:
        return _validate_fred_frame(df, allow_non_positive=allow_non_pos)

    try:
        entry = cache.get(
            sid,
            fetch=_download,
            validate=_validate,
            force=force,
            metadata={"series_id": sid, "unit": meta["unit"], "frequency": meta["frequency"]},
        )
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"{type(exc).__name__}: {exc}", source=FRED_SOURCE)

    frame = entry.frame
    return DataResult.ok(
        {
            "df": frame,
            "series_id": sid,
            "name": meta["name"],
            "unit": meta["unit"],
            "frequency": meta["frequency"],
            "rows": len(frame),
            "start": str(frame["date"].iloc[0].date()),
            "end": str(frame["date"].iloc[-1].date()),
            "latest": float(frame["value"].iloc[-1]),
        },
        source=f"{FRED_SOURCE}:{sid}",
        fetched_at=entry.fetched_at,
        data_date=str(frame["date"].iloc[-1].date()),
        is_stale=entry.stale_cache,
        from_cache=entry.from_cache,
        stale_cache=entry.stale_cache,
    )


def fetch_us_macro_snapshot(
    series_ids: Optional[Iterable[str]] = None,
    *,
    cache_dir: Optional[Path] = None,
    force: bool = False,
    timeout: int = 15,
    http_get: Callable[..., Any] = requests.get,
) -> DataResult:
    """汇总美国核心宏观指标最新快照（含 CPI 同比由 CPIAUCSL 确定性派生）。"""
    targets = [str(s).strip().upper() for s in (series_ids or FRED_SERIES_META.keys())]
    items: Dict[str, Dict[str, Any]] = {}
    missing: list[str] = []
    any_stale = False
    latest_dates: list[str] = []

    for sid in targets:
        res = fetch_fred_series(sid, cache_dir=cache_dir, force=force, timeout=timeout, http_get=http_get)
        if not res.available:
            missing.append(sid)
            continue
        any_stale = any_stale or res.is_stale
        if res.data_date:
            latest_dates.append(res.data_date)
        df = res["df"]
        rec: Dict[str, Any] = {
            "name": res["name"],
            "latest": float(df["value"].iloc[-1]),
            "date": res.data_date,
            "unit": res["unit"],
            "rows": int(len(df)),
            "stale_cache": res.stale_cache,
        }
        if sid == "CPIAUCSL" and len(df) >= 13:
            prev_yr = float(df["value"].iloc[-13])
            if prev_yr > 0:
                rec["yoy_pct"] = round((float(df["value"].iloc[-1]) / prev_yr - 1.0) * 100.0, 2)
        items[sid] = rec

    if not items:
        return DataResult.failed(
            f"全部 FRED 宏观序列抓取失败: {', '.join(missing)}",
            source=FRED_SOURCE,
            missing_fields=tuple(missing),
        )

    return DataResult.ok(
        {"items": items, "count": len(items)},
        source=FRED_SOURCE,
        data_date=max(latest_dates) if latest_dates else None,
        is_stale=any_stale,
        missing_fields=tuple(missing),
    )
