"""知行分析的数据获取入口（已下沉 data_access.market.ohlcv）。

从 market_monitor/analysis/zhixing.py 拆出。
"""
from typing import Optional
import numpy as np
import pandas as pd


def fetch_stock_history(
    code: str,
    period: str = "daily",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    adjust: str = "qfq",
) -> Optional[pd.DataFrame]:
    """
    获取个股历史数据（取数下沉到 data_access.market.ohlcv）。

    Args:
        code: 股票代码，如 "000001" 或 "000001.SZ"
        period: 数据周期，"daily"/"weekly"/"monthly"
        start_date: 开始日期 "YYYY-MM-DD"
        end_date: 结束日期 "YYYY-MM-DD"
        adjust: 复权方式，"qfq"(前复权)/"hfq"(后复权)/""(不复权)

    Returns:
        DataFrame，包含 date/open/high/low/close/volume 等字段；取不到返回 None
    """
    from data_access.market.ohlcv import fetch_stock_ohlcv

    res = fetch_stock_ohlcv(
        code, period=period, start_date=start_date, end_date=end_date, adjust=adjust,
    )
    df = res.get("df")
    if df is None or df.empty:
        print(f"[知行趋势线] 获取股票 {code} 历史数据失败: {res.get('error')}")
        return None
    return df

def fetch_etf_history(
    code: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Optional[pd.DataFrame]:
    """
    获取ETF历史数据（取数下沉到 data_access.market.ohlcv，前复权）。

    Args:
        code: ETF代码，如 "510300"
        start_date: 开始日期 "YYYY-MM-DD"
        end_date: 结束日期 "YYYY-MM-DD"

    Returns:
        DataFrame，包含 date/open/high/low/close/volume 等字段；取不到返回 None
    """
    from data_access.market.ohlcv import fetch_etf_ohlcv

    res = fetch_etf_ohlcv(code, start_date=start_date, end_date=end_date, adjust="qfq")
    df = res.get("df")
    if df is None or df.empty:
        print(f"[知行趋势线] 获取ETF {code} 历史数据失败: {res.get('error')}")
        return None
    return df

def fetch_index_history_xalpha(
    xa_code: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Optional[pd.DataFrame]:
    """
    通过 xalpha 获取指数历史数据（取数下沉到 data_access.market.ohlcv）。

    xalpha 指数代码格式：
        A股中证: ZZ930601
        港股: HKHSTECH, HKHSIII
        深证: SZ399673
        上证: SH000688
        国证: GZ987018

    数据层不伪造缺失字段：若上游只提供 close，此处按既有口径用 close 填充
    open/high/low 以便 KDJ 可计算（结果退化为中性 K=D=J=50），并打印口径提示。

    Args:
        xa_code: xalpha 指数代码
        start_date: 开始日期 "YYYYMMDD" 或 "YYYY-MM-DD"
        end_date: 结束日期

    Returns:
        DataFrame，包含 date/open/high/low/close(/volume) 字段；取不到返回 None
    """
    from data_access.market.ohlcv import fetch_index_ohlcv

    res = fetch_index_ohlcv(xa_code, start_date=start_date, end_date=end_date)
    df = res.get("df")
    if df is None or df.empty:
        print(f"[知行趋势线] 获取指数 {xa_code} 历史数据失败: {res.get('error')}")
        return None

    filled = []
    for col in ["open", "high", "low"]:
        if col not in df.columns:
            df[col] = np.nan
        if df[col].isna().all() or df[col].isna().sum() > len(df) * 0.5:
            df[col] = df["close"]
            filled.append(col)
    if filled:
        print(f"[知行趋势线] {xa_code} 缺失 {filled}，已用 close 填充（KDJ 退化为中性）")

    columns = ["date", "open", "high", "low", "close"]
    if "volume" in df.columns:
        columns.append("volume")
    return df[columns].sort_values("date").reset_index(drop=True)
