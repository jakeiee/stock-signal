"""板块当日截面快照（东方财富 / 申万）。

与 sector.py 的分工：
  sector.py      同花顺板块名称与驱动事件、概念板块历史行情（无当日涨跌幅）
  sector_spot.py 当日截面快照，含涨跌幅与主力净流入

数据源（每项最多两个）：
  板块快照：东方财富 stock_board_change_em
  行业快照：东方财富 stock_board_industry_spot_em → 申万一级
            （sw_index_first_info + index_hist_sw）

返回约定：
  {"rows": [...], "source": str, "fetched_at": str, "data_date": str|None,
   "all_zero": bool, "is_stale": bool, "error": str|None}
  rows 至少含 name 与 change_pct；板块快照额外含 code 与 net_inflow。
  is_stale=True 表示取数失败或疑似非交易日（全部涨跌幅为 0）。
"""

import time
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd

from data_access.contracts import DataResult


def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return default


def _retry(func, tries: int = 3, delay: float = 1.5):
    """东财接口常间歇性限流，附加重试。"""
    last = None
    for i in range(tries):
        try:
            return func()
        except Exception as exc:
            last = exc
            if i < tries - 1:
                time.sleep(delay)
    raise last


def _result(
    rows: List[Dict],
    source: str,
    error: Optional[str] = None,
    data_date: Optional[str] = None,
    all_zero: bool = False,
) -> DataResult:
    payload = {"rows": rows, "all_zero": all_zero}
    if error:
        return DataResult.failed(error, source=source, payload=payload, data_date=data_date)
    return DataResult.ok(payload, source=source, data_date=data_date, is_stale=all_zero)


def fetch_board_change_snapshot(tries: int = 3, delay: float = 1.5) -> DataResult:
    """东方财富板块当日快照（含涨跌幅与主力净流入）。"""
    try:
        import akshare as ak

        df = _retry(ak.stock_board_change_em, tries=tries, delay=delay)
    except Exception as exc:
        return _result([], "none", error=f"stock_board_change_em:{type(exc).__name__}:{exc}")
    if df is None or df.empty:
        return _result([], "none", error="stock_board_change_em empty")

    rows: List[Dict] = []
    all_zero = True
    for _, row in df.iterrows():
        change = _safe_float(row.get("涨跌幅", 0))
        if abs(change) > 0.01:
            all_zero = False
        rows.append({
            "name": str(row.get("板块名称", "")),
            "code": str(row.get("板块代码", "")),
            "change_pct": change,
            "net_inflow": _safe_float(row.get("主力净流入", 0)),
        })
    return _result(rows, "eastmoney stock_board_change_em", all_zero=all_zero)


def fetch_industry_spot_snapshot(tries: int = 3, delay: float = 1.5) -> DataResult:
    """东方财富行业板块当日快照。"""
    try:
        import akshare as ak

        df = _retry(ak.stock_board_industry_spot_em, tries=tries, delay=delay)
    except Exception as exc:
        return _result([], "none", error=f"stock_board_industry_spot_em:{type(exc).__name__}:{exc}")
    if df is None or df.empty:
        return _result([], "none", error="stock_board_industry_spot_em empty")

    rows = [
        {
            "name": str(row.get("板块名称", "")),
            "change_pct": _safe_float(row.get("板块涨跌幅", 0)),
        }
        for _, row in df.iterrows()
    ]
    return _result(rows, "eastmoney stock_board_industry_spot_em")


def fetch_sw_industry_snapshot(tries: int = 2, delay: float = 1.0) -> DataResult:
    """申万一级行业当日涨跌（末两根日线折算）。"""
    try:
        import akshare as ak

        info = _retry(ak.sw_index_first_info, tries=tries, delay=delay)
    except Exception as exc:
        return _result([], "none", error=f"sw_index_first_info:{type(exc).__name__}:{exc}")
    if info is None or info.empty:
        return _result([], "none", error="sw_index_first_info empty")

    rows: List[Dict] = []
    for _, row in info.iterrows():
        code = str(row.get("行业代码", ""))
        name = str(row.get("行业名称", ""))
        change = _sw_change_pct(code, tries, delay)
        if change is None:
            continue
        rows.append({"name": name, "code": code, "change_pct": change})
    if not rows:
        return _result([], "none", error="sw industry history unavailable")
    return _result(rows, "sw 一级行业 index_hist_sw")


def _sw_change_pct(code: str, tries: int, delay: float) -> Optional[float]:
    """单只申万行业指数的当日涨跌幅（%），取不到返回 None。"""
    import akshare as ak

    for symbol in (code, code.replace(".SI", "")):
        try:
            hist = _retry(
                lambda: ak.index_hist_sw(symbol=symbol, period="day"),
                tries=tries,
                delay=delay,
            )
        except Exception:
            continue
        if hist is None or len(hist) < 2:
            continue
        closes = pd.to_numeric(hist["收盘"], errors="coerce")
        prev, cur = closes.iloc[-2], closes.iloc[-1]
        if pd.isna(prev) or pd.isna(cur) or prev == 0:
            continue
        return round((cur / prev - 1) * 100, 2)
    return None


def fetch_industry_snapshot() -> DataResult:
    """行业当日快照：东财 spot 优先，失败回落申万一级。"""
    spot = fetch_industry_spot_snapshot()
    if spot["rows"]:
        return spot
    sw = fetch_sw_industry_snapshot()
    if sw["rows"]:
        return replace(sw, source=f"{sw.source}（东财 spot 失败回落）")
    return _result(
        [],
        "none",
        error=f"industry spot: {spot['error']}; sw: {sw['error']}",
    )
