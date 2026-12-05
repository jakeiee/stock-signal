#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import (
    PortfolioBacktestConfig,
    build_timing_targets,
    run_target_weight_backtest,
    serializable_result,
    valuation_percentile_signal,
)
from market_monitor.backtest.splice import splice_total_return_history
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from market_monitor.data_sources.legulegu_history import LeguleguValuationHistory
from market_monitor.investment.model_portfolios import ASSETS, build_defense_theme_grid


CANDIDATES = {
    "baseline": "balanced_core_defense35_theme5",
    "conservative": "global_broad_core_defense35_theme5",
}
RISKY_ASSETS = ("red_low_vol", "csi300", "sp500_cny", "hang_seng", "theme_proxy")
CANONICAL = {
    "valuation_low": 0.20,
    "valuation_high": 0.80,
    "valuation_tilt": 0.20,
    "trend_months": 10,
    "trend_risk_off_multiplier": 0.70,
}


def parse_args():
    parser = argparse.ArgumentParser(description="Backtest valuation and trend timing overlays")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "timing_overlays.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--cash-yield", type=float, default=0.015)
    return parser.parse_args()


def run_strategy(
    prices,
    weights,
    strategy,
    valuation_signals,
    config,
    signal_prices=None,
    **params,
):
    settings = dict(CANONICAL)
    settings.update(params)
    signal_prices = prices if signal_prices is None else signal_prices
    targets = build_timing_targets(
        signal_prices,
        weights,
        strategy=strategy,
        valuation_signals=valuation_signals,
        risky_assets=RISKY_ASSETS,
        theme_cap=0.10,
        **settings,
    )
    start = pd.Timestamp(prices.index[0])
    end = pd.Timestamp(prices.index[-1])
    prior_targets = targets.loc[targets.index <= start]
    initial_weights = (
        weights
        if prior_targets.empty
        else {asset: float(value) for asset, value in prior_targets.iloc[-1].items()}
    )
    active_targets = targets.loc[(targets.index > start) & (targets.index <= end)]
    result = run_target_weight_backtest(prices, initial_weights, active_targets, config)
    output = serializable_result(result)
    if not active_targets.empty:
        output["latest_rebalance_date"] = str(active_targets.index[-1].date())
        output["latest_target_weights"] = {
            asset: float(weight) for asset, weight in active_targets.iloc[-1].items()
        }
    elif not prior_targets.empty:
        output["latest_rebalance_date"] = str(prior_targets.index[-1].date())
        output["latest_target_weights"] = {
            asset: float(weight) for asset, weight in prior_targets.iloc[-1].items()
        }
    return output


def improvement_summary(variants, fixed):
    values = list(variants.values())
    return {
        "variants": len(values),
        "higher_cagr_count": sum(item["cagr"] > fixed["cagr"] for item in values),
        "lower_drawdown_count": sum(item["max_drawdown"] > fixed["max_drawdown"] for item in values),
        "both_improved_count": sum(
            item["cagr"] > fixed["cagr"] and item["max_drawdown"] > fixed["max_drawdown"]
            for item in values
        ),
        "cagr_range": [min(item["cagr"] for item in values), max(item["cagr"] for item in values)],
        "max_drawdown_range": [
            min(item["max_drawdown"] for item in values),
            max(item["max_drawdown"] for item in values),
        ],
    }


