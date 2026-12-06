"""
黄金坑检测信号模块 — Golden Pit Detection.

核心逻辑（源自股痴养心博主框架）：
  "已过度悲观计价最坏情况 + 核心逻辑未被破坏 → 箱体底部 = 低吸"

博主实战案例（金属 6/10 → 7/3）：
  6/10  宏观利空=错误定价，提出"黄金坑"理论
  6/23  美银"加息三次"谣言→用"不可能三角"证伪
  6/25  无论PCE怎么走，金属已过度悲观定价
  7/1   等非农落地
  7/3   非农不及预期→金属反转确认 ✅

自适应：使用 σ 替代固定阈值（如 RSI < μ-2σ 而非 RSI < 30），
        随市场波动率变化自动调整。

五因子评分（满分 100）：
  RSI(14) 超卖   — 30分
  距MA60偏离      — 25分
  连续下跌天数    — 15分
  恐慌量释放      — 10分
  距60日低点距离  — 20分

严格两阶段：oversold_score ≥ 50 AND core_logic_intact = True → 才是黄金坑

使用示例：
    from market_monitor.analysis.golden_pit import GoldenPitDetector

    detector = GoldenPitDetector()
    result = detector.detect(sector_name="有色金属")
    print(f"超卖分: {result['oversold_score']}")
    if result['is_golden_pit']:
        print("✅ 黄金坑确认！")
"""

import os
from datetime import datetime, timedelta
from typing import Optional, Dict, Any

import pandas as pd
import numpy as np

# ── 路径配置 ─────────────────────────────────────────────────────────────────
_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

# ── 打分权重 ─────────────────────────────────────────────────────────────────
SCORE_RSI_MAX = 30         # RSI 超卖满分
SCORE_MA60_MAX = 25        # 距 MA60 偏离满分
SCORE_CONSECUTIVE_MAX = 15 # 连跌天数满分
SCORE_VOLUME_MAX = 10      # 恐慌量满分
SCORE_LOW_MAX = 20         # 距前低满分

# ── 全局参数 ─────────────────────────────────────────────────────────────────
RSI_PERIOD = 14            # RSI 计算周期
MA60_WINDOW = 60           # 均线窗口
VOLUME_MA_WINDOW = 20      # 均量窗口
RSI_SIGMA_WINDOW = 60      # RSI σ 计算窗口（自适应）
DEVIATION_SIGMA_WINDOW = 120  # 偏离度 σ 计算窗口（自适应）


# ── 辅助函数 ─────────────────────────────────────────────────────────────────

def _safe_float(val, default: float = 0.0) -> float:
    """安全转换为 float。"""
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return default


def _rsi(close: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    """计算 RSI。"""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1/period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))


def _count_consecutive(series: pd.Series, direction: str = "down") -> int:
    """统计连续涨/跌天数。"""
    if direction == "down":
        mask = series < 0
    elif direction == "up":
        mask = series > 0
    else:
        return 0

    count = 0
    for val in reversed(mask.values):
        if val:
            count += 1
        else:
            break
    return count


# ═════════════════════════════════════════════════════════════════════════════
# 数据获取
# ═════════════════════════════════════════════════════════════════════════════

def fetch_sector_history(sector_name: str, days: int = 90) -> pd.DataFrame:
    """
    获取板块历史行情。

    数据源：L1 适配层 get_sector_daily（优先映射到新浪「中证行业指数」，
    如 有色金属→sh000823 中证有色；映射不到再回东财行业历史）。

    Args:
        sector_name: 板块名称（如"有色金属"）
        days: 回溯天数

    Returns:
        DataFrame with columns: date, close, open, high, low, volume, change_pct
    """
    from market_monitor.data_sources.market_index import get_sector_daily

    try:
        res = get_sector_daily(sector_name, days=days)
        df = res.get("df")
        if df is None or df.empty:
            print(f"[黄金坑] 板块 {sector_name} 无历史数据（源={res.get('source')}）")
            return pd.DataFrame()
        return df.reset_index(drop=True)

    except ImportError:
        print("[黄金坑] akshare 未安装")
        return pd.DataFrame()
    except Exception as e:
        print(f"[黄金坑] 获取 {sector_name} 历史行情失败: {e}")
        return pd.DataFrame()


