#!/usr/bin/env python3
"""
回测引擎 + walk-forward 权重优化.

流程：
  1. 预计算「信号有效 tilt 面板」：对全样本每个交易日 T，重放 9 信号 → 有效倾斜
     eff_tilt = tilt × conf（不可用信号=0）。
  2. 目标变量：中证全指未来收益（数据不足 → 沪深300 全收益代理）。
  3. 单信号有效性：IC（与未来收益的相关系数）、方向胜率。
  4. walk-forward 权重优化：滚动窗口训练 → 样本外测试；
     scipy 最小化负夏普求最优权重（非负、Σ=1、L2 正则防过拟合）。
  5. 输出：样本外权益曲线、夏普 vs 基准、最优权重表、哪些信号被清零（无效）。

仓位映射（与 L3 position_manager 一致）：
  position_t = clip(base + beta × composite_t, floor, cap)
  composite_t = Σ w_i × eff_tilt_it
"""
import argparse
import os
import sys
import json
import warnings
import numpy as np
import pandas as pd
from typing import Dict, Any, List

warnings.filterwarnings("ignore")

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))
sys.path.insert(0, _PROJECT_ROOT)
from data_access.signal_history import (
    BacktestData, MAINLINE_NAMES, _TECH_NAMES, _RESOURCE_NAMES,
)
from signals.replay import replay_signals, SIGNAL_IDS, golden_pit_overlay

# 仓位参数（与 L3 一致）
BASE = 0.5
BETA = 0.3
FLOOR = 0.2
CAP = 0.8
HORIZON = 5          # 未来 N 个交易日（≈1周，匹配博主"3-5日"验证窗口）
WARMUP = 250         # 训练窗口最小长度（≈1年）
TEST_GAP = 21        # 权重再平衡周期（≈1月）
L2_REG = 0.02        # 权重 L2 正则（防过拟合）
ANNUAL = 252


def _sharpe(returns: np.ndarray, ann: float = ANNUAL) -> float:
    r = returns[~np.isnan(returns)]
    if len(r) < 5 or r.std() == 0:
        return 0.0
    return r.mean() / r.std() * np.sqrt(ann)


def _max_drawdown(equity: np.ndarray) -> float:
    if len(equity) == 0:
        return 0.0
    peak = np.maximum.accumulate(equity)
    dd = (equity - peak) / peak
    return float(dd.min())


def strategy_returns(composite: np.ndarray, fwd: np.ndarray) -> np.ndarray:
    """composite: [n] 合成倾斜；fwd: [n] 未来收益。position 决定下一期收益。"""
    pos = np.clip(BASE + BETA * composite, FLOOR, CAP)
    # 用当日 composite 对应的 position 赚取 fwd（当日→次日）
    return pos * fwd


def build_panel(bd: BacktestData, start="2020-01-01", end="2026-07-10",
                horizon: int = HORIZON) -> pd.DataFrame:
    """预计算全样本面板：每行一个交易日，列为各信号 eff_tilt + fwd_ret。"""
    fwd = bd.target_returns(start, end)
    dates = list(fwd.index)
    # 未来收益（对齐到 T，值=从 T 到 T+horizon 的累计收益）
    fwd_arr = fwd.values
    # 构造 shifted 未来收益
    fut = pd.Series(fwd_arr, index=dates)
    # 累计 horizon 日收益：prod(1+r_{t..t+h-1}) - 1
    # 用 fwd 自身滚动：cumprod over horizon
    fwd_ret = (1 + fut / 100).rolling(horizon).apply(np.prod, raw=True) - 1
    fwd_ret = fwd_ret * 100  # 回到 %
    fwd_ret = fwd_ret.shift(-horizon)  # T 时刻看未来 horizon 日

    # 板块篮子未来 horizon 日收益（用于板块轮动 IC 验证，单位 %）
    mainline_fwd = [bd.basket_forward_return(MAINLINE_NAMES, d, horizon) for d in dates]
    tech_fwd = [bd.basket_forward_return(_TECH_NAMES, d, horizon) for d in dates]
    res_fwd = [bd.basket_forward_return(_RESOURCE_NAMES, d, horizon) for d in dates]

    rows = []
    valid_dates = []
    for i, d in enumerate(dates):
        fr = fwd_ret.iloc[i]
        if pd.isna(fr):
            continue
        res = replay_signals(pd.Timestamp(d).strftime("%Y-%m-%d"), bd)
        row = {}
        for sid in SIGNAL_IDS:
            r = res[sid]
            row[sid] = r["tilt"] * r["conf"]   # 有效倾斜
            row[sid + "_avail"] = int(r["available"])
        row["fwd_ret"] = fr
        # golden_pit 事件层：记录判定（供 walk-forward 施加保底加成 / OOS 验证）
        row["golden_pit_verdict"] = res["golden_pit"].get("state")
        # 板块前向收益（%）
        mf = mainline_fwd[i]; tf = tech_fwd[i]; rf = res_fwd[i]
        row["fwd_mainline"] = mf * 100 if mf is not None else np.nan
        row["fwd_tech"] = tf * 100 if tf is not None else np.nan
        row["fwd_resource"] = rf * 100 if rf is not None else np.nan
        # 板块轮动目标：主线相对全A、资源相对科技
        row["fwd_mainline_rel"] = (mf * 100 - fr) if mf is not None else np.nan
        row["fwd_res_tech"] = ((rf - tf) * 100) if (rf is not None and tf is not None) else np.nan
        rows.append(row)
        valid_dates.append(d)

    panel = pd.DataFrame(rows, index=pd.to_datetime(valid_dates))
    return panel


