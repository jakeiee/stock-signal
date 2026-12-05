#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import PortfolioBacktestConfig, run_portfolio_backtest, serializable_result
from market_monitor.backtest.splice import splice_total_return_history
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from market_monitor.investment.model_portfolios import ASSETS, build_red_low_vol_sensitivity


START_DATES = ("2014-01-01", "2015-01-01", "2018-01-01", "2020-01-01", "2022-01-01")
STRESS_PERIODS = {
    "china_2015_2016": ("2015-06-12", "2016-02-29"),
    "a_share_2018": ("2018-01-01", "2019-01-01"),
    "covid_2020": ("2020-02-01", "2020-04-30"),
    "growth_bear_2021_2022": ("2021-02-18", "2022-10-31"),
}


def parse_args():
    parser = argparse.ArgumentParser(description="Test red-low-vol weight inside the strategic core")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "red_low_vol_weight_sensitivity.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    funds = PublicFundTotalValue(PROJECT_ROOT / "data" / "history" / "fund_total_value")
    indices = XalphaIndexHistory(PROJECT_ROOT / "data" / "history" / "index_total_return")
    series = {
        name: funds.fetch(symbol, force=args.force_refresh).frame.set_index("date")["close"]
        for name, symbol in ASSETS.items()
    }
    red_index = indices.fetch("ZZH20269", start="20130101", force=args.force_refresh)
    series["red_low_vol"], splice = splice_total_return_history(
        red_index.frame.set_index("date")["close"], series["red_low_vol"]
    )
    prices = pd.concat(series, axis=1).sort_index()
    common_start = max(prices[column].first_valid_index() for column in prices.columns)
    prices = prices.loc[common_start:]

    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=10.0,
        annual_cash_yield=0.015,
    )
    portfolios = build_red_low_vol_sensitivity()
    results = {}
    for name, weights in portfolios.items():
        full = serializable_result(run_portfolio_backtest(prices, weights, config))
        start_drawdowns = {}
        for start in START_DATES:
            sample = prices.loc[prices.index >= pd.Timestamp(start)]
            start_drawdowns[start] = run_portfolio_backtest(sample, weights, config)["max_drawdown"]
        stress_drawdowns = {}
        for label, (start, end) in STRESS_PERIODS.items():
            sample = prices.loc[(prices.index >= start) & (prices.index <= end)]
            stress_drawdowns[label] = run_portfolio_backtest(sample, weights, config)["max_drawdown"]
        all_drawdowns = [full["max_drawdown"], *start_drawdowns.values(), *stress_drawdowns.values()]
        results[name] = {
            "weights": weights,
            "metrics": full,
            "worst_tested_drawdown": min(all_drawdowns),
            "soft_25pct_pass": all(abs(value) <= 0.25 for value in all_drawdowns),
            "hard_30pct_pass": all(abs(value) <= 0.30 for value in all_drawdowns),
            "start_date_drawdowns": start_drawdowns,
            "stress_drawdowns": stress_drawdowns,
        }

    output = {
        "method": {
            "fixed_defense_weight": 0.35,
            "fixed_theme_weight": 0.05,
            "core_weight": 0.60,
            "red_low_vol_share_of_core": [0.10, 0.20, 0.30, 0.40, 0.50, 0.60],
            "remaining_core_split": "CSI300 40%, S&P500 CNY 40%, Hang Seng 20%",
            "weight_status": "sensitivity candidates, not optimizer-derived optima",
            "sample": [str(prices.index[0].date()), str(prices.index[-1].date())],
        },
        "splice_diagnostics": splice,
        "results": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(args.output)
    print("红利低波占核心  组合权重  年化收益  最大回撤  最差3年  最坏测试回撤  25%软约束  30%硬上限")
    for name, item in results.items():
        metrics = item["metrics"]
        print("{:>12s} {:>9.1%} {:>9.2%} {:>9.2%} {:>9.2%} {:>12.2%} {:>10s} {:>10s}".format(
            name.split("_")[-1],
            item["weights"]["red_low_vol"],
            metrics["cagr"],
            metrics["max_drawdown"],
            metrics["worst_rolling_3y_cagr"],
            item["worst_tested_drawdown"],
            str(item["soft_25pct_pass"]),
            str(item["hard_30pct_pass"]),
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
