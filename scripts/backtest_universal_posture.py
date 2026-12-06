#!/usr/bin/env python3
"""
验证「底仓 + 周线 J<0 加满 / J>100 减回」这个姿势是否跨资产通用。

对比三种姿势（同一价格序列，价格口径，无股息）：
  A. 买入持有
  B. 纯择时 J<0买/J>100卖（用户原来的姿势，长期踏空）
  C. 底仓 X% + J<0加满/J>100减回（推荐姿势）

用法：python scripts/backtest_universal_posture.py
"""

import os
import sys

import numpy as np
import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _HERE)
sys.path.insert(0, _ROOT)

from backtest_dividend_kdj import weekly_kdj  # noqa
from backtest_dividend_core_satellite import run_core_satellite, _fractional_metrics  # noqa

DATA = {
    "沪深300": "data/history/csi300.csv",
    "中证全指": "data/history/all_a.csv",
    "创业板指": "data/history/chinext.csv",
    "科创50": "data/history/star50.csv",
    "有色金属": "data/history/nonferrous.csv",
    "中证红利": "data/history/dividend.csv",
}


def main():
    print("=" * 100)
    print("三种姿势对比（价格口径）：买入持有 vs 纯择时 vs 底仓+J<0加仓")
    print("=" * 100)
    print(f"{'指数':<8}{'买入持有':>10}{'纯择时':>10}{'底仓60%':>10}{'底仓最优':>10}"
          f"{'最优底仓':>8}{'| BH回撤':>8}{'底仓回撤':>9}")
    print("-" * 100)

    for name, path in DATA.items():
        df = pd.read_csv(path)
        df["date"] = pd.to_datetime(df["date"])
        w = weekly_kdj(df)
        fv = w["J"].first_valid_index()
        if fv is None:
            continue
        w = w.loc[fv:].reset_index(drop=True)
        if len(w) < 100:
            continue

        # A. 买入持有
        bh = w["close"].iloc[-1] / w["close"].iloc[0] - 1
        bh_pos = np.ones(len(w))
        bh_m = _fractional_metrics(w, bh_pos)
        bh_dd = bh_m["max_drawdown"]

        # B. 纯择时
        pos_pure, _ = run_core_satellite(w, 0, 100, 0.0)
        pure = _fractional_metrics(w, pos_pure)

        # C1. 固定底仓 60%
        pos60, _ = run_core_satellite(w, 0, 100, 0.6)
        c60 = _fractional_metrics(w, pos60)

        # C2. 每只指数扫底仓，取「收益≥买入持有90% 且 回撤更小」中回撤最小的
        best_base, best_m = None, None
        for base in [0.4, 0.5, 0.6, 0.7, 0.8, 0.9]:
            pos, n_adds = run_core_satellite(w, 0, 100, base)
            m = _fractional_metrics(w, pos)
            if m["total_return"] >= 0.9 * bh and m["max_drawdown"] > bh_dd:
                if best_m is None or m["max_drawdown"] > best_m["max_drawdown"]:
                    best_base, best_m = base, m
        if best_m is None:  # 无满足条件的，退回最接近买入持有收益的
            best_base, best_m = 0.6, c60

        print(f"{name:<8}{bh*100:>9.0f}%{pure['total_return']*100:>9.0f}%"
              f"{c60['total_return']*100:>9.0f}%{best_m['total_return']*100:>9.0f}%"
              f"{best_base:>7.0%}{bh_dd*100:>8.0f}%{best_m['max_drawdown']*100:>9.0f}%")

    # 尝试纳指
    print("\n尝试获取纳指/标普（新浪源）...")
    try:
        import akshare as ak
        for sym, nm in [(".IXIC", "纳斯达克"), (".INX", "标普500")]:
            try:
                d = ak.index_us_stock_sina(symbol=sym)
                if d is None or len(d) == 0:
                    raise ValueError("empty")
                d = d.rename(columns={c: c.lower() for c in d.columns})
                need = {"date", "open", "high", "low", "close"}
                if not need.issubset(set(d.columns)):
                    print(f"  {nm}: 列不全 {list(d.columns)[:8]}，跳过")
                    continue
                d["date"] = pd.to_datetime(d["date"])
                d = d[["date", "open", "high", "low", "close", "volume"]].sort_values("date")
                w = weekly_kdj(d)
                fv = w["J"].first_valid_index()
                if fv is None:
                    continue
                w = w.loc[fv:].reset_index(drop=True)
                bh = w["close"].iloc[-1] / w["close"].iloc[0] - 1
                pos_pure, _ = run_core_satellite(w, 0, 100, 0.0)
                pure = _fractional_metrics(w, pos_pure)
                pos60, _ = run_core_satellite(w, 0, 100, 0.6)
                c60 = _fractional_metrics(w, pos60)
                bh_dd = _fractional_metrics(w, np.ones(len(w)))["max_drawdown"]
                print(f"  {nm:<8}{str(w['date'].min().date())[:7]}~{str(w['date'].max().date())[:7]}  "
                      f"买入持有 {bh*100:+.0f}%  纯择时 {pure['total_return']*100:+.0f}%  "
                      f"底仓60% {c60['total_return']*100:+.0f}%  BH回撤 {bh_dd*100:.0f}%")
            except Exception as e:
                print(f"  {nm}: 获取失败 {str(e)[:60]}")
    except ImportError:
        print("  akshare 不可用")

    print("\n说明：价格口径（未含股息）；底仓姿势用「周线 J<0 加满、J>100 减回、底仓 X% 常驻」。")


if __name__ == "__main__":
    main()
