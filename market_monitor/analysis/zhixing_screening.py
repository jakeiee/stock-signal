"""个股/ETF 批量分析、筛选与推荐生成。

从 market_monitor/analysis/zhixing.py 拆出。
"""
from typing import Dict
from typing import List
from typing import Optional
from market_monitor.analysis.zhixing_data import fetch_etf_history, fetch_stock_history
from market_monitor.analysis.zhixing_signals import get_trend_status


def analyze_stock(code: str, name: Optional[str] = None) -> Dict:
    """
    分析单只股票/ETF。
    
    Args:
        code: 股票/ETF代码
        name: 名称（可选）
    
    Returns:
        分析结果字典
    """
    # 判断是ETF还是股票
    is_etf = code.startswith(("51", "15", "16", "50", "56"))
    
    # 获取数据
    if is_etf:
        df = fetch_etf_history(code)
    else:
        df = fetch_stock_history(code)
    
    if df is None or df.empty:
        return {"code": code, "name": name or code, "error": "获取数据失败"}
    
    # 计算指标
    status = get_trend_status(df)
    status["code"] = code
    status["name"] = name or code
    status["is_etf"] = is_etf
    
    return status

def analyze_stocks(codes: List[str], names: Optional[List[str]] = None) -> List[Dict]:
    """
    批量分析多只股票/ETF。
    
    Args:
        codes: 代码列表
        names: 名称列表（可选）
    
    Returns:
        分析结果列表
    """
    results = []
    names = names or [None] * len(codes)
    
    for code, name in zip(codes, names):
        result = analyze_stock(code, name)
        results.append(result)
    
    return results

def screen_by_signal(results: List[Dict], signal: str) -> List[Dict]:
    """
    按信号筛选股票。
    
    Args:
        results: analyze_stocks 输出结果
        signal: 信号类型 "BUY"/"SELL"/"HOLD_*"
    
    Returns:
        符合条件的股票列表
    """
    return [r for r in results if r.get("signal") == signal]

def screen_bullish(results: List[Dict]) -> List[Dict]:
    """筛选多头排列的股票"""
    return [r for r in results if "多头排列" in r.get("position", "")]

def analyze_positions(positions: List[Dict]) -> Dict:
    """
    分析持仓列表。
    
    Args:
        positions: 持仓列表，每项包含 code/name/amount/cost
    
    Returns:
        {
            "positions": List[Dict],  # 每只持仓的分析结果
            "summary": {
                "total": int,
                "bullish": int,
                "bearish": int,
                "buy_signals": int,
                "sell_signals": int,
            }
        }
    """
    codes = [p.get("code", p.get("stock_code", "")) for p in positions]
    names = [p.get("name", p.get("stock_name", "")) for p in positions]
    
    analyses = analyze_stocks(codes, names)
    
    # 合并持仓信息
    for analysis, position in zip(analyses, positions):
        analysis["amount"] = position.get("amount", position.get("shares", 0))
        analysis["cost"] = position.get("cost", position.get("avg_cost", 0))
        
        # 计算盈亏
        if analysis.get("price") and analysis.get("cost"):
            analysis["profit_pct"] = (analysis["price"] - analysis["cost"]) / analysis["cost"] * 100
        else:
            analysis["profit_pct"] = 0
    
    # 汇总统计
    summary = {
        "total": len(analyses),
        "bullish": sum(1 for a in analyses if "多头排列" in a.get("position", "")),
        "bearish": sum(1 for a in analyses if "空头排列" in a.get("position", "")),
        "buy_signals": sum(1 for a in analyses if a.get("signal") == "BUY"),
        "sell_signals": sum(1 for a in analyses if a.get("signal") == "SELL"),
    }
    
    return {
        "positions": analyses,
        "summary": summary,
    }

def generate_recommendations(analysis_results: List[Dict], top_n: int = 10) -> Dict:
    """
    生成选股推荐。
    
    Args:
        analysis_results: 分析结果列表
        top_n: 返回推荐数量
    
    Returns:
        {
            "buy_recommendations": List[Dict],  # 买入推荐
            "hold_recommendations": List[Dict],  # 持有推荐
            "etf_recommendations": List[Dict],   # ETF推荐
        }
    """
    # 买入信号
    buy_recs = [
        r for r in analysis_results 
        if r.get("signal") in ["BUY", "HOLD_BULL"] 
        and r.get("trend_diff_pct", 0) > 1
    ]
    buy_recs.sort(key=lambda x: x.get("trend_diff_pct", 0), reverse=True)
    
    # 持有推荐（多头排列但暂无买入信号）
    hold_recs = [
        r for r in analysis_results
        if r.get("signal") == "HOLD_NEUTRAL"
        and "多头排列" in r.get("position", "")
    ]
    
    # ETF推荐
    etf_recs = [r for r in buy_recs if r.get("is_etf")]
    
    return {
        "buy_recommendations": buy_recs[:top_n],
        "hold_recommendations": hold_recs[:top_n],
        "etf_recommendations": etf_recs[:top_n],
    }
