"""跨资产验证数据：中美 10 年期国债收益率与黄金当日涨跌。

数据源（每项最多两个）：
  中美国债收益率：akshare bond_zh_us_rate（同一接口返回两国 10Y）
  黄金：akshare futures_foreign_hist（COMEX）→ spot_golden_benchmark_sge（上海金）

本模块只负责取数与标准化。收益率变动折算 bp、近似债券价格变动（久期假设）
属于投资判断，保留在业务层。

返回约定：
  {"available": bool, "source": str, "error": str|None, "fetched_at": str,
   "data_date": str, ...}
"""

from datetime import datetime
from typing import Any, Dict, Optional

import pandas as pd

_US_COL = "美国国债收益率10年"
_CN_COL = "中国国债收益率10年"


def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return default


def _meta(source: str, error: Optional[str] = None) -> Dict[str, Any]:
    return {
        "available": error is None,
        "source": source,
        "error": error,
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_date": "",
    }


def fetch_cn_us_10y() -> Dict[str, Any]:
    """中美 10 年期国债收益率及前值。

    Returns:
        {"available", "source", "error", "fetched_at", "data_date",
         "us": {"yield_pct", "prev_yield_pct"},
         "cn": {"yield_pct", "prev_yield_pct"},
         "spread_pct"}
    """
    try:
        import akshare as ak

        df = ak.bond_zh_us_rate()
    except ImportError:
        return _meta("none", "akshare 未安装")
    except Exception as exc:
        return _meta("none", f"{type(exc).__name__}: {exc}")

    if df is None or df.empty:
        return _meta("none", "无数据")

    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) > 1 else latest
    us_cur = _safe_float(latest.get(_US_COL, 0))
    cn_cur = _safe_float(latest.get(_CN_COL, 0))
    result = _meta("akshare bond_zh_us_rate")
    result["data_date"] = str(latest.get("日期", "")) if "日期" in df.columns else ""
    result["us"] = {"yield_pct": us_cur, "prev_yield_pct": _safe_float(prev.get(_US_COL, 0))}
    result["cn"] = {"yield_pct": cn_cur, "prev_yield_pct": _safe_float(prev.get(_CN_COL, 0))}
    result["spread_pct"] = us_cur - cn_cur
    return result


def _gold_close_column(df: pd.DataFrame) -> Optional[str]:
    for column in ("收盘价", "close", "latest_price"):
        if column in df.columns:
            return column
    return None


def fetch_gold_daily_change() -> Dict[str, Any]:
    """黄金当日涨跌（COMEX 优先，失败回落上海金现货）。

    Returns:
        {"available", "source", "error", "fetched_at", "data_date",
         "current_price", "prev_price", "change_pct"}
    """
    frames = []
    try:
        import akshare as ak

        for symbol in ("黄金", "COMEX黄金"):
            try:
                frames.append((f"COMEX黄金({symbol})", ak.futures_foreign_hist(symbol=symbol)))
            except Exception:
                continue
        if not any(frame is not None and not frame.empty for _, frame in frames):
            frames.append(("上海金现货", ak.spot_golden_benchmark_sge()))
    except ImportError:
        return _meta("none", "akshare 未安装")
    except Exception as exc:
        return _meta("none", f"{type(exc).__name__}: {exc}")

    for source, df in frames:
        if df is None or df.empty:
            continue
        column = _gold_close_column(df)
        if column is None:
            continue
        latest = _safe_float(df[column].iloc[-1])
        prev = _safe_float(df[column].iloc[-2]) if len(df) > 1 else latest
        change = ((latest - prev) / prev * 100) if prev > 0 else 0.0
        result = _meta(source)
        result["data_date"] = str(df.iloc[-1].get("date", df.iloc[-1].get("日期", "")))
        result["current_price"] = round(latest, 2)
        result["prev_price"] = round(prev, 2)
        result["change_pct"] = round(change, 2)
        return result

    return _meta("none", "无数据或无法识别价格列")
