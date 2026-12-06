"""
风格割裂信号模块 — Style Divide Detection（划江而治）。

核心逻辑（源自股痴养心博主框架）：
  6/29 首次提出"两类资金不同源→不再联动→盘面划江而治"

五阶段演进（全时间线）：
  5/12-29  前奏     "风格切换了吗？"反复提问未定论
  6/22     萌芽     首次三条件框架：量能兜底+方向有基本面+原主线被增量接住
  6/29     技术突破  "两类资金不同源→不再联动→盘面划江而治"
  7/1      确立      "划江而治格局确立"，养殖业反弹=信号
  7/2      固化      "缩量=风格切换近尾声→划江而治固化"
  7/3      稳态      "划江而治格局稳定"

风格切换三条件（6/22提出，缺一不可）：
  ① 量能兜底：volume_ratio > 1.0
  ② 切换方向有基本面支撑
  ③ 原主线被增量资金接住

自适应：相关系数阈值用 MA(corr,60) - 1σ 替代固定 -0.5

使用示例：
    from market_monitor.analysis.style_divide import StyleDivideTracker

    tracker = StyleDivideTracker(volume_ratio=1.35)
    result = tracker.detect()
    print(f"风格状态: {result['state']}")
"""

import os
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple

import pandas as pd
import numpy as np

# ── 路径配置 ─────────────────────────────────────────────────────────────────
_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

# ── 指数代码 ─────────────────────────────────────────────────────────────────
# 科技侧：申万电子(801080) 或 半导体ETF(512480)
# 价值侧：中证红利(000922) 或 申万银行(801780)
# 使用东方财富行业指数，更贴近博主关注
TECH_INDEX = "801080"   # 申万电子
VALUE_INDEX = "801780"  # 申万银行

# ── 相关系数参数 ─────────────────────────────────────────────────────────────
CORR_WINDOW = 10         # 10日滚动相关系数
CORR_DIVIDED = -0.5      # 强负相关 = 划江而治（自适应后会替换）
CORR_DECOUPLING = 0      # 弱负相关 = 开始分化
MIN_HISTORY_DAYS = 30    # 最少需要多少天历史数据

# ── 五阶段定义 ───────────────────────────────────────────────────────────────
FIVE_STAGES = [
    {
        "stage": "PRELUDIO",
        "label": "前奏",
        "date_range": "5/12-29",
        "description": "风格切换尚不能下定论，反复提问",
        "source": {"date": "2026-05-27", "quote": "风格切换尚不能下定论"},
    },
    {
        "stage": "SPROUT",
        "label": "萌芽",
        "date_range": "6/22",
        "description": "首次三条件框架建立",
        "source": {"date": "2026-06-22", "quote": "风格切换≠主线改变"},
    },
    {
        "stage": "BREAKTHROUGH",
        "label": "技术突破",
        "date_range": "6/29",
        "description": "两类资金不同源→不再联动",
        "source": {"date": "2026-06-29", "quote": "两类资金不同源→不再联动→盘面划江而治"},
    },
    {
        "stage": "ESTABLISHED",
        "label": "确立",
        "date_range": "7/1",
        "description": "划江而治格局确立，风格再平衡完成",
        "source": {"date": "2026-07-01", "quote": "'划江而治'格局确立"},
    },
    {
        "stage": "SOLIDIFIED",
        "label": "固化→稳态",
        "date_range": "7/2-3",
        "description": "两边资金各自为战，不再互相牵制",
        "source": {"date": "2026-07-02", "quote": "划江而治固化"},
    },
]

