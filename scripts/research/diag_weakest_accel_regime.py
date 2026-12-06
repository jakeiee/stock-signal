#!/usr/bin/env python3
"""
weakest_alert / acceleration_risk 方向 regime 复核（新框架：②类方向抵消检验）.

背景：
  replay.py 在 2026-07-19 体检时把这两个信号从"偏空"翻转成"偏多"
  （acceleration HIGH_RISK→+0.7；weakest STRONG_ALERT→+0.5），
  依据是"看空日后续收益为正（样本外 +0.54% / +3.66%）"——单一方向判断。
  新框架质疑：这种单一 IC 符号可能是 ②类（方向随 regime 抵消），
  翻转未必稳健。本脚本分段验证。

方法：
  1. 用 bd.series 直接取 chinext / sw_industries 历史，逐日重算两信号 state/score
     （与 replay 同一套纯函数，忠实还原历史序列，不重放全部12信号以求快）。
  2. 目标变量：国证A指(sz399317) 未来5日累计收益%（与回测同口径）。
  3. regime 代理：国证A指 60日累计收益 → UP(>+5%) / DOWN(<-5%) / SIDE。
  4. 分段报告：
     - 当前 eff_tilt（翻后偏多映射）IC 与方向
     - 原始 score IC（真实单调方向）
     - 触发日 vs 非触发日 平均未来收益(edge) 与触发率
  5. 判据：若 eff_tilt/原始 score 的 IC 符号在各 regime 一致 → 真方向（翻转稳健）；
           若符号翻转 → ②类方向抵消，翻转脆弱，需 regime gate / 条件映射。
"""
import os, sys, json, warnings
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
sys.path.insert(0, _ROOT)

from data_access.signal_history import BacktestData
from market_monitor.analysis.acceleration_risk import compute_acceleration_risk
from market_monitor.analysis.weakest_alert import find_extreme_sectors
from signals.replay import _ensure_cols, _map_acceleration, _map_weakest

START, END = "2020-01-01", "2026-07-10"
HORIZON = 5


def ic(x, y):
    x = np.asarray(x, float); y = np.asarray(y, float)
    m = ~np.isnan(x) & ~np.isnan(y)
    if m.sum() < 10 or x[m].std() == 0:
        return float("nan")
    return float(np.corrcoef(x[m], y[m])[0, 1])


def edge_on_fire(mask_fire, y):
    """触发日 vs 非触发日 平均未来收益差(edge, %) 与各自均值。"""
    y = np.asarray(y, float)
    mf = mask_fire & ~np.isnan(y)
    if mf.sum() == 0:
        return None, None, None
    fire = y[mf].mean()
    non = y[~mask_fire & ~np.isnan(y)].mean()
    return float(fire), float(non), float(fire - non)


