"""通杀日判定与独苗筛选。

从 market_monitor/analysis/lone_survivor.py 拆出。
"""
from typing import Any
from typing import Dict
from typing import List
from market_monitor.analysis.lone_survivor_config import SLAUGHTER_MARKET_DROP, SLAUGHTER_UP_RATIO, SURVIVOR_MIN_CHANGE
from market_monitor.analysis.lone_survivor_data import fetch_market_breadth


def detect_slaughter_day(
    industry_sectors: List[Dict],
    market_change: float = 0.0,
) -> Dict[str, Any]:
    """
    基于行业板块判断是否为通杀日。

    两条判据（都满足才是通杀日）：
      1. 上涨行业占比 < SLAUGHTER_UP_RATIO（20%），即 80%+ 行业在跌
      2. 大盘跌幅 > SLAUGHTER_MARKET_DROP（1.5%）

    用行业板块（~86个）而非概念板块的原因是：行业代表真实的资金流向，
    不会被"瓷砖地板""食用菌"等噪声概念干扰。

    Args:
        industry_sectors: 行业板块行情列表
        market_change: 大盘涨跌幅（辅助判据）

    Returns:
        {
            "is_slaughter_day": bool,
            "reasons": [判据说明],
            "up_ratio": 上涨占比,
            "up_count/down_count/total": 计数,
        }
    """
    if not industry_sectors:
        return {
            "is_slaughter_day": False,
            "reasons": ["无行业板块数据"],
            "up_ratio": 0.0,
            "up_count": 0,
            "down_count": 0,
            "total": 0,
        }

    breadth = fetch_market_breadth(industry_sectors)
    up_ratio = breadth["up_ratio"]
    up_count = breadth["up_count"]
    down_count = breadth["down_count"]
    total = breadth["total"]

    reasons = []
    is_slaughter = True

    # 判据1：上涨行业占比
    if up_ratio < SLAUGHTER_UP_RATIO:
        reasons.append(f"上涨行业仅 {up_count}/{total}（{up_ratio:.1%}）→ 通杀 ✓")
    else:
        is_slaughter = False
        reasons.append(f"上涨行业 {up_count}/{total}（{up_ratio:.1%}）→ 未达 {SLAUGHTER_UP_RATIO:.0%} 阈值")

    # 判据2：大盘跌幅
    if abs(market_change) >= abs(SLAUGHTER_MARKET_DROP):
        reasons.append(f"大盘跌幅 {market_change:+.1f}% → 通杀 ✓")
    else:
        is_slaughter = False
        reasons.append(f"大盘跌幅 {market_change:+.1f}% → 未达 {SLAUGHTER_MARKET_DROP:+.0f}% 阈值")

    return {
        "is_slaughter_day": is_slaughter,
        "reasons": reasons,
        "up_ratio": up_ratio,
        "up_count": up_count,
        "down_count": down_count,
        "total": total,
    }

def find_survivors(concept_sectors: List[Dict]) -> List[Dict]:
    """
    在概念板块中找到通杀日逆势上涨的品种。

    筛选条件：
      - 当日涨幅 > SURVIVOR_MIN_CHANGE（0.5%）
      - 独苗数量 ≤ 3（否则为普反，非独苗信号）

    Args:
        concept_sectors: 过滤后的概念板块行情列表

    Returns:
        独苗列表
    """
    if not concept_sectors:
        return []

    survivors = []
    for s in concept_sectors:
        change = s.get("change_pct", 0)
        if change < SURVIVOR_MIN_CHANGE:
            continue

        survivors.append({
            "name": s.get("name", ""),
            "code": s.get("code", ""),
            "change_pct": round(change, 2),
            "net_inflow": s.get("net_inflow", 0),
            "close": 0,
            "volume_ratio": 1.0,
        })

    # 独苗太多 → 普反，非独苗
    if len(survivors) > 3:
        return []

    return survivors
