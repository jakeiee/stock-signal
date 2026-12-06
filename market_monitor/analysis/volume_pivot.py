"""
成交量分水岭信号模块 — Volume Pivot Detection.

核心逻辑（源自股痴养心博主框架）：
  "量在价先，量决定风格。3.5万亿是分水岭。"

阈值演进（博主从 2026年4月到7月的认知迭代）：
  4/23  "2.5万亿以上量能=轮动延续"
  5/6   "成交量暴增至3万亿+"（开门红）
  5/11  "成交量暴增至3.5万亿级以上"
  5/21  首次体系化：≥3万亿轮动活跃；2.8~3万亿观望；<3万亿注意回落
  6/23  "3.5万亿成交量及格"
  6/24  三档决策树正式确立：≥3.5万亿分庭抗礼；≈3万亿只涨一方；<3万亿防御
  6/26  "3.5万亿成交是分水岭"（标题级结论）
  7/1-3  "3-3.5万亿及格范畴，划江而治格局稳定"

自适应：使用 volume_ratio（当日成交额/MA20均量）替代绝对额，
        阈值不随市场扩容而失效。

使用示例：
    from market_monitor.analysis.volume_pivot import VolumePivotTracker

    tracker = VolumePivotTracker()
    result = tracker.detect()
    print(f"成交量状态: {result['state']}")
    print(f"建议仓位: {result['position_suggestion']}")
"""

import os
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any

import pandas as pd
import numpy as np

# ── 路径配置 ─────────────────────────────────────────────────────────────────
_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

# ── 阈值配置（自适应：使用 ratio 而非绝对额）──────────────────────────────────
# ratio = 当日成交额 / MA(20日成交额)
# 当 ratio 固定时，绝对阈值随市场扩容自动上移
VOLUME_RATIO_BREAKOUT = 1.5       # 破局：成交量远超平均
VOLUME_RATIO_BALANCED = 1.3       # 分庭抗礼：科技+低位可同时做
VOLUME_RATIO_SELECTIVE = 1.0      # 精选：只做一方
VOLUME_RATIO_DEFENSIVE = 0.8      # 弱平衡：精选个股

# ── 五态定义与博主溯源 ──────────────────────────────────────────────────────
STATE_DEFINITIONS = {
    "BREAKOUT": {
        "ratio_min": VOLUME_RATIO_BREAKOUT,
        "label": "破局",
        "position": "全面出击，8成仓位",
        "description": "成交量远超近期均量，场外资金大举入场，有破局信号",
        "source": {"date": "2026-06-22", "quote": "证券5%大阳线=广告效应→场外资金入场"},
    },
    "BALANCED": {
        "ratio_min": VOLUME_RATIO_BALANCED,
        "label": "分庭抗礼",
        "position": "科技+低位可同时做，6-8成仓位",
        "description": "成交量充足，高低位品种可各自活跃，不互斥",
        "source": {"date": "2026-06-24", "quote": "3.5万亿成交是分水岭：以上分庭抗礼"},
    },
    "SELECTIVE": {
        "ratio_min": VOLUME_RATIO_SELECTIVE,
        "label": "精选",
        "position": "只做一方（科技或低位），4-6成仓位",
        "description": "量能仅够支撑单一方向，科技和低位互斥",
        "source": {"date": "2026-05-21", "quote": "≥3万亿→轮动活跃；2.8~3万亿→观望"},
    },
    "DEFENSIVE": {
        "ratio_min": VOLUME_RATIO_DEFENSIVE,
        "label": "弱平衡",
        "position": "精选个股，2-4成仓位",
        "description": "量能收缩，赚钱效应弱化，多看少动",
        "source": {"date": "2026-05-21", "quote": "<3万亿→注意回落"},
    },
    "GARBAGE_TIME": {
        "ratio_min": 0,
        "label": "垃圾时间",
        "position": "防御，1-2成仓位或不参与",
        "description": "成交量枯竭，无方向性机会",
        "source": {"date": "2026-04-23", "quote": "2.5万亿以上量能=轮动延续"},
    },
}

# ── 阈值演进时间表（供追踪溯源）──────────────────────────────────────────────
THRESHOLD_EVOLUTION = [
    {"date": "2026-04-23", "stage": "早期", "threshold": "2.5万亿", "file": "养心解盘_4月23日"},
    {"date": "2026-05-06", "stage": "开门红", "threshold": "3万亿+", "file": "养心解盘_5月6日"},
    {"date": "2026-05-11", "stage": "首次3.5万亿", "threshold": "3.5万亿级", "file": "养心解盘_5月11日"},
    {"date": "2026-05-21", "stage": "首次体系化", "threshold": "3万亿/2.8万亿/3万亿", "file": "养心解盘_5月21日"},
    {"date": "2026-06-24", "stage": "三档决策树", "threshold": "3.5万亿/3万亿/<3万亿", "file": "养心解盘_6月24日"},
    {"date": "2026-06-26", "stage": "标题级结论", "threshold": "3.5万亿=分水岭", "file": "养心解盘_6月26日"},
    {"date": "2026-07-01", "stage": "稳态引用", "threshold": "3-3.5万亿=及格", "file": "养心解盘_7月1日"},
]


