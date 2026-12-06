"""知行趋势线与 KDJ 等指标计算，含参数常量。

从 market_monitor/analysis/zhixing.py 拆出。
"""
from typing import List
from typing import Tuple
import pandas as pd


SHORT_EMA_PERIOD = 10

LONG_MA_PERIODS = [14, 28, 57, 114]

KDJ_N = 9       # RSV平滑周期

KDJ_M1 = 3      # K线平滑因子

KDJ_M2 = 3      # D线平滑因子

CROSSOVER_THRESHOLD = 0.001  # 金叉/死叉判定阈值（相对变化）

BULLISH_THRESHOLD = 0.01     # 多头排列阈值（短期至少高于长期1%）

def calculate_short_trend(close: pd.Series, period: int = SHORT_EMA_PERIOD) -> pd.Series:
    """
    计算短期趋势线：双重EMA
    
    Formula: EMA(EMA(C, period), period)
    
    Args:
        close: 收盘价序列
        period: EMA周期，默认10
    
    Returns:
        短期趋势线序列
    """
    # 第一层EMA
    ema1 = close.ewm(span=period, adjust=False).mean()
    # 第二层EMA
    ema2 = ema1.ewm(span=period, adjust=False).mean()
    return ema2

def calculate_long_trend(
    close: pd.Series,
    periods: List[int] = LONG_MA_PERIODS,
) -> pd.Series:
    """
    计算多空趋势线：4周期均线平均
    
    Formula: (MA(C,14) + MA(C,28) + MA(C,57) + MA(C,114)) / 4
    
    Args:
        close: 收盘价序列
        periods: 均线周期列表，默认 [14, 28, 57, 114]
    
    Returns:
        多空趋势线序列
    """
    ma_sum = pd.Series(0.0, index=close.index)
    
    for p in periods:
        ma_sum += close.rolling(window=p, min_periods=1).mean()
    
    return ma_sum / len(periods)

def calculate_kdj(high: pd.Series, low: pd.Series, close: pd.Series, 
                   n: int = KDJ_N, m1: int = KDJ_M1, m2: int = KDJ_M2) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """
    计算KDJ指标。
    
    Args:
        high: 最高价序列
        low: 最低价序列
        close: 收盘价序列
        n: RSV平滑周期
        m1: K线平滑因子
        m2: D线平滑因子
    
    Returns:
        (K, D, J) 三条线序列
    """
    # 计算RSV
    lowest_low = low.rolling(window=n, min_periods=1).min()
    highest_high = high.rolling(window=n, min_periods=1).max()
    
    rsv = (close - lowest_low) / (highest_high - lowest_low + 1e-10) * 100
    
    # 计算K、D、J
    k = rsv.ewm(alpha=1/m1, adjust=False).mean()
    d = k.ewm(alpha=1/m2, adjust=False).mean()
    j = 3 * k - 2 * d
    
    return k, d, j

def calculate_zhixing(df: pd.DataFrame) -> pd.DataFrame:
    """
    计算完整的知行趋势线指标。
    
    Args:
        df: 包含 high/low/close 列的DataFrame
    
    Returns:
        添加了知行趋势线指标的DataFrame
    """
    if df is None or df.empty:
        return df
    
    result = df.copy()
    
    # 计算短期趋势线（双重EMA）
    result["short_trend"] = calculate_short_trend(result["close"])
    
    # 计算多空趋势线（4周期MA平均）
    result["long_trend"] = calculate_long_trend(result["close"])
    
    # 计算KDJ
    k, d, j = calculate_kdj(result["high"], result["low"], result["close"])
    result["kdj_k"] = k
    result["kdj_d"] = d
    result["kdj_j"] = j
    
    # 计算趋势差值（短期 - 长期）
    result["trend_diff"] = result["short_trend"] - result["long_trend"]
    result["trend_diff_pct"] = result["trend_diff"] / result["long_trend"] * 100
    
    # 计算状态标志
    result["bullish"] = result["short_trend"] > result["long_trend"] * (1 + BULLISH_THRESHOLD)
    
    return result