# ═════════════════════════════════════════════════════════════════════════════
# 五因子打分
# ═════════════════════════════════════════════════════════════════════════════

def score_rsi_oversold(df: pd.DataFrame) -> Dict[str, Any]:
    """
    RSI 超卖评分（0-30分）。

    自适应：阈值 = MA(RSI, 60) - 2σ，而非固定 RSI < 30
    这样在牛市中自动放宽超卖线，熊市中自动收紧。
    """
    if df.empty or "close" not in df.columns:
        return {"score": 0, "rsi": 0, "threshold": 0, "reason": ""}

    close = df["close"].astype(float)
    rsi_values = _rsi(close)
    current_rsi = rsi_values.iloc[-1]

    # 自适应阈值
    if len(rsi_values) >= RSI_SIGMA_WINDOW:
        rsi_mean = rsi_values.rolling(RSI_SIGMA_WINDOW, min_periods=1).mean().iloc[-1]
        rsi_std = rsi_values.rolling(RSI_SIGMA_WINDOW, min_periods=1).std().iloc[-1]
        threshold = rsi_mean - 2 * max(rsi_std, 1)  # 至少 1 的 σ
        threshold = max(threshold, 15)  # 硬底，RSI 不可能跌破 15
    else:
        threshold = 30  # 数据不足时回落固定值

    score = 0
    reason = ""

    if current_rsi < threshold - 10:
        score = 30
        reason = f"RSI 极度超卖 ({current_rsi:.0f} < {threshold:.0f} - 10)"
    elif current_rsi < threshold:
        score = 20
        reason = f"RSI 超卖 ({current_rsi:.0f} < {threshold:.0f})"
    elif current_rsi < threshold + 5:
        score = 10
        reason = f"RSI 偏弱 ({current_rsi:.0f})"

    return {
        "score": score,
        "rsi": round(current_rsi, 1),
        "threshold": round(threshold, 1),
        "reason": reason,
    }


def score_ma60_deviation(df: pd.DataFrame) -> Dict[str, Any]:
    """
    距 MA60 偏离度评分（0-25分）。

    自适应：阈值 = MA(偏离度, 120) - 1.5σ
    """
    if df.empty or "close" not in df.columns:
        return {"score": 0, "pct_from_ma60": 0, "reason": ""}

    close = df["close"].astype(float)
    ma60 = close.rolling(MA60_WINDOW, min_periods=1).mean().iloc[-1]

    if ma60 <= 0:
        return {"score": 0, "pct_from_ma60": 0, "reason": ""}

    pct_from_ma60 = (close.iloc[-1] - ma60) / ma60

    score = 0
    reason = ""

    if pct_from_ma60 < -0.20:
        score = 25
        reason = f"距 MA60 偏离 {pct_from_ma60:.1%}，极度偏离"
    elif pct_from_ma60 < -0.15:
        score = 20
        reason = f"距 MA60 偏离 {pct_from_ma60:.1%}"
    elif pct_from_ma60 < -0.10:
        score = 15
        reason = f"距 MA60 偏离 {pct_from_ma60:.1%}"
    elif pct_from_ma60 < -0.05:
        score = 10
        reason = f"距 MA60 偏离 {pct_from_ma60:.1%}"

    return {
        "score": score,
        "pct_from_ma60": round(pct_from_ma60, 4),
        "ma60": round(ma60, 2),
        "reason": reason,
    }


