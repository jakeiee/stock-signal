#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import (
    CASH,
    PortfolioBacktestConfig,
    build_rolling_risk_parity_targets,
    run_portfolio_backtest,
    run_portfolio_weight_grid,
    run_target_weight_backtest,
    serializable_result,
)
from market_monitor.backtest.splice import splice_total_return_history
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from market_monitor.investment.model_portfolios import ASSETS


CORE_ASSETS = ("red_low_vol", "csi300", "sp500_cny", "hang_seng")
REFERENCE_CORE_SHARES = {
    "equal_1_1_1_1": (0.25, 0.25, 0.25, 0.25),
    "preference_4_3_3_1": (4 / 11, 3 / 11, 3 / 11, 1 / 11),
    "global_broad_1_4_4_2": (1 / 11, 4 / 11, 4 / 11, 2 / 11),
}
SUBPERIODS = {
    "2014_2019": ("2014-01-01", "2019-12-31"),
    "2020_latest": ("2020-01-01", None),
    "2022_latest": ("2022-01-01", None),
}


def parse_args():
    parser = argparse.ArgumentParser(description="Exhaustive core-weight grid and rolling risk parity")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "core_weight_grid_risk_parity.json",
    )
    parser.add_argument(
        "--grid-csv",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "core_weight_grid.csv",
    )
    parser.add_argument("--step", type=float, default=0.05)
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def build_grid(step, defense_weights=(0.30, 0.35), theme_weight=0.05):
    units = round(1.0 / step)
    if not np.isclose(units * step, 1.0):
        raise ValueError("step must divide one exactly")
    candidates = {}
    attributes = {}
    for defense in defense_weights:
        core_weight = 1.0 - defense - theme_weight
        gold = 0.05
        bond = (defense - gold) / 2
        cash = defense - gold - bond
        for red_units in range(units + 1):
            for csi_units in range(units - red_units + 1):
                for sp_units in range(units - red_units - csi_units + 1):
                    hang_units = units - red_units - csi_units - sp_units
                    shares = np.array(
                        [red_units, csi_units, sp_units, hang_units], dtype=float
                    ) / units
                    name = "d{:02d}_r{:02d}_a{:02d}_u{:02d}_h{:02d}".format(
                        int(defense * 100),
                        int(shares[0] * 100),
                        int(shares[1] * 100),
                        int(shares[2] * 100),
                        int(shares[3] * 100),
                    )
                    weights = {
                        asset: float(share * core_weight)
                        for asset, share in zip(CORE_ASSETS, shares)
                    }
                    weights.update(
                        {
                            "theme_proxy": theme_weight,
                            "gold": gold,
                            "government_bond": bond,
                            CASH: cash,
                        }
                    )
                    candidates[name] = weights
                    attributes[name] = {
                        "defense_weight": defense,
                        "core_weight": core_weight,
                        **{
                            "{}_core_share".format(asset): float(share)
                            for asset, share in zip(CORE_ASSETS, shares)
                        },
                        **{
                            "{}_portfolio_weight".format(asset): float(weights[asset])
                            for asset in CORE_ASSETS
                        },
                    }
    return candidates, pd.DataFrame.from_dict(attributes, orient="index")


def pareto_names(frame):
    values = frame[["cagr", "max_drawdown", "worst_rolling_3y_cagr"]].to_numpy()
    names = list(frame.index)
    frontier = []
    for index, value in enumerate(values):
        dominates = np.all(values >= value, axis=1) & np.any(values > value, axis=1)
        dominates[index] = False
        if not dominates.any():
            frontier.append(names[index])
    return frontier


def nearest_reference(frame, defense, shares):
    subset = frame.loc[np.isclose(frame["defense_weight"], defense)]
    columns = ["{}_core_share".format(asset) for asset in CORE_ASSETS]
    distance = np.abs(subset[columns].to_numpy() - np.asarray(shares)).sum(axis=1)
    return subset.index[int(np.argmin(distance))]


def compact_row(frame, name):
    row = frame.loc[name]
    return {
        "name": name,
        "defense_weight": float(row["defense_weight"]),
        "core_shares": {
            asset: float(row["{}_core_share".format(asset)]) for asset in CORE_ASSETS
        },
        "portfolio_weights": {
            asset: float(row["{}_portfolio_weight".format(asset)]) for asset in CORE_ASSETS
        },
        "metrics": {
            metric: float(row[metric])
            for metric in (
                "cagr",
                "annualized_volatility",
                "max_drawdown",
                "worst_rolling_3y_cagr",
                "positive_rolling_3y_share",
                "calmar",
                "total_turnover",
            )
        },
    }


