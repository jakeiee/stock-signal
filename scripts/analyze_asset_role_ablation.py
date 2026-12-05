#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import CASH, PortfolioBacktestConfig, run_portfolio_backtest, serializable_result
from market_monitor.backtest.splice import splice_total_return_history
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from market_monitor.investment.model_portfolios import ASSETS, RECOMMENDED_CANDIDATE


ALTERNATIVES = {
    "csi_dividend": "515080",
    "sse_dividend": "510880",
    "dividend_low_vol_50": "515450",
    "csi500": "510500",
    "csi1000": "512100",
    "nasdaq100": "513100",
    "hscei": "510900",
    "hstech": "513180",
    "government_bond_10y": "511260",
}
BASE_CORE_SHARES = {
    "red_low_vol": 0.25,
    "csi300": 0.20,
    "sp500_cny": 0.40,
    "hang_seng": 0.15,
}


def parse_args():
    parser = argparse.ArgumentParser(description="Ablate and substitute portfolio index roles")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "asset_role_ablation.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def base_weights(theme=0.05, gold=0.05, defense=0.30):
    core = 1.0 - defense - theme
    bond = (defense - gold) / 2
    cash = defense - gold - bond
    weights = {asset: share * core for asset, share in BASE_CORE_SHARES.items()}
    weights.update(
        {
            "theme_proxy": theme,
            "gold": gold,
            "government_bond": bond,
            CASH: cash,
        }
    )
    return weights


def run_group(prices, scenarios, config):
    market_assets = sorted(
        {
            asset
            for weights in scenarios.values()
            for asset, weight in weights.items()
            if asset != CASH and weight > 0
        }
    )
    common_start = max(prices[asset].first_valid_index() for asset in market_assets)
    sample = prices.loc[prices.index >= common_start]
    results = {}
    for name, weights in scenarios.items():
        positive = {asset: weight for asset, weight in weights.items() if weight > 0}
        results[name] = serializable_result(
            run_portfolio_backtest(sample, positive, config)
        )
    return {
        "common_sample": [str(sample.index[0].date()), str(sample.index[-1].date())],
        "results": results,
    }


def replace_asset(weights, old, new):
    changed = dict(weights)
    weight = changed.pop(old)
    changed[new] = changed.get(new, 0.0) + weight
    return changed