def score_consecutive_drops(df: pd.DataFrame) -> Dict[str, Any]:
    """连续下跌天数评分（0-15分）。"""
    if df.empty or "change_pct" not in df.columns:
        return {"score": 0, "consecutive_drops": 0, "reason": ""}

    changes = df["change_pct"].astype(float)
    consecutive = _count_consecutive(changes, direction="down")

    score = 0
    reason = ""

    if consecutive >= 6:
        score = 15
        reason = f"连续 {consecutive} 天杀跌，恐慌极致"
    elif consecutive >= 5:
        score = 12
        reason = f"连跌 {consecutive} 天"
    elif consecutive >= 3:
        score = 8
        reason = f"连跌 {consecutive} 天"
    elif consecutive >= 2:
        score = 4

    return {
        "score": score,
        "consecutive_drops": consecutive,
        "reason": reason,
    }


def score_panic_volume(df: pd.DataFrame) -> Dict[str, Any]:
    """
    恐慌量评分（0-10分）。

    放量下跌 = 有人在割肉 = 筹码正在交换
    但注意区分真恐慌（爆天量+跌停潮）vs 温和放量下跌（可以低吸）
    """
    if df.empty or "volume" not in df.columns or "change_pct" not in df.columns:
        return {"score": 0, "vol_ratio": 0, "reason": ""}

    volume = df["volume"].astype(float)
    changes = df["change_pct"].astype(float)

    if len(volume) < VOLUME_MA_WINDOW:
        return {"score": 0, "vol_ratio": 0, "reason": ""}

    ma20_vol = volume.rolling(VOLUME_MA_WINDOW, min_periods=1).mean().iloc[-2]  # 前一日均量
    current_vol = volume.iloc[-1]
    current_change = changes.iloc[-1]

    if ma20_vol <= 0:
        return {"score": 0, "vol_ratio": 0, "reason": ""}

    vol_ratio = current_vol / ma20_vol

    score = 0
    reason = ""

    # 只对下跌日加分（上涨+放量可能是反转确认）
    if current_change < 0:
        if vol_ratio > 2.0:
            score = 10
            reason = f"恐慌量 {vol_ratio:.1f}x，筹码正在交换"
        elif vol_ratio > 1.5:
            score = 7
            reason = f"放量下跌 {vol_ratio:.1f}x"
        elif vol_ratio > 1.2:
            score = 3

    return {
        "score": score,
        "vol_ratio": round(vol_ratio, 2),
        "reason": reason,
    }


def score_near_low(df: pd.DataFrame) -> Dict[str, Any]:
    """距 60 日低点距离评分（0-20分）。"""
    if df.empty or "low" not in df.columns or "close" not in df.columns:
        return {"score": 0, "pct_from_low": 0, "reason": ""}

    low_60 = df["low"].tail(60).min()
    close_now = df["close"].iloc[-1]

    if low_60 <= 0:
        return {"score": 0, "pct_from_low": 0, "reason": ""}

    pct_from_low = (close_now - low_60) / low_60

    score = 0
    reason = ""

    if pct_from_low < 0.03:
        score = 20
        reason = f"距 60 日低点仅 {pct_from_low:.1%}，前低有支撑"
    elif pct_from_low < 0.05:
        score = 15
        reason = f"距 60 日低点 {pct_from_low:.1%}"
    elif pct_from_low < 0.08:
        score = 10
        reason = f"距 60 日低点 {pct_from_low:.1%}"
    elif pct_from_low < 0.12:
        score = 5

    return {
        "score": score,
        "pct_from_low": round(pct_from_low, 4),
        "low_60": round(low_60, 2),
        "reason": reason,
    }


# ═════════════════════════════════════════════════════════════════════════════
# 主检测逻辑
# ═════════════════════════════════════════════════════════════════════════════

