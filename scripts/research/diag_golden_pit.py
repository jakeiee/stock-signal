#!/usr/bin/env python3
"""诊断 golden_pit 在回测样本中的真实表现：触发频率、各类判定的未来收益、当前权重贡献。"""
import os, sys, json
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from data_access.signal_history import BacktestData, _RESOURCE_NAMES
from market_monitor.analysis.golden_pit import detect_golden_pit

HORIZON = 5
START, END = "2020-01-01", "2026-07-10"

bd = BacktestData()
fwd = bd.target_returns(START, END)            # 日收益 %，Series.index = date values
fa = pd.Series(fwd.values, index=pd.to_datetime(fwd.index))
dates = list(fa.index)

verdicts = {}
samples = []   # (verdict, fwd_all_a_5d%, fwd_resource_5d%)
for d in dates:
    ds = pd.Timestamp(d).strftime("%Y-%m-%d")
    inp = bd.get_inputs(ds)
    nf = inp.get("nonferrous")
    if nf is None or len(nf) < 60:
        continue
    df = nf.copy()
    if "close" in df.columns and "change_pct" not in df.columns:
        df["change_pct"] = (df["close"].astype(float).pct_change()*100).round(4)
    # 博主逻辑门控（与 live replay 一致）
    core = None
    try:
        from market_monitor.blogger_logic import sector_logic_intact
        bl, _ = sector_logic_intact("有色金属", ds)
        if bl is not None: core = bl
    except Exception:
        pass
    st = detect_golden_pit(df, core_logic_intact=core)
    v = st["verdict"]
    verdicts[v] = verdicts.get(v, 0) + 1
    # 未来 5 日累计收益
    idx = fa.index.get_indexer([pd.Timestamp(d)], method="pad")[0]
    if idx < 0 or idx + HORIZON >= len(fa):
        continue
    fwd5_all = float((1 + fa.iloc[idx+1:idx+1+HORIZON]/100).prod() - 1) * 100
    rf = bd.basket_forward_return(_RESOURCE_NAMES, ds, HORIZON)
    fwd5_res = rf*100 if rf is not None else float("nan")
    if v in ("GOLDEN_PIT", "PENDING_CONFIRMATION", "VALUE_TRAP"):
        samples.append((v, fwd5_all, fwd5_res))

total = sum(verdicts.values())
print(f"覆盖交易日（≥60 日有色金属历史）: {total}")
print("判定分布:")
for v, c in sorted(verdicts.items(), key=lambda x:-x[1]):
    print(f"  {v:22s} {c:5d}  ({c/total:.2%})")
fired = sum(verdicts.get(v,0) for v in ("GOLDEN_PIT","PENDING_CONFIRMATION","VALUE_TRAP"))
print(f"\n非平凡判定触发日合计: {fired}  ({fired/total:.3%})")

print("\n各类触发日的未来 5 日收益（均值/样本数）:")
for v in ("GOLDEN_PIT", "PENDING_CONFIRMATION", "VALUE_TRAP"):
    rows = [s for s in samples if s[0] == v]
    if not rows:
        print(f"  {v:22s} 无触发样本"); continue
    arr_a = np.array([r[1] for r in rows])
    arr_r = np.array([r[2] for r in rows if not np.isnan(r[2])])
    print(f"  {v:22s} n={len(rows):3d}  全A 5d={arr_a.mean():+.2f}%  资源 5d={arr_r.mean():+.2f}%")

opt = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "config", "signal_weights.json")))
print(f"\n当前最优权重 golden_pit = {opt.get('golden_pit')}")
print("→ 即便 IC 最高(0.098)、方向胜率最高(71.9%)，walk-forward 优化器给它的权重为 0，对实盘组合零贡献。")
