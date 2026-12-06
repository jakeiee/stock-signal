#!/usr/bin/env python3
"""
红利指数基金 —— 含息（分红再投资）口径回测。

背景：此前回测用的是价格指数（不含分红）。红利基金实际每年分红 ~2.7%~4.5%，
而 KDJ 择时平均只有 ~40%~60% 时间在场 → 会系统性错过分红。

本脚本：
  1. 把三只价格指数还原成「含息」口径（按当前股息率做常量日度应计近似），
     重跑「买入持有 vs 纯择时 vs 底仓+动态仓」，看分红如何拉大差距。
  2. 用 ETF 实际净值（新浪，未复权）做短期确认。

基金映射：
  563020 红利低波ETF易方达   → H30269 中证红利低波动
  159758 红利质量ETF华夏     → 931468 中证红利质量
  012708 东方红红利低波A    → 931446 中证东方红红利低波（场外）

用法：
    python scripts/backtest_dividend_funds.py --offline
"""

import os
import sys
import argparse
from datetime import datetime

import numpy as np
import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _HERE)
sys.path.insert(0, _ROOT)

from backtest_dividend_kdj import fetch_history, weekly_kdj, INDEXES, RISK_FREE, _fmt_pct  # noqa
from backtest_dividend_core_satellite import run_core_satellite  # noqa

# 当前股息率（近似，历史实际更高）
DIV_YIELD = {"H30269": 0.045, "931468": 0.027, "931446": 0.045}

FUNDS = {
    "H30269": {"fund": "563020", "fname": "红利低波ETF易方达", "sina": "sh563020",
               "est": "2023-12-06", "launch": "2013-12-19"},
    "931468": {"fund": "159758", "fname": "红利质量ETF华夏",   "sina": "sz159758",
               "est": "2021-12-20", "launch": "2020-05-21"},
    "931446": {"fund": "012708", "fname": "东方红红利低波A",   "sina": None,
               "est": "2021-12-30", "launch": "2020-04-21"},
}

BUY_GRID = [-15, -10, -5, 0, 5, 10, 15]
SELL_GRID = [80, 90, 100, 110, 120]
BASE_GRID = [0.3, 0.5, 0.7, 0.9]
MIN_ADDS = 3


def _metrics_div(w: pd.DataFrame, pos: np.ndarray, div_yield: float) -> dict:
    """含息口径：周收益 = 价格收益 + 股息率/52（只在持仓周应计）。"""
    closes = w["close"].values
    n = len(closes)
    weekly_div = div_yield / 52
    ret = np.zeros(n)
    for i in range(1, n):
        ret[i] = pos[i - 1] * (closes[i] / closes[i - 1] - 1 + weekly_div)
    equity = np.cumprod(1 + ret)
    total = equity[-1] - 1
    years = n / 52.0
    cagr = equity[-1] ** (1 / years) - 1 if equity[-1] > 0 else -1.0
    mu, sd = ret[1:].mean(), ret[1:].std()
    sharpe = (mu - RISK_FREE / 52) / sd * np.sqrt(52) if sd > 0 else 0.0
    peak = np.maximum.accumulate(equity)
    mdd = float(((equity - peak) / peak).min())
    return {"total_return": total, "cagr": cagr, "sharpe": sharpe,
            "max_drawdown": mdd, "exposure": float(pos.mean())}


