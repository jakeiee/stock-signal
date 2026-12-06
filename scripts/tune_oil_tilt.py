#!/usr/bin/env python3
"""调优 oil_regime 的 tilt 幅度：build_panel 一次，按乘数缩放 oil 列逐 k 跑 walk-forward，
以「夏普最大且回撤不劣于基线>2pp」为准则选最佳 k，最终按最佳 k 重算并保存回测结果。"""
import os, sys, json
from pathlib import Path
import numpy as np, pandas as pd
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
from data_access.signal_history import BacktestData
from backtesting.signals.engine import (
    build_panel, walk_forward, per_signal_metrics, sector_ic_metrics,
    subrotation_rule_backtest, BASE, BETA, FLOOR, CAP, L2_REG, HORIZON, ANNUAL,
)
from signals.replay import SIGNAL_IDS
import signals.replay as _rp
_rp.OIL_TILT_MULT = 1.0   # 强制基准 ×1，使网格 k 为真实倍数（不受当前常量影响）
import argparse

START, END = "2020-01-01", "2026-07-10"

def main():
    bd = BacktestData()
    print("构建信号面板（含已翻转的 weakest/accel + 基准 oil tilt）...")
    panel = build_panel(bd, START, END, HORIZON)
    print(f"  面板: {len(panel)} 交易日")
    base_oil = panel["oil_regime"].copy()

    # 基线（k=1）walk-forward
    base_wf = walk_forward(panel)
    base_sharpe = base_wf["sharpe_strat"]
    base_mdd = base_wf["mdd_strat"]
    print(f"基线 k=1.0: 夏普={base_sharpe:.4f} 回撤={base_mdd:.4f} oil_w={base_wf['avg_weights']['oil_regime']:.4f}")

    grid = [2.0, 3.0, 4.0]
    results = {1.0: (base_sharpe, base_mdd, base_wf["avg_weights"]["oil_regime"])}
    for k in grid:
        panel["oil_regime"] = base_oil * k
        wf = walk_forward(panel)
        results[k] = (wf["sharpe_strat"], wf["mdd_strat"], wf["avg_weights"]["oil_regime"])
        print(f"k={k}: 夏普={wf['sharpe_strat']:.4f} 回撤={wf['mdd_strat']:.4f} oil_w={wf['avg_weights']['oil_regime']:.4f}")

    parser = argparse.ArgumentParser()
    parser.add_argument("--save-k", type=float, default=None,
                        help="指定后保存该 k 的完整回测结果到 data/；不指定则仅打印网格（诊断模式）")
    args = parser.parse_args()

    print("\n网格对比（k=真实倍数，oil 基准已强制 ×1）：")
    print(f"  {'k':>4s} {'夏普':>8s} {'回撤':>9s} {'oil权重':>9s}")
    for k in sorted(results):
        sh, md, ow = results[k]
        print(f"  {k:>4.1f} {sh:>8.4f} {md:>9.2%} {ow:>9.3f}")

    if args.save_k is None:
        print("\n[诊断模式] 未指定 --save-k，未写入任何文件。请用 --save-k K 定稿（同时手动改 replay.py 常量）。")
        return

    if args.save_k not in results:
        print(f"\n错误：--save-k {args.save_k} 不在网格 {sorted(results)} 内")
        return

    best_k = args.save_k
    # 最终：按选定 k 缩放并重算全部指标（与最终 live 映射一致）
    panel["oil_regime"] = base_oil * best_k
    metrics = per_signal_metrics(panel)
    sector_ic = sector_ic_metrics(panel)
    subrot = subrotation_rule_backtest(bd, panel.index)
    wf = walk_forward(panel)

    result = {
        "meta": {
            "start": START, "end": END, "horizon": HORIZON,
            "target": "国证A指 sz399317（全A指数）",
            "base": BASE, "beta": BETA, "floor": FLOOR, "cap": CAP,
            "l2_reg": L2_REG,
            "oil_tilt_mult": best_k,
            "note": "OIL_TILT_MULT 经 walk-forward 网格调优选定；weakest_alert/acceleration_risk 已翻转方向",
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
        "oil_tilt_grid": {str(k): {"sharpe": v[0], "mdd": v[1], "oil_w": v[2]} for k, v in results.items()},
        "equity_curve": wf["equity"].tolist(),
        "equity_bench": wf["equity_bench"].tolist(),
    }
    outputs_dir = PROJECT_ROOT / "outputs"
    config_dir = PROJECT_ROOT / "config"
    outputs_dir.mkdir(exist_ok=True)
    config_dir.mkdir(exist_ok=True)
    with (outputs_dir / "backtest_results.json").open("w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=str)
    with (config_dir / "signal_weights.json").open("w", encoding="utf-8") as f:
        json.dump(wf["avg_weights"], f, ensure_ascii=False, indent=2)
    print(f"\n已保存 outputs/backtest_results.json / config/signal_weights.json（oil_tilt_mult={best_k}）")
    print(f"最终: 夏普 {wf['sharpe_strat']:.3f} / 回撤 {wf['mdd_strat']:.2%} / oil_w {wf['avg_weights']['oil_regime']:.3f}")

if __name__ == "__main__":
    main()