def main():
    args = parse_args()
    fund_provider = PublicFundTotalValue(PROJECT_ROOT / "data" / "history" / "fund_total_value")
    index_provider = XalphaIndexHistory(PROJECT_ROOT / "data" / "history" / "index_total_return")
    valuation_provider = LeguleguValuationHistory(PROJECT_ROOT / "data" / "history" / "valuation")

    series = {}
    sources = {}
    for name, symbol in ASSETS.items():
        fetched = fund_provider.fetch(symbol, force=args.force_refresh)
        series[name] = fetched.frame.set_index("date")["close"]
        sources[name] = {"symbol": symbol, "source": fetched.source}
    red_index = index_provider.fetch("ZZH20269", start="20130101", force=args.force_refresh)
    series["red_low_vol"], splice_diagnostics = splice_total_return_history(
        red_index.frame.set_index("date")["close"], series["red_low_vol"]
    )
    prices = pd.concat(series, axis=1).sort_index()
    common_start = max(prices[column].first_valid_index() for column in prices.columns)
    prices = prices.loc[common_start:]

    valuation_frames = {
        "csi300": valuation_provider.fetch("000300.SH", force=args.force_refresh).frame,
        "theme_proxy": valuation_provider.fetch("399006.SZ", force=args.force_refresh).frame,
    }
    valuation_signals = {
        asset: valuation_percentile_signal(frame, window=60)
        for asset, frame in valuation_frames.items()
    }
    valuation_coverage = {
        asset: {
            "start": str(signal.index[0].date()),
            "end": str(signal.index[-1].date()),
            "months": int(len(signal)),
        }
        for asset, signal in valuation_signals.items()
    }

    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=args.transaction_cost_bps,
        annual_cash_yield=args.cash_yield,
    )
    grid = build_defense_theme_grid()
    models = {}
    parameter_sensitivity = {}

    for label, portfolio_name in CANDIDATES.items():
        weights = grid[portfolio_name]
        canonical_results = {
            strategy: run_strategy(
                prices, weights, strategy, valuation_signals, config
            )
            for strategy in ("fixed", "valuation", "trend", "combined")
        }
        models[label] = {
            "portfolio_name": portfolio_name,
            "weights": weights,
            "strategies": canonical_results,
        }

        trend_variants = {}
        combined_variants = {}
        for months in (8, 10, 12):
            for risk_off in (0.50, 0.70, 0.80):
                key = "ma{}_keep{}".format(months, int(risk_off * 100))
                params = {
                    "trend_months": months,
                    "trend_risk_off_multiplier": risk_off,
                }
                trend_variants[key] = run_strategy(
                    prices, weights, "trend", valuation_signals, config, **params
                )
                combined_variants[key] = run_strategy(
                    prices, weights, "combined", valuation_signals, config, **params
                )

        valuation_variants = {}
        for low, high in ((0.20, 0.80), (0.30, 0.70)):
            for tilt in (0.10, 0.20, 0.30):
                key = "pct{}-{}_tilt{}".format(
                    int(low * 100), int(high * 100), int(tilt * 100)
                )
                valuation_variants[key] = run_strategy(
                    prices,
                    weights,
                    "valuation",
                    valuation_signals,
                    config,
                    valuation_low=low,
                    valuation_high=high,
                    valuation_tilt=tilt,
                )

        fixed = canonical_results["fixed"]
        parameter_sensitivity[label] = {
            "trend": {
                "summary": improvement_summary(trend_variants, fixed),
                "variants": trend_variants,
            },
            "valuation": {
                "summary": improvement_summary(valuation_variants, fixed),
                "variants": valuation_variants,
            },
            "combined": {
                "summary": improvement_summary(combined_variants, fixed),
                "variants": combined_variants,
            },
        }

    subperiods = {}
    for period, (start, end) in {
        "pre_2020": ("2013-12-05", "2019-12-31"),
        "post_2020": ("2020-01-01", "2026-11-26"),
    }.items():
        sample = prices.loc[
            (prices.index >= pd.Timestamp(start)) & (prices.index <= pd.Timestamp(end))
        ]
        subperiods[period] = {}
        for label, portfolio_name in CANDIDATES.items():
            weights = grid[portfolio_name]
            subperiods[period][label] = {
                strategy: run_strategy(
                    sample,
                    weights,
                    strategy,
                    valuation_signals,
                    config,
                    signal_prices=prices,
                )
                for strategy in ("fixed", "valuation", "trend", "combined")
            }

    stress_periods = {}
    for period, (start, end) in {
        "china_2015_2016": ("2015-06-12", "2016-02-29"),
        "a_share_2018": ("2018-01-01", "2019-01-01"),
        "covid_2020": ("2020-02-01", "2020-04-30"),
        "growth_bear_2021_2022": ("2021-02-18", "2022-10-31"),
    }.items():
        sample = prices.loc[
            (prices.index >= pd.Timestamp(start)) & (prices.index <= pd.Timestamp(end))
        ]
        stress_periods[period] = {}
        for label, portfolio_name in CANDIDATES.items():
            weights = grid[portfolio_name]
            stress_periods[period][label] = {
                strategy: run_strategy(
                    sample,
                    weights,
                    strategy,
                    valuation_signals,
                    config,
                    signal_prices=prices,
                )
                for strategy in ("fixed", "valuation", "trend", "combined")
            }

    output = {
        "method": {
            "sample": [str(prices.index[0].date()), str(prices.index[-1].date())],
            "canonical_parameters": CANONICAL,
            "valuation_scope": "Only CSI 300 and ChiNext proxy have repeatable PE/PB history",
            "trend_scope": list(RISKY_ASSETS),
            "valuation_rule": "Average 60-month PE/PB percentile; <=20% weight x1.2, >=80% weight x0.8",
            "trend_rule": "At quarter start, use prior month-end price versus 10-month MA; below MA weight x0.7",
            "cash_rule": "All removed or added weight is offset against cash",
            "execution": "Signals use dates strictly before each quarterly rebalance date",
            "transaction_cost_bps": args.transaction_cost_bps,
            "limitations": [
                "Valuation timing is unavailable for red-low-vol, S&P 500, Hang Seng, gold, and bonds in this free-data test.",
                "Parameter variants share the same history and are robustness checks, not independent out-of-sample trials.",
                "Trend rules can miss sharp rebounds; valuation rules can remain cheap for long periods.",
            ],
        },
        "sources": sources,
        "splice_diagnostics": splice_diagnostics,
        "valuation_coverage": valuation_coverage,
        "models": models,
        "parameter_sensitivity": parameter_sensitivity,
        "subperiods": subperiods,
        "stress_periods": stress_periods,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.output)
    print("\n模型          策略       年化    最大回撤  最差3年  恢复天数  平均现金")
    for label, model in models.items():
        for strategy, result in model["strategies"].items():
            recovery = "未恢复" if result["recovery_days"] is None else str(result["recovery_days"])
            print(
                "{:<13s} {:<10s} {:>6.2f}% {:>8.2f}% {:>8.2f}% {:>8s} {:>8.2f}%".format(
                    label,
                    strategy,
                    result["cagr"] * 100,
                    result["max_drawdown"] * 100,
                    result["worst_rolling_3y_cagr"] * 100,
                    recovery,
                    result["average_target_weights"]["CASH"] * 100,
                )
            )
    print("\n参数邻域中同时改善年化和回撤的数量")
    for label, groups in parameter_sensitivity.items():
        print(label, {name: data["summary"]["both_improved_count"] for name, data in groups.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