def _buyhold_div(w: pd.DataFrame, div_yield: float) -> dict:
    pos = np.ones(len(w))
    return _metrics_div(w, pos, div_yield)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()

    print("=" * 90)
    print("红利指数基金 —— 含息（分红再投资）口径回测")
    print("=" * 90)

    rows = []
    for idx in INDEXES:
        code, name = idx["code"], idx["name"]
        dy = DIV_YIELD[code]
        fund = FUNDS[code]
        print(f"\n[{name} {code}] 基金 {fund['fund']} {fund['fname']}，股息率≈{dy:.1%} ...")
        df = fetch_history(code, force=False)
        # 只用发布后数据（去掉发布前中证回填的幸存者偏差）
        df = df[df["date"] >= pd.to_datetime(fund["launch"])].reset_index(drop=True)
        print(f"  发布日 {fund['launch']} 起，日线 {len(df)} 条，{df['date'].min().date()} ~ {df['date'].max().date()}")
        w = weekly_kdj(df)
        fv = w["J"].first_valid_index()
        if fv is None:
            continue
        w = w.loc[fv:].reset_index(drop=True)

        bh_no_div = _buyhold_div(w, 0.0)          # 不含息
        bh_div = _buyhold_div(w, dy)              # 含息

        # 纯择时（0/100）含息
        pos0, _ = run_core_satellite(w, 0, 100, 0.0)
        pure0100 = _metrics_div(w, pos0, dy)

        # 纯择时最优（收益，≥3次，含息）
        pure_best = None
        for b in BUY_GRID:
            for s in SELL_GRID:
                pos, n_adds = run_core_satellite(w, b, s, 0.0)
                if n_adds < MIN_ADDS:
                    continue
                m = _metrics_div(w, pos, dy)
                if pure_best is None or m["total_return"] > pure_best["total_return"]:
                    pure_best = {"buy": b, "sell": s, "n_adds": n_adds, **m}

        # 底仓+动态仓最优（收益，含息）
        cs_best = None
        for bf in BASE_GRID:
            for b in BUY_GRID:
                for s in SELL_GRID:
                    pos, n_adds = run_core_satellite(w, b, s, bf)
                    if n_adds < MIN_ADDS:
                        continue
                    m = _metrics_div(w, pos, dy)
                    if cs_best is None or m["total_return"] > cs_best["total_return"]:
                        cs_best = {"base": bf, "buy": b, "sell": s, "n_adds": n_adds, **m}

        print(f"  买入持有: 不含息 {_fmt_pct(bh_no_div['total_return'])}  含息 {_fmt_pct(bh_div['total_return'])}")
        print(f"  纯择时(0/100)含息: {_fmt_pct(pure0100['total_return'])}  (仓位 {_fmt_pct(pure0100['exposure'])})")
        print(f"  纯择时最优含息: J<{pure_best['buy']}/J>{pure_best['sell']} {_fmt_pct(pure_best['total_return'])}")
        print(f"  底仓+动仓最优含息: 底仓{cs_best['base']:.0%} J<{cs_best['buy']}/J>{cs_best['sell']} {_fmt_pct(cs_best['total_return'])}")

        rows.append({
            "name": name, "code": code, "fund": fund["fund"], "fname": fund["fname"],
            "est": fund["est"], "dy": dy,
            "bh_no_div": bh_no_div["total_return"], "bh_div": bh_div["total_return"],
            "pure0100_div": pure0100["total_return"],
            "pure0100_exposure": pure0100["exposure"],
            "pure_best": pure_best, "cs_best": cs_best,
            "gap_div": bh_div["total_return"] - pure0100["total_return"],
        })

    # 汇总
    print("\n" + "=" * 90)
    print("含息口径 汇总：买入持有 vs 择时")
    print("=" * 90)
    print(f"{'基金':<8}{'指数':<8}{'含息买入持有':>12}{'纯择时0/100含息':>16}{'择时错过分红':>12}")
    for r in rows:
        print(f"{r['fund']:<8}{r['code']:<8}{_fmt_pct(r['bh_div']):>12}{_fmt_pct(r['pure0100_div']):>16}"
              f"{_fmt_pct(r['gap_div']):>12}")

    # 基金 ETF 净值短期确认（仅两只场内 ETF）
    print("\n" + "=" * 90)
    print("ETF 实际净值短期确认（新浪，未复权价，未含分红）")
    print("=" * 90)
    try:
        import akshare as ak
        for r in rows:
            sina = FUNDS[r["code"]]["sina"]
            if not sina:
                continue
            try:
                etf = ak.fund_etf_hist_sina(symbol=sina)
                etf = etf.rename(columns={"date": "date"})
                etf["date"] = pd.to_datetime(etf["date"])
                etf = etf[["date", "open", "high", "low", "close", "volume"]].sort_values("date")
                w2 = weekly_kdj(etf)
                fv2 = w2["J"].first_valid_index()
                if fv2 is None:
                    continue
                w2 = w2.loc[fv2:].reset_index(drop=True)
                bh = w2["close"].iloc[-1] / w2["close"].iloc[0] - 1
                pos, _ = run_core_satellite(w2, 0, 100, 0.0)
                m = _metrics_div(w2, pos, 0.0)
                print(f"  {r['fund']} {r['fname']}: {len(w2)} 周（{w2['date'].min().date()}~{w2['date'].max().date()}）")
                print(f"    买入持有 {_fmt_pct(bh)}  纯择时0/100 {_fmt_pct(m['total_return'])}  "
                      f"回撤 {_fmt_pct(m['max_drawdown'])} 仓位 {_fmt_pct(m['exposure'])}")
            except Exception as e:
                print(f"  {r['fund']}: 净值获取失败 {str(e)[:80]}")
    except ImportError:
        print("  akshare 不可用，跳过 ETF 确认")

    print("\n完成。")


if __name__ == "__main__":
    main()