def main():
    args = parse_args()
    funds = PublicFundTotalValue(PROJECT_ROOT / "data" / "history" / "fund_total_value")
    indices = XalphaIndexHistory(PROJECT_ROOT / "data" / "history" / "index_total_return")
    series = {
        name: funds.fetch(symbol, force=args.force_refresh).frame.set_index("date")["close"]
        for name, symbol in ASSETS.items()
    }
    for name, symbol in ALTERNATIVES.items():
        series[name] = funds.fetch(symbol, force=args.force_refresh).frame.set_index("date")["close"]
    red_index = indices.fetch("ZZH20269", start="20130101", force=args.force_refresh)
    series["red_low_vol"], splice = splice_total_return_history(
        red_index.frame.set_index("date")["close"], series["red_low_vol"]
    )
    prices = pd.concat(series, axis=1).sort_index()
    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=10.0,
        annual_cash_yield=0.015,
    )
    base = base_weights()

    candidate_baseline = {
        "red_low_vol": 0.1625,
        "csi300": 0.1625,
        "sp500_cny": 0.2708333333,
        "nasdaq100": 0.0541666667,
        "gold": 0.0500,
        "government_bond": 0.1250,
        CASH: 0.1750,
    }
    chinext_candidate_scenarios = {
        "no_chinext": candidate_baseline,
        "chinext_5_from_cash": {
            **candidate_baseline,
            "chinext": 0.0500,
            CASH: 0.1250,
        },
        "chinext_5_from_core": dict(RECOMMENDED_CANDIDATE),
        "chinext_4_67_from_core": {
            "red_low_vol": 0.150825,
            "csi300": 0.150825,
            "sp500_cny": 0.251375,
            "nasdaq100": 0.050275,
            "chinext": 0.046700,
            "gold": 0.0500,
            "government_bond": 0.1250,
            CASH: 0.1750,
        },
    }

    theme_scenarios = {}
    for theme in (0.00, 0.05, 0.10):
        weights = dict(base)
        difference = theme - weights["theme_proxy"]
        weights["theme_proxy"] = theme
        weights[CASH] -= difference
        theme_scenarios["theme_{:02d}".format(int(theme * 100))] = weights

    gold_scenarios = {}
    for gold in (0.00, 0.05, 0.10):
        weights = dict(base)
        difference = gold - weights["gold"]
        weights["gold"] = gold
        weights[CASH] -= difference
        gold_scenarios["gold_{:02d}".format(int(gold * 100))] = weights

    hang_scenarios = {}
    remaining_ratio = {
        "red_low_vol": 0.25 / 0.85,
        "csi300": 0.20 / 0.85,
        "sp500_cny": 0.40 / 0.85,
    }
    core_weight = 0.65
    for hang_share in (0.00, 0.05, 0.10, 0.15, 0.20, 0.25):
        weights = dict(base)
        weights["hang_seng"] = core_weight * hang_share
        for asset, ratio in remaining_ratio.items():
            weights[asset] = core_weight * (1.0 - hang_share) * ratio
        hang_scenarios["hang_core_{:02d}".format(int(hang_share * 100))] = weights

    substitution_groups = {
        "dividend_index": {
            "red_low_vol": base,
            "csi_dividend": replace_asset(base, "red_low_vol", "csi_dividend"),
            "sse_dividend": replace_asset(base, "red_low_vol", "sse_dividend"),
            "dividend_low_vol_50": replace_asset(base, "red_low_vol", "dividend_low_vol_50"),
        },
        "a_share_core": {
            "csi300": base,
            "csi500": replace_asset(base, "csi300", "csi500"),
            "csi1000": replace_asset(base, "csi300", "csi1000"),
            "chinext": replace_asset(base, "csi300", "theme_proxy"),
        },
        "us_core": {
            "sp500": base,
            "nasdaq100": replace_asset(base, "sp500_cny", "nasdaq100"),
        },
        "hk_core": {
            "hang_seng": base,
            "hscei": replace_asset(base, "hang_seng", "hscei"),
            "hstech": replace_asset(base, "hang_seng", "hstech"),
        },
        "bond_duration": {
            "government_bond_5y": base,
            "government_bond_10y": replace_asset(
                base, "government_bond", "government_bond_10y"
            ),
        },
    }

    output = {
        "method": {
            "base": "30% defense, 5% theme, 65% core; core shares red-low-vol/CSI300/S&P500/Hang Seng = 25/20/40/15",
            "test": "Change one role at a time and use a common sample within each comparison",
            "return_measure": "Cumulative NAV including distributions",
            "rebalance": "quarterly",
            "transaction_cost_bps": 10.0,
            "cash_yield": 0.015,
        },
        "splice_diagnostics": splice,
        "chinext_candidate_funding": run_group(prices, chinext_candidate_scenarios, config),
        "chinext_candidate_periods": {
            "2014_2019": run_group(prices.loc["2014-01-01":"2019-12-31"], chinext_candidate_scenarios, config),
            "2020_onward": run_group(prices.loc["2020-01-01":], chinext_candidate_scenarios, config),
            "2022_onward": run_group(prices.loc["2022-01-01":], chinext_candidate_scenarios, config),
        },
        "theme_budget": run_group(prices, theme_scenarios, config),
        "gold_weight": run_group(prices, gold_scenarios, config),
        "hang_seng_weight": run_group(prices, hang_scenarios, config),
        "substitutions": {
            name: run_group(prices, scenarios, config)
            for name, scenarios in substitution_groups.items()
        },
        "warnings": [
            "The base allocation was selected after inspecting earlier results and is not an out-of-sample optimum.",
            "Substitution samples differ across groups because ETF live histories differ.",
            "One-at-a-time ablation does not capture all interactions between asset choices.",
            "Cumulative NAV excludes the exchange premium or discount paid by an investor.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(args.output)
    sections = {
        "chinext_candidate_funding": output["chinext_candidate_funding"],
        "theme_budget": output["theme_budget"],
        "gold_weight": output["gold_weight"],
        "hang_seng_weight": output["hang_seng_weight"],
        **output["substitutions"],
    }
    for label, section in sections.items():
        print("\n{} {}".format(label, section["common_sample"]))
        for name, metrics in section["results"].items():
            print(
                "{:<25s} CAGR={:>7.2%} vol={:>7.2%} DD={:>7.2%} worst3={}".format(
                    name,
                    metrics["cagr"],
                    metrics["annualized_volatility"],
                    metrics["max_drawdown"],
                    "N/A" if metrics["worst_rolling_3y_cagr"] is None else "{:.2%}".format(metrics["worst_rolling_3y_cagr"]),
                )
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
