#!/usr/bin/env python3
"""
红利低波「底仓 + 周线 KDJ 加/减仓」规则精确回测。

规则：始终持有底仓 base；周线 J < 买入阈值 → 加仓到满仓；J > 卖出阈值 → 减回底仓。
用发布后数据（去掉回填幸存者偏差）+ 含息（分红再投资）口径。

输出：满仓基准 vs 纯择时 vs 底仓规则的网格最优，并给出一组可直接执行的参数。

用法：
    python scripts/backtest_dividend_ladder.py --offline
"""

import os
import sys
import argparse

import numpy as np
import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _HERE)
sys.path.insert(0, _ROOT)

from backtest_dividend_kdj import fetch_history, weekly_kdj, RISK_FREE, _fmt_pct  # noqa
from backtest_dividend_core_satellite import run_core_satellite  # noqa
from backtest_dividend_funds import DIV_YIELD, FUNDS, _metrics_div  # noqa

BASE_GRID = [0.4, 0.5, 0.6, 0.7, 0.8]
BUY_GRID = [-15, -10, -5, 0, 5]
SELL_GRID = [90, 100, 110, 120]
MIN_ADDS = 3  # 至少触发 3 次加仓，避免退化成纯底仓不动


def _run_ladder3(w, base, buy1, buy2, sell):
    """三档分批加仓：J<buy1 加到 mid，J<buy2 满仓，J>sell 回底仓，中性区维持。"""
    jvals = w["J"].values
    n = len(w)
    pos = np.zeros(n)
    mid = base + (1 - base) * 0.5
    state = base
    n_adds = 0
    for i in range(n):
        j = jvals[i]
        if not pd.isna(j):
            if j > sell:
                state = base
            elif j < buy2:
                if state < 1.0:
                    n_adds += 1
                state = 1.0
            elif j < buy1:
                if state < mid:
                    n_adds += 1
                state = max(state, mid)
        pos[i] = state
    return pos, n_adds


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()

    print("=" * 92)
    print("红利低波「底仓 + 周线 KDJ 加/减仓」精确回测（发布后 + 含息）")
    print("=" * 92)

    for idx_code in ["H30269", "931468", "931446"]:
        name = {"H30269": "红利低波", "931468": "红利质量", "931446": "东证红利低波"}[idx_code]
        fund = FUNDS[idx_code]
        dy = DIV_YIELD[idx_code]
        print(f"\n{'='*92}\n【{name} {idx_code}】基金 {fund['fund']} {fund['fname']}  股息率≈{dy:.1%}\n{'='*92}")

        df = fetch_history(idx_code, force=False)
        df = df[df["date"] >= pd.to_datetime(fund["launch"])].reset_index(drop=True)
        w = weekly_kdj(df)
        fv = w["J"].first_valid_index()
        if fv is None:
            continue
        w = w.loc[fv:].reset_index(drop=True)
        print(f"  回测区间 {w['date'].min().date()} ~ {w['date'].max().date()}，共 {len(w)} 周")

        # 基准：满仓含息
        pos_full = np.ones(len(w))
        bh = _metrics_div(w, pos_full, dy)
        print(f"  满仓(含息)基准: 累计 {_fmt_pct(bh['total_return'])}  年化 {_fmt_pct(bh['cagr'])}  "
              f"回撤 {_fmt_pct(bh['max_drawdown'])}")

        # 基准：纯择时 0/100
        pos0, _ = run_core_satellite(w, 0, 100, 0.0)
        pure = _metrics_div(w, pos0, dy)
        print(f"  纯择时(0/100)  : 累计 {_fmt_pct(pure['total_return'])}  回撤 {_fmt_pct(pure['max_drawdown'])}  "
              f"仓位 {_fmt_pct(pure['exposure'])}")

        # 网格：两档（底仓 ↔ 满仓）
        rows = []
        for base in BASE_GRID:
            for b in BUY_GRID:
                for s in SELL_GRID:
                    pos, n_adds = run_core_satellite(w, b, s, base)
                    m = _metrics_div(w, pos, dy)
                    rows.append({"base": base, "buy": b, "sell": s, "n_adds": n_adds, **m})
        valid = [r for r in rows if r["n_adds"] >= MIN_ADDS]

        best_ret = max(valid, key=lambda r: r["total_return"])
        best_sharpe = max(valid, key=lambda r: r["sharpe"])

        # 平衡推荐：收益 ≥ 满仓 90% 且回撤 < 满仓 的组合里，取夏普最高
        balanced = [r for r in valid
                    if r["total_return"] >= 0.9 * bh["total_return"]
                    and r["max_drawdown"] > bh["max_drawdown"]]
        if balanced:
            rec = max(balanced, key=lambda r: r["sharpe"])
        else:
            # 退而求其次：收益最接近满仓且回撤更小
            rec = max(valid, key=lambda r: r["total_return"])

        print(f"\n  ── 两档「底仓↔满仓」网格（{len(valid)} 个有效组合）──")
        print(f"  最优收益  : 底仓{best_ret['base']:.0%} J<{best_ret['buy']}/J>{best_ret['sell']}  "
              f"累计 {_fmt_pct(best_ret['total_return'])} 回撤 {_fmt_pct(best_ret['max_drawdown'])} "
              f"加仓{best_ret['n_adds']}次 仓位{_fmt_pct(best_ret['exposure'])}")
        print(f"  最优夏普  : 底仓{best_sharpe['base']:.0%} J<{best_sharpe['buy']}/J>{best_sharpe['sell']}  "
              f"累计 {_fmt_pct(best_sharpe['total_return'])} 夏普 {best_sharpe['sharpe']:.2f} "
              f"回撤 {_fmt_pct(best_sharpe['max_drawdown'])}")
        print(f"  ★ 平衡推荐 : 底仓{rec['base']:.0%} J<{rec['buy']}/J>{rec['sell']}  "
              f"累计 {_fmt_pct(rec['total_return'])} 年化 {_fmt_pct(rec['cagr'])} "
              f"回撤 {_fmt_pct(rec['max_drawdown'])} 仓位 {_fmt_pct(rec['exposure'])}")

        # 三档分批加仓（固定 buy1=0, buy2=-15, 扫 base 和 sell）
        print(f"\n  ── 三档分批加仓（J<0 加到中档、J<-15 满仓、J>卖出阈值回底仓）──")
        ladder_rows = []
        for base in [0.4, 0.5, 0.6, 0.7]:
            for s in [90, 100, 110]:
                pos, n_adds = _run_ladder3(w, base, 0, -15, s)
                m = _metrics_div(w, pos, dy)
                ladder_rows.append({"base": base, "sell": s, "n_adds": n_adds, **m})
        lvalid = [r for r in ladder_rows if r["n_adds"] >= MIN_ADDS]
        lbest = max(lvalid, key=lambda r: r["sharpe"]) if lvalid else None
        if lbest:
            print(f"  分批最优  : 底仓{lbest['base']:.0%} (J<0→75%/J<-15→满/J>{lbest['sell']}回)  "
                  f"累计 {_fmt_pct(lbest['total_return'])} 回撤 {_fmt_pct(lbest['max_drawdown'])} "
                  f"夏普 {lbest['sharpe']:.2f} 仓位 {_fmt_pct(lbest['exposure'])}")

    print(f"\n{'='*92}\n说明：以上均含息（分红再投资，按当前股息率常量近似）、发布后数据、信号周收盘成交。")
    print("「加仓次数」指从底仓提升仓位的次数；约束 ≥3 次是为避免退化成'纯底仓不动'。")
    print("=" * 92)


if __name__ == "__main__":
    main()
