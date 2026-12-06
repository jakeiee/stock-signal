#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import PortfolioBacktestConfig, rolling_withdrawal_test
from market_monitor.backtest.splice import splice_total_return_history
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from market_monitor.investment.model_portfolios import (
    ASSETS,
    RECOMMENDED_CANDIDATE,
    build_defense_theme_grid,
)


CANDIDATES = (
    "global_broad_core_defense30_theme5",
    "global_broad_core_defense35_theme5",
    "balanced_core_defense30_theme5",
    "balanced_core_defense35_theme5",
)

CURRENT_CANDIDATES = {
    "candidate_no_chinext": {
        "red_low_vol": 0.1625,
        "csi300": 0.1625,
        "sp500_cny": 0.2708333333,
        "nasdaq100": 0.0541666667,
        "gold": 0.0500,
        "government_bond": 0.1250,
        "CASH": 0.1750,
    },
    "candidate_chinext_5_from_cash": {
        "red_low_vol": 0.1625,
        "csi300": 0.1625,
        "sp500_cny": 0.2708333333,
        "nasdaq100": 0.0541666667,
        "chinext": 0.0500,
        "gold": 0.0500,
        "government_bond": 0.1250,
        "CASH": 0.1250,
    },
    "candidate_chinext_5_from_core": dict(RECOMMENDED_CANDIDATE),
}


def parse_args():
    parser = argparse.ArgumentParser(description="Test one-time withdrawals across rolling five-year windows")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "withdrawal_resilience.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--cash-yield", type=float, default=0.015)
    return parser.parse_args()


def main():
    args = parse_args()
    fund_provider = PublicFundTotalValue(
        PROJECT_ROOT / "data" / "history" / "fund_total_value"
    )
    index_provider = XalphaIndexHistory(
        PROJECT_ROOT / "data" / "history" / "index_total_return"
    )
    series = {}
    for name, symbol in ASSETS.items():
        try:
            fetched = fund_provider.fetch(symbol, force=args.force_refresh)
        except Exception as error:
            print("Cumulative ETF NAV unavailable for {}: {}".format(symbol, error), file=sys.stderr)
            return 2
        series[name] = fetched.frame.set_index("date")["close"]

    index_result = index_provider.fetch("ZZH20269", start="20130101", force=args.force_refresh)
    red_series, splice_diagnostics = splice_total_return_history(
        index_result.frame.set_index("date")["close"], series["red_low_vol"]
    )
    series["red_low_vol"] = red_series
    prices = pd.concat(series, axis=1).sort_index()

    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=args.transaction_cost_bps,
        annual_cash_yield=args.cash_yield,
    )
    grid = build_defense_theme_grid()
    grid.update(CURRENT_CANDIDATES)
    candidates = CANDIDATES + tuple(CURRENT_CANDIDATES)
    scenarios = {}
    for candidate in candidates:
        weights = grid[candidate]
        market_assets = [
            asset
            for asset, weight in weights.items()
            if asset != "CASH" and weight > 0
        ]
        candidate_start = max(
            prices[asset].first_valid_index() for asset in market_assets
        )
        candidate_prices = prices.loc[prices.index >= candidate_start]
        scenarios[candidate] = {}
        for withdrawal_year in (3, 5):
            for amount in (0.10, 0.20, 0.30):
                key = "year{}_amount{}".format(withdrawal_year, int(amount * 100))
                scenarios[candidate][key] = rolling_withdrawal_test(
                    candidate_prices,
                    weights,
                    config,
                    horizon_years=5,
                    withdrawal_year=withdrawal_year,
                    withdrawal_fraction_of_initial=amount,
                )

    output = {
        "method": {
            "sample": "Per-candidate common history of assets with positive target weights",
            "data_end": str(prices.index[-1].date()),
            "rolling_starts": "First available trading day of every month with a complete five-year horizon",
            "withdrawals": "One-time 10%, 20%, or 30% of initial capital at year 3 or year 5",
            "funding_order": ["cash", "government_bond", "all remaining assets pro rata"],
            "rebalance": "quarterly",
            "transaction_cost_bps": args.transaction_cost_bps,
            "cash_yield": args.cash_yield,
            "limitations": [
                "Withdrawal amounts are fractions of initial capital, not inflation-adjusted liabilities.",
                "No taxes or exchange premium/discount are modeled.",
                "Historical rolling starts overlap and are not independent probabilities.",
                "The test uses one withdrawal rather than a recurring spending plan.",
            ],
        },
        "splice_diagnostics": splice_diagnostics,
        "candidate_weights": {name: grid[name] for name in candidates},
        "scenarios": scenarios,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.output)
    print("\n候选组合                         时点  提款  安全资产独立覆盖  最差提款后余额  最差5年末余额")
    for candidate in candidates:
        for withdrawal_year in (3, 5):
            for amount in (0.10, 0.20, 0.30):
                key = "year{}_amount{}".format(withdrawal_year, int(amount * 100))
                result = scenarios[candidate][key]
                print(
                    "{:<34s} {:>3d}年 {:>3.0f}% {:>15.1f}% {:>14.2f} {:>13.2f}".format(
                        candidate,
                        withdrawal_year,
                        amount * 100,
                        result["safe_assets_only_share"] * 100,
                        result["minimum_balance_after_withdrawal"],
                        result["minimum_ending_balance"],
                    )
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
