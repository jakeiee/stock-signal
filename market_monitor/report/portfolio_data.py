"""持仓报告数据准备：指数行情、实时报价与累计净值。

从 portfolio_professional.py 拆出，取数统一经 data_access。
"""

import pandas as pd


def get_index_data(index_code_xalpha: str) -> pd.DataFrame:
    """获取指数历史数据（取数下沉到 data_access.market.ohlcv）。"""
    from data_access.market.ohlcv import fetch_index_ohlcv

    res = fetch_index_ohlcv(index_code_xalpha)
    df = res.get("df")
    if df is None or df.empty:
        print(f"  [错误] 获取 {index_code_xalpha} 数据失败: {res.get('error')}")
        return pd.DataFrame()

    df = df.copy()
    # 补全缺失列（上游只提供 close 时以 close 填充，KDJ 将退化为中性）
    for col in ["high", "low", "open"]:
        if col not in df.columns:
            df[col] = df["close"]
    if "volume" not in df.columns:
        df["volume"] = 0.0
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)

def get_realtime_price(codes: list) -> dict:
    """获取ETF实时价格（取数下沉到 data_access.market.realtime）。"""
    from data_access.market.realtime import fetch_etf_realtime_prices

    res = fetch_etf_realtime_prices(codes)
    prices = res.get("prices") or {}
    if not prices:
        print(f"  [警告] 实时价格获取失败: {res.get('error')}")
    elif res.get("missing"):
        print(f"  [警告] 以下ETF无有效报价: {', '.join(res['missing'])}")
    return prices

def get_etf_nav(code: str) -> tuple:
    """获取ETF最新累计净值与日期（仅作参考展示）。

    口径说明：data_access.market.etf_history.PublicFundTotalValue 提供**累计净值**
    （单位净值 + 累计分红），与原 xalpha FundInfo 的单位净值口径不同。
    本函数不参与市值与盈亏计算（市值使用实时价），仅用于展示。
    """
    from pathlib import Path
    from data_access.market.etf_history import PublicFundTotalValue

    try:
        cache_dir = Path(__file__).resolve().parents[2] / "data" / "history" / "fund_total_value"
        result = PublicFundTotalValue(cache_dir).fetch(code)
        frame = result.frame
        if frame is None or frame.empty:
            return 0.0, None
        latest = frame.iloc[-1]
        return float(latest["close"]), str(pd.to_datetime(latest["date"]).date())
    except Exception as e:
        print(f"  [警告] 获取 {code} 净值失败: {e}")
        return 0.0, None