def weights_from_core_shares(defense, shares, theme_weight=0.05):
    core_weight = 1.0 - defense - theme_weight
    weights = {
        asset: float(share * core_weight)
        for asset, share in zip(CORE_ASSETS, shares)
    }
    weights.update(
        {
            "theme_proxy": theme_weight,
            "gold": 0.05,
            "government_bond": (defense - 0.05) / 2,
            CASH: (defense - 0.05) / 2,
        }
    )
    return weights


def exact_reference_result(prices, defense, label, shares, config):
    weights = weights_from_core_shares(defense, shares)
    result = serializable_result(run_portfolio_backtest(prices, weights, config))
    return {
        "name": label,
        "defense_weight": defense,
        "core_shares": {
            asset: float(share) for asset, share in zip(CORE_ASSETS, shares)
        },
        "portfolio_weights": {asset: weights[asset] for asset in CORE_ASSETS},
        "metrics": {
            metric: result[metric]
            for metric in (
                "cagr",
                "annualized_volatility",
                "max_drawdown",
                "worst_rolling_3y_cagr",
                "positive_rolling_3y_share",
                "calmar",
                "total_turnover",
            )
        },
    }


def subperiod_results(prices, candidates, names, config):
    output = {}
    for name in names:
        output[name] = {}
        for label, (start, end) in SUBPERIODS.items():
            sample = prices.loc[prices.index >= pd.Timestamp(start)]
            if end:
                sample = sample.loc[sample.index <= pd.Timestamp(end)]
            output[name][label] = serializable_result(
                run_portfolio_backtest(sample, candidates[name], config)
            )
    return output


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
    candidates, attributes = build_grid(args.step)
    metrics, metadata = run_portfolio_weight_grid(prices, candidates, config)
    grid = attributes.join(metrics)
    core_share_columns = ["{}_core_share".format(asset) for asset in CORE_ASSETS]
    grid["diversified"] = (
        (grid[core_share_columns].min(axis=1) >= 0.05 - 1e-9)
        & (grid[core_share_columns].max(axis=1) <= 0.60 + 1e-9)
    )
    grid["within_25pct"] = grid["max_drawdown"] >= -0.25
    grid["within_30pct"] = grid["max_drawdown"] >= -0.30
    args.grid_csv.parent.mkdir(parents=True, exist_ok=True)
    grid.to_csv(args.grid_csv)

    summaries = {}
    selected_names = set()
    for defense in (0.30, 0.35):
        subset = grid.loc[
            np.isclose(grid["defense_weight"], defense)
            & grid["diversified"]
            & grid["within_25pct"]
        ]
        frontier = pareto_names(subset)
        nearest_references = {
            label: nearest_reference(grid, defense, shares)
            for label, shares in REFERENCE_CORE_SHARES.items()
        }
        exact_references = {
            label: exact_reference_result(prices, defense, label, shares, config)
            for label, shares in REFERENCE_CORE_SHARES.items()
        }
        leaders = {
            "highest_cagr": subset["cagr"].idxmax(),
            "lowest_drawdown": subset["max_drawdown"].idxmax(),
            "best_worst_3y": subset["worst_rolling_3y_cagr"].idxmax(),
            "highest_calmar": subset["calmar"].idxmax(),
        }
        selected_names.update(nearest_references.values())
        selected_names.update(leaders.values())
        selected_names.update(frontier)
        summaries[str(defense)] = {
            "diversified_within_25pct_count": int(len(subset)),
            "pareto_count": int(len(frontier)),
            "references": exact_references,
            "nearest_grid_references": {
                label: compact_row(grid, name)
                for label, name in nearest_references.items()
            },
            "leaders": {
                label: compact_row(grid, name) for label, name in leaders.items()
            },
            "pareto_frontier": [compact_row(grid, name) for name in frontier],
        }

    rolling_targets_base = build_rolling_risk_parity_targets(
        prices,
        CORE_ASSETS,
        {
            "theme_proxy": 0.05,
            "gold": 0.05,
            "government_bond": 0.125,
            CASH: 0.125,
        },
        core_weight=0.65,
        lookback_months=60,
        min_history_months=36,
    )
    risk_parity = {}
    for defense in (0.30, 0.35):
        core_weight = 1.0 - defense - 0.05
        fixed = {
            "theme_proxy": 0.05,
            "gold": 0.05,
            "government_bond": (defense - 0.05) / 2,
            CASH: (defense - 0.05) / 2,
        }
        targets = rolling_targets_base.copy()
        core_shares = targets[list(CORE_ASSETS)].div(
            targets[list(CORE_ASSETS)].sum(axis=1), axis=0
        )
        targets[list(CORE_ASSETS)] = core_shares * core_weight
        for asset, weight in fixed.items():
            targets[asset] = weight
        ordered_assets = list(candidates[next(iter(candidates))])
        targets = targets[ordered_assets]
        start = targets.index[0]
        sample = prices.loc[prices.index >= start]
        initial = targets.iloc[0].to_dict()
        dynamic = serializable_result(
            run_target_weight_backtest(sample, initial, targets, config)
        )
        comparisons = {}
        for label, shares in REFERENCE_CORE_SHARES.items():
            weights = {
                asset: float(share * core_weight)
                for asset, share in zip(CORE_ASSETS, shares)
            }
            weights.update(fixed)
            comparisons[label] = serializable_result(
                run_portfolio_backtest(sample, weights, config)
            )
        risk_parity[str(defense)] = {
            "sample": [str(sample.index[0].date()), str(sample.index[-1].date())],
            "lookback_months": 60,
            "min_history_months": 36,
            "rebalance": "quarterly",
            "metrics": dynamic,
            "core_share_summary": {
                asset: {
                    "mean": float(core_shares[asset].mean()),
                    "p10": float(core_shares[asset].quantile(0.10)),
                    "p90": float(core_shares[asset].quantile(0.90)),
                    "latest": float(core_shares[asset].iloc[-1]),
                }
                for asset in CORE_ASSETS
            },
            "fixed_comparisons_same_sample": comparisons,
        }

    exact_reference_candidates = {}
    for defense in (0.30, 0.35):
        for label, shares in REFERENCE_CORE_SHARES.items():
            name = "d{:02d}_exact_{}".format(int(defense * 100), label)
            exact_reference_candidates[name] = weights_from_core_shares(
                defense, shares
            )

    robust_names = sorted(selected_names)
    output = {
        "method": {
            **metadata,
            "grid_step": args.step,
            "defense_scenarios": [0.30, 0.35],
            "fixed_theme_weight": 0.05,
            "core_assets": list(CORE_ASSETS),
            "grid": "Complete long-only simplex including zero weights",
            "diversified_filter": "Every core asset 5%-60% of the core",
            "selection": "Parallel metrics and Pareto frontier; no single optimized score",
            "risk_parity": "Quarterly equal-risk-contribution weights from only the prior 60 monthly returns, minimum 36 months",
            "transaction_cost_bps": 10.0,
            "cash_yield": 0.015,
        },
        "splice_diagnostics": splice,
        "grid_summary": summaries,
        "risk_parity": risk_parity,
        "selected_subperiods": subperiod_results(
            prices, candidates, robust_names, config
        ),
        "exact_reference_subperiods": subperiod_results(
            prices,
            exact_reference_candidates,
            sorted(exact_reference_candidates),
            config,
        ),
        "files": {"full_grid_csv": str(args.grid_csv)},
        "warnings": [
            "The grid is exhaustive only at the stated step size.",
            "Leaders are in-sample descriptions, not forecasts or unique optima.",
            "The diversified filter and 5% theme weight are policy assumptions.",
            "Risk parity controls historical covariance risk, not valuation or expected return.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(args.output)
    print(args.grid_csv)
    print("完整网格: {} 组".format(len(grid)))
    for defense in ("0.3", "0.35"):
        print("\n缓冲 {}".format(defense))
        for label, item in summaries[defense]["references"].items():
            metrics = item["metrics"]
            print(
                "{:<24s} core={} 年化={:.2%} 回撤={:.2%} 最差3年={:.2%}".format(
                    label,
                    "/".join("{:.0%}".format(item["core_shares"][asset]) for asset in CORE_ASSETS),
                    metrics["cagr"],
                    metrics["max_drawdown"],
                    metrics["worst_rolling_3y_cagr"],
                )
            )
        rp = risk_parity[defense]
        print(
            "rolling_risk_parity      core={} 年化={:.2%} 回撤={:.2%} 最差3年={:.2%}".format(
                "/".join(
                    "{:.0%}".format(rp["core_share_summary"][asset]["mean"])
                    for asset in CORE_ASSETS
                ),
                rp["metrics"]["cagr"],
                rp["metrics"]["max_drawdown"],
                rp["metrics"]["worst_rolling_3y_cagr"],
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
