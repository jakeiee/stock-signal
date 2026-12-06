#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import run_weekly_accumulation_backtest
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from scripts.backtest_dividend_kdj import fetch_history, weekly_kdj


def parse_args():
    parser = argparse.ArgumentParser(description="Backtest weekly red-low-vol accumulation rules")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "red_low_vol_accumulation.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--cash-yield", type=float, default=0.015)
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--core-fraction", type=float, default=0.70)
    return parser.parse_args()


def main():
    args = parse_args()
    price_history = fetch_history("H30269", force=args.force_refresh)
    kdj = weekly_kdj(price_history).set_index("date")

    provider = XalphaIndexHistory(PROJECT_ROOT / "data" / "history" / "index_total_return")
    total_return = provider.fetch("ZZH20269", start="20050101", force=args.force_refresh)
    weekly_total_return = (
        total_return.frame.set_index("date")["close"]
        .sort_index()
        .resample("W-FRI")
        .last()
        .dropna()
    )

    thresholds = {}
    for threshold in (0.0, -10.0, -20.0):
        thresholds[str(int(threshold))] = run_weekly_accumulation_backtest(
            weekly_total_return,
            kdj["J"],
            core_fraction=args.core_fraction,
            annual_cash_yield=args.cash_yield,
            transaction_cost_bps=args.transaction_cost_bps,
            j_threshold=threshold,
        )

    output = {
        "sources": {
            "signal": {
                "index": "H30269 price index",
                "source": "CSI index-perf cached OHLC",
                "start": str(price_history.iloc[0]["date"].date()),
                "end": str(price_history.iloc[-1]["date"].date()),
            },
            "return": {
                "index": "H20269 total return index",
                "provider_code": "ZZH20269",
                "source": total_return.source,
                "start": str(total_return.frame.iloc[0]["date"].date()),
                "end": str(total_return.frame.iloc[-1]["date"].date()),
                "from_cache": total_return.from_cache,
                "stale_cache": total_return.stale_cache,
            },
        },
        "strategy_definitions": {
            "weekly_dca": "Invest the full equal contribution every week regardless of KDJ",
            "j_below_zero_only": "Invest one weekly contribution only when the prior week's J is below threshold; otherwise retain cash",
            "core_plus_signal_reserve": "Invest 70% every week; retain 30% and deploy all accumulated reserve when the prior week's J is below threshold",
        },
        "threshold_sensitivity": thresholds,
        "warnings": [
            "KDJ is computed from the price index; portfolio value uses the total-return index.",
            "Signals execute one week later, so the backtest does not trade at the same close used to calculate J.",
            "Money-weighted return is comparable because every strategy receives the same weekly external contribution.",
            "Rolling five-year windows overlap and are a robustness check, not independent samples.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(args.output)
    print("\nJ<0 主结果")
    result = thresholds["0"]
    print("样本: {start} 至 {end}, {weeks}周; 信号 {signals}周 ({share:.1%})".format(
        start=result["sample"]["start"],
        end=result["sample"]["end"],
        weeks=result["sample"]["weeks"],
        signals=result["signal"]["weeks"],
        share=result["signal"]["share"],
    ))
    print("策略                         期末值  资金加权年化  最大回撤  平均现金  5年胜率")
    rolling = result["rolling_5y"]
    for strategy, metrics in result["strategies"].items():
        print(
            "{:<28s} {:>7.1f} {:>12.2%} {:>9.2%} {:>9.2%} {:>8.1%}".format(
                strategy,
                metrics["final_value"],
                metrics["annualized_money_weighted_return"],
                metrics["max_drawdown"],
                metrics["average_cash_weight"],
                rolling[strategy]["outperformance_share_vs_weekly_dca"],
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
