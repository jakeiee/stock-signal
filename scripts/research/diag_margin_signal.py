#!/usr/bin/env python3
"""融资盘 / 两融余额 信号 IC 可行性体检（长历史版，准入闸第一道）。

【数据源】优先用 scripts/fetch_margin_long.py 产出的长历史缓存
  data/history/margin_balance_long.csv
  （akshare 时间序列接口，沪深合计，2019-01 → 2026-07，约 1837 行；
   比 East Money RPTA 的 500 天分页长 3.7 倍，与系统其他信号样本窗口对齐）

【候选信号】（均基于沪深合计两融余额，天然反向/去杠杆逻辑）
  - rz_chg_5d       融资余额 5 日变化率%   （去杠杆快变量，趋势稳健）
  - rz_chg_20d      融资余额 20 日变化率%  （去杠杆慢变量）
  - rz_bal_dev252   融资余额 / 252日均线 - 1（杠杆水位，免市值，yezb 等价代理）
  - total_bal_dev252 两融余额 / 252日均线 - 1
  - rz_buy_z60      融资买入额 60 日 z（活跃度脉冲，过热反向）

【IC 口径】与 backtest_engine.per_signal_metrics 完全一致
  - 目标变量 fwd_ret = 国证A指(sz399317) 未来 HORIZON 日累计收益(%)
  - IC = Pearson corr(signal_t, fwd_ret_t)，另附 Spearman 鲁棒性
  - 方向体检：signal>0 桶 vs <0 桶 的未来5日均值差(edge)
  - 附加：最佳候选的「按自然年 IC」稳定性拆解（跨牛熊验证）

【博主叙事】7/20「融资盘出清」+ 7/31「去杠杆进入尾声」= 反向/出清逻辑
  融资余额高企/急升 → 杠杆资金拥挤看多 → 未来易跑输（反向偏空）
  融资余额急降(去杠杆/强平) → 下跌末端出清 → 未来反而偏多
"""
import os, sys, json
import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from data_access.signal_history import BacktestData

HORIZON = 5
START, END = "2019-01-01", "2026-07-31"
LONG_CACHE = os.path.join(ROOT, "data", "history", "margin_balance_long.csv")


