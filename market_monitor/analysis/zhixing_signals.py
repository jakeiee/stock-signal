"""金叉/死叉检测与趋势状态判定。

从 market_monitor/analysis/zhixing.py 拆出。
"""
from typing import Dict
from typing import Tuple
import pandas as pd
from market_monitor.analysis.zhixing_indicators import CROSSOVER_THRESHOLD, calculate_zhixing


def detect_crossover(
    short: pd.Series, 
    long: pd.Series,
) -> Tuple[pd.Series, pd.Series]:
    """
    检测金叉和死叉。
    
    Returns:
        (golden_cross, dead_cross) - bool Series
    """
    # 金叉：短期从下往上穿过长期
    golden_cross = (short > long) & (short.shift(1) <= long.shift(1))
    
    # 死叉：短期从上往下穿过长期
    dead_cross = (short < long) & (short.shift(1) >= long.shift(1))
    
    return golden_cross, dead_cross

def generate_signal(df: pd.DataFrame, threshold: float = CROSSOVER_THRESHOLD) -> str:
    """
    生成交易信号。
    
    Args:
        df: 包含知行趋势线指标的DataFrame
        threshold: 交叉判定阈值
    
    Returns:
        信号类型："BUY" / "SELL" / "HOLD"
    """
    if df is None or len(df) < 2:
        return "HOLD"
    
    result = calculate_zhixing(df)
    if result is None:
        return "HOLD"
    
    # 获取最近几天的数据
    recent = result.tail(5)
    
    # 检测金叉/死叉
    golden_cross, dead_cross = detect_crossover(recent["short_trend"], recent["long_trend"])
    
    # 获取最新状态
    latest = result.iloc[-1]
    prev = result.iloc[-2] if len(result) >= 2 else latest
    
    # 金叉信号
    if golden_cross.iloc[-1]:
        return "BUY"
    
    # 死叉信号
    if dead_cross.iloc[-1]:
        return "SELL"
    
    # 多头排列（持有信号）
    if latest["short_trend"] > latest["long_trend"] * (1 + threshold):
        if latest["close"] > latest["short_trend"]:
            return "HOLD_BULL"  # 多头排列，持有
    
    # 空头排列（观望）
    if latest["short_trend"] < latest["long_trend"] * (1 - threshold):
        return "HOLD_BEAR"  # 空头排列
    
    return "HOLD_NEUTRAL"

def get_trend_status(df: pd.DataFrame) -> Dict:
    """
    获取趋势状态详情。
    
    Returns:
        {
            "signal": str,           # 信号 BUY/SELL/HOLD_*
            "short_trend": float,     # 短期趋势线值
            "long_trend": float,      # 多空趋势线值
            "trend_diff_pct": float,  # 差值百分比
            "kdj_k": float,           # K值
            "kdj_d": float,           # D值
            "kdj_j": float,           # J值
            "position": str,           # 排列状态
            "trend_direction": str,    # 趋势方向
        }
    """
    if df is None or len(df) < 114:  # 需要足够的历史数据
        return {"error": "数据不足"}
    
    result = calculate_zhixing(df)
    if result is None:
        return {"error": "计算失败"}
    
    latest = result.iloc[-1]
    prev = result.iloc[-2] if len(result) >= 2 else latest
    
    # 判断排列状态
    if latest["short_trend"] > latest["long_trend"] * 1.01:
        position = "多头排列"
    elif latest["short_trend"] < latest["long_trend"] * 0.99:
        position = "空头排列"
    else:
        position = "纠缠整理"
    
    # 判断趋势方向
    short_slope = (latest["short_trend"] - result.iloc[-5]["short_trend"]) if len(result) >= 5 else 0
    long_slope = (latest["long_trend"] - result.iloc[-5]["long_trend"]) if len(result) >= 5 else 0
    
    if short_slope > 0 and long_slope > 0:
        trend_direction = "上升"
    elif short_slope < 0 and long_slope < 0:
        trend_direction = "下降"
    else:
        trend_direction = "震荡"
    
    return {
        "signal": generate_signal(df),
        "short_trend": round(latest["short_trend"], 3),
        "long_trend": round(latest["long_trend"], 3),
        "trend_diff_pct": round(latest["trend_diff_pct"], 2),
        "kdj_k": round(latest["kdj_k"], 2),
        "kdj_d": round(latest["kdj_d"], 2),
        "kdj_j": round(latest["kdj_j"], 2),
        "position": position,
        "trend_direction": trend_direction,
        "price": round(latest["close"], 2),
        "change_pct": round(latest.get("change_pct", 0), 2),
    }