# ── 辅助函数 ─────────────────────────────────────────────────────────────────

def _safe_float(val, default: float = 0.0) -> float:
    """安全转换为 float。"""
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return default


# ═════════════════════════════════════════════════════════════════════════════
# 数据获取
# ═════════════════════════════════════════════════════════════════════════════

def fetch_market_volume(days: int = 30) -> Dict[str, Any]:
    """
    获取全市场成交额（亿元）。

    数据源：L1 适配层 get_market_turnover —— 中证全指 000985，
    直接从中证官网拉（非东财，周末可用），返回真实成交额时间序列。

    说明：这才是博主「3.5万亿成交是分水岭」的正统口径（全市场成交额，亿元）。
    之前的版本误用新浪指数「股数」代替，已在用户指出项目已接入成交额源后纠正。

    Returns:
        {
          "df": DataFrame[date, turnover(亿元), ma20_turnover, volume_ratio],
          "data_date": 数据末日, "source": csindex(中证全指), "is_stale": bool,
        }
    """
    from market_monitor.data_sources.market_index import get_market_turnover

    try:
        return get_market_turnover(days=days)
    except Exception as e:
        print(f"[成交量] 获取成交额失败: {e}")
        return {"df": pd.DataFrame(), "data_date": None, "source": "none", "is_stale": True}


# ═════════════════════════════════════════════════════════════════════════════
# 状态判定
# ═════════════════════════════════════════════════════════════════════════════

def classify_volume_state(volume_ratio: float) -> Dict[str, Any]:
    """
    根据 volume_ratio 判定五态。

    Args:
        volume_ratio: 当日成交额 / MA20 均量

    Returns:
        {
            "state": "BREAKOUT"|"BALANCED"|"SELECTIVE"|"DEFENSIVE"|"GARBAGE_TIME",
            "label": 中文标签,
            "position": 仓位建议,
            "source": 博主溯源,
        }
    """
    for state_name, info in STATE_DEFINITIONS.items():
        if volume_ratio >= info["ratio_min"]:
            return {
                "state": state_name,
                "label": info["label"],
                "position": info["position"],
                "description": info["description"],
                "source": info["source"],
            }

    # 兜底（理论上不会到这里）
    return STATE_DEFINITIONS["GARBAGE_TIME"]


def detect_state_change(
    prev_state: Optional[str],
    curr_state: str,
    volume_ratio: float,
) -> Optional[str]:
    """
    检测状态变化，生成交易信号。

    Args:
        prev_state: 前一状态
        curr_state: 当前状态
        volume_ratio: 当前 volume_ratio

    Returns:
        状态变化信号文本，无变化则 None
    """
    if prev_state is None or prev_state == curr_state:
        return None

    upgrades = ["GARBAGE_TIME", "DEFENSIVE", "SELECTIVE", "BALANCED", "BREAKOUT"]
    prev_idx = upgrades.index(prev_state) if prev_state in upgrades else 0
    curr_idx = upgrades.index(curr_state) if curr_state in upgrades else 0

    if curr_idx > prev_idx:
        direction = "↑ 放量升级"
        action = "可扩大仓位或开新方向"
    else:
        direction = "↓ 缩量降级"
        action = "建议收缩仓位，只留最强方向"

    return f"{direction}: {STATE_DEFINITIONS[prev_state]['label']} → {STATE_DEFINITIONS[curr_state]['label']}，{action}（volume_ratio={volume_ratio:.2f}）"


# ═════════════════════════════════════════════════════════════════════════════
# 主入口类
# ═════════════════════════════════════════════════════════════════════════════