# ── 状态定义 ─────────────────────────────────────────────────────────────────
STATE_DEFINITIONS = {
    "DIVIDED": {
        "label": "划江而治",
        "desc": "科技与价值强负相关→两类资金不同源→各自独立运行",
        "tech_action": "科技震荡中深水低吸，持筹做T",
        "value_action": "低位有业绩品种可轮动参与",
        "combined": "两边可同时做（需量能 >3.5万亿）",
    },
    "DECOUPLING": {
        "label": "开始分化",
        "desc": "弱负相关→资金开始分流，但尚未形成独立走势",
        "tech_action": "科技仍为主配，注意高位风险",
        "value_action": "低位品种关注但不急于建仓",
        "combined": "谨慎，等确认后再加仓低位",
    },
    "SYNCHRONIZED": {
        "label": "同涨同跌",
        "desc": "正相关→市场回归传统轮动模式",
        "tech_action": "同涨=做多科技；同跌=减仓防御",
        "value_action": "同涨=补涨低位；同跌=不做",
        "combined": "回归传统择时策略",
    },
}


# ── 辅助函数 ─────────────────────────────────────────────────────────────────

def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return default


# ═════════════════════════════════════════════════════════════════════════════
# 数据获取
# ═════════════════════════════════════════════════════════════════════════════

def fetch_index_returns(symbol: str, days: int = 60) -> pd.Series:
    """
    获取指数日收益序列。

    Data source: L1 适配层 get_index_daily（优先新浪，东财兜底）。
    symbol 支持新浪代码（sz399006 创业板指 / sh000015 红利指数）或
    申万代码（801080/801780 会自动映射为可用新浪代理指数）。

    Args:
        symbol: 指数代码
        days: 回溯天数

    Returns:
        Series of daily returns（index=datetime）
    """
    from market_monitor.data_sources.market_index import get_index_daily, resolve_index_symbol

    resolved = resolve_index_symbol(symbol)
    try:
        res = get_index_daily(resolved, days=days + 10)
        df = res.get("df")
        if df is None or df.empty:
            return pd.Series(dtype=float)

        close = df["close"].astype(float)
        returns = close.pct_change().dropna()
        returns.index = pd.to_datetime(df["date"].iloc[1:])

        if len(returns) > days:
            returns = returns.tail(days)

        return returns

    except Exception as e:
        print(f"[风格割裂] 获取 {symbol} 收益失败: {e}")
        return pd.Series(dtype=float)


# ═════════════════════════════════════════════════════════════════════════════
# 核心判定
# ═════════════════════════════════════════════════════════════════════════════

def compute_style_correlation(
    tech_returns: pd.Series,
    value_returns: pd.Series,
    window: int = CORR_WINDOW,
) -> Tuple[float, pd.Series]:
    """
    计算滚动相关系数。

    Returns:
        current_corr: 最新相关系数
        corr_series: 完整滚动相关系数序列
    """
    # 对齐日期
    aligned = pd.concat([tech_returns, value_returns], axis=1, join="inner")
    aligned.columns = ["tech", "value"]

    if len(aligned) < window:
        return 0.0, pd.Series()

    rolling_corr = aligned["tech"].rolling(window=window, min_periods=window).corr(aligned["value"])
    current_corr = rolling_corr.iloc[-1] if len(rolling_corr) > 0 else 0.0

    return current_corr, rolling_corr


def classify_style_state(
    corr: float,
    corr_history: pd.Series,
    volume_ratio: float = 1.0,
) -> Dict[str, Any]:
    """
    根据相关系数判定风格状态。

    自适应阈值：corr_threshold = MA(corr, 60) - 1σ
    有足够历史数据时自动调整，避免固定 -0.5 在同步化市场失效。
    """
    # 自适应阈值
    if len(corr_history) >= 60:
        corr_mean = corr_history.rolling(60, min_periods=1).mean().iloc[-1]
        corr_std = corr_history.rolling(60, min_periods=1).std().iloc[-1]
        adaptive_divided = corr_mean - 1 * max(corr_std, 0.05)
        adaptive_divided = min(adaptive_divided, -0.4)  # 上限：至少要到 -0.4
    else:
        adaptive_divided = CORR_DIVIDED

    # 状态判定
    if corr < adaptive_divided:
        state = "DIVIDED"
    elif corr < CORR_DECOUPLING:
        state = "DECOUPLING"
    else:
        state = "SYNCHRONIZED"

    info = STATE_DEFINITIONS[state]

    # 结合量能给出操作建议
    if state == "DIVIDED":
        if volume_ratio > 1.3:
            combined_suggestion = "分庭抗礼：量能充足，科技+低位可同时做"
        else:
            combined_suggestion = "割裂但量不足：只做强势一方（科技）"
    elif state == "SYNCHRONIZED":
        combined_suggestion = "同步模式：同涨=做多，同跌=全面防御"
    else:
        combined_suggestion = info["combined"]

    return {
        "state": state,
        "label": info["label"],
        "description": info["desc"],
        "correlation": round(corr, 4),
        "adaptive_threshold_divided": round(adaptive_divided, 4),
        "tech_action": info["tech_action"],
        "value_action": info["value_action"],
        "combined_suggestion": combined_suggestion,
    }


