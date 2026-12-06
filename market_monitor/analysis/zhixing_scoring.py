"""综合评分系统与持仓评分。

从 market_monitor/analysis/zhixing.py 拆出。
"""
from typing import Dict
from typing import List
import pandas as pd
from market_monitor.analysis.zhixing_data import fetch_etf_history, fetch_stock_history
from market_monitor.analysis.zhixing_indicators import calculate_zhixing
from market_monitor.analysis.zhixing_screening import analyze_stock
from market_monitor.analysis.zhixing_signals import detect_crossover


def comprehensive_score(df: pd.DataFrame) -> Dict:
    """
    计算持仓ETF综合评分（v2 重写）。
    
    评分维度：
    1. 趋势健康度（梯级化）：金叉/死叉 + trend_diff 梯级 → -25~+30
    2. 反转信号：KDJ超卖 + RSI超卖 + 底背离 + 缩量止跌 → 0~+40
    3. 趋势强度：trend_diff → -5~+10
    
    总分范围：-30（深度死叉无反转） ~ +80（金叉+超跌启动）
    
    Args:
        df: 包含知行趋势线指标的DataFrame
    
    Returns:
        {
            "total_score": int,           # 总分
            "rating": str,                # 描述性评估
            "trend_score": int,           # 趋势健康度
            "reversal_score": int,        # 反转信号强度
            "strength_score": int,        # 趋势强度
            "trend_detail": str,          # 趋势详情
            "reversal_detail": str,       # 反转信号详情
            "strength_detail": str,       # 强度详情
            "summary": str,               # 一句话评估
        }
    """
    if df is None or len(df) < 10:
        return {"total_score": 0, "rating": "数据不足", "error": "数据不足"}
    
    result = calculate_zhixing(df)
    if result is None:
        return {"total_score": 0, "rating": "计算失败", "error": "计算失败"}
    
    latest = result.iloc[-1]
    
    # ── 1. 趋势健康度（梯级化，取代一刀切 +20/-20/0）───────────────────
    golden_cross, dead_cross = detect_crossover(result["short_trend"], result["long_trend"])
    trend_diff_pct = latest["trend_diff_pct"]  # 白线-黄线 差异%
    
    trend_score = 0
    trend_detail = ""
    
    if golden_cross.iloc[-1]:
        trend_score = 30
        trend_detail = f"✅ 金叉买入（偏离{trend_diff_pct:+.2f}%）"
    elif dead_cross.iloc[-1]:
        trend_score = -25
        trend_detail = f"⚠️ 死叉卖出（偏离{trend_diff_pct:+.2f}%）"
    elif trend_diff_pct > 5:
        trend_score = 20
        trend_detail = f"📈 强势多头（偏离+{trend_diff_pct:.1f}%）"
    elif trend_diff_pct > 0:
        trend_score = 10
        trend_detail = f"↗ 温和多头（偏离+{trend_diff_pct:.1f}%）"
    elif trend_diff_pct > -3:
        trend_score = 0
        trend_detail = f"⚪ 纠缠整理（偏离{trend_diff_pct:+.1f}%）"
    elif trend_diff_pct > -7:
        trend_score = -10
        trend_detail = f"↘ 温和空头（偏离{trend_diff_pct:.1f}%）"
    elif trend_diff_pct > -15:
        trend_score = -20
        trend_detail = f"📉 中度空头（偏离{trend_diff_pct:.1f}%）"
    else:
        trend_score = -25
        trend_detail = f"🔻 深度空头（偏离{trend_diff_pct:.1f}%）"
    
    # ── 2. 反转信号强度（替代无用的回踩分）──────────────────────────────
    reversal_score = 0
    reversal_items = []
    
    # KDJ 极端超卖
    j_value = latest["kdj_j"]
    if j_value < -15:
        reversal_score += 15
        reversal_items.append(f"🔥 J={j_value:.0f} 极度超卖")
    elif j_value < -5:
        reversal_score += 8
        reversal_items.append(f"📉 J={j_value:.0f} 超卖")
    
    # RSI 超卖
    rsi = latest.get("rsi14", 50)
    if rsi < 25:
        reversal_score += 12
        reversal_items.append(f"🟢 RSI={rsi:.0f} 超卖")
    elif rsi < 35:
        reversal_score += 6
        reversal_items.append(f"🟠 RSI={rsi:.0f} 偏弱")
    
    # 量价背离（价跌量缩 = 抛压衰竭）
    vol_ratio = latest.get("vol_ratio", 1)
    price_change = latest.get("price_change", 0) or 0
    if price_change < 0 and vol_ratio < 0.8:
        reversal_score += 10
        reversal_items.append("📊 缩量下跌（抛压衰竭）")
    elif price_change < 0 and vol_ratio < 1.0:
        reversal_score += 5
        reversal_items.append("📊 缩量下跌")
    
    # MACD 底背离形态（柱状图缩窄 = 动能减弱）
    macd_hist = latest.get("macd_hist", 0)
    prev_hist = result.iloc[-2].get("macd_hist", 0) if len(result) >= 2 else 0
    if macd_hist < 0 and macd_hist > prev_hist:
        reversal_score += 8
        reversal_items.append("🔧 MACD绿柱缩窄（动能减弱中）")
    
    reversal_detail = " | ".join(reversal_items) if reversal_items else "暂无反转信号"
    
    # ── 3. 趋势强度（简化）──────────────────────────────────────────────
    strength_score = 0
    strength_detail = ""
    
    if trend_diff_pct > 8:
        strength_score = 10
        strength_detail = f"💪 极强势（{trend_diff_pct:.1f}%）"
    elif trend_diff_pct > 3:
        strength_score = 5
        strength_detail = f"📈 偏强（{trend_diff_pct:.1f}%）"
    elif trend_diff_pct < -12:
        strength_score = -5
        strength_detail = f"🔻 极弱势（{trend_diff_pct:.1f}%）"
    else:
        strength_score = 0
        strength_detail = f"⚪ 中性（{trend_diff_pct:.1f}%）"
    
    # ── 综合评分 ──────────────────────────────────────────────────────
    total_score = trend_score + reversal_score + strength_score
    total_score = max(-30, min(80, total_score))
    
    # ── 评估描述（替代数字评级）────────────────────────────────────────
    if trend_diff_pct > 0:
        if total_score >= 30:
            summary = "🟢 多头强势，可持有或加仓"
        elif reversal_score >= 10:
            summary = "🟡 多头但有超买风险"
        else:
            summary = "🟡 偏多，趋势温和"
    else:
        if reversal_score >= 15:
            summary = f"🔴 空头但底部信号强（J={j_value:.0f} RSI={rsi:.0f}），关注反转"
        elif reversal_score >= 8:
            summary = f"🔴 空头，出现部分底部信号，等待确认"
        elif trend_diff_pct < -10:
            summary = f"🔴 深度空头（偏离{trend_diff_pct:.1f}%），继续观望"
        else:
            summary = f"🔴 空头排列，暂无明确反转信号"
    
    return {
        "total_score": total_score,
        "summary": summary,
        "trend_score": trend_score,
        "reversal_score": reversal_score,
        "strength_score": strength_score,
        "trend_detail": trend_detail,
        "reversal_detail": reversal_detail,
        "strength_detail": strength_detail,
    }