class VolumePivotTracker:
    """
    成交量分水岭追踪器。

    使用示例：
        tracker = VolumePivotTracker()
        result = tracker.detect()

        print(f"状态: {result['state_label']}")
        print(f"仓位: {result['position_suggestion']}")
        if result['state_change']:
            print(f"信号: {result['state_change']}")
    """

    def __init__(self):
        self.history: List[Dict] = []  # 历史检测记录
        self._prev_state: Optional[str] = None

    def detect(self, date: Optional[str] = None) -> Dict[str, Any]:
        """
        单日成交量分水岭检测。

        Args:
            date: 日期 YYYYMMDD（默认最新）

        Returns:
            完整检测结果字典
        """
        if date is None:
            date = datetime.now().strftime("%Y%m%d")

        print(f"[成交量] 检测 {date}...", end=" ", flush=True)

        # 1. 获取数据
        res = fetch_market_volume(days=30)
        df = res.get("df")
        if df is None or df.empty:
            print("无数据")
            return self._empty_result(date)
        data_date = res.get("data_date")
        data_source = res.get("source") or res.get("data_source")

        latest = df.iloc[-1]
        turnover = latest["turnover"]
        volume_ratio = latest["volume_ratio"]
        ma20 = latest.get("ma20_turnover", 0)

        # 2. 判定状态
        state_info = classify_volume_state(volume_ratio)

        # 3. 检测状态变化
        state_change = detect_state_change(self._prev_state, state_info["state"], volume_ratio)

        # 4. 构建结果
        result = {
            "date": date,
            "data_date": str(data_date)[:10] if data_date else str(latest.get("date", ""))[:10],
            "data_source": data_source,
            "turnover_yi": round(turnover, 0),  # 亿元（全市场成交额）
            "turnover_unit": "亿元",
            "turnover_trillion": round(turnover / 10000, 3),  # 万亿
            "ma20_turnover_yi": round(ma20, 0),
            "volume_ratio": round(volume_ratio, 2),
            "state": state_info["state"],
            "state_label": state_info["label"],
            "state_description": state_info["description"],
            "position_suggestion": state_info["position"],
            "state_change": state_change,
            "prev_state": self._prev_state,
            "source": {
                "blogger_rule": "成交量分水岭",
                "blogger_date": state_info["source"]["date"],
                "blogger_quote": state_info["source"]["quote"],
                "threshold_evolution": THRESHOLD_EVOLUTION,
            },
            "prediction": {
                "statement": f"当前量能状态={state_info['label']}，{state_info['description']}",
                "verification_window": "3个交易日",
                "verification_criteria": "科技指数与价值指数是否如预期运行",
                "verified": None,
            },
        }

        # 更新历史
        self._prev_state = state_info["state"]
        self.history.append(result)

        # 状态变化提示
        if state_change:
            print(f"{state_info['label']} (成交额={turnover:.0f}亿 / ratio={volume_ratio:.2f}) {state_change}")
        else:
            print(f"{state_info['label']} (成交额={turnover:.0f}亿 / ratio={volume_ratio:.2f})")

        return result

    def report(self) -> Dict[str, Any]:
        """生成信号报告。"""
        if not self.history:
            return {"status": "无历史数据", "generated_at": datetime.now().isoformat()}

        latest = self.history[-1]
        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "current_state": latest["state_label"],
            "volume_trillion": latest["volume_trillion"],
            "volume_ratio": latest["volume_ratio"],
            "position_suggestion": latest["position_suggestion"],
            "state_change": latest["state_change"],
            "recent_history": [
                {"date": h["date"], "state": h["state_label"], "ratio": h["volume_ratio"]}
                for h in self.history[-5:]
            ],
            "threshold_evolution": THRESHOLD_EVOLUTION,
        }

    def _empty_result(self, date: str) -> Dict:
        return {
            "date": date,
            "state": "UNKNOWN",
            "state_label": "无数据",
            "position_suggestion": "无法判断",
            "volume_ratio": 0,
            "source": None,
            "prediction": None,
        }


# ═════════════════════════════════════════════════════════════════════════════
# 测试入口
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tracker = VolumePivotTracker()
    result = tracker.detect()

    print(f"\n{'='*60}")
    print(f"成交量分水岭 — {result['date']}")
    print(f"{'='*60}")
    print(f"全市场成交额: {result.get('turnover_yi', 0):.0f} 亿元 ({result.get('turnover_trillion', 0):.3f} 万亿)")
    print(f"MA20均成交额: {result.get('ma20_turnover_yi', 0):.0f} 亿元")
    print(f"volume_ratio: {result.get('volume_ratio', 0):.2f}")
    print(f"状态: {result['state_label']}")
    print(f"仓位建议: {result['position_suggestion']}")
    if result.get("state_change"):
        print(f"⚠️ 状态变化: {result['state_change']}")

    if result.get("source"):
        print(f"\n博主溯源: {result['source']['blogger_date']}")
        print(f"  \"{result['source']['blogger_quote']}\"")
    print(f"\n阈值演进:")
    for t in THRESHOLD_EVOLUTION:
        print(f"  {t['date']} [{t['stage']}] {t['threshold']}")