def detect_real_style_switch(
    volume_ratio: float,
    value_has_fundamentals: bool = False,
    tech_has_inflow: bool = False,
) -> Dict[str, Any]:
    """
    风格切换三条件检测（6/22提出）。

    ① 量能兜底：volume_ratio > 1.0
    ② 切换方向有基本面支撑
    ③ 原主线被增量资金接住

    Returns:
        {"is_real_switch": bool, "conditions_met": [], "conditions_missing": []}
    """
    conditions = []
    missing = []

    if volume_ratio > 1.0:
        conditions.append("① 量能兜底 ✅")
    else:
        missing.append("① 量能不足")

    if value_has_fundamentals:
        conditions.append("② 切换方向有基本面 ✅")
    else:
        missing.append("② 切换方向缺乏基本面")

    if tech_has_inflow:
        conditions.append("③ 原主线被增量接住 ✅")
    else:
        missing.append("③ 原主线资金可能流出")

    is_real = len(conditions) == 3

    return {
        "is_real_switch": is_real,
        "conditions_met": conditions,
        "conditions_missing": missing,
        "source": {"date": "2026-06-22", "quote": "风格切换≠主线改变"},
    }


# ═════════════════════════════════════════════════════════════════════════════
# 主入口类
# ═════════════════════════════════════════════════════════════════════════════

