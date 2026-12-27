"""实时指数估值与中证官方全收益数据接入层。

遵循 `.codebuddy/rules/02-DATA-SOURCES.md` 与 `data_access/contracts.py`：
  - 仅做获取、字段校验、标准化、缓存与元数据封装，不做信号判断或投资建议；
  - 所有公开取数入口返回 `DataResult`；
  - 降级链：新鲜缓存 → 主数据源 →（可选备用源）→ 明确标记的陈旧缓存 → DataResult.failed；
  - 严禁关闭 TLS 证书校验，严禁伪造缺失值或前向填充缺失观测；
  - 所有缓存路径经 `data_access.paths.CACHE_DIR` 解析，禁止硬编码绝对路径。

覆盖数据源（均已登记于 `data_access/source_registry.py`）：
  1. 雪球基金 / 蛋卷估值 API (`danjuan_valuation_history`)：
     - 实时估值快照 + 10 年周度 PE/PB 历史（覆盖 SH000300 / CSIH30269 / HKHSTECH / HKHSI / NDX / SP500）；
     - 2026-12-27 实测与 Choice 10 年周度数据交叉校验（n=513 周）：
       SH000300 PE corr=0.9998 (中位误差 0.21%)、PB corr=0.9942 (0.58%)；
       CSIH30269 PE corr=1.0000 (中位误差 0.05%)、PB corr=0.9992 (0.64%)。
  2. 中证指数官网 (`csindex_official_valuation`)：
     - 官方指数估值表（近 20 交易日）：pe1(总市值加权) / pe2(真实成分股权重调和平均，R-004 首选) / dy1 / dy2；
     - 官方全收益指数日线行情（H00300 / H20269 等，与 Choice 收盘点位 0.00 点一致）。
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pandas as pd
import requests

from data_access.cache import CachedSeries
from data_access.contracts import DataResult
from data_access.paths import CACHE_DIR
from data_access.source_scheduler import resolve

DANJUAN_SNAPSHOT_URL = "https://danjuanfunds.com/djapi/index_eva/dj"
DANJUAN_HISTORY_URL_TEMPLATE = "https://danjuanfunds.com/djapi/index_eva/{endpoint}/{code}"
CSINDEX_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"

DANJUAN_SNAPSHOT_SOURCE = "danjuan_valuation_snapshot"
DANJUAN_HISTORY_SOURCE = "danjuan_valuation_history"
CSINDEX_VALUATION_SOURCE = "csindex_official_valuation"
CSINDEX_TRI_SOURCE = "csindex_total_return_daily"

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}

# 蛋卷指数代码元数据（明确币种与对应 Choice 备用代码）
DANJUAN_INDEX_META: Dict[str, Dict[str, Any]] = {
    "SH000300": {
        "name": "沪深300",
        "currency": "CNY",
        "choice_code": "H00300.CSI",
        "csindex_code": "000300",
        "official_percentile_caliber": "蛋卷官方近10年分位（仅透传，不可与滚动分位混用）",
    },
    "CSIH30269": {
        "name": "中证红利低波",
        "currency": "CNY",
        "choice_code": "H20269.CSI",
        "csindex_code": "H30269",
        "official_percentile_caliber": "蛋卷官方近10年分位（仅透传，2026-12-14改规后需折价参考）",
    },
    "HKHSTECH": {
        "name": "恒生科技",
        "currency": "HKD",
        "choice_code": "HSTECH.HI",
        "csindex_code": None,
        "official_percentile_caliber": "蛋卷官方分位（仅透传，2026-12-07扩容50只后需折价参考）",
    },
    "HKHSI": {
        "name": "恒生指数",
        "currency": "HKD",
        "choice_code": "HSI.HI",
        "csindex_code": None,
        "official_percentile_caliber": "蛋卷官方近10年分位（仅透传）",
    },
    "NDX": {
        "name": "纳斯达克100",
        "currency": "USD",
        "choice_code": "NDX.GI",
        "csindex_code": None,
        "official_percentile_caliber": "蛋卷官方近10年分位（仅透传）",
    },
    "SP500": {
        "name": "标普500",
        "currency": "USD",
        "choice_code": None,
        "csindex_code": None,
        "official_percentile_caliber": "蛋卷官方近10年分位（仅透传，PE口径与Shiller不同）",
    },
}

# 常用别名 -> 蛋卷标准代码
INDEX_ALIASES: Dict[str, str] = {
    "000300": "SH000300",
    "H00300": "SH000300",
    "H00300.CSI": "SH000300",
    "SH000300": "SH000300",
    "H30269": "CSIH30269",
    "H30269.CSI": "CSIH30269",
    "H20269": "CSIH30269",
    "H20269.CSI": "CSIH30269",
    "CSIH30269": "CSIH30269",
    "HSTECH": "HKHSTECH",
    "HSTECH.HI": "HKHSTECH",
    "HKHSTECH": "HKHSTECH",
    "HSI": "HKHSI",
    "HSI.HI": "HKHSI",
    "HKHSI": "HKHSI",
    "NDX": "NDX",
    "NDX.GI": "NDX",
    "SPX": "SP500",
    "SP500": "SP500",
}

CSINDEX_TOTAL_RETURN_CODES = {"H00300", "H20269", "H00905", "H00016", "H00922"}

DEFAULT_DANJUAN_CACHE_DIR = CACHE_DIR / "danjuan_valuation"
DEFAULT_CSINDEX_VAL_CACHE_DIR = CACHE_DIR / "csindex_valuation"
DEFAULT_CSINDEX_TRI_CACHE_DIR = CACHE_DIR / "csindex_total_return"


def _normalize_date_series(series: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(series, errors="coerce")
    if hasattr(parsed.dt, "tz") and parsed.dt.tz is not None:
        parsed = parsed.dt.tz_localize(None)
    return parsed.dt.normalize()


def _ts_ms_to_date_str(ts_ms: Any) -> Optional[str]:
    try:
        val = float(ts_ms)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return datetime.fromtimestamp(val / 1000.0).strftime("%Y-%m-%d")


def _positive_or_none(value: Any) -> Optional[float]:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _non_negative_or_none(value: Any) -> Optional[float]:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _validate_danjuan_history_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """校验并标准化蛋卷 PE/PB 历史序列（不前向填充，非正值置 NaN）。"""
    if frame is None or frame.empty:
        raise ValueError("蛋卷估值历史为空")
    if "date" not in frame.columns:
        raise ValueError("蛋卷估值历史缺少必需列: date")
    if "pe" not in frame.columns and "pb" not in frame.columns:
        raise ValueError("蛋卷估值历史缺少估值列: pe / pb")

    clean = frame.copy()
    clean["date"] = _normalize_date_series(clean["date"])
    clean = clean.dropna(subset=["date"])
    if clean.empty:
        raise ValueError("蛋卷估值历史无有效日期")

    for col in ("pe", "pb"):
        if col in clean.columns:
            vals = pd.to_numeric(clean[col], errors="coerce")
            clean[col] = vals.where(vals > 0)
        else:
            clean[col] = float("nan")

    clean = clean[["date", "pe", "pb"]].sort_values("date").drop_duplicates("date", keep="last")
    clean = clean.dropna(subset=["pe", "pb"], how="all")
    if clean.empty:
        raise ValueError("蛋卷估值历史无有效 PE/PB 观测")
    return clean.reset_index(drop=True)


def _validate_csindex_valuation_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """校验并标准化中证指数官网估值表（含 R-004 调和平均 pe2 / dividend_yield2）。"""
    if frame is None or frame.empty:
        raise ValueError("中证官方估值表为空")

    col_map = {
        "日期": "date",
        "市盈率1": "pe1",
        "市盈率2": "pe2",
        "股息率1": "dividend_yield1",
        "股息率2": "dividend_yield2",
    }
    clean = frame.rename(columns=col_map).copy()
    if "date" not in clean.columns:
        raise ValueError("中证官方估值表缺少必需列: date/日期")
    if "pe1" not in clean.columns and "pe2" not in clean.columns:
        raise ValueError("中证官方估值表缺少市盈率列: 市盈率1/市盈率2")

    clean["date"] = _normalize_date_series(clean["date"])
    clean = clean.dropna(subset=["date"])
    if clean.empty:
        raise ValueError("中证官方估值表无有效日期")

    for col in ("pe1", "pe2"):
        if col in clean.columns:
            vals = pd.to_numeric(clean[col], errors="coerce")
            clean[col] = vals.where(vals > 0)
        else:
            clean[col] = float("nan")

    for col in ("dividend_yield1", "dividend_yield2"):
        if col in clean.columns:
            vals = pd.to_numeric(clean[col], errors="coerce")
            clean[col] = vals.where(vals >= 0)
        else:
            clean[col] = float("nan")

    keep = ["date", "pe1", "pe2", "dividend_yield1", "dividend_yield2"]
    clean = clean[keep].sort_values("date").drop_duplicates("date", keep="last")
    clean = clean.dropna(subset=["pe1", "pe2", "dividend_yield1", "dividend_yield2"], how="all")
    if clean.empty:
        raise ValueError("中证官方估值表无有效观测")
    return clean.reset_index(drop=True)


def _validate_csindex_tri_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """校验并标准化中证指数官网全收益日线行情。"""
    if frame is None or frame.empty:
        raise ValueError("中证官网行情为空")

    clean = frame.rename(columns={"tradeDate": "date", "peg": "pe_static"}).copy()
    missing = [col for col in ("date", "close") if col not in clean.columns]
    if missing:
        raise ValueError(f"中证官网行情缺少必需列: {', '.join(missing)}")

    clean["date"] = _normalize_date_series(clean["date"])
    clean["close"] = pd.to_numeric(clean["close"], errors="coerce")
    clean["close"] = clean["close"].where(clean["close"] > 0)
    if "pe_static" in clean.columns:
        pe_vals = pd.to_numeric(clean["pe_static"], errors="coerce")
        clean["pe_static"] = pe_vals.where(pe_vals > 0)
    else:
        clean["pe_static"] = float("nan")

    clean = clean[["date", "close", "pe_static"]].dropna(subset=["date", "close"])
    clean = clean.sort_values("date").drop_duplicates("date", keep="last")
    if clean.empty:
        raise ValueError("中证官网行情无有效价格观测")
    return clean.reset_index(drop=True)


def _parse_danjuan_history_payload(payload: Dict[str, Any], value_key: str) -> pd.DataFrame:
    if not isinstance(payload, dict) or payload.get("result_code") != 0:
        raise ValueError(f"蛋卷接口返回异常: result_code={payload.get('result_code') if isinstance(payload, dict) else 'invalid'}")
    data = payload.get("data") or {}
    list_key = "index_eva_pe_growths" if value_key == "pe" else "index_eva_pb_growths"
    rows = data.get(list_key)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"蛋卷 {list_key} 为空")
    records = []
    for item in rows:
        dt = _ts_ms_to_date_str(item.get("ts"))
        if not dt:
            continue
        records.append({"date": dt, value_key: item.get(value_key)})
    if not records:
        raise ValueError(f"蛋卷 {list_key} 无有效日期记录")
    return pd.DataFrame(records)


def fetch_danjuan_valuation_snapshot(
    index_codes: Optional[Iterable[str]] = None,
    *,
    timeout: int = 15,
    http_get: Callable[..., Any] = requests.get,
) -> DataResult:
    """获取雪球基金/蛋卷全市场指数实时估值快照。"""
    try:
        resp = http_get(DANJUAN_SNAPSHOT_URL, headers=_HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"{type(exc).__name__}: {exc}", source=DANJUAN_SNAPSHOT_SOURCE)

    if not isinstance(payload, dict) or payload.get("result_code") != 0:
        return DataResult.failed(
            f"蛋卷快照接口返回异常: result_code={payload.get('result_code') if isinstance(payload, dict) else 'invalid'}",
            source=DANJUAN_SNAPSHOT_SOURCE,
        )

    raw_items = (payload.get("data") or {}).get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return DataResult.failed("蛋卷快照 items 为空", source=DANJUAN_SNAPSHOT_SOURCE)

    target_set = None
    if index_codes is not None:
        target_set = {INDEX_ALIASES.get(str(c).strip().upper(), str(c).strip().upper()) for c in index_codes}

    records: List[Dict[str, Any]] = []
    for item in raw_items:
        code = str(item.get("index_code") or "").strip().upper()
        if not code:
            continue
        if target_set is not None and code not in target_set:
            continue
        dt = _ts_ms_to_date_str(item.get("ts"))
        pe_pct = _non_negative_or_none(item.get("pe_percentile"))
        pb_pct = _non_negative_or_none(item.get("pb_percentile"))
        dy = _non_negative_or_none(item.get("yeild"))
        records.append(
            {
                "index_code": code,
                "name": item.get("name") or DANJUAN_INDEX_META.get(code, {}).get("name", code),
                "date": dt,
                "pe": _positive_or_none(item.get("pe")),
                "pb": _positive_or_none(item.get("pb")),
                "dividend_yield_pct": round(dy * 100.0, 4) if dy is not None else None,
                "danjuan_pe_percentile": round(pe_pct * 100.0, 2) if pe_pct is not None else None,
                "danjuan_pb_percentile": round(pb_pct * 100.0, 2) if pb_pct is not None else None,
                "eva_type": item.get("eva_type"),
                "currency": DANJUAN_INDEX_META.get(code, {}).get("currency"),
            }
        )

    if not records:
        return DataResult.failed("未匹配到任何有效指数快照", source=DANJUAN_SNAPSHOT_SOURCE)

    valid_dates = sorted(r["date"] for r in records if r["date"])
    data_date = valid_dates[-1] if valid_dates else None
    by_code = {r["index_code"]: r for r in records}
    return DataResult.ok(
        {
            "items": by_code,
            "df": pd.DataFrame(records),
            "rows": len(records),
            "official_percentile_caliber": "蛋卷官方近10年分位（仅透传，不得直接替代滚动窗口信号）",
        },
        source=DANJUAN_SNAPSHOT_SOURCE,
        data_date=data_date,
    )


def fetch_danjuan_valuation_history(
    index_code: str,
    *,
    cache_dir: Optional[Path] = None,
    max_cache_age_days: int = 1,
    force: bool = False,
    timeout: int = 15,
    http_get: Callable[..., Any] = requests.get,
) -> DataResult:
    """获取蛋卷指数 10 年周度 PE/PB 历史序列（带缓存与陈旧回退）。"""
    canonical = INDEX_ALIASES.get(str(index_code).strip().upper(), str(index_code).strip().upper())
    if not canonical:
        return DataResult.failed("指数代码为空", source=DANJUAN_HISTORY_SOURCE)

    cache = CachedSeries(
        cache_dir or DEFAULT_DANJUAN_CACHE_DIR,
        max_cache_age_days=max_cache_age_days,
        source=DANJUAN_HISTORY_SOURCE,
        read_csv_kwargs={"parse_dates": ["date"]},
    )

    def _download() -> pd.DataFrame:
        pe_resp = http_get(
            DANJUAN_HISTORY_URL_TEMPLATE.format(endpoint="pe_history", code=canonical),
            params={"day": "all"},
            headers=_HTTP_HEADERS,
            timeout=timeout,
        )
        pe_resp.raise_for_status()
        pe_df = _parse_danjuan_history_payload(pe_resp.json(), "pe")

        pb_resp = http_get(
            DANJUAN_HISTORY_URL_TEMPLATE.format(endpoint="pb_history", code=canonical),
            params={"day": "all"},
            headers=_HTTP_HEADERS,
            timeout=timeout,
        )
        pb_resp.raise_for_status()
        pb_df = _parse_danjuan_history_payload(pb_resp.json(), "pb")

        return pd.merge(pe_df, pb_df, on="date", how="outer")

    meta = DANJUAN_INDEX_META.get(canonical, {})
    try:
        entry = cache.get(
            canonical,
            fetch=_download,
            validate=_validate_danjuan_history_frame,
            force=force,
            metadata={"index_code": canonical, "currency": meta.get("currency")},
        )
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"{type(exc).__name__}: {exc}", source=DANJUAN_HISTORY_SOURCE)

    frame = entry.frame
    return DataResult.ok(
        {
            "df": frame,
            "index_code": canonical,
            "name": meta.get("name", canonical),
            "currency": meta.get("currency"),
            "rows": len(frame),
            "start": str(frame["date"].iloc[0].date()),
            "end": str(frame["date"].iloc[-1].date()),
            "frequency": "weekly_plus_latest",
            "pe_caliber": "蛋卷总市值加权 TTM PE（与 Choice 10 年周度相关性 >=0.999）",
        },
        source=DANJUAN_HISTORY_SOURCE,
        fetched_at=entry.fetched_at,
        data_date=str(frame["date"].iloc[-1].date()),
        is_stale=entry.stale_cache,
        from_cache=entry.from_cache,
        stale_cache=entry.stale_cache,
    )


def fetch_csindex_official_valuation(
    index_code: str,
    *,
    cache_dir: Optional[Path] = None,
    max_cache_age_days: int = 1,
    force: bool = False,
    fetcher: Optional[Callable[[str], pd.DataFrame]] = None,
) -> DataResult:
    """获取中证指数官网官方估值表（近 20 日：市盈率1/市盈率2/股息率1/股息率2）。

    说明：遵循 R-004，评估指数/ETF 组合真实估值时首选 `pe2`（按真实成分股权重调和平均 PE）
    与 `dividend_yield2`（真实权重股息率，单位 %）。
    """
    code = str(index_code).strip().upper()
    if code.endswith(".CSI"):
        code = code[:-4]
    if code == "H00300":
        code = "000300"
    elif code == "H20269":
        code = "H30269"
    if not code:
        return DataResult.failed("中证指数代码为空", source=CSINDEX_VALUATION_SOURCE)

    cache = CachedSeries(
        cache_dir or DEFAULT_CSINDEX_VAL_CACHE_DIR,
        max_cache_age_days=max_cache_age_days,
        source=CSINDEX_VALUATION_SOURCE,
        read_csv_kwargs={"parse_dates": ["date"]},
    )

    def _download() -> pd.DataFrame:
        if fetcher is not None:
            return fetcher(code)
        import akshare as ak

        return ak.stock_zh_index_value_csindex(symbol=code)

    try:
        entry = cache.get(
            code,
            fetch=_download,
            validate=_validate_csindex_valuation_frame,
            force=force,
            metadata={"index_code": code, "pe2_caliber": "harmonic_weighted_R004"},
        )
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"{type(exc).__name__}: {exc}", source=CSINDEX_VALUATION_SOURCE)

    frame = entry.frame
    return DataResult.ok(
        {
            "df": frame,
            "index_code": code,
            "rows": len(frame),
            "start": str(frame["date"].iloc[0].date()),
            "end": str(frame["date"].iloc[-1].date()),
            "pe_caliber": "pe1=总市值加权PE, pe2=真实成分股权重调和平均PE(R-004首选)",
            "dividend_yield_unit": "PCT",
        },
        source=CSINDEX_VALUATION_SOURCE,
        fetched_at=entry.fetched_at,
        data_date=str(frame["date"].iloc[-1].date()),
        is_stale=entry.stale_cache,
        from_cache=entry.from_cache,
        stale_cache=entry.stale_cache,
    )


def fetch_csindex_total_return_history(
    index_code: str,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    max_cache_age_days: int = 1,
    force: bool = False,
    timeout: int = 15,
    http_get: Callable[..., Any] = requests.get,
) -> DataResult:
    """获取中证指数官网日频行情（支持 H00300 / H20269 等全收益指数）。"""
    code = str(index_code).strip().upper()
    if code.endswith(".CSI"):
        code = code[:-4]
    if not code:
        return DataResult.failed("中证指数代码为空", source=CSINDEX_TRI_SOURCE)

    end_str = (end_date or datetime.now().strftime("%Y%m%d")).replace("-", "")
    start_str = (
        start_date or (datetime.now() - timedelta(days=365 * 5)).strftime("%Y%m%d")
    ).replace("-", "")

    cache = CachedSeries(
        cache_dir or DEFAULT_CSINDEX_TRI_CACHE_DIR,
        max_cache_age_days=max_cache_age_days,
        source=CSINDEX_TRI_SOURCE,
        read_csv_kwargs={"parse_dates": ["date"]},
    )

    def _download() -> pd.DataFrame:
        resp = http_get(
            CSINDEX_PERF_URL,
            params={"indexCode": code, "startDate": start_str, "endDate": end_str},
            headers={**_HTTP_HEADERS, "Referer": "https://www.csindex.com.cn/"},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"中证官网未返回 {code} 行情数据")
        return pd.DataFrame(rows)

    is_tri = code in CSINDEX_TOTAL_RETURN_CODES
    try:
        entry = cache.get(
            code,
            fetch=_download,
            validate=_validate_csindex_tri_frame,
            force=force,
            metadata={"index_code": code, "total_return": is_tri},
        )
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"{type(exc).__name__}: {exc}", source=CSINDEX_TRI_SOURCE)

    frame = entry.frame
    return DataResult.ok(
        {
            "df": frame,
            "index_code": code,
            "total_return": is_tri,
            "adjustment": "total_return" if is_tri else "price_index",
            "rows": len(frame),
            "start": str(frame["date"].iloc[0].date()),
            "end": str(frame["date"].iloc[-1].date()),
        },
        source=CSINDEX_TRI_SOURCE,
        fetched_at=entry.fetched_at,
        data_date=str(frame["date"].iloc[-1].date()),
        is_stale=entry.stale_cache,
        from_cache=entry.from_cache,
        stale_cache=entry.stale_cache,
    )


def fetch_live_index_valuation(
    index_code: str,
    *,
    cache_dir: Optional[Path] = None,
    force: bool = False,
    danjuan_provider: Optional[Callable[[], DataResult]] = None,
    choice_provider: Optional[Callable[[], DataResult]] = None,
) -> DataResult:
    """按 `source_registry` 严格调度获取指数估值历史（主源蛋卷实时 → 备用 Choice 手动导出）。"""
    canonical = INDEX_ALIASES.get(str(index_code).strip().upper(), str(index_code).strip().upper())
    meta = DANJUAN_INDEX_META.get(canonical, {})
    choice_code = meta.get("choice_code")

    def _danjuan() -> DataResult:
        res = (
            danjuan_provider()
            if danjuan_provider is not None
            else fetch_danjuan_valuation_history(canonical, cache_dir=cache_dir, force=force)
        )
        if not res.available:
            raise RuntimeError(res.error or "danjuan unavailable")
        return res

    def _choice() -> DataResult:
        if choice_provider is not None:
            res = choice_provider()
        else:
            if not choice_code:
                raise RuntimeError(f"{canonical} 无对应 Choice 备用代码")
            from data_access.market.choice_valuation import fetch_choice_valuation_history

            res = fetch_choice_valuation_history(choice_code)
        if not res.available:
            raise RuntimeError(res.error or "choice unavailable")
        return res

    providers: Dict[str, Callable[[], DataResult]] = {
        DANJUAN_HISTORY_SOURCE: _danjuan,
        "choice_terminal_export": _choice,
    }
    resolution = resolve("live_index_valuation_history", providers, strict_registry=True)
    if not resolution.ok:
        return DataResult.failed(
            f"全部估值源失败: {resolution.error}",
            source="live_index_valuation_scheduler",
            payload={"resolution_trace": resolution.trace()},
        )

    result: DataResult = resolution.value
    return result.with_payload(
        resolved_source_key=resolution.source_key,
        resolution_trace=resolution.trace(),
    )
