#!/usr/bin/env python3
"""融资盘信号重新审视（结构/阶段框架）。

核心问题：博主"融资盘出清=未来偏多"的反向逻辑，到底在哪种 regime 成立？
融资盘机制本身是结构性的（杠杆情绪跨周期），但有效方向可能 regime 依赖：
  - 加杠杆期(UP)：杠杆升→趋势延续（动量，信号与未来收益正相关）
  - 去杠杆期(DOWN)：出清末端→反弹（反向，信号与未来收益负相关）
若两段符号相反，则全样本 IC 近零（之前的"证伪"结论），但分段后各自显著 →
说明它是"机制结构性 + 方向 regime 依赖"的混合信号，需 regime-switching 才能用。

数据源：data/history/margin_balance_long.csv（2019-2026 沪深合计两融）
IC 口径：corr(信号_t, 国证A指未来5日收益%)，与系统一致。
"""
import os, sys, json
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, ROOT)
from market_monitor.backtest_data import BacktestData

HORIZON = 5
START, END = "2019-01-01", "2026-07-31"
LONG_CACHE = os.path.join(ROOT, "data", "history", "margin_balance_long.csv")


def load():
    d = pd.read_csv(LONG_CACHE, parse_dates=["date"]).sort_values("date")
    return d


def build(mb):
    mb = mb.copy()
    mb["date"] = pd.to_datetime(mb["date"])
    rz = mb["rz_bal"].astype(float)
    tot = mb["total_bal"].astype(float)
    buy = mb["rz_buy"].astype(float)
    mb["rz_chg_20d"] = rz.pct_change(20) * 100
    rm = rz.rolling(252)
    mb["rz_bal_dev252"] = (rz / rm.mean() - 1) * 100
    bm = buy.rolling(60)
    mb["rz_buy_z60"] = (buy - bm.mean()) / bm.std()
    return mb.set_index("date")


def ic(a, b):
    m = np.isfinite(a) & np.isfinite(b)
    if m.sum() < 30:
        return None
    return float(np.corrcoef(a[m], b[m])[0, 1]), int(m.sum())


def edge(a, b):
    m = np.isfinite(a) & np.isfinite(b)
    if m.sum() < 60:
        return None
    s, f = a[m], b[m]
    pos = f[s > 0]; neg = f[s < 0]
    if len(pos) < 5 or len(neg) < 5:
        return None
    return float(pos.mean() - neg.mean())


def main():
    bd = BacktestData()
    fwd = bd.target_returns(START, END)
    aidx = pd.Series(fwd.values, index=pd.to_datetime(fwd.index))
    cum = (1 + aidx / 100).rolling(HORIZON).apply(np.prod, raw=True) - 1
    cum = cum.shift(-1) * 100

    mb = build(load())
    mb["fwd5"] = cum.reindex(mb.index)
    mb = mb.dropna(subset=["fwd5", "rz_chg_20d", "rz_bal_dev252", "rz_buy_z60"])

    cands = ["rz_chg_20d", "rz_bal_dev252", "rz_buy_z60"]
    mb["regime"] = np.where(mb["rz_chg_20d"] > 0, "UP", "DOWN")

    def gic(t, w=8, d=3):
        return f"{t[0]:+{w}.{d}f}" if t else f"{'n/a':>{w}}"
    def ged(t, w=7, d=2):
        return f"{t:+{w}.{d}f}" if t is not None else f"{'n/a':>{w}}"

    n_up = int((mb["regime"] == "UP").sum())
    n_dn = int((mb["regime"] == "DOWN").sum())
    print(f"样本 {len(mb)} 交易日; UP(加杠杆) {n_up} / DOWN(去杠杆) {n_dn}")
    print(f"\n{'信号':16s} | {'全样本IC':>9s} {'edge':>7s} | {'UP期IC':>8s} {'edge':>7s} | {'DOWN期IC':>9s} {'edge':>7s}")
    print("-" * 82)
    summary = {}
    for c in cands:
        s = mb[c].values
        f = mb["fwd5"].values
        r_all = ic(s, f); e_all = edge(s, f)
        up = mb[mb["regime"] == "UP"]
        r_up = ic(up[c].values, up["fwd5"].values); e_up = edge(up[c].values, up["fwd5"].values)
        dn = mb[mb["regime"] == "DOWN"]
        r_dn = ic(dn[c].values, dn["fwd5"].values); e_dn = edge(dn[c].values, dn["fwd5"].values)
        print(f"{c:16s} | {gic(r_all)} {ged(e_all)} | {gic(r_up)} {ged(e_up)} | {gic(r_dn)} {ged(e_dn)}")
        summary[c] = {"ic_all": r_all, "edge_all": e_all,
                      "ic_up": r_up, "edge_up": e_up,
                      "ic_down": r_dn, "edge_down": e_dn}

    out = os.path.join(ROOT, "data", "margin_revisit.json")
    json.dump({"start": START, "end": END, "n": len(mb), "n_up": n_up, "n_down": n_dn,
               "candidates": summary}, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"\n→ 写入 {out}")


if __name__ == "__main__":
    main()
