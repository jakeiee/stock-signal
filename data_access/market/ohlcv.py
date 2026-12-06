"""统一 OHLCV provider：个股、场内 ETF 与 xalpha 指数。

背景：etf_history.PublicEtfHistory 与 index_total_return.XalphaIndexHistory
只保留 date/close 两列，无法满足知行趋势线与 KDJ 对 OHLC+volume 的需求；
index_analysis.fetch_index_history 又不识别 ZZ/GZ/HK/YH 等 xalpha 前缀码。
本模块提供全字段 OHLCV，并统一来源与时效元数据。

返回约定：
  {"df": DataFrame[date, open, high, low, close, volume...], "source": str,
   "fetched_at": str, "data_date": str|None, "is_stale": bool,
   "missing_fields": [str], "error": str|None}
  取数失败时 df 为空 DataFrame，error 记录原因，绝不伪造数据。
"""

import contextlib
import io
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

STALE_DAYS = 5
_DEFAULT_LOOKBACK_DAYS = 730

_RENAME = {
    "日期": "date",
    "开盘": "open",
    "收盘": "close",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
    "成交额": "turnover",
    "振幅": "amplitude",
    "涨跌幅": "change_pct",
    "涨跌额": "change",
    "换手率": "turnover_rate",
}
_OHLC = ["open", "high", "low", "close"]


def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return default


def _stale_flag(data_date: Optional[str]) -> bool:
    if not data_date:
        return True
    try:
        return (datetime.now() - pd.to_datetime(data_date)).days > STALE_DAYS
    except Exception:
        return True


def _result(df: pd.DataFrame, source: str, error: Optional[str] = None) -> Dict[str, Any]:
    if df is None or df.empty:
        return {
            "df": pd.DataFrame(), "source": source, "fetched_at": datetime.now().isoformat(),
            "data_date": None, "is_stale": True, "missing_fields": list(_OHLC), "error": error,
        }
    data_date = str(pd.to_datetime(df["date"].iloc[-1]).date())
    missing = [c for c in _OHLC if c not in df.columns or df[c].isna().all()]
    return {
        "df": df.reset_index(drop=True), "source": source, "fetched_at": datetime.now().isoformat(),
        "data_date": data_date, "is_stale": _stale_flag(data_date),
        "missing_fields": missing, "error": error,
    }


def _date_range(start_date: Optional[str], end_date: Optional[str]) -> tuple:
    end = (end_date or datetime.now().strftime("%Y%m%d")).replace("-", "")
    start = (
        start_date.replace("-", "")
        if start_date
        else (datetime.now() - timedelta(days=_DEFAULT_LOOKBACK_DAYS)).strftime("%Y%m%d")
    )
    return start, end


def _normalize_em(df: pd.DataFrame) -> pd.DataFrame:
    df = df.rename(columns=_RENAME).copy()
    df["date"] = pd.to_datetime(df["date"])
    for column in _OHLC + ["volume"]:
        if column in df.columns:
            df[column] = pd.to_numeric(df[column], errors="coerce")
    return df.sort_values("date").reset_index(drop=True)


def _stock_symbol(code: str) -> str:
    """把 6 位代码或带后缀代码归一为东财要求的 6 位符号。"""
    return code.replace(".SH", "").replace(".SZ", "").replace(".BJ", "")


def fetch_stock_ohlcv(
    code: str,
    period: str = "daily",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    adjust: str = "qfq",
) -> Dict[str, Any]:
    """个股日线 OHLCV（东方财富 stock_zh_a_hist）。"""
    start, end = _date_range(start_date, end_date)
    try:
        import akshare as ak

        df = ak.stock_zh_a_hist(
            symbol=_stock_symbol(code), period=period,
            start_date=start, end_date=end, adjust=adjust,
        )
    except Exception as exc:
        return _result(pd.DataFrame(), "none", f"stock_zh_a_hist:{type(exc).__name__}:{exc}")
    if df is None or df.empty:
        return _result(pd.DataFrame(), "none", f"stock_zh_a_hist empty for {code}")
    return _result(_normalize_em(df), f"eastmoney stock_zh_a_hist(adjust={adjust or 'none'})")


def fetch_etf_ohlcv(
    code: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    adjust: str = "qfq",
) -> Dict[str, Any]:
    """场内 ETF 日线 OHLCV（东方财富 fund_etf_hist_em）。"""
    start, end = _date_range(start_date, end_date)
    try:
        import akshare as ak

        df = ak.fund_etf_hist_em(
            symbol=code, period="daily", start_date=start, end_date=end, adjust=adjust,
        )
    except Exception as exc:
        return _result(pd.DataFrame(), "none", f"fund_etf_hist_em:{type(exc).__name__}:{exc}")
    if df is None or df.empty:
        return _result(pd.DataFrame(), "none", f"fund_etf_hist_em empty for {code}")
    return _result(_normalize_em(df), f"eastmoney fund_etf_hist_em(adjust={adjust or 'none'})")


def _xalpha_frame(info, start: str) -> pd.DataFrame:
    """从 xalpha indexinfo 对象取价格表，兼容 price 与 history 两种入口。"""
    frame = getattr(info, "price", None)
    if frame is None or frame.empty:
        frame = info.history(start=start)
    if frame is None or frame.empty:
        return pd.DataFrame()
    frame = frame.copy()
    if "date" not in frame.columns:
        frame = frame.reset_index()
    frame.columns = [str(c).lower() for c in frame.columns]
    frame["date"] = pd.to_datetime(frame["date"])
    return frame


def fetch_index_ohlcv(
    xa_code: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    """xalpha 指数日线 OHLCV，兼容 ZZ/GZ/HK/SH/SZ/YH 前缀。

    缺失的 OHLC 字段不伪造：保留 NaN 并在 missing_fields 中声明，
    由业务层决定是否降级（例如以 close 填充并标注口径）。
    """
    start, end = _date_range(start_date, end_date)
    try:
        import xalpha as xa

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            info = xa.indexinfo(code=xa_code)
            frame = _xalpha_frame(info, start)
    except ImportError:
        return _result(pd.DataFrame(), "none", "xalpha 未安装")
    except Exception as exc:
        return _result(pd.DataFrame(), "none", f"xalpha indexinfo:{type(exc).__name__}:{exc}")
    if frame.empty:
        return _result(pd.DataFrame(), "none", f"xalpha indexinfo empty for {xa_code}")

    start_dt = pd.to_datetime(start[:8])
    end_dt = pd.to_datetime(end[:8])
    frame = frame[(frame["date"] >= start_dt) & (frame["date"] <= end_dt)]
    if frame.empty:
        return _result(pd.DataFrame(), "none", f"xalpha {xa_code} 在区间内无数据")

    columns: List[str] = ["date"]
    for column in _OHLC + ["volume"]:
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
            columns.append(column)
    return _result(
        frame[columns].sort_values("date").reset_index(drop=True),
        f"xalpha indexinfo({xa_code})",
    )
