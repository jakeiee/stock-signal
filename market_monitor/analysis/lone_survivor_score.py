"""独苗四维打分（逆势力/位置力/持续力/催化力）。

从 market_monitor/analysis/lone_survivor.py 拆出。
"""
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple
import pandas as pd
from market_monitor.analysis.lone_survivor_config import KNOWN_CATALYSTS, SCORE_CATALYST_MAX, SCORE_MOMENTUM_MAX, SCORE_PERSISTENCE_MAX, SCORE_POSITION_MAX


def score_momentum(survivor: Dict, sector_history: Optional[pd.DataFrame] = None) -> Tuple[int, List[str]]:
    """
    逆势力评分（0-30分）。

    因子：
      - 当日涨幅（越大越好）
      - 资金净流入（stock_board_change_em 的主力净流入）
    """
    score = 0
    reasons = []

    change = survivor.get("change_pct", 0)

    # 子因子1：涨幅
    if change > 5:
        score += 20
        reasons.append(f"大涨 {change:.1f}%")
    elif change > 3:
        score += 15
        reasons.append(f"强劲 {change:.1f}%")
    elif change > 2:
        score += 10
        reasons.append(f"温和 {change:.1f}%")
    elif change > 0.5:
        score += 5

    # 子因子2：资金净流入（主力态度）
    net_inflow = survivor.get("net_inflow", 0)
    if net_inflow > 1e8:           # 净流入 > 1亿
        score += 10
        reasons.append(f"主力净流入 {net_inflow/1e8:.1f}亿")
    elif net_inflow > 1e7:         # > 1000万
        score += 5

    return min(score, SCORE_MOMENTUM_MAX), reasons

def score_position(survivor: Dict, sector_history: Optional[pd.DataFrame] = None) -> Tuple[int, List[str]]:
    """
    位置力评分（0-25分）。

    因子：
      - 距60日高点距离（越低越好，有爆发空间）
      - 距60日低点距离（离底部越近越安全）
    """
    score = 0
    reasons = []

    if sector_history is not None and len(sector_history) >= 60:
        recent = sector_history.tail(60)
        high_60 = recent["high"].max() if "high" in recent.columns else recent["close"].max()
        low_60 = recent["low"].min() if "low" in recent.columns else recent["close"].min()
        close = survivor.get("close", 0)

        if high_60 > 0:
            pct_from_high = (close - high_60) / high_60

            if pct_from_high < -0.15:
                score += 20
                reasons.append(f"距60日高点 {pct_from_high:.0%}，低位爆发空间大")
            elif pct_from_high < -0.10:
                score += 15
                reasons.append(f"距60日高点 {pct_from_high:.0%}")
            elif pct_from_high < -0.05:
                score += 10
            elif pct_from_high > 0:  # 已在高位
                reasons.append("已在60日高点附近，独苗可能是诱多")
                # 不加分
            else:
                score += 5

        # 距底部距离（越近越安全）
        if low_60 > 0:
            pct_from_low = (close - low_60) / low_60
            if pct_from_low < 0.10:
                score += 5
                reasons.append(f"距底部仅 {pct_from_low:.0%}，安全边际高")

    return min(score, SCORE_POSITION_MAX), reasons

def score_persistence(survivor: Dict, sector_history: Optional[pd.DataFrame] = None) -> Tuple[int, List[str]]:
    """
    持续力评分（0-25分）。

    回溯过去5个交易日（博主用的回溯窗口），统计逆势次数：
      - 3次以上 → "已形成独立走势"
      - 2次 → "在培养中"
      - 1次（仅今日）→ "可能偶然"
    """
    score = 0
    reasons = []

    if sector_history is not None and len(sector_history) >= 5:
        recent = sector_history.tail(5)

        # 统计过去5天中逆势上涨的天数
        if "change_pct" in recent.columns:
            up_days = sum(1 for v in recent["change_pct"] if v > 0)

            if up_days >= 3:
                score += 25
                reasons.append(f"过去5天 {up_days} 次逆势，已形成独立走势")
            elif up_days == 2:
                score += 15
                reasons.append(f"过去5天 {up_days} 次逆势，资金在培养中")
            elif up_days == 1:
                score += 5
                reasons.append("仅今日逆势，可能偶然，需继续观察")

    return min(score, SCORE_PERSISTENCE_MAX), reasons

def score_catalyst(survivor_name: str) -> Tuple[int, List[str]]:
    """
    催化力评分（0-20分）。

    从 KNOWN_CATALYSTS 字典中查找匹配的催化剂：
      - 有明确产业催化剂（IPO/量产/政策）→ 20分
      - 有模糊预期无时间表 → 10分
      - 无任何催化剂 → 0分（纯资金行为，不可靠）
    """
    score = 0
    reasons = []

    for keyword, events in KNOWN_CATALYSTS.items():
        if keyword in survivor_name:
            for event in events:
                score += event.get("score", 0)
                reasons.append(f"催化剂: {event.get('event', '')} ({event.get('date', '')})")

    return min(score, SCORE_CATALYST_MAX), reasons

def score_survivor(
    survivor: Dict,
    sector_history: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    对独苗品种进行四维综合打分。

    Args:
        survivor: 独苗基本信息
        sector_history: 板块历史行情 DataFrame（可选，提升精度）

    Returns:
        {
            "name": 板块名,
            "total_score": 总分 (0-100),
            "level": "POTENTIAL_MAINLINE"|"WATCH"|"WEAK_SIGNAL",
            "breakdown": { 各维度得分和原因 },
            "suggestion": 操作建议,
        }
    """
    # 四维打分
    m_score, m_reasons = score_momentum(survivor, sector_history)
    p_score, p_reasons = score_position(survivor, sector_history)
    s_score, s_reasons = score_persistence(survivor, sector_history)
    c_score, c_reasons = score_catalyst(survivor.get("name", ""))

    total = m_score + p_score + s_score + c_score

    # 等级判定
    if total >= 60:
        level = "POTENTIAL_MAINLINE"
        suggestion = "有主线培养潜力 → 小仓位试探，持续追踪"
    elif total >= 40:
        level = "WATCH"
        suggestion = "值得关注 → 加入观察列表，等二次确认"
    else:
        level = "WEAK_SIGNAL"
        suggestion = "信号不够强 → 可能是偶然或诱多，暂不参与"

    return {
        "name": survivor.get("name", ""),
        "code": survivor.get("code", ""),
        "change_pct": survivor.get("change_pct", 0),
        "close": survivor.get("close", 0),
        "volume_ratio": survivor.get("volume_ratio", 1.0),
        "total_score": total,
        "level": level,
        "suggestion": suggestion,
        "breakdown": {
            "momentum": {"score": m_score, "max": SCORE_MOMENTUM_MAX, "reasons": m_reasons},
            "position": {"score": p_score, "max": SCORE_POSITION_MAX, "reasons": p_reasons},
            "persistence": {"score": s_score, "max": SCORE_PERSISTENCE_MAX, "reasons": s_reasons},
            "catalyst": {"score": c_score, "max": SCORE_CATALYST_MAX, "reasons": c_reasons},
        },
    }
