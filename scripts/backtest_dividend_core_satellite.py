#!/usr/bin/env python3
"""
红利指数 周线 KDJ ——「底仓 + 动态仓」组合回测 与 更优 J 阈值寻优。

背景：纯择时规则（J<0 买 / J>100 卖）空仓时间太长，长期上涨被踏空，累计收益跑输买入持有。

本脚本做两件事：
  A. 纯择时：更细的 J 阈值网格，找「提高在场时间」后的最优阈值。
  B. 底仓+动态仓：始终保留 base_frac 底仓（吃长期趋势），KDJ 只调度动态仓
     （J<买入阈值 → 满仓；J>卖出阈值 → 退回底仓）。资金利用率 = 平均仓位。

用法：
    python scripts/backtest_dividend_core_satellite.py
    python scripts/backtest_dividend_core_satellite.py --offline
"""

import os
import sys
import argparse
from datetime import datetime

import numpy as np
import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _HERE)   # 让 backtest_dividend_kdj 可被 import
sys.path.insert(0, _ROOT)

# 复用纯择时脚本的取数/KDJ/基准
from backtest_dividend_kdj import (
    fetch_history, weekly_kdj, _buyhold_metrics, _dca_metrics, INDEXES, RISK_FREE,
)

OUT_DIR = os.path.join(_ROOT, "outputs")