def analyze_position_with_score(position: Dict) -> Dict:
    """
    分析单个持仓（包含综合评分）。
    
    Args:
        position: 持仓信息 {"code", "name", "amount", "cost", ...}
    
    Returns:
        包含评分信息的分析结果
    """
    code = position.get("code", position.get("stock_code", ""))
    name = position.get("name", position.get("stock_name", ""))
    
    # 获取基础分析
    base_analysis = analyze_stock(code, name)
    
    if "error" in base_analysis:
        return {**position, **base_analysis}
    
    # 获取原始数据用于评分
    is_etf = code.startswith(("51", "15", "16", "50", "56"))
    if is_etf:
        df = fetch_etf_history(code)
    else:
        df = fetch_stock_history(code)
    
    if df is not None and not df.empty:
        score = comprehensive_score(df)
        base_analysis.update(score)
    
    # 合并持仓信息
    base_analysis["amount"] = position.get("amount", position.get("shares", 0))
    base_analysis["cost"] = position.get("cost", position.get("avg_cost", 0))
    
    # 计算盈亏
    if base_analysis.get("price") and base_analysis.get("cost"):
        base_analysis["profit_pct"] = (base_analysis["price"] - base_analysis["cost"]) / base_analysis["cost"] * 100
    else:
        base_analysis["profit_pct"] = 0
    
    return base_analysis

def analyze_positions_with_scores(positions: List[Dict]) -> Dict:
    """
    分析持仓列表（包含综合评分）。
    
    Args:
        positions: 持仓列表
    
    Returns:
        {
            "positions": List[Dict],
            "summary": {...},
        }
    """
    analyses = [analyze_position_with_score(p) for p in positions]
    
    # 汇总统计
    summary = {
        "total": len(analyses),
        "buy_strong": sum(1 for a in analyses if a.get("rating_code") == "BUY_STRONG"),
        "buy": sum(1 for a in analyses if a.get("rating_code") == "BUY"),
        "hold": sum(1 for a in analyses if a.get("rating_code") == "HOLD"),
        "sell": sum(1 for a in analyses if a.get("rating_code") == "SELL"),
        "avg_score": sum(a.get("total_score", 0) for a in analyses) / len(analyses) if analyses else 0,
    }
    
    # 按评分排序
    analyses.sort(key=lambda x: x.get("total_score", 0), reverse=True)
    
    return {
        "positions": analyses,
        "summary": summary,
    }
