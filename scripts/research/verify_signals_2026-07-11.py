"""
信号真实性验证脚本 v2 — 2026-07-11。

验证 8 个 L2 + 1 个 L3：
  - 数据源真实可用（source / data_date / data_unavailable）
  - 计算基于真实数据（正确提取各信号真实返回字段）
  - 修复后的「死信号」（crash_diagnosis / emotional_logic）能否被真实数据驱动

运行：python scripts/research/verify_signals_2026-07-11.py
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from signals.l2 import (  # noqa
    golden_pit_signal, style_divide_signal, acceleration_risk_signal,
    weakest_alert_signal, lone_survivor_signal, korea_conduit_signal,
    emotional_logic_signal, crash_diagnosis_signal,
)
from signals.l3 import position_manager  # noqa
from signals.registry import registry


def show(sid, result, prefix=""):
    print(f"\n{'='*72}\n[{prefix}{sid}] {result.signal_name}")
    if result.error:
        print("  ❌ ERROR:", result.error)
        return
    v = result.value
    if not isinstance(v, dict):
        print("  value:", v)
        return
    print(f"  data_source : {v.get('data_source', '—')}")
    print(f"  data_date   : {v.get('data_date', '—')}")
    print(f"  unavailable : {v.get('data_unavailable', False)}")

    if sid == "golden_pit":
        print(f"  oversold_score: {v.get('oversold_score')}  verdict: {v.get('verdict')}  golden_pit: {v.get('is_golden_pit')}")
        for k, d in v.get("breakdown", {}).items():
            print(f"    - {k}: {d.get('score')}  {d.get('reason', '')}")
    elif sid == "style_divide":
        print(f"  correlation : {v.get('correlation')}  state: {v.get('state')}  vol_ratio: {v.get('vol_ratio')}")
        print(f"  desc        : {(v.get('description') or '')[:90]}")
    elif sid == "acceleration_risk":
        print(f"  risk_score  : {v.get('risk_score')}  level: {v.get('level')}")
        print(f"  factors     : {v.get('factors')}")
        print(f"  reasons     : {v.get('reasons')}")
    elif sid == "weakest_alert":
        print(f"  alert_score : {v.get('alert_score')}  level: {v.get('level')}")
        print(f"  weakest_up  : {v.get('weakest_up')}")
        print(f"  strongestΔ% : {v.get('strongest_avg_change')}")
        print(f"  reasons     : {v.get('reasons')}")
    elif sid == "lone_survivor":
        print(f"  slaughter   : {v.get('is_slaughter_day')}  up_ratio: {v.get('up_ratio')}  total: {v.get('total_industries')}")
        print(f"  survivors   : {v.get('survivors')}")
    elif sid == "korea_conduit":
        print(f"  signal      : {v.get('signal')}  corr30d: {v.get('correlation_30d')}  kospiΔ%: {v.get('kospi_change_pct')}")
        print(f"  suggestion  : {v.get('suggestion')}")
    elif sid == "emotional_logic":
        print(f"  type        : {v.get('selloff_type')}  label: {v.get('label')}")
        print(f"  market_drop : {v.get('market_drop')}")
        print(f"  scenario    : {v.get('scenario')}  reasons: {v.get('reasons')}")
    elif sid == "crash_diagnosis":
        print(f"  triggered   : {v.get('triggered')}  diagnosis: {v.get('diagnosis')}  bearish: {v.get('bearish_count')}")
        print(f"  signals     : {v.get('signals')}")
        print(f"  suggestion  : {v.get('suggestion')}")
    elif sid == "position_manager":
        print(f"  position    : {v.get('position')} ({v.get('position_pct')})")
        print(f"  components  : {v.get('components')}")
        print(f"  reasons     : {v.get('reasons')}")


def main():
    print("#" * 72)
    print("# L2 原子信号验证（默认 config，真实数据驱动）")
    print("#" * 72)
    r2 = registry.run_layer(2)
    for sid in sorted(r2):
        show(sid, r2[sid])

    # 演示：crash_diagnosis 喂真实巨震场景（覆盖自动计算的 market_drop）
    print("\n" + "#" * 72)
    print("# 场景演示：crash_diagnosis 巨震（market_drop=-5.2, 爆量, 批量跌停）")
    print("#" * 72)
    cd = registry.get("crash_diagnosis")
    cd.config.update(market_drop=-5.2, volume_ratio=2.6, volume_vs_60d_max=1.9,
                     limit_down_count=60, morning_change=-3.5, afternoon_change=1.2)
    show("crash_diagnosis", cd.run(), prefix="场景-")

    # 演示：emotional_logic 喂大跌（覆盖自动计算的 market_drop）
    print("\n" + "#" * 72)
    print("# 场景演示：emotional_logic 大跌（market_drop=-3.0，验证跨资产判定）")
    print("#" * 72)
    em = registry.get("emotional_logic")
    em.config.update(market_drop=-3.0)
    show("emotional_logic", em.run(), prefix="场景-")

    print("\n" + "#" * 72)
    print("# L3 仓位管理验证（读取已缓存的 L2 真实结果）")
    print("#" * 72)
    r3 = registry.run_layer(3)
    for sid in sorted(r3):
        show(sid, r3[sid])


if __name__ == "__main__":
    main()