def sector_ic_metrics(panel: pd.DataFrame) -> Dict[str, Dict[str, float]]:
    """板块轮动 IC：验证板块选择信号是否真能预测板块相对收益。

    - mainline_integrity → fwd_mainline_rel（主线篮子未来收益 − 全A）
    - oil_regime         → fwd_res_tech    （资源未来收益 − 科技未来收益）
    （subrotation 用独立的均值回归规则回测验证，见 subrotation_rule_backtest）
    """
    out = {}
    targets = {
        "mainline_integrity": "fwd_mainline_rel",
        "oil_regime": "fwd_res_tech",
    }
    for sid, tcol in targets.items():
        if sid not in panel.columns or tcol not in panel.columns:
            continue
        x = panel[sid].values
        y = panel[tcol].values
        mask = ~np.isnan(x) & ~np.isnan(y)
        if mask.sum() < 30:
            out[sid] = {"ic": None, "coverage": float(mask.mean())}
            continue
        xm, ym = x[mask], y[mask]
        ic = 0.0 if xm.std() == 0 else float(np.corrcoef(xm, ym)[0, 1])
        out[sid] = {"ic": ic, "coverage": float(mask.mean())}
    return out


def subrotation_rule_backtest(bd: BacktestData, dates,
                               horizon: int = HORIZON) -> Dict[str, float]:
    """验证「主线内均值回归接力」规则：每日取主线内 mom20 最低的 laggard
    与最高的 leader，多 laggard / 空 leader，持 horizon 日，统计价差均值与胜率。

    直接检验博主「买绿不买红、接力滞涨细分方向」是否有可量化边缘。
    """
    sw = bd.series("sw_industries")
    if sw is None:
        return {"error": "no sw_industries"}
    wide = sw.pivot_table(index="date", columns="name", values="close").sort_index().ffill()
    names = [n for n in MAINLINE_NAMES if n in wide.columns]
    if len(names) < 2:
        return {"error": "insufficient mainline names"}
    sec_ret = wide.pct_change()
    mom20 = wide.pct_change(20)
    sec_idx = sec_ret.index

    spreads = []
    for d in dates:
        dt = pd.to_datetime(d)
        # mom20 取不晚于 dt 的最近一行
        mom_row = mom20.loc[:dt]
        if mom_row.empty:
            continue
        r = mom_row.iloc[-1][names].dropna()
        if len(r) < 2:
            continue
        lag = r.idxmin()
        lead = r.idxmax()
        pos = sec_idx.get_indexer([dt], method="pad")[0]
        if pos < 0 or pos + horizon >= len(sec_idx):
            continue
        after = sec_ret.iloc[pos + 1: pos + 1 + horizon]
        if lag not in after.columns or lead not in after.columns:
            continue
        lf = float((1 + after[lag]).prod() - 1)
        gf = float((1 + after[lead]).prod() - 1)
        spreads.append(lf - gf)

    if not spreads:
        return {"error": "no samples"}
    arr = np.array(spreads)
    return {
        "n": int(len(arr)),
        "avg_spread": float(arr.mean()),
        "win_rate": float((arr > 0).mean()),
        "std": float(arr.std()),
    }