def main():
    bd = BacktestData()
    fwd = bd.target_returns(START, END)
    dates = list(fwd.index)
    ax_daily = pd.Series(fwd.values, index=dates)          # 国证A指日收益%
    # 未来 horizon 日累计收益%（T 看未来）
    fut = (1 + ax_daily / 100).rolling(HORIZON).apply(np.prod, raw=True) - 1
    fwd_ret = (fut * 100).shift(-HORIZON)
    # regime：60日累计收益
    reg60 = ax_daily.rolling(60).sum()

    # ── acceleration：chinext 历史 ──
    ch = bd.series("chinext").copy()
    ch = _ensure_cols(ch)
    ch = ch.sort_values("date")
    chx = ch.set_index("date")
    acc_state, acc_score = {}, {}
    for d in dates:
        dt = pd.Timestamp(d)
        win = chx.loc[:dt].tail(30)
        if len(win) < 14:
            acc_state[d] = None; acc_score[d] = np.nan
            continue
        st = compute_acceleration_risk(win.reset_index())
        acc_state[d] = st.get("level")
        acc_score[d] = float(st.get("risk_score", 0) or 0)

    # ── weakest：sw_industries 历史 ──
    sw = bd.series("sw_industries").copy()
    sw = sw.sort_values(["name", "date"])
    # 每行业日收益
    sw["chg"] = sw.groupby("name")["close"].pct_change() * 100
    wide = sw.pivot_table(index="date", columns="name", values="chg")
    weak_state, weak_score = {}, {}
    for d in dates:
        ds = pd.Timestamp(d)
        if ds not in wide.index:
            weak_state[d] = None; weak_score[d] = np.nan
            continue
        row = wide.loc[ds].dropna()
        if row.empty:
            weak_state[d] = None; weak_score[d] = np.nan
            continue
        sectors = [{"name": n, "change_pct": float(v)} for n, v in row.items()]
        st = find_extreme_sectors(sectors)
        weak_state[d] = st.get("level")
        weak_score[d] = float(st.get("alert_score", 0) or 0)

    # ── 组装面板 ──
    rec = []
    for d in dates:
        fr = fwd_ret.get(d)
        r60 = reg60.get(d)
        if pd.isna(fr) or pd.isna(r60):
            continue
        # regime 标签
        if r60 > 5: regime = "UP"
        elif r60 < -5: regime = "DOWN"
        else: regime = "SIDE"
        # acceleration eff_tilt（翻后偏多映射）
        a_state = acc_state.get(d)
        a_score = acc_score.get(d)
        a_eff = np.nan
        if a_state is not None:
            t, c = _map_acceleration({"level": a_state})
            a_eff = t * c
        # weakest eff_tilt
        w_state = weak_state.get(d)
        w_score = weak_score.get(d)
        w_eff = np.nan
        if w_state is not None:
            t, c = _map_weakest({"level": w_state})
            w_eff = t * c
        rec.append({
            "date": d, "fwd": fr, "regime": regime,
            "acc_state": a_state, "acc_score": a_score, "acc_eff": a_eff,
            "weak_state": w_state, "weak_score": w_score, "weak_eff": w_eff,
        })
    df = pd.DataFrame(rec)
    df = df[~df["fwd"].isna()]
    print(f"面板: {len(df)} 交易日; 触发覆盖 acc={df['acc_eff'].notna().mean():.2f} weak={df['weak_eff'].notna().mean():.2f}")

    out = {}
    for sig, stcol, scol, effcol, fire_levels in [
        ("acceleration_risk", "acc_state", "acc_score", "acc_eff", ["HIGH_RISK", "ELEVATED"]),
        ("weakest_alert", "weak_state", "weak_score", "weak_eff", ["STRONG_ALERT", "MODERATE_ALERT"]),
    ]:
        sub = df.dropna(subset=[effcol])
        r = {"n": int(len(sub))}
        # 全样本
        r["ic_eff_all"] = ic(sub[effcol], sub["fwd"])
        r["ic_score_all"] = ic(sub[scol], sub["fwd"])
        fire = sub[stcol].isin(fire_levels)
        fa, na, ed = edge_on_fire(fire.values, sub["fwd"].values)
        r["fire_rate"] = float(fire.mean())
        r["fire_avg_fwd"] = fa; r["nonfire_avg_fwd"] = na; r["edge_all"] = ed
        # 分段
        by_reg = {}
        for reg in ["UP", "DOWN", "SIDE"]:
            s2 = sub[sub["regime"] == reg]
            if len(s2) < 20:
                by_reg[reg] = {"n": int(len(s2)), "ic_eff": None, "ic_score": None,
                               "edge": None, "fire_rate": None}
                continue
            ic_e = ic(s2[effcol], s2["fwd"])
            ic_s = ic(s2[scol], s2["fwd"])
            f2 = s2[stcol].isin(fire_levels)
            fa2, na2, ed2 = edge_on_fire(f2.values, s2["fwd"].values)
            by_reg[reg] = {"n": int(len(s2)), "ic_eff": ic_e, "ic_score": ic_s,
                           "edge": ed2, "fire_rate": float(f2.mean()),
                           "fire_avg_fwd": fa2, "nonfire_avg_fwd": na2}
        r["by_regime"] = by_reg
        out[sig] = r

    # 打印
    for sig, r in out.items():
        print(f"\n===== {sig} =====")
        print(f"全样本 n={r['n']} 触发率={r['fire_rate']:.2%}")
        print(f"  IC(eff翻后偏多)={r['ic_eff_all']:+.3f}  IC(raw score)={r['ic_score_all']:+.3f}")
        print(f"  edge(触发-非触发)={r['edge_all']:+.3f}%  触发日fwd={r['fire_avg_fwd']:+.3f} 非触发={r['nonfire_avg_fwd']:+.3f}")
        print(f"  {'regime':7s} {'n':>5s} {'IC_eff':>8s} {'IC_score':>9s} {'edge':>8s} {'fire%':>7s}")
        for reg in ["UP", "DOWN", "SIDE"]:
            b = r["by_regime"][reg]
            ic_e = f"{b['ic_eff']:+.3f}" if b['ic_eff'] is not None else "  N/A"
            ic_s = f"{b['ic_score']:+.3f}" if b['ic_score'] is not None else "  N/A"
            ed = f"{b['edge']:+.3f}" if b['edge'] is not None else "  N/A"
            fr = f"{b['fire_rate']:.2%}" if b['fire_rate'] is not None else "  N/A"
            print(f"  {reg:7s} {b['n']:5d} {ic_e:>8s} {ic_s:>9s} {ed:>8s} {fr:>7s}")
        # 判定：先按触发率区分"可验证 / 不可验证"
        if r["fire_rate"] < 0.01:
            verdict = "样本不足(罕见触发<1%): 无法稳健验证翻转, 建议降级为预警(不参与仓位倾斜)"
        else:
            # 仅在"有触发"的 regime 内看方向是否一致（不触发的regime不参与方向判定）
            fired_regs = [reg for reg in ["UP", "DOWN", "SIDE"]
                          if r["by_regime"][reg]["fire_rate"] is not None
                          and r["by_regime"][reg]["fire_rate"] > 0]
            s_eff = [np.sign(r["by_regime"][reg]["ic_eff"]) for reg in fired_regs
                     if r["by_regime"][reg]["ic_eff"] is not None]
            s_sco = [np.sign(r["by_regime"][reg]["ic_score"]) for reg in fired_regs
                     if r["by_regime"][reg]["ic_score"] is not None]
            if len(set(s_eff)) <= 1 and len(set(s_sco)) <= 1:
                verdict = "真方向(有触发regime一致)→翻转稳健"
            else:
                verdict = "②类方向抵消(符号翻转)→翻转脆弱,需regime gate"
            # 附注：若某regime完全不触发，单独提示
            zero_regs = [reg for reg in ["UP", "DOWN", "SIDE"]
                         if r["by_regime"][reg]["fire_rate"] == 0.0]
            if zero_regs:
                verdict += f" | 注:{','.join(zero_regs)} regime 从不触发"
        out[sig]["verdict"] = verdict
        print(f"  >>> 判定: {verdict}")

    with open(os.path.join(_ROOT, "data", "weakest_accel_regime.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2, default=str)
    print("\n已写入 data/weakest_accel_regime.json")


if __name__ == "__main__":
    main()
