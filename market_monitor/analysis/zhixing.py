"""知行趋势线分析门面。

按职责拆分到 zhixing_data / zhixing_indicators / zhixing_signals /
zhixing_screening / zhixing_scoring，此处统一导出，调用方导入方式不变。
"""
from market_monitor.analysis.zhixing_data import (
    fetch_etf_history,
    fetch_index_history_xalpha,
    fetch_stock_history,
)
from market_monitor.analysis.zhixing_indicators import (
    BULLISH_THRESHOLD,
    CROSSOVER_THRESHOLD,
    KDJ_M1,
    KDJ_M2,
    KDJ_N,
    LONG_MA_PERIODS,
    SHORT_EMA_PERIOD,
    calculate_kdj,
    calculate_long_trend,
    calculate_short_trend,
    calculate_zhixing,
    compute_all_indicators,
)
from market_monitor.analysis.zhixing_signals import (
    detect_crossover,
    generate_signal,
    get_trend_status,
)
from market_monitor.analysis.zhixing_screening import (
    analyze_positions,
    analyze_stock,
    analyze_stocks,
    generate_recommendations,
    screen_bullish,
    screen_by_signal,
)
from market_monitor.analysis.zhixing_scoring import (
    analyze_position_with_score,
    analyze_positions_with_scores,
    comprehensive_score,
)

__all__ = [
    "BULLISH_THRESHOLD",
    "CROSSOVER_THRESHOLD",
    "KDJ_M1",
    "KDJ_M2",
    "KDJ_N",
    "LONG_MA_PERIODS",
    "SHORT_EMA_PERIOD",
    "analyze_position_with_score",
    "analyze_positions",
    "analyze_positions_with_scores",
    "analyze_stock",
    "analyze_stocks",
    "calculate_kdj",
    "calculate_long_trend",
    "calculate_short_trend",
    "calculate_zhixing",
    "comprehensive_score",
    "compute_all_indicators",
    "detect_crossover",
    "fetch_etf_history",
    "fetch_index_history_xalpha",
    "fetch_stock_history",
    "generate_recommendations",
    "generate_signal",
    "get_trend_status",
    "screen_bullish",
    "screen_by_signal",
]

if __name__ == "__main__":
    # 自测：分析贵州茅台
    print("[知行趋势线] 测试分析贵州茅台...")
    result = analyze_stock("600519", "贵州茅台")
    print(f"信号: {result.get('signal')}")
    print(f"短期趋势线: {result.get('short_trend')}")
    print(f"多空趋势线: {result.get('long_trend')}")
    print(f"排列状态: {result.get('position')}")
    print(f"KDJ: K={result.get('kdj_k')}, D={result.get('kdj_d')}, J={result.get('kdj_j')}")
