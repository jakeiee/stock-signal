"""
L1 数据适配层 — 统一行情源（绕开东财限流）。

设计目标（呼应 stock-signal 蓝图 L1 层）：
  1. 优先级：新浪源（周末可用，返回「最近交易日」快照） > 东财源（限流时兜底）。
  2. 每个取数都返回结构化元数据：{df, source, data_date, is_stale, error}，
     使上层信号可「追踪数据来源 / 数据延迟」，满足「可追踪可预测」。
  3. 板块历史：优先映射到新浪「中证行业指数」；映射不到再回东财行业历史。

已验证可用源（2026-07-11 周六实测）：
  - 新浪 stock_zh_index_daily：sh000001/sz399001/sh000300/sz399006(创业板指)
    /sh000688(科创50)/sh000905/sh000016(上证50)/sh000015(红利指数)
    /sh000823(中证有色)/sh000935(中证信息)/sh000932(中证消费)/sh000827(中证农业)
    —— 均末日 2026-07-10（周五），周末照常返回。
  - 新浪 stock_zh_a_daily：个股（含 amount），ETF 当前被限流。
  - 东财 bond_zh_us_rate / spot_golden_benchmark_sge / stock_board_change_em：
    周末可用。

注意：新浪指数日线 **无 amount（成交额）列**，仅 volume（手）。
    但成交量分水岭信号的正统口径是「全市场成交额（亿元）」，由独立接口
    get_market_turnover（中证全指 000985，中证官网直拉）提供，不依赖新浪。
    博主「3.5万亿成交」即指该口径，故 volume_pivot 直接复用此源。
"""

from datetime import datetime
from typing import Dict, Any, Optional

import pandas as pd
import numpy as np

# 数据延迟超过该天数视为 stale（非交易日容忍度放宽到 5 天）
STALE_DAYS = 5


def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return default


def _normalize(df: pd.DataFrame, date_col: str = "date", has_amount: bool = False) -> pd.DataFrame:
    """把不同源的 DataFrame 标准化为统一列：date/open/high/low/close/volume/amount/change_pct。"""
    df = df.copy()
    df = df.rename(columns={
        date_col: "date",
        "开盘": "open", "open": "open",
        "最高": "high", "high": "high",
        "最低": "low", "low": "low",
        "收盘": "close", "close": "close",
        "成交量": "volume", "volume": "volume",
        "成交额": "amount", "amount": "amount",
    })
    keep = [c for c in ["date", "open", "high", "low", "close", "volume", "amount"] if c in df.columns]
    df = df[keep]
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").reset_index(drop=True)
    for c in ["open", "high", "low", "close", "volume"]:
        if c in df.columns:
            df[c] = df[c].astype(float)
    if "amount" not in df.columns:
        df["amount"] = np.nan
    df["amount"] = df["amount"].astype(float)
    df["change_pct"] = df["close"].pct_change() * 100
    return df


def _stale_flag(data_date: Optional[str]) -> bool:
    if data_date is None:
        return True
    try:
        return (datetime.now() - pd.to_datetime(data_date)).days > STALE_DAYS
    except Exception:
        return True


def get_index_daily(symbol: str, days: int = 250) -> Dict[str, Any]:
    """
    获取指数日线。优先新浪，东财兜底。

    Args:
        symbol: 新浪指数代码（如 sh000001, sz399006, sh000823...）或东财代码
        days: 返回最近 N 天

    Returns:
        {df, source, data_date, is_stale, error}
    """
    # 1) 新浪源（周末可用）
    try:
        import akshare as ak
        df = ak.stock_zh_index_daily(symbol=symbol)
        if df is None or df.empty:
            raise RuntimeError("sina empty")
        df = _normalize(df)
        dd = df["date"].iloc[-1]
        return {
            "df": df.tail(days), "source": "sina",
            "data_date": str(dd.date()), "is_stale": _stale_flag(str(dd.date())),
            "error": None,
        }
    except Exception as se:
        # 2) 东财兜底（限流时可能失败）
        try:
            import akshare as ak
            df = ak.stock_zh_index_daily_em(symbol=symbol)
            if df is None or df.empty:
                raise RuntimeError("em empty")
            df = _normalize(df, has_amount=True)
            dd = df["date"].iloc[-1]
            return {
                "df": df.tail(days), "source": "eastmoney-em",
                "data_date": str(dd.date()), "is_stale": _stale_flag(str(dd.date())),
                "error": None,
            }
        except Exception as ee:
            return {
                "df": pd.DataFrame(), "source": "none", "data_date": None,
                "is_stale": True, "error": f"sina:{type(se).__name__}; em:{type(ee).__name__}",
            }