# 底仓比例候选
BASE_GRID = [0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
BUY_GRID = [-15, -10, -5, 0, 5, 10, 15]
SELL_GRID = [80, 90, 100, 110, 120]
MIN_ADDS = 3  # 稳健性：至少触发 3 次加仓，避免退化成「纯底仓不动」


def run_core_satellite(w: pd.DataFrame, buy_below: float, sell_above: float,
                       base_frac: float):
    """底仓+动态仓状态机。返回 (pos[浮点仓位], n_adds[加仓次数])。"""
    jvals = w["J"].values
    n = len(w)
    pos = np.zeros(n)
    full = False          # 初始持有底仓（不满仓）
    n_adds = 0
    for i in range(n):
        j = jvals[i]
        if not pd.isna(j):
            if not full and j < buy_below:
                full = True
                n_adds += 1
            elif full and j > sell_above:
                full = False
        pos[i] = 1.0 if full else base_frac
    return pos, n_adds


def _fractional_metrics(w: pd.DataFrame, pos: np.ndarray) -> dict:
    """浮点仓位下的周频指标。"""
    closes = w["close"].values
    n = len(closes)
    ret = np.zeros(n)
    for i in range(1, n):
        ret[i] = pos[i - 1] * (closes[i] / closes[i - 1] - 1)
    equity = np.cumprod(1 + ret)
    total = equity[-1] - 1
    years = n / 52.0
    cagr = equity[-1] ** (1 / years) - 1 if equity[-1] > 0 else -1.0
    mu, sd = ret[1:].mean(), ret[1:].std()
    sharpe = (mu - RISK_FREE / 52) / sd * np.sqrt(52) if sd > 0 else 0.0
    peak = np.maximum.accumulate(equity)
    mdd = float(((equity - peak) / peak).min())
    calmar = cagr / abs(mdd) if mdd < 0 else None
    return {
        "total_return": total, "cagr": cagr, "sharpe": sharpe,
        "max_drawdown": mdd, "calmar": calmar,
        "exposure": float(pos.mean()),
    }


def _fmt_pct(x, digits=1):
    return "N/A" if x is None else f"{x * 100:.{digits}f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    print("=" * 90)
    print("红利指数 周线 KDJ —— 底仓+动态仓 组合 & J 阈值寻优")
    print("=" * 90)

    results = {}
    for idx in INDEXES:
        code, name = idx["code"], idx["name"]
        print(f"\n[{name} {code}] ...")
        df = fetch_history(code, force=args.force)
        w = weekly_kdj(df)
        fv = w["J"].first_valid_index()
        if fv is None:
            continue
        w = w.loc[fv:].reset_index(drop=True)

        bh = _buyhold_metrics(w)
        print(f"  买入持有: 累计 {_fmt_pct(bh['total_return'])}  年化 {_fmt_pct(bh['cagr'])}  "
              f"夏普 {bh['sharpe']:.2f}  回撤 {_fmt_pct(bh['max_drawdown'])}")

        # ── A. 纯择时：更细 J 网格（提高在场时间方向） ──
        pure_rows = []
        for b in BUY_GRID:
            for s in SELL_GRID:
                pos, n_adds = run_core_satellite(w, b, s, base_frac=0.0)  # base=0 即纯择时
                m = _fractional_metrics(w, pos)
                pure_rows.append({"base": 0.0, "buy": b, "sell": s, "n_adds": n_adds, **m})

        pure_robust = [g for g in pure_rows if g["n_adds"] >= MIN_ADDS]
        pure_best_ret = max(pure_robust, key=lambda g: g["total_return"])
        pure_best_sharpe = max(pure_robust, key=lambda g: g["sharpe"])

        # ── B. 底仓+动态仓 网格 ──
        cs_rows = []
        for bf in BASE_GRID:
            for b in BUY_GRID:
                for s in SELL_GRID:
                    pos, n_adds = run_core_satellite(w, b, s, bf)
                    m = _fractional_metrics(w, pos)
                    cs_rows.append({"base": bf, "buy": b, "sell": s,
                                    "n_adds": n_adds, **m})
        cs_robust = [g for g in cs_rows if g["n_adds"] >= MIN_ADDS]
        cs_best_ret = max(cs_robust, key=lambda g: g["total_return"])
        cs_best_sharpe = max(cs_robust, key=lambda g: g["sharpe"])

        # 是否「收益超过买入持有且回撤更小」
        beat_bh = [g for g in cs_robust
                   if g["total_return"] > bh["total_return"]
                   and g["max_drawdown"] > bh["max_drawdown"]]  # mdd 负值，越大=回撤越小

        results[code] = {
            "name": name,
            "range": [str(w["date"].min().date()), str(w["date"].max().date())],
            "buyhold": bh,
            "pure_best_ret": pure_best_ret,
            "pure_best_sharpe": pure_best_sharpe,
            "cs_best_ret": cs_best_ret,
            "cs_best_sharpe": cs_best_sharpe,
            "n_beat_bh": len(beat_bh),
            "beat_bh_sample": max(beat_bh, key=lambda g: g["sharpe"]) if beat_bh else None,
        }

        print(f"  纯择时最优(收益,≥{MIN_ADDS}次建仓): J<{pure_best_ret['buy']}/J>{pure_best_ret['sell']} "
              f"累计 {_fmt_pct(pure_best_ret['total_return'])} 夏普 {pure_best_ret['sharpe']:.2f} "
              f"回撤 {_fmt_pct(pure_best_ret['max_drawdown'])} 建仓 {pure_best_ret['n_adds']} 次 仓位 {_fmt_pct(pure_best_ret['exposure'])}")
        print(f"  底仓+动态仓 最优(收益): 底仓{cs_best_ret['base']:.0%} J<{cs_best_ret['buy']}/J>{cs_best_ret['sell']} "
              f"累计 {_fmt_pct(cs_best_ret['total_return'])} 夏普 {cs_best_ret['sharpe']:.2f} "
              f"回撤 {_fmt_pct(cs_best_ret['max_drawdown'])} 加仓 {cs_best_ret['n_adds']} 次 仓位 {_fmt_pct(cs_best_ret['exposure'])}")
        print(f"  底仓+动态仓 最优(夏普): 底仓{cs_best_sharpe['base']:.0%} J<{cs_best_sharpe['buy']}/J>{cs_best_sharpe['sell']} "
              f"累计 {_fmt_pct(cs_best_sharpe['total_return'])} 夏普 {cs_best_sharpe['sharpe']:.2f} "
              f"回撤 {_fmt_pct(cs_best_sharpe['max_drawdown'])} 仓位 {_fmt_pct(cs_best_sharpe['exposure'])}")
        if results[code]["beat_bh_sample"]:
            g = results[code]["beat_bh_sample"]
            print(f"  ★ 收益超买入持有且回撤更小的组合有 {results[code]['n_beat_bh']} 个，代表："
                  f"底仓{g['base']:.0%} J<{g['buy']}/J>{g['sell']} "
                  f"累计 {_fmt_pct(g['total_return'])} 回撤 {_fmt_pct(g['max_drawdown'])}")
        else:
            print(f"  （无组合能在收益超过买入持有的同时降低回撤）")

    # ── Markdown 报告 ──
    L = ["# 红利指数 周线 KDJ —— 底仓+动态仓 组合 与 J 阈值寻优", "",
         f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
         "- 底仓+动态仓：始终持有底仓（base），`J<买入阈值`→满仓，`J>卖出阈值`→退回底仓。",
         f"- 稳健性约束：加仓/建仓次数 ≥ {MIN_ADDS} 次（避免退化成单笔或纯底仓）。",
         f"- 无风险利率 {RISK_FREE:.1%}；信号周收盘成交，未计手续费/分红。", ""]

    L.append("## 结论速览（收益口径，稳健约束）")
    L.append("")
    L.append("| 指数 | 买入持有 | 纯择时最优(收益) | 底仓+动仓最优(收益) | 底仓+动仓最优(夏普) |")
    L.append("|---|---|---|---|---|")
    for code, r in results.items():
        bh = r["buyhold"]
        L.append(f"| {r['name']}({code}) | {_fmt_pct(bh['total_return'])} "
                 f"| {_fmt_pct(r['pure_best_ret']['total_return'])} (J<{r['pure_best_ret']['buy']}/J>{r['pure_best_ret']['sell']}) "
                 f"| {_fmt_pct(r['cs_best_ret']['total_return'])} (底仓{r['cs_best_ret']['base']:.0%}) "
                 f"| {_fmt_pct(r['cs_best_sharpe']['total_return'])} (底仓{r['cs_best_sharpe']['base']:.0%}) |")
    L.append("")

    for code, r in results.items():
        L.append(f"## {r['name']}（{code}）")
        L.append("")
        L.append(f"数据区间 {r['range'][0]} ~ {r['range'][1]}。")
        L.append("")
        L.append("| 策略 | 底仓 | 买入J | 卖出J | 累计收益 | 年化 | 夏普 | 最大回撤 | Calmar | 平均仓位 | 加仓次数 |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|")
        L.append(f"| 买入持有 | — | — | — | {_fmt_pct(r['buyhold']['total_return'])} "
                 f"| {_fmt_pct(r['buyhold']['cagr'])} | {r['buyhold']['sharpe']:.2f} "
                 f"| {_fmt_pct(r['buyhold']['max_drawdown'])} | {r['buyhold']['calmar']:.2f} | 100% | — |")
        for label, g in [("纯择时(收益)", r["pure_best_ret"]),
                         ("底仓+动仓(收益)", r["cs_best_ret"]),
                         ("底仓+动仓(夏普)", r["cs_best_sharpe"])]:
            L.append(f"| {label} | {g['base']:.0%} | J<{g['buy']} | J>{g['sell']} "
                     f"| {_fmt_pct(g['total_return'])} | {_fmt_pct(g['cagr'])} | {g['sharpe']:.2f} "
                     f"| {_fmt_pct(g['max_drawdown'])} | {g['calmar']:.2f} "
                     f"| {_fmt_pct(g['exposure'])} | {g['n_adds']} |")
        L.append("")
        if r["beat_bh_sample"]:
            g = r["beat_bh_sample"]
            L.append(f"> ★ 存在 **{r['n_beat_bh']}** 个「收益超过买入持有、同时回撤更小」的组合。代表配置："
                     f"底仓 {g['base']:.0%}、J<{g['buy']} 加满、J>{g['sell']} 退回底仓，"
                     f"累计 {_fmt_pct(g['total_return'])}、回撤 {_fmt_pct(g['max_drawdown'])}。")
        else:
            L.append("> 该指数没有组合能在「收益超过买入持有」的同时「降低回撤」。")
        L.append("")

    L.append("## 说明")
    L.append("")
    L.append("- 底仓+动态仓的「平均仓位」即资金利用率；底仓越高越接近买入持有。")
    L.append("- 收益口径为价格指数（未计分红），红利指数实际股息收益被低估。")
    L.append("- 数据缺口与回填偏差同前一报告（931468 仅 2021-05 起、H30269 有 2016-2018 缺口）。")
    L.append("")
    md = "\n".join(L)

    out_file = os.path.join(OUT_DIR, "dividend_kdj_core_satellite.md")
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"\n报告已保存: {out_file}")


if __name__ == "__main__":
    main()
