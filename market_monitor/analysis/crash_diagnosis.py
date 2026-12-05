"""
巨震三判据 — Crash Diagnosis Detection.

核心逻辑（源自股痴养心博主框架）：
  6/29 科技暴跌时用三个问题判断是见顶还是正常回档：
    判据1：爆天量了吗？→ 否 = 不是恐慌出逃
    判据2：龙头批量跌停了吗？→ 否 = 不是泡沫破裂
    判据3：午后修复了吗？→ 有 = 有承接
  → 三否 = 正常回档，深水=机会

综合判定：
  0个利空 → NORMAL_PULLBACK：深水=机会
  1个利空 → WATCH：密切关注
  2个利空 → WARNING：减仓
  3个利空 → POTENTIAL_TOP：可能见顶，大幅减仓
"""

import numpy as np
from datetime import datetime
from typing import Dict, Any, Optional


def _safe_float(val, default: float = 0.0) -> float:
    try: return float(str(val).replace(",", ""))
    except: return default


def diagnose_crash(
    volume_ratio: float,
    volume_vs_60d_max: float = 0.0,
    limit_down_count: int = 0,
    morning_change: float = 0.0,
    afternoon_change: float = 0.0,
) -> Dict[str, Any]:
    """
    三判据崩溃诊断。

    Args:
        volume_ratio: 当日量/20日均量
        volume_vs_60d_max: 当日量占60日最大量的比例
        limit_down_count: 龙头跌停数（市值前5中跌停数）
        morning_change: 上午涨跌幅
        afternoon_change: 下午涨跌幅

    Returns:
        {diagnosis, signals, bearish_count, suggestion}
    """
    signals = []
    bearish_count = 0

    # 判据1：爆天量？
    is_blowout = volume_ratio > 2.0 or volume_vs_60d_max > 0.95
    if is_blowout:
        bearish_count += 1
        signals.append({"criterion": "爆天量", "result": True, "verdict": "利空"})
    else:
        signals.append({"criterion": "未爆量", "result": False, "verdict": "非恐慌出逃"})

    # 判据2：龙头批量跌停？
    is_leader_crash = limit_down_count >= 3
    if is_leader_crash:
        bearish_count += 1
        signals.append({"criterion": f"龙头跌停({limit_down_count}/5)", "result": True, "verdict": "利空"})
    else:
        signals.append({"criterion": f"无批量跌停({limit_down_count}/5)", "result": False, "verdict": "非泡沫破裂"})

    # 判据3：午后修复？
    recovery = afternoon_change - morning_change
    if recovery > 1.5:
        signals.append({"criterion": "午后强修复", "result": False, "verdict": "利好"})
    elif recovery > 0.5:
        signals.append({"criterion": "午后弱修复", "result": False, "verdict": "中性"})
    else:
        bearish_count += 1
        signals.append({"criterion": "午后无修复", "result": True, "verdict": "利空"})

    # 综合判定
    if bearish_count == 0:
        diagnosis = "NORMAL_PULLBACK"
        suggestion = "正常回档→深水=低吸机会"
    elif bearish_count == 1:
        diagnosis = "WATCH_CLOSELY"
        suggestion = "密切关注→可能转弱，暂不加仓"
    elif bearish_count == 2:
        diagnosis = "WARNING"
        suggestion = "风险升级→减仓至4成以下"
    else:
        diagnosis = "POTENTIAL_TOP"
        suggestion = "可能见顶→大幅减仓至2成以下"

    return {
        "diagnosis": diagnosis,
        "bearish_count": bearish_count,
        "signals": signals,
        "suggestion": suggestion,
        "source": {"rule": "巨震三判据", "date": "2026-06-29",
                    "quote": "爆天量？龙头跌停？午后修复？三否=正常回档"},
    }


class CrashDiagnosisDetector:
    """
    巨震三判据检测器。

    仅在市场大跌日（跌幅 > -2%）时调用。
    需外部提供 volume_ratio（来自 volume_pivot）和
    limit_down_count（来自市场宽度数据）。
    """

    def detect(
        self,
        market_drop: float = 0.0,
        volume_ratio: float = 1.0,
        volume_vs_60d_max: float = 0.0,
        limit_down_count: int = 0,
        morning_change: float = 0.0,
        afternoon_change: float = 0.0,
    ) -> Dict[str, Any]:
        date = datetime.now().strftime("%Y-%m-%d")

        # 只有大跌日才触发（market_drop 为带符号涨跌幅，负数=下跌）
        # 注意：必须用 market_drop > -2.0 而非 abs()，否则大涨日(如 +2.15%)会被误触发
        if market_drop > -2.0:
            return {
                "date": date, "triggered": False, "diagnosis": "NOT_TRIGGERED",
                "reason": f"当日涨跌 {market_drop:+.1f}% 未达下跌触发阈值(-2%)",
                "suggestion": "非暴跌日→不触发巨震诊断",
            }

        result = diagnose_crash(
            volume_ratio=volume_ratio,
            volume_vs_60d_max=volume_vs_60d_max,
            limit_down_count=limit_down_count,
            morning_change=morning_change,
            afternoon_change=afternoon_change,
        )
        result["date"] = date
        result["triggered"] = True
        result["market_drop"] = market_drop

        icons = {"NORMAL_PULLBACK": "✅", "WATCH_CLOSELY": "👀", "WARNING": "⚠️", "POTENTIAL_TOP": "🚨"}
        print(f"[巨震诊断] {icons.get(result['diagnosis'], '?')} {result['diagnosis']} (利空{result['bearish_count']}/3)")
        return result


if __name__ == "__main__":
    d = CrashDiagnosisDetector()

    # 测试1：模拟大跌+三否场景（正常回档）
    r1 = d.detect(market_drop=-3.0, volume_ratio=1.2, volume_vs_60d_max=0.5,
                   limit_down_count=0, morning_change=-3.0, afternoon_change=-0.5)
    print(f"\n模拟1(正常回档): {r1['diagnosis']}")
    for s in r1.get("signals", []): print(f"  {s['criterion']} → {s['verdict']}")
    print(f"建议: {r1['suggestion']}")

    # 测试2：模拟大跌+爆量+批量跌停（见顶）
    r2 = d.detect(market_drop=-5.0, volume_ratio=2.5, volume_vs_60d_max=0.98,
                   limit_down_count=4, morning_change=-4.0, afternoon_change=-5.0)
    print(f"\n模拟2(可能见顶): {r2['diagnosis']}")
    for s in r2.get("signals", []): print(f"  {s['criterion']} → {s['verdict']}")
    print(f"建议: {r2['suggestion']}")