def get_stock_daily(symbol: str, days: int = 250) -> Dict[str, Any]:
    """新浪个股/ETF 日线（含 amount）。用作板块/行业替代源。"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_daily(symbol=symbol, adjust="qfq")
        if df is None or df.empty:
            raise RuntimeError("empty")
        df = _normalize(df, has_amount=True)
        dd = df["date"].iloc[-1]
        return {
            "df": df.tail(days), "source": "sina",
            "data_date": str(dd.date()), "is_stale": _stale_flag(str(dd.date())),
            "error": None,
        }
    except Exception as e:
        return {
            "df": pd.DataFrame(), "source": "none", "data_date": None,
            "is_stale": True, "error": f"sina:{type(e).__name__}",
        }


# ── 申万行业代码 → 新浪可替代指数（风格割裂 / 加速预警用）────────────────────
SW_TO_SINA = {
    "801080": "sz399006",   # 申万电子 → 创业板指（成长侧）
    "801081": "sh000688",   # 申万半导体 → 科创50（半导体重）
    "801780": "sh000015",   # 申万银行 → 红利指数（价值侧）
}

# ── 板块名称 → 新浪中证行业指数（黄金坑 / 独苗历史用）──────────────────────────
# 键为子串，命中即映射。仅收录已验证「周末可用且当前」的中证指数。
SECTOR_INDEX_MAP = {
    "有色": "sh000823",     # 中证有色
    "金属": "sh000823",
    "半导体": "sh000935",   # 中证信息
    "科技": "sh000935",
    "电子": "sh000935",
    "信息": "sh000935",
    "消费": "sh000932",     # 中证主要消费
    "农业": "sh000827",     # 中证农业
    "军工": "sh000935",     # 近似（无独立可用军工指数）
}


def resolve_index_symbol(symbol: str) -> str:
    """把申万代码映射为可用新浪指数代码，否则原样返回。"""
    return SW_TO_SINA.get(symbol, symbol)


def get_sector_daily(sector_name: str, days: int = 250) -> Dict[str, Any]:
    """
    板块日线：优先映射到新浪「中证行业指数」；否则东财行业历史兜底。

    Args:
        sector_name: 板块名称（如「有色金属」「半导体」）
        days: 回溯天数

    Returns:
        {df, source, data_date, is_stale, error, resolved_code}
    """
    code = None
    for key, val in SECTOR_INDEX_MAP.items():
        if key in sector_name:
            code = val
            break
    if code:
        res = get_index_daily(code, days)
        res["resolved_code"] = code
        return res
    # 兜底：东财行业历史（限流时可能失败）
    try:
        import akshare as ak
        df = ak.stock_board_industry_hist_em(symbol=sector_name, period="日k", adjust="qfq")
        if df is None or df.empty:
            raise RuntimeError("em industry empty")
        df = _normalize(df, date_col="日期", has_amount=True)
        dd = df["date"].iloc[-1]
        return {
            "df": df.tail(days), "source": "eastmoney-em",
            "data_date": str(dd.date()), "is_stale": _stale_flag(str(dd.date())),
            "error": None, "resolved_code": None,
        }
    except Exception as e:
        return {
            "df": pd.DataFrame(), "source": "none", "data_date": None,
            "is_stale": True, "error": f"sector:{type(e).__name__}", "resolved_code": None,
        }


def get_market_turnover(days: int = 30) -> Dict[str, Any]:
    """
    全市场成交额（亿元）——数据源：中证全指 000985，直接从中证官网拉（非东财，周末可用）。

    这是成交量分水岭信号的「正统」数据源：博主说的「3.5万亿成交」就是全市场成交额，
    与 STATE_DEFINITIONS 里的「万亿」原话口径完全一致。返回时间序列可算 MA20 / 量比。

    复用项目已接入的 protected_data_sources.capital._csindex_ohlcv，不重复造轮子。

    Returns:
        {df, source, data_date, is_stale, error}
        df columns: date, turnover(亿元), ma20_turnover, volume_ratio
    """
    try:
        from protected_data_sources.capital import _csindex_ohlcv
        df = _csindex_ohlcv("000985", days=days + 20)
    except Exception as e:
        return {
            "df": pd.DataFrame(), "source": "none", "data_date": None,
            "is_stale": True, "error": f"csindex:{type(e).__name__}:{e}",
        }
    if df is None or df.empty:
        return {
            "df": pd.DataFrame(), "source": "none", "data_date": None,
            "is_stale": True, "error": "csindex empty",
        }
    df = df.copy()
    df["turnover"] = df["turnover"].astype(float)
    df = df.sort_values("date").reset_index(drop=True)
    df = df.tail(days).reset_index(drop=True)
    df["ma20_turnover"] = df["turnover"].rolling(
        window=min(20, len(df)), min_periods=1
    ).mean()
    df["volume_ratio"] = df["turnover"] / df["ma20_turnover"].replace(0, 1)
    dd = df["date"].iloc[-1]
    return {
        "df": df[["date", "turnover", "ma20_turnover", "volume_ratio"]],
        "source": "csindex(中证全指)",
        "data_date": str(dd),
        "is_stale": _stale_flag(str(dd)),
        "error": None,
    }
