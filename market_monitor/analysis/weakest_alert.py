"""
最弱反弹→最强回调预警 — Weakest Sector Alert.

核心逻辑（源自股痴养心博主框架）：
  7/1 养殖业上午率先反弹 → "连最弱的都在涨" → 资金已大幅流出半导体
  → 当天下午半导体果然冲高回落

四步判定：
  1. 找出过去20日累计收益最低的3个板块（最弱）
  2. 找出过去20日累计收益最高的3个板块（最强）
  3. anomaly = 最弱板块今日涨幅 / |过去20日均收益|
  4. 最弱涨+最强跌 → 两面印证

实战信号：
  alert > 60 → 强烈预警：强势方向日内可能冲高回落
"""

import numpy as np
from datetime import datetime
from typing import List, Dict, Any


def _safe_float(val, default: float = 0.0) -> float:
    try: return float(str(val).replace(",", ""))
    except: return default


def fetch_all_sector_data() -> List[Dict]:
    """获取概念板块行情（复用 lone_survivor 的数据源）。"""
    try:
        import akshare as ak
        from market_monitor.analysis.lone_survivor import _is_concept_noise
        df = ak.stock_board_change_em()
        if df is None or df.empty: return []

        sectors = []
        for _, row in df.iterrows():
            name = str(row.get("板块名称", ""))
            if _is_concept_noise(name): continue
            sectors.append({
                "name": name,
                "change_pct": _safe_float(row.get("涨跌幅", 0)),
            })
        return sectors
    except Exception as e:
        print(f"[最弱预警] 数据获取失败: {e}")
        return []


def find_extreme_sectors(sectors: List[Dict]) -> Dict[str, Any]:
    """
    找出最弱和最强板块，计算预警分。

    注：理想情况应使用20日累计收益，但 stock_board_change_em 只有当日数据。
    简化处理：用当日涨跌幅排序替代。
    """
    if not sectors:
        return {"alert_score": 0, "level": "NO_DATA", "reasons": []}

    # 按涨跌幅排序
    sorted_sectors = sorted(sectors, key=lambda x: x["change_pct"])
    weakest = [s for s in sorted_sectors[:3] if s["change_pct"] > 0]  # 最弱中涨的
    strongest = sorted_sectors[-3:]  # 最强的
    strongest_change = np.mean([s["change_pct"] for s in strongest])

    score = 0
    reasons = []

    # 判据1：最弱品种异常上涨
    for s in weakest:
        anomaly = s["change_pct"]
        if anomaly > 3:
            score += 15
            reasons.append(f"{s['name']} 逆势大涨 {anomaly:+.1f}%")
        elif anomaly > 1.5:
            score += 8

    # 判据2：最强品种同步在跌（两面印证）
    if strongest_change < -1.0 and score > 10:
        score += 20
        reasons.append(f"最强板块均值 {strongest_change:+.1f}%，两面印证")

    score = min(score, 100)

    if score >= 60: level = "STRONG_ALERT"
    elif score >= 40: level = "MODERATE_ALERT"
    elif score > 0: level = "WEAK_SIGNAL"
    else: level = "NONE"

    suggestions = {
        "STRONG_ALERT": "强烈预警→强势方向日内可能冲高回落，做好减仓/T出准备",
        "MODERATE_ALERT": "中度预警→关注下午盘面变化",
        "WEAK_SIGNAL": "弱信号→暂不需要操作",
        "NONE": "无异常",
    }

    return {
        "alert_score": score,
        "level": level,
        "suggestion": suggestions[level],
        "weakest_up": [(s["name"], s["change_pct"]) for s in weakest],
        "strongest_avg_change": round(strongest_change, 2),
        "reasons": reasons,
        "source": {"rule": "最弱反弹预警", "date": "2026-07-01",
                    "quote": "养殖业反弹→科技冲高回落（当日完美验证）"},
    }


class WeakestAlertDetector:
    def detect(self) -> Dict[str, Any]:
        sectors = fetch_all_sector_data()
        result = find_extreme_sectors(sectors)
        result["date"] = datetime.now().strftime("%Y-%m-%d")
        print(f"[最弱预警] 得分={result['alert_score']} [{result['level']}]")
        return result


if __name__ == "__main__":
    d = WeakestAlertDetector()
    r = d.detect()
    print(f"\n最弱反弹预警: {r['alert_score']}/100 [{r['level']}]")
    for reason in r["reasons"]: print(f"  → {reason}")