def load_margin_long():
    if not os.path.exists(LONG_CACHE):
        print("[warn] 长历史缓存缺失，尝试生成（需联网调用 akshare）...")
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "fetch_margin_long", os.path.join(ROOT, "scripts", "fetch_margin_long.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.fetch_long(use_cache=False)
    d = pd.read_csv(LONG_CACHE, parse_dates=["date"]).sort_values("date")
    print(f"[data] 长历史两融：{d['date'].min().date()} ~ {d['date'].max().date()} ({len(d)} 行)")
    return d


def build_signal(mb: pd.DataFrame) -> pd.DataFrame:
    mb = mb.copy()
    mb["date"] = pd.to_datetime(mb["date"])
    rz = mb["rz_bal"].astype(float)
    tot = mb["total_bal"].astype(float)
    buy = mb["rz_buy"].astype(float)
    # A. 融资余额变化率（去杠杆变量）
    mb["rz_chg_5d"] = rz.pct_change(5) * 100.0
    mb["rz_chg_20d"] = rz.pct_change(20) * 100.0
    # B. 杠杆水位（免市值，yezb 等价代理）：相对 252 日均线偏离
    rm = rz.rolling(252)
    mb["rz_bal_dev252"] = (rz / rm.mean() - 1.0) * 100.0
    tm = tot.rolling(252)
    mb["total_bal_dev252"] = (tot / tm.mean() - 1.0) * 100.0
    # C. 融资买入额活跃度脉冲（60 日 z）
    bm = buy.rolling(60)
    mb["rz_buy_z60"] = (buy - bm.mean()) / bm.std()
    return mb.set_index("date")


def _pearson(a, b):
    m = np.isfinite(a) & np.isfinite(b)
    if m.sum() < 30:
        return np.nan, int(m.sum())
    return float(np.corrcoef(a[m], b[m])[0, 1]), int(m.sum())


def _spearman(a, b):
    m = np.isfinite(a) & np.isfinite(b)
    if m.sum() < 30:
        return np.nan, int(m.sum())
    ra = pd.Series(a[m]).rank().values
    rb = pd.Series(b[m]).rank().values
    return float(np.corrcoef(ra, rb)[0, 1]), int(m.sum())


def _edge(sig, fwd):
    m = np.isfinite(sig) & np.isfinite(fwd)
    if m.sum() < 60:
        return np.nan, np.nan, 0
    s, f = sig[m], fwd[m]
    pos = f[s > 0]; neg = f[s < 0]
    if len(pos) < 5 or len(neg) < 5:
        return np.nan, np.nan, int(m.sum())
    return float(pos.mean()), float(neg.mean()), int(m.sum())


def main():
    mb_raw = load_margin_long()
    mb = build_signal(mb_raw)

    bd = BacktestData()
    fwd = bd.target_returns(START, END)              # 日收益 %，index=date(str)
    fa = pd.Series(fwd.values, index=pd.to_datetime(fwd.index))
    fwd5_map = {}
    for i, d in enumerate(fa.index):
        if i + HORIZON >= len(fa):
            break
        ret = float((1 + fa.iloc[i + 1:i + 1 + HORIZON] / 100).prod() - 1) * 100
        fwd5_map[pd.Timestamp(d).strftime("%Y-%m-%d")] = ret

    cand = ["rz_chg_5d", "rz_chg_20d", "rz_bal_dev252", "total_bal_dev252", "rz_buy_z60"]
    cut = pd.Timestamp(END) - pd.Timedelta(days=365 * 3)

    summary = {}
    print(f"\n{'信号':16s} | {'全样本 IC':>10s} {'Spear':>8s} {'edge%':>8s} {'n':>6s} || {'近3年 IC':>10s} {'edge%':>8s} {'n':>6s}")
    print("-" * 94)
    for col in cand:
        s_all = mb[col]
        f_all = s_all.index.map(lambda d: fwd5_map.get(d.strftime("%Y-%m-%d")))
        a = s_all.values.astype(float)
        b = np.array([np.nan if v is None else v for v in f_all], dtype=float)

        pa, na = _pearson(a, b); ps_, _ = _spearman(a, b)
        pos_a, neg_a, na2 = _edge(a, b)
        ea = (pos_a - neg_a) if (pos_a == pos_a and neg_a == neg_a) else np.nan

        rec_mask = (s_all.index >= cut)
        a_r = a[rec_mask]; b_r = b[rec_mask]
        pr, nr = _pearson(a_r, b_r)
        pos_r, neg_r, _ = _edge(a_r, b_r)
        er = (pos_r - neg_r) if (pos_r == pos_r and neg_r == neg_r) else np.nan

        ic_all = pa if pa == pa else 0.0
        verdict = "PASS" if abs(ic_all) >= 0.02 else ("FAIL" if abs(ic_all) < 0.01 else "WATCH")
        tilt_dir = "正向" if ic_all >= 0 else "反向(取负)"
        print(f"{col:16s} | {pa:+10.3f} {ps_:+8.3f} {ea:+8.2f} {na2:6d} || {pr:+10.3f} {er:+8.2f} {nr:6d}   [{verdict}/{tilt_dir}]")

        summary[col] = {
            "ic_all": round(pa, 4) if pa == pa else None,
            "spearman_all": round(ps_, 4) if ps_ == ps_ else None,
            "edge_all": round(ea, 3) if ea == ea else None,
            "n_all": na2,
            "ic_recent3y": round(pr, 4) if pr == pr else None,
            "edge_recent3y": round(er, 3) if er == er else None,
            "n_recent3y": nr,
            "tilt_direction": tilt_dir,
            "verdict": verdict,
        }

    best = max(summary, key=lambda c: abs(summary[c]["ic_all"] or 0))
    print(f"\n→ 最佳候选：{best}  (|IC|={abs(summary[best]['ic_all'] or 0):.3f})")
    print("→ 准入结论：", "✅ 可进入 walk-forward 权重测算（下一步接 registry/replay）"
          if summary[best]["verdict"] == "PASS" else
          "⚠️ 需复核（IC 偏弱），建议先不独立入池")

    # ---- 按自然年 IC 稳定性拆解（仅对最佳候选）----
    print(f"\n=== {best} 按自然年 IC（Pearson, 国证A指未来5日收益）===")
    yearly = {}
    s_best = mb[best]
    for yr in range(2019, 2027):
        mask = s_best.index.year == yr
        sv = s_best[mask].values.astype(float)
        fv = np.array([fwd5_map.get(d.strftime("%Y-%m-%d")) for d in s_best[mask].index], dtype=float)
        ic, n = _pearson(sv, fv)
        yearly[str(yr)] = {"ic": round(ic, 4) if ic == ic else None, "n": n}
        if ic == ic:
            print(f"  {yr}: IC={ic:+7.3f}  n={n:4d}  {'+' if ic>0 else ('-' if ic<0 else ' ')}")
        else:
            print(f"  {yr}: IC=  n/a   n={n:4d}")
    summary[best]["yearly_ic"] = yearly

    out = os.path.join(ROOT, "data", "margin_ic_feasibility.json")
    json.dump({"start": START, "end": END, "horizon": HORIZON, "source": "margin_balance_long.csv",
               "candidates": summary, "best": best},
              open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"\n→ 结果已写入 {out}")


if __name__ == "__main__":
    main()