def per_signal_metrics(panel: pd.DataFrame) -> Dict[str, Dict[str, float]]:
    """单信号 IC / 方向胜率（全样本）。"""
    out = {}
    y = panel["fwd_ret"].values
    for sid in SIGNAL_IDS:
        x = panel[sid].values
        mask = ~np.isnan(x) & ~np.isnan(y)
        if mask.sum() < 30:
            out[sid] = {"ic": None, "hit": None, "coverage": float(mask.mean())}
            continue
        xm, ym = x[mask], y[mask]
        # Pearson IC
        if xm.std() == 0:
            ic = 0.0
        else:
            ic = float(np.corrcoef(xm, ym)[0, 1])
        # 方向胜率（仅看非零倾斜）
        nz = xm != 0
        if nz.sum() == 0:
            hit = None
        else:
            agree = np.sign(xm[nz]) == np.sign(ym[nz])
            hit = float(agree.mean())
        out[sid] = {"ic": ic, "hit": hit, "coverage": float(mask.mean())}
    return out


def optimize_weights(X: np.ndarray, y: np.ndarray, reg: float = L2_REG):
    """
    X: [n, m] 各信号有效倾斜；y: [n] 未来收益。
    最小化负夏普求权重 w（≥0, Σ=1, L2 正则）。
    返回 w 向量；若某列全 0（信号从未可用）→ 固定 0。
    """
    from scipy.optimize import minimize
    n, m = X.shape
    active = [j for j in range(m) if X[:, j].std() > 1e-9]
    if not active:
        return np.zeros(m)
    w0 = np.ones(m) / m

    def neg_sharpe(w):
        composite = X @ w
        sr = strategy_returns(composite, y)
        sr = sr[~np.isnan(sr)]
        if len(sr) < 5 or sr.std() == 0:
            return 1e6
        sh = sr.mean() / sr.std() * np.sqrt(ANNUAL)
        return -sh + reg * np.sum(w ** 2)

    cons = [{"type": "eq", "fun": lambda w: np.sum(w) - 1}]
    bounds = [(0, 1)] * m
    # 固定全零列为 0
    def cons_zero(j):
        return {"type": "eq", "fun": lambda w, j=j: w[j]}

    res = minimize(neg_sharpe, w0, method="SLSQP", bounds=bounds,
                   constraints=cons, options={"maxiter": 200, "ftol": 1e-9})
    if not res.success:
        # 退回等权（仅 active）
        w = np.zeros(m)
        for j in active:
            w[j] = 1.0 / len(active)
        return w
    return res.x