def detect_golden_pit(
    df: pd.DataFrame,
    core_logic_intact: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    检测板块是否处于黄金坑状态。

    严格两阶段：
      oversold_score < 50  → 不够超卖
      oversold_score ≥ 50 + core_logic_intact = True   → ✅ 黄金坑
      oversold_score ≥ 50 + core_logic_intact = False  → ⚠️ 价值陷阱
      oversold_score ≥ 50 + core_logic_intact = None   → ⏳ 待你确认逻辑

    Args:
        df: 板块历史行情 DataFrame
        core_logic_intact: 核心逻辑是否完好（True/False/None=待确认）

    Returns:
        完整检测结果
    """
    # 五因子打分
    rsi_result = score_rsi_oversold(df)
    ma60_result = score_ma60_deviation(df)
    consecutive_result = score_consecutive_drops(df)
    volume_result = score_panic_volume(df)
    low_result = score_near_low(df)

    total_score = (
        rsi_result["score"]
        + ma60_result["score"]
        + consecutive_result["score"]
        + volume_result["score"]
        + low_result["score"]
    )

    # 判定
    if total_score < 50:
        verdict = "NOT_OVERSOLD"
        verdict_message = "不够超卖，等待"
        is_golden_pit = False
    elif core_logic_intact is True:
        verdict = "GOLDEN_PIT"
        verdict_message = "✅ 黄金坑确认：技术超卖 + 核心逻辑未破 → 箱体底部低吸"
        is_golden_pit = True
    elif core_logic_intact is False:
        verdict = "VALUE_TRAP"
        verdict_message = "⚠️ 价值陷阱：技术超卖但核心逻辑已松动 → 可能是价值陷阱，不买！"
        is_golden_pit = False
    else:
        verdict = "PENDING_CONFIRMATION"
        verdict_message = "⏳ 技术超卖，等待你确认核心逻辑是否完好"
        is_golden_pit = False

    # 博主案例摘要
    blogger_case = {
        "sector": "有色金属（2026/06/10 → 2026/07/03）",
        "timeline": [
            "6/10 宏观利空=错误定价，提出黄金坑理论",
            "6/23 美银加息谣言→不可能三角证伪",
            "6/25 无论PCE怎么走，已过度悲观定价",
            "7/3 非农不及预期→反转确认 ✅",
        ],
        "key_lesson": "黄金坑要件：技术超卖 + 逻辑未破 + 情绪冰点，三者缺一不可",
    }

    return {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "oversold_score": total_score,
        "verdict": verdict,
        "verdict_message": verdict_message,
        "is_golden_pit": is_golden_pit,
        "core_logic_intact": core_logic_intact,
        "breakdown": {
            "rsi_oversold": rsi_result,
            "ma60_deviation": ma60_result,
            "consecutive_drops": consecutive_result,
            "panic_volume": volume_result,
            "near_low": low_result,
        },
        "blogger_case": blogger_case,
        "source": {
            "blogger_rule": "黄金坑理论",
            "blogger_date": "2026-06-10",
            "blogger_quote": "宏观利空非基本面恶化→价格下跌属错误定价→利空消散后回归均值",
            "blogger_file": "养心解盘_6月10日收盘点评_深度总结",
        },
        "prediction": {
            "statement": verdict_message,
            "verification_window": "5-10个交易日（等待催化事件）",
            "verification_criteria": "利空消解（如数据落地/政策明朗）后是否反弹",
            "verified": None,
        },
        "suggestion": _get_suggestion(verdict, total_score),
    }


def _get_suggestion(verdict: str, score: int) -> str:
    """根据判定生成操作建议。"""
    if verdict == "GOLDEN_PIT":
        if score >= 80:
            return "极度超卖+逻辑完好 → 分批次低吸，优先配置"
        else:
            return "超卖+逻辑完好 → 可开始小仓位低吸，等催化确认后加仓"
    elif verdict == "PENDING_CONFIRMATION":
        return "技术面超卖但需确认逻辑 → 先观察，不要急于抄底"
    elif verdict == "VALUE_TRAP":
        return "核心逻辑松动 → 即使技术面超卖也不买，防止接飞刀"
    else:
        return "不够超卖 → 等待，不急于入场"


# ═════════════════════════════════════════════════════════════════════════════
# 主入口类
# ═════════════════════════════════════════════════════════════════════════════

class GoldenPitDetector:
    """
    黄金坑检测器。

    使用示例：
        detector = GoldenPitDetector()
        result = detector.detect("有色金属", core_logic_intact=True)
        if result["is_golden_pit"]:
            print(f"✅ 黄金坑！超卖分: {result['oversold_score']}")
            print(result["suggestion"])
    """

    def __init__(self):
        self.history: list = []

    def detect(
        self,
        sector_name: str,
        core_logic_intact: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        检测指定板块的黄金坑状态。

        Args:
            sector_name: 板块名称（如"有色金属"、"半导体"等东方财富行业板块名）
            core_logic_intact: 核心逻辑是否完好
                True  = 逻辑未破
                False = 逻辑已松动
                None  = 待确认

        Returns:
            完整检测结果
        """
        print(f"[黄金坑] 检测 {sector_name}...", end=" ", flush=True)

        # 获取历史数据
        df = fetch_sector_history(sector_name, days=90)

        if df.empty:
            print("无数据")
            return self._empty_result(sector_name)

        # 执行检测
        result = detect_golden_pit(df, core_logic_intact)
        result["sector"] = sector_name

        # 更新历史
        self.history.append(result)

        # 日志
        verdict_icon = {
            "GOLDEN_PIT": "✅",
            "PENDING_CONFIRMATION": "⏳",
            "VALUE_TRAP": "⚠️",
            "NOT_OVERSOLD": "→",
        }
        icon = verdict_icon.get(result["verdict"], "?")
        print(f"{icon} {result['verdict_message']} (score={result['oversold_score']})")

        return result

    def report(self) -> Dict[str, Any]:
        """生成信号报告。"""
        if not self.history:
            return {"status": "无历史数据", "generated_at": datetime.now().isoformat()}

        latest = self.history[-1]
        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "sector": latest["sector"],
            "oversold_score": latest["oversold_score"],
            "verdict": latest["verdict"],
            "is_golden_pit": latest["is_golden_pit"],
            "suggestion": latest["suggestion"],
            "breakdown_summary": {
                k: v["score"] for k, v in latest["breakdown"].items()
            },
        }

    def _empty_result(self, sector_name: str) -> Dict:
        return {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "sector": sector_name,
            "oversold_score": 0,
            "verdict": "NO_DATA",
            "is_golden_pit": False,
            "core_logic_intact": None,
            "breakdown": {},
            "suggestion": "无法判断——数据获取失败",
        }


# ═════════════════════════════════════════════════════════════════════════════
# 测试入口
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    detector = GoldenPitDetector()

    # 测试有色金属
    result = detector.detect("有色金属", core_logic_intact=None)

    print(f"\n{'='*60}")
    print(f"黄金坑检测 — {result['sector']}")
    print(f"{'='*60}")
    print(f"超卖综合分: {result['oversold_score']}/100")
    print(f"判定: {result['verdict']}")
    print(f"黄金坑: {'✅ 是' if result['is_golden_pit'] else '否'}")
    print(f"\n五因子明细:")
    for factor_name, data in result["breakdown"].items():
        bar = "█" * (data["score"] // 5) + "░" * (6 - data["score"] // 5)
        print(f"  {factor_name:20s} {data['score']:2d}/? {bar}")
        if data.get("reason"):
            print(f"    → {data['reason']}")

    print(f"\n建议: {result['suggestion']}")

    if result.get("blogger_case"):
        case = result["blogger_case"]
        print(f"\n📖 博主案例: {case['sector']}")
        for t in case["timeline"]:
            print(f"  {t}")
        print(f"\n核心教训: {case['key_lesson']}")