class StyleDivideTracker:
    """
    风格割裂追踪器。

    使用示例：
        tracker = StyleDivideTracker(volume_ratio=1.35)
        result = tracker.detect()

        print(f"状态: {result['state_label']}")
        print(f"相关: {result['correlation']}")
        print(f"操作: {result['combined_suggestion']}")
    """

    def __init__(self, volume_ratio: float = 1.0):
        self.volume_ratio = volume_ratio
        self.history: List[Dict] = []
        self._prev_state: Optional[str] = None

    def detect(
        self,
        tech_returns: Optional[pd.Series] = None,
        value_returns: Optional[pd.Series] = None,
        value_has_fundamentals: bool = False,
        tech_has_inflow: bool = False,
    ) -> Dict[str, Any]:
        """
        单日风格割裂检测。

        Args:
            tech_returns: 科技指数日收益序列（不提供则自动获取）
            value_returns: 价值指数日收益序列（不提供则自动获取）
            value_has_fundamentals: 切换方向是否有基本面（人工判断）
            tech_has_inflow: 原主线是否有增量承接

        Returns:
            完整检测结果
        """
        date = datetime.now().strftime("%Y%m%d")
        print(f"[风格割裂] 检测 {date}...", end=" ", flush=True)

        # 获取数据
        if tech_returns is None:
            tech_returns = fetch_index_returns(TECH_INDEX)
        if value_returns is None:
            value_returns = fetch_index_returns(VALUE_INDEX)

        if len(tech_returns) < MIN_HISTORY_DAYS or len(value_returns) < MIN_HISTORY_DAYS:
            print("数据不足")
            return self._empty_result(date)

        # 计算相关系数
        corr, corr_history = compute_style_correlation(tech_returns, value_returns)

        # 判定状态
        style_info = classify_style_state(corr, corr_history, self.volume_ratio)

        # 风格切换三条件
        switch_check = detect_real_style_switch(
            self.volume_ratio, value_has_fundamentals, tech_has_inflow
        )

        # 状态变化检测
        state_change = None
        if self._prev_state and self._prev_state != style_info["state"]:
            state_change = f"{STATE_DEFINITIONS[self._prev_state]['label']} → {style_info['label']}"

        result = {
            "date": date,
            "state": style_info["state"],
            "state_label": style_info["label"],
            "state_description": style_info["description"],
            "correlation": style_info["correlation"],
            "adaptive_threshold": style_info["adaptive_threshold_divided"],
            "tech_action": style_info["tech_action"],
            "value_action": style_info["value_action"],
            "combined_suggestion": style_info["combined_suggestion"],
            "state_change": state_change,
            "prev_state": self._prev_state,
            "real_style_switch": switch_check,
            "five_stages": FIVE_STAGES,
            "source": {
                "blogger_rule": "划江而治",
                "blogger_date": "2026-06-29",
                "blogger_quote": "两类资金不同源→不再联动→盘面划江而治",
                "blogger_file": "养心解盘_6月29日收盘点评_深度总结",
            },
            "prediction": {
                "statement": f"风格状态={style_info['label']}，{style_info['desc']}",
                "verification_window": "5个交易日",
                "verification_criteria": "科技与价值是否继续各自独立运行",
                "verified": None,
            },
        }

        self._prev_state = style_info["state"]
        self.history.append(result)

        print(f"{style_info['label']} (corr={corr:.3f}, threshold={style_info['adaptive_threshold_divided']:.3f})")
        return result

    def report(self) -> Dict[str, Any]:
        """生成信号报告。"""
        if not self.history:
            return {"status": "无历史数据"}

        latest = self.history[-1]
        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "state": latest["state_label"],
            "correlation": latest["correlation"],
            "combined_suggestion": latest["combined_suggestion"],
            "real_switch_probability": latest["real_style_switch"]["is_real_switch"],
            "recent_history": [
                {"date": h["date"], "state": h["state_label"], "corr": h["correlation"]}
                for h in self.history[-5:]
            ],
            "five_stages": FIVE_STAGES,
        }

    def _empty_result(self, date: str) -> Dict:
        return {
            "date": date,
            "state": "UNKNOWN",
            "state_label": "无数据",
            "combined_suggestion": "无法判断",
            "five_stages": FIVE_STAGES,
            "source": None,
        }


# ═════════════════════════════════════════════════════════════════════════════
# 测试入口
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tracker = StyleDivideTracker(volume_ratio=1.35)
    result = tracker.detect(value_has_fundamentals=True, tech_has_inflow=True)

    print(f"\n{'='*60}")
    print(f"风格割裂 — {result['date']}")
    print(f"{'='*60}")
    print(f"状态: {result['state_label']}")
    if result.get("correlation") is not None:
        print(f"相关系数: {result['correlation']:.4f}")
        print(f"自适应阈值: {result['adaptive_threshold']:.4f}")
        print(f"科技操作: {result['tech_action']}")
        print(f"价值操作: {result['value_action']}")
        print(f"综合建议: {result['combined_suggestion']}")

        switch = result.get("real_style_switch", {})
        if switch:
            print(f"\n风格切换三条件:")
            for c in switch.get("conditions_met", []):
                print(f"  {c}")
            for m in switch.get("conditions_missing", []):
                print(f"  {m}")
            print(f"真切换: {'是 ✅' if switch.get('is_real_switch') else '否'}")
            if switch.get("source"):
                print(f"  (源自博主 {switch['source']['date']}: \"{switch['source']['quote']}\")")

        if result.get("state_change"):
            print(f"\n⚠️ 状态变化: {result['state_change']}")

    print(f"\n五阶段演进:")
    for stage in FIVE_STAGES:
        marker = "◀" if stage["stage"] == "SOLIDIFIED" else " "
        print(f"  {marker} {stage['date_range']:8s} [{stage['label']}] {stage['description']}")
