"""
强势板块加速/巨震预警 — Acceleration Risk Detection.

核心逻辑（源自股痴养心博主框架）：
  "科技连续加速+集体暴动 → 加速后可能巨震 → 不等于见顶，深水=低吸窗口"

四因子加权（满分100）：
  RSI(14) 过热    — 40分
  距MA20偏离       — 30分
  连续阳线数       — 20分
  涨速加速         — 10分

实战信号：
  risk > 70 → 持筹者盛宴，不追高
  risk > 70 + 日内深水 > 3% → 低吸做T窗口
  risk < 30 → 加速风险释放完毕
"""

import pandas as pd
import numpy as np
from datetime import datetime
from typing import Optional, Dict, Any


def _safe_float(val, default: float = 0.0) -> float:
    try: return float(str(val).replace(",", ""))
    except: return default


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1/period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))


def _ma(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window=window, min_periods=1).mean()


def fetch_index_data(symbol: str = "sz399006", days: int = 30) -> pd.DataFrame:
    """获取指数日线数据（成长/科技侧，默认创业板指）。

    数据源：L1 适配层 get_index_daily（优先新浪，东财兜底）。
    申万代码（如 801080）会自动映射为可用新浪代理指数。
    """
    from market_monitor.data_sources.market_index import get_index_daily, resolve_index_symbol
    try:
        resolved = resolve_index_symbol(symbol)
        res = get_index_daily(resolved, days=days + 10)
        df = res.get("df")
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.tail(days).reset_index(drop=True)
        return df
    except Exception as e:
        print(f"[加速预警] 数据获取失败: {e}")
        return pd.DataFrame()


def compute_acceleration_risk(df: pd.DataFrame) -> Dict[str, Any]:
    """
    四因子加权计算加速风险分。

    Args:
        df: 指数日线 DataFrame (date, close, change_pct, high, low)

    Returns:
        {risk_score: 0-100, level, factors, suggestion}
    """
    if df.empty or len(df) < 14:
        return _empty_result()

    close = df["close"]
    changes = df["change_pct"].values

    score = 0
    reasons = []

    # 因子1：RSI过热 (0-40分)
    rsi_val = _rsi(close).iloc[-1]
    if rsi_val > 80:
        score += 40; reasons.append(f"RSI极度过热({rsi_val:.0f})")
    elif rsi_val > 70:
        score += 25; reasons.append(f"RSI过热({rsi_val:.0f})")
    elif rsi_val > 60:
        score += 10; reasons.append(f"RSI偏强({rsi_val:.0f})")

    # 因子2：距MA20偏离 (0-30分)
    ma20 = _ma(close, 20).iloc[-1]
    pct_from_ma20 = (close.iloc[-1] - ma20) / ma20 if ma20 > 0 else 0
    if pct_from_ma20 > 0.15:
        score += 30; reasons.append(f"距MA20偏离{pct_from_ma20:.1%}")
    elif pct_from_ma20 > 0.10:
        score += 20; reasons.append(f"距MA20偏离{pct_from_ma20:.1%}")
    elif pct_from_ma20 > 0.05:
        score += 10

    # 因子3：连续阳线数 (0-20分)
    consecutive = 0
    for c in reversed(changes):
        if c > 0: consecutive += 1
        else: break
    if consecutive >= 5: score += 20; reasons.append(f"连阳{consecutive}天")
    elif consecutive >= 3: score += 10

    # 因子4：涨速加速 (0-10分)
    if len(changes) >= 10:
        recent = sum(changes[-5:])
        prior = sum(changes[-10:-5])
        if prior > 0 and recent > 2 * prior:
            score += 10; reasons.append("涨速加速（后5日 > 前5日×2）")
        elif recent > prior:
            score += 5

    score = min(score, 100)

    # 等级
    if score >= 70: level = "HIGH_RISK"
    elif score >= 50: level = "ELEVATED"
    elif score >= 30: level = "MODERATE"
    else: level = "LOW"

    suggestions = {
        "HIGH_RISK": "持筹者盛宴，不追高→日内深水(<-3%)=低吸做T窗口",
        "ELEVATED": "谨慎追高，只做低吸",
        "MODERATE": "正常持有",
        "LOW": "加速风险已释放，可考虑建仓",
    }

    return {
        "risk_score": score,
        "level": level,
        "suggestion": suggestions[level],
        "factors": {
            "rsi": round(rsi_val, 1),
            "pct_from_ma20": round(pct_from_ma20, 4),
            "consecutive_up": consecutive,
        },
        "reasons": reasons,
        "source": {"rule": "加速预警", "date": "2026-06-24", "quote": "加速≠逃顶，深水=低吸窗口"},
    }


class AccelerationRiskTracker:
    def __init__(self, symbol: str = "801080"):
        self.symbol = symbol

    def detect(self) -> Dict[str, Any]:
        df = fetch_index_data(self.symbol)
        result = compute_acceleration_risk(df)
        result["symbol"] = self.symbol
        result["date"] = datetime.now().strftime("%Y-%m-%d")
        return result


def _empty_result() -> Dict:
    return {"risk_score": 0, "level": "NO_DATA", "suggestion": "数据不足", "factors": {}, "reasons": []}


if __name__ == "__main__":
    t = AccelerationRiskTracker()
    r = t.detect()
    print(f"加速风险: {r['risk_score']}/100 [{r['level']}]")
    for reason in r["reasons"]: print(f"  → {reason}")
    print(f"建议: {r['suggestion']}")