def compute_all_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """
    一站式技术指标计算 — 唯一的统一入口。
    
    供 portfolio_professional.py 等模块调用，替代其内嵌的 calculate_technical()。
    整合了知行趋势线、全部均线、KDJ、MACD、RSI、成交量分析、价格位置等所有指标。
    
    Args:
        df: 包含 date/open/high/low/close/volume 的标准化DataFrame
    
    Returns:
        附加了全部技术指标列的DataFrame，字段包括:
        - 均线: ma5, ma10, ma14, ma20, ma28, ma57, ma60, ma114
        - 知行趋势线: zx_short, zx_long (等同于 short_trend/long_trend)
        - KDJ: kdj_k, kdj_d, kdj_j
        - MACD: macd_diff, macd_dea, macd_hist
        - RSI: rsi14
        - 成交量: ma_vol_5, ma_vol_60, vol_ratio, vol_match
        - 价格位置: price_pos_60d
        - 偏离比例: close_pct_short, close_pct_long, short_pct_long
        - 三线位置: line_position (收盘/白线/黄线关系描述)
        - 均线排列: ma_pattern
    """
    if df is None or len(df) < 60:
        return df
    
    result = df.copy()
    close = result["close"]
    
    # ── 均线 ────────────────────────────────────────────────
    for p in [5, 10, 14, 20, 28, 57, 60, 114]:
        result[f"ma{p}"] = close.rolling(window=p, min_periods=1).mean()
    
    # ── 知行趋势线 ──────────────────────────────────────────
    ema10 = close.ewm(span=10, adjust=False).mean()
    result["zx_short"] = ema10.ewm(span=10, adjust=False).mean()
    result["zx_long"] = (result["ma14"] + result["ma28"] + result["ma57"] + result["ma114"]) / 4
    
    # ── KDJ ─────────────────────────────────────────────────
    low14 = result["low"].rolling(window=9, min_periods=1).min()
    high14 = result["high"].rolling(window=9, min_periods=1).max()
    diff = (high14 - low14).replace(0, 0.001)
    rsv = ((close - low14) / diff * 100).fillna(50)
    result["kdj_k"] = rsv.ewm(alpha=1/3, adjust=False).mean()
    result["kdj_d"] = result["kdj_k"].ewm(alpha=1/3, adjust=False).mean()
    result["kdj_j"] = 3 * result["kdj_k"] - 2 * result["kdj_d"]
    
    # ── MACD ─────────────────────────────────────────────────
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    result["macd_diff"] = ema12 - ema26
    result["macd_dea"] = result["macd_diff"].ewm(span=9, adjust=False).mean()
    result["macd_hist"] = (result["macd_diff"] - result["macd_dea"]) * 2
    
    # ── RSI ──────────────────────────────────────────────────
    delta = close.diff()
    gain = delta.where(delta > 0, 0)
    loss = (-delta).where(delta < 0, 0)
    avg_gain = gain.rolling(window=14, min_periods=1).mean()
    avg_loss = loss.rolling(window=14, min_periods=1).mean()
    rs = avg_gain / avg_loss.replace(0, 0.001)
    result["rsi14"] = 100 - (100 / (1 + rs))
    
    # ── 成交量分析 ────────────────────────────────────────────
    result["ma_vol_5"] = result.get("volume", pd.Series(0, index=result.index)).rolling(window=5, min_periods=1).mean()
    result["ma_vol_60"] = result.get("volume", pd.Series(0, index=result.index)).rolling(window=60, min_periods=1).mean()
    result["vol_ratio"] = result.get("volume", pd.Series(0, index=result.index)) / result["ma_vol_5"].shift(1).replace(0, 1)
    result["price_change"] = close.pct_change()
    result["vol_match"] = (
        ((result["price_change"] > 0) & (result["vol_ratio"] > 1.0)) |
        ((result["price_change"] < 0) & (result["vol_ratio"] < 1.0))
    )
    
    # ── 价格位置 ──────────────────────────────────────────────
    rolling_high = close.rolling(window=60, min_periods=20).max()
    rolling_low = close.rolling(window=60, min_periods=20).min()
    result["price_pos_60d"] = (close - rolling_low) / (rolling_high - rolling_low).replace(0, 1) * 100
    
    # ── 偏离比例 ──────────────────────────────────────────────
    result["close_pct_short"] = ((close / result["zx_short"]) - 1) * 100
    result["close_pct_long"] = ((close / result["zx_long"]) - 1) * 100
    result["short_pct_long"] = ((result["zx_short"] / result["zx_long"]) - 1) * 100
    
    # ── 三线位置 ──────────────────────────────────────────────
    def _line_position(row):
        c = row["close"]; s = row["zx_short"]; l = row["zx_long"]
        if c > s > l: return "收盘>白线>黄线（三线多头）"
        elif s > c > l: return "白线>收盘>黄线（偏弱反弹）"
        elif c > l > s: return "收盘>黄线>白线（反弹整理）"
        elif l > s > c: return "黄线>白线>收盘（空头排列）"
        elif l > c > s: return "黄线>收盘>白线（弱势）"
        elif s > l > c: return "白线>黄线>收盘（偏弱）"
        else: return "三线纠缠"
    result["line_position"] = result.apply(_line_position, axis=1)
    
    # ── 均线排列 ──────────────────────────────────────────────
    def _ma_pattern(row):
        if row.get("ma5",0) > row.get("ma10",0) > row.get("ma20",0) > row.get("ma60",0):
            return "多头排列（强势上涨）"
        elif row.get("ma5",0) < row.get("ma10",0) < row.get("ma20",0) < row.get("ma60",0):
            return "空头排列（弱势下跌）"
        elif row.get("ma5",0) > row.get("ma20",0) and row.get("ma10",0) > row.get("ma20",0):
            return "偏多整理"
        elif row.get("ma5",0) < row.get("ma20",0) and row.get("ma10",0) < row.get("ma20",0):
            return "偏空整理"
        else:
            return "均线纠缠"
    result["ma_pattern"] = result.apply(_ma_pattern, axis=1)
    
    return result
