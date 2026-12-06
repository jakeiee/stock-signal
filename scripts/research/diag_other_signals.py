#!/usr/bin/env python3
"""非 golden_pit 信号回测体检：用 LIVE tilt 映射重放全样本，按 tilt 符号分桶看未来5日收益。"""
import os, sys, json
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from data_access.signal_history import BacktestData
from signals.replay import replay_signals, SIGNAL_IDS

START, END = "2020-01-01", "2026-07-10"
HORIZON = 5
SKIP = "golden_pit"

bd = BacktestData()
fwd = bd.target_returns(START, END)
fa = pd.Series(fwd.values, index=pd.to_datetime(fwd.index))

# 结果容器
res = {sid: {"tilt_pos": [], "tilt_neg": [], "tilt_zero": [], "fired": 0, "avail": 0}
       for sid in SIGNAL_IDS if sid != SKIP}

dates = list(fa.index)
for d in dates:
    ds = pd.Timestamp(d).strftime("%Y-%m-%d")
    r = replay_signals(ds, bd)
    idx = fa.index.get_indexer([pd.Timestamp(d)], method="pad")[0]
    if idx < 0 or idx + HORIZON >= len(fa):
        continue
    fwd5 = float((1 + fa.iloc[idx+1:idx+1+HORIZON]/100).prod() - 1) * 100
    for sid in res:
        rec = r[sid]
        if not rec["available"]:
            continue
        res[sid]["avail"] += 1
        t = rec["tilt"]
        if t > 0:
            res[sid]["tilt_pos"].append(fwd5); res[sid]["fired"] += 1
        elif t < 0:
            res[sid]["tilt_neg"].append(fwd5); res[sid]["fired"] += 1
        else:
            res[sid]["tilt_zero"].append(fwd5)

opt = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "config", "signal_weights.json")))

print(f"{'signal':18s} {'avail%':>7s} {'fired%':>7s} {'w':>7s} | {'pos5d':>8s} {'neg5d':>8s} {'edge':>8s} {'dir?':>6s}")
print("-"*78)
rows = []
for sid in [s for s in SIGNAL_IDS if s != SKIP]:
    d = res[sid]
    navail = d["avail"]; nfired = d["fired"]
    pos = np.mean(d["tilt_pos"]) if d["tilt_pos"] else float("nan")
    neg = np.mean(d["tilt_neg"]) if d["tilt_neg"] else float("nan")
    edge = (pos - neg) if (d["tilt_pos"] and d["tilt_neg"]) else float("nan")
    avail_pct = navail/len(dates)*100
    fired_pct = nfired/len(dates)*100
    w = opt.get(sid, 0.0)
    # 方向是否自洽：pos>neg 表示"看多日确实涨更多"，映射方向正确
    dir_ok = "OK" if (not np.isnan(edge) and edge > 0) else ("REV" if (not np.isnan(edge) and edge < 0) else "-")
    print(f"{sid:18s} {avail_pct:6.1f}% {fired_pct:6.1f}% {w:7.3f} | "
          f"{pos:+.2f}% {neg:+.2f}% {edge:+.2f}% {dir_ok:>6s}")
    rows.append((sid, avail_pct, fired_pct, w, pos, neg, edge, dir_ok))

print("\n图例: avail%=有数据天数占比; fired%=发出非零倾斜天数占比; w=walk-forward权重")
print("pos5d=看多日未来5日均值; neg5d=看空日未来5日均值; edge=pos-neg(>0方向正确)")
