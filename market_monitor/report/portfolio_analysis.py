"""持仓报告单只 ETF 分析：指标计算与五级信号。

从 portfolio_professional.py 拆出；指标计算仍以 zhixing 为唯一源。
"""

from typing import Dict

import pandas as pd

from market_monitor.analysis.zhixing import (
    comprehensive_score as _comprehensive_score,
    compute_all_indicators as _compute_indicators,
    get_trend_status as _get_trend_status,
)
from market_monitor.report.portfolio_data import get_index_data


def calculate_technical(df: pd.DataFrame) -> pd.DataFrame:
    """计算技术指标（调用 zhixing 统一入口，向后兼容包装器）"""
    return _compute_indicators(df)

def analyze_etf(etf_code: str, etf_name: str, index_code: str, index_name: str) -> Dict:
    """分析单只ETF（使用 zhixing 统一指标计算和信号系统）"""
    print(f"  [{etf_code}] {etf_name} -> {index_name}")

    # 获取数据
    df = get_index_data(index_code)
    if df.empty:
        return None

    # 计算技术指标（zhixing 统一入口）
    df = calculate_technical(df)
    if len(df) < 60:
        return None

    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else latest

    # 使用 zhixing 五级信号体系
    trend_status = _get_trend_status(df)
    if "error" in trend_status:
        return None
    signal = trend_status["signal"]  # BUY/HOLD_BULL/HOLD_NEUTRAL/HOLD_BEAR/SELL
    position = trend_status["position"]  # 多头排列/空头排列/纠缠整理

    # 综合评分
    score_result = _comprehensive_score(df)
    pattern_score = score_result.get("total_score", 0)
    summary = score_result.get("summary", "")
    reversal_score = score_result.get("reversal_score", 0)
    reversal_detail = score_result.get("reversal_detail", "")

    # 知行趋势线
    short_trend = latest.get("zx_short", 0)
    long_trend = latest.get("zx_long", 0)
    close_price = latest.get("close", 0)

    # 前一天数据（用于计算偏离变化）
    prev_short = prev.get("zx_short", 0)
    prev_close = prev.get("close", 0)

    # 偏离比例（从 DataFrame 直接取）
    close_pct_short = latest.get("close_pct_short", 0) or ((close_price / short_trend) - 1) * 100 if short_trend else 0
    close_pct_long = latest.get("close_pct_long", 0) or ((close_price / long_trend) - 1) * 100 if long_trend else 0
    short_pct_long = latest.get("short_pct_long", 0) or ((short_trend / long_trend) - 1) * 100 if long_trend else 0
    prev_close_pct = ((prev_close / prev_short) - 1) * 100 if prev_short else 0
    close_deviation_change = close_pct_short - prev_close_pct

    # 三线位置 / 均线排列（从 DataFrame 直接取）
    line_position = latest.get("line_position", "三线纠缠")
    ma_pattern = latest.get("ma_pattern", "均线纠缠")

    # 异常量能
    abnormal = []
    price_pos = latest.get("price_pos_60d", 50)
    is_huge = latest.get("vol_ratio", 1) > 3
    if is_huge and price_pos < 30:
        abnormal.append({"type": "底部放巨量", "description": "低位出现巨量，可能预示反转", "severity": "positive"})
    if is_huge and price_pos > 70:
        price_change = latest.get("price_change", 0) * 100
        if price_change < 2:
            abnormal.append({"type": "顶部放量滞涨", "description": f"高位放量但涨幅仅{price_change:.2f}%", "severity": "warning"})
    if not latest.get("vol_match", False) and latest.get("vol_ratio", 1) > 1.2:
        if price_pos > 60 and latest.get("price_change", 0) > 0:
            abnormal.append({"type": "顶背离", "description": "价涨量缩，上涨动力不足", "severity": "warning"})
        elif price_pos < 40 and latest.get("price_change", 0) < 0:
            abnormal.append({"type": "底背离", "description": "价跌量缩，可能企稳", "severity": "positive"})

    return {
        "etf_code": etf_code,
        "etf_name": etf_name,
        "index_code": index_code,
        "index_name": index_name,
        "close": close_price,
        "zx_short": short_trend,
        "zx_long": long_trend,
        "ma5": latest.get("ma5", 0),
        "ma10": latest.get("ma10", 0),
        "ma14": latest.get("ma14", 0),
        "ma20": latest.get("ma20", 0),
        "ma28": latest.get("ma28", 0),
        "ma57": latest.get("ma57", 0),
        "ma60": latest.get("ma60", 0),
        "ma114": latest.get("ma114", 0),
        "kdj_k": latest.get("kdj_k", 0),
        "kdj_d": latest.get("kdj_d", 0),
        "kdj_j": latest.get("kdj_j", 0),
        "macd_diff": latest.get("macd_diff", 0),
        "macd_dea": latest.get("macd_dea", 0),
        "macd_hist": latest.get("macd_hist", 0),
        "rsi14": latest.get("rsi14", 50),
        "vol_ratio": latest.get("vol_ratio", 1),
        "vol_match": latest.get("vol_match", False),
        "price_pos_60d": price_pos,
        "signal": signal,
        "position": position,
        "pattern_score": pattern_score,
        "summary": summary,
        "reversal_score": reversal_score,
        "reversal_detail": reversal_detail,
        "abnormal_signals": abnormal,
        "close_pct_short": close_pct_short,
        "close_pct_long": close_pct_long,
        "short_pct_long": short_pct_long,
        "close_deviation_change": close_deviation_change,
        "line_position": line_position,
        "ma_pattern": ma_pattern,
    }