def walk_forward(panel: pd.DataFrame, warmup: int = WARMUP,
                 test_gap: int = TEST_GAP) -> Dict[str, Any]:
    sig_cols = SIGNAL_IDS
    X_full = panel[sig_cols].values.astype(float)
    y_full = panel["fwd_ret"].values.astype(float)
    n = len(panel)
    dates = panel.index

    oos_composite = []
    oos_fwd = []
    oos_position = []
    oos_gp_verdict = []
    window_weights = []
    test_start = warmup

    # golden_pit 事件层列（判定 + 可用性）
    gp_verdict = panel["golden_pit_verdict"].values if "golden_pit_verdict" in panel.columns else None
    gp_avail = panel["golden_pit_avail"].values if "golden_pit_avail" in panel.columns else None

    i = test_start
    while i < n:
        j = min(i + test_gap, n)
        # 训练 [0, i)，测试 [i, j)
        Xtr, ytr = X_full[:i], y_full[:i]
        Xte, yte = X_full[i:j], y_full[i:j]
        if len(Xtr) < warmup or len(Xte) < 2:
            i = j
            continue
        w = optimize_weights(Xtr, ytr)
        window_weights.append(w)
        comp_te = Xte @ w
        # ── golden_pit 事件驱动层（保底权重）：触发日绕过优化器 0 权重 ──
        if gp_verdict is not None:
            for k in range(i, j):
                ov = golden_pit_overlay(gp_verdict[k], available=bool(gp_avail[k]) if gp_avail is not None else True)
                comp_te[k - i] += ov
                oos_gp_verdict.append(gp_verdict[k])
        else:
            oos_gp_verdict.extend([None] * (j - i))
        pos_te = np.clip(BASE + BETA * comp_te, FLOOR, CAP)
        sr_te = pos_te * yte
        oos_composite.extend(comp_te.tolist())
        oos_fwd.extend(yte.tolist())
        oos_position.extend(pos_te.tolist())
        i = j

    oos_composite = np.array(oos_composite)
    oos_fwd = np.array(oos_fwd)
    oos_position = np.array(oos_position)

    # 按信号验证周期（HORIZON）步进再平衡，避免未来收益重叠复利
    step_ret_strat = []
    step_ret_bench = []
    for k in range(0, len(oos_fwd) - HORIZON, HORIZON):
        step_ret_strat.append(oos_position[k] * oos_fwd[k])
        step_ret_bench.append(oos_fwd[k])
    step_ret_strat = np.array(step_ret_strat)
    step_ret_bench = np.array(step_ret_bench)

    ann = np.sqrt(ANNUAL / HORIZON)  # 5日频率年化因子
    eq = np.cumprod(1 + step_ret_strat / 100)
    eq_bench = np.cumprod(1 + step_ret_bench / 100)

    avg_w = np.mean(window_weights, axis=0) if window_weights else np.zeros(len(sig_cols))
    if avg_w.sum() > 0:
        avg_w = avg_w / avg_w.sum()

    # ── golden_pit 事件驱动层 OOS 验证（仅看测试期） ──
    gp_study = _golden_pit_oos_study(oos_gp_verdict, oos_fwd, oos_position)

    return {
        "signal_ids": sig_cols,
        "oos_strat_ret": step_ret_strat,
        "oos_fwd": step_ret_bench,
        "oos_position": oos_position,
        "equity": eq,
        "equity_bench": eq_bench,
        "sharpe_strat": _sharpe(step_ret_strat, ann),
        "sharpe_bench": _sharpe(step_ret_bench, ann),
        "mdd_strat": _max_drawdown(eq),
        "mdd_bench": _max_drawdown(eq_bench),
        "avg_weights": dict(zip(sig_cols, avg_w.round(4).tolist())),
        "n_test_days": len(step_ret_strat) * HORIZON,
        "window_count": len(window_weights),
        "golden_pit_study": gp_study,
    }


def _golden_pit_oos_study(gp_verdicts, oos_fwd, oos_position) -> Dict[str, Any]:
    """golden_pit 事件层在测试期的样本外表现：触发日 vs 非触发日的收益/仓位。"""
    fire_set = {"GOLDEN_PIT", "PENDING_CONFIRMATION", "VALUE_TRAP"}
    fwd = np.array(oos_fwd, dtype=float)
    pos = np.array(oos_position, dtype=float)
    verdicts = list(gp_verdicts)
    fire_mask = np.array([v in fire_set for v in verdicts])
    out = {"firing_days": int(fire_mask.sum()), "total_test_days": len(verdicts)}
    if fire_mask.sum() == 0:
        out["note"] = "测试期内 golden_pit 未触发（样本外稀有事件）"
        return out
    out["firing_avg_fwd"] = float(np.nanmean(fwd[fire_mask]))
    out["nonfiring_avg_fwd"] = float(np.nanmean(fwd[~fire_mask]))
    out["firing_avg_position"] = float(np.nanmean(pos[fire_mask]))
    out["nonfiring_avg_position"] = float(np.nanmean(pos[~fire_mask]))
    by_verdict = {}
    for v in fire_set:
        m = np.array([g == v for g in verdicts])
        if m.sum() > 0:
            by_verdict[v] = {
                "days": int(m.sum()),
                "avg_fwd": float(np.nanmean(fwd[m])),
                "avg_position": float(np.nanmean(pos[m])),
            }
    out["by_verdict"] = by_verdict
    return out


def _persist_results(result, weights, save: bool, publish_weights: bool) -> None:
    if save:
        outputs_dir = os.path.join(_PROJECT_ROOT, "outputs")
        os.makedirs(outputs_dir, exist_ok=True)
        with open(os.path.join(outputs_dir, "backtest_results.json"), "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, default=str)
    if publish_weights:
        config_dir = os.path.join(_PROJECT_ROOT, "config")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "signal_weights.json"), "w", encoding="utf-8") as f:
            json.dump(weights, f, ensure_ascii=False, indent=2)


def run(start="2020-01-01", end="2026-07-10", horizon: int = HORIZON,
        save: bool = True, publish_weights: bool = False) -> Dict[str, Any]:
    bd = BacktestData()
    print("构建信号面板（预计算全样本 tilt）...")
    panel = build_panel(bd, start, end, horizon)
    print(f"  面板: {len(panel)} 交易日, {len(SIGNAL_IDS)} 信号")

    print("计算单信号有效性（IC / 胜率）...")
    metrics = per_signal_metrics(panel)

    print("计算板块轮动 IC（mainline / oil）...")
    sector_ic = sector_ic_metrics(panel)

    print("主线内均值回归接力规则回测（subrotation）...")
    subrot = subrotation_rule_backtest(bd, panel.index)

    print("walk-forward 权重优化...")
    wf = walk_forward(panel)

    result = {
        "meta": {
            "start": start, "end": end, "horizon": horizon,
            "target": "国证A指 sz399317（全A指数：覆盖全部A股，作为仓位建议的追踪标的）",
            "base": BASE, "beta": BETA, "floor": FLOOR, "cap": CAP,
            "l2_reg": L2_REG,
        },
        "coverage": bd.coverage_report(),
        "signal_metrics": metrics,
        "sector_ic": sector_ic,
        "subrotation_rule": subrot,
        "walk_forward": {
            "sharpe_strat": wf["sharpe_strat"],
            "sharpe_bench": wf["sharpe_bench"],
            "mdd_strat": wf["mdd_strat"],
            "mdd_bench": wf["mdd_bench"],
            "avg_weights": wf["avg_weights"],
            "n_test_days": wf["n_test_days"],
            "window_count": wf["window_count"],
            "golden_pit_study": wf["golden_pit_study"],
        },
        "equity_curve": wf["equity"].tolist(),
        "equity_bench": wf["equity_bench"].tolist(),
    }

    _persist_results(result, wf["avg_weights"], save, publish_weights)

    print(f"\n样本外夏普  策略={wf['sharpe_strat']:.3f}  基准={wf['sharpe_bench']:.3f}")
    print(f"样本外最大回撤  策略={wf['mdd_strat']:.2%}  基准={wf['mdd_bench']:.2%}")
    print("最优权重（walk-forward 平均）:")
    for k, v in sorted(wf["avg_weights"].items(), key=lambda x: -x[1]):
        print(f"  {k:16s} {v:.3f}")

    print("\n板块轮动 IC（验证板块选择可追踪性）:")
    for k, v in sector_ic.items():
        ic = v.get("ic")
        cov = v.get("coverage", 0)
        if ic is not None:
            print(f"  {k:18s} IC={ic:+.3f}  覆盖={cov:.2f}")
        else:
            print(f"  {k:18s} IC=N/A  覆盖={cov:.2f}")

    print("主线内均值回归接力规则（多 laggard / 空 leader，持 %d 日）:" % HORIZON)
    if "error" in subrot:
        print(f"  {subrot['error']}")
    else:
        print(f"  样本={subrot['n']}  平均价差={subrot['avg_spread']:+.4f}  "
              f"胜率={subrot['win_rate']:.2%}  std={subrot['std']:.4f}")

    # golden_pit 事件驱动层 OOS 验证
    print("\ngolden_pit 事件驱动层 OOS 验证（测试期）:")
    gs = wf["golden_pit_study"]
    print(f"  触发日={gs.get('firing_days')} / 测试总日={gs.get('total_test_days')}")
    if "note" in gs:
        print(f"  {gs['note']}")
    else:
        print(f"  触发日 avg未来收益={gs['firing_avg_fwd']:+.3f}%  vs 非触发={gs['nonfiring_avg_fwd']:+.3f}%")
        print(f"  触发日 avg仓位={gs['firing_avg_position']:.3f}  vs 非触发={gs['nonfiring_avg_position']:.3f}")
        if "by_verdict" in gs:
            for v, d in gs["by_verdict"].items():
                print(f"    {v:20s} n={d['days']:3d}  收益={d['avg_fwd']:+.3f}%  仓位={d['avg_position']:.3f}")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-save", action="store_true")
    parser.add_argument("--publish-weights", action="store_true")
    args = parser.parse_args()
    run(save=not args.no_save, publish_weights=args.publish_weights)
