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
    run_portfolio_backtest,
    serializable_result,
)
from market_monitor.backtest.splice import splice_total_return_history
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from market_monitor.investment import InvestmentPolicy
from market_monitor.investment.model_portfolios import ASSETS, BENCHMARKS, PORTFOLIOS


STRESS_PERIODS = {
    "china_2015_2016": ("2015-06-12", "2016-02-29"),
    "a_share_2018": ("2018-01-01", "2019-01-01"),
    "covid_2020": ("2020-02-01", "2020-04-30"),
    "growth_bear_2021_2022": ("2021-02-18", "2022-10-31"),
}


def parse_args():
    parser = argparse.ArgumentParser(description="Robustness backtest with pre-ETF total-return history")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "core_portfolios_robustness.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--cash-yield", type=float, default=0.015)
    return parser.parse_args()


def run_models(prices, config, policy):
    portfolios = {}
    for name, weights in PORTFOLIOS.items():
        result = serializable_result(run_portfolio_backtest(prices, weights, config))
        theme_weight = weights["theme_proxy"]
        result["policy_checks"] = {
            "theme_weight": theme_weight,
            "theme_weight_limit": policy.max_theme_weight,
            "theme_weight_within_limit": theme_weight <= policy.max_theme_weight,
            "historical_drawdown_research_upper": policy.drawdown_research_upper,
            "historical_drawdown_within_research_upper": (
                abs(result["max_drawdown"]) <= policy.drawdown_research_upper
            ),
            "drawdown_status": policy.drawdown_status,
        }
        portfolios[name] = result
    benchmarks = {
        name: serializable_result(run_portfolio_backtest(prices, weights, config))
        for name, weights in BENCHMARKS.items()
    }
    return portfolios, benchmarks


def compare_rounds(current, previous_path):
    if not previous_path.exists():
        return {}
    previous = json.loads(previous_path.read_text(encoding="utf-8"))
    comparison = {}
    for name, result in current.items():
        old = previous.get("portfolios", {}).get(name)
        if not old:
            continue
        comparison[name] = {
            "cagr_change": result["cagr"] - old["cagr"],
            "max_drawdown_change": result["max_drawdown"] - old["max_drawdown"],
            "worst_rolling_3y_cagr_change": (
                None
                if result["worst_rolling_3y_cagr"] is None or old["worst_rolling_3y_cagr"] is None
                else result["worst_rolling_3y_cagr"] - old["worst_rolling_3y_cagr"]
            ),
        }
    return comparison


def main():
    args = parse_args()
    fund_provider = PublicFundTotalValue(
        PROJECT_ROOT / "data" / "history" / "fund_total_value"
    )
    index_provider = XalphaIndexHistory(
        PROJECT_ROOT / "data" / "history" / "index_total_return"
    )

    series = {}
    sources = {}
    for name, symbol in ASSETS.items():
        try:
            result = fund_provider.fetch(symbol, force=args.force_refresh)
        except Exception as error:
            print("Cumulative ETF NAV unavailable for {} ({}): {}".format(name, symbol, error), file=sys.stderr)
            return 2
        series[name] = result.frame.set_index("date")["close"]
        sources[name] = {
            "symbol": symbol,
            "source": result.source,
            "adjustment": result.adjustment,
            "start": str(result.frame.iloc[0]["date"].date()),
            "end": str(result.frame.iloc[-1]["date"].date()),
            "from_cache": result.from_cache,
            "stale_cache": result.stale_cache,
        }

    try:
        index_result = index_provider.fetch("ZZH20269", start="20130101", force=args.force_refresh)
    except Exception as error:
        print("Red-low-vol total-return index unavailable: {}".format(error), file=sys.stderr)
        return 2

    index_series = index_result.frame.set_index("date")["close"]
    actual_red = series["red_low_vol"]
    calibrated_red, splice_diagnostics = splice_total_return_history(index_series, actual_red)
    zero_difference_red, zero_difference_diagnostics = splice_total_return_history(
        index_series, actual_red, annual_tracking_difference=0.0
    )

    def build_prices(red_series):
        values = dict(series)
        values["red_low_vol"] = red_series
        frame = pd.concat(values, axis=1).sort_index()
        common_start = max(frame[column].first_valid_index() for column in frame.columns)
        return frame.loc[common_start:]

    calibrated_prices = build_prices(calibrated_red)
    zero_difference_prices = build_prices(zero_difference_red)
    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=args.transaction_cost_bps,
        annual_cash_yield=args.cash_yield,
    )
    policy = InvestmentPolicy.from_ini(PROJECT_ROOT / "config" / "investment_harness.ini")
    portfolios, benchmarks = run_models(calibrated_prices, config, policy)
    zero_difference_portfolios, _ = run_models(zero_difference_prices, config, policy)

    start_sensitivity = {}
    for start in ["2014-01-01", "2015-01-01", "2018-01-01", "2020-01-01", "2022-01-01"]:
        sample = calibrated_prices.loc[calibrated_prices.index >= pd.Timestamp(start)]
        if len(sample) < 252:
            continue
        models, refs = run_models(sample, config, policy)
        start_sensitivity[start] = {**models, **refs}

    stress_periods = {}
    for label, (start, end) in STRESS_PERIODS.items():
        sample = calibrated_prices.loc[
            (calibrated_prices.index >= pd.Timestamp(start))
            & (calibrated_prices.index <= pd.Timestamp(end))
        ]
        if len(sample) < 20:
            continue
        models, refs = run_models(sample, config, policy)
        stress_periods[label] = {**models, **refs}

    zero_difference_sensitivity = {
        name: {
            "cagr_change": zero_difference_portfolios[name]["cagr"] - result["cagr"],
            "max_drawdown_change": zero_difference_portfolios[name]["max_drawdown"] - result["max_drawdown"],
        }
        for name, result in portfolios.items()
    }
    previous_path = PROJECT_ROOT / "cache_data" / "investment_harness" / "core_portfolios.json"
    output = {
        "method": {
            "sample_extension": "H20269 total-return index before ETF inception, cumulative ETF NAV afterwards",
            "backfill": "Observed annual tracking difference is applied backwards and anchored at ETF inception",
            "alternative_backfill": "Zero tracking difference sensitivity is reported separately",
            "rebalance": "quarterly",
            "transaction_cost_bps": args.transaction_cost_bps,
            "cash_yield": args.cash_yield,
            "limitations": [
                "Pre-inception red-low-vol history is hypothetical and cannot represent ETF trading frictions.",
                "Tracking drag estimated after ETF inception may not have been constant before inception.",
                "Current fund selection still creates survivorship and selection bias.",
                "Cumulative NAV excludes exchange premium/discount and investor taxes.",
            ],
        },
        "sources": {
            **sources,
            "red_low_vol_backfill_index": {
                "code": "ZZH20269",
                "source": index_result.source,
                "start": str(index_result.frame.iloc[0]["date"].date()),
                "end": str(index_result.frame.iloc[-1]["date"].date()),
                "from_cache": index_result.from_cache,
                "stale_cache": index_result.stale_cache,
            },
        },
        "splice_diagnostics": splice_diagnostics,
        "zero_tracking_difference_splice_diagnostics": zero_difference_diagnostics,
        "portfolios": portfolios,
        "benchmarks": benchmarks,
        "first_round_comparison": compare_rounds(portfolios, previous_path),
        "zero_tracking_difference_sensitivity": zero_difference_sensitivity,
        "start_date_sensitivity": start_sensitivity,
        "stress_periods": stress_periods,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.output)
    print(
        "拼接: 年化跟踪差 {:+.2f}%, 日收益相关 {:.3f}, 年化跟踪误差 {:.2f}%".format(
            splice_diagnostics["observed_annual_tracking_difference"] * 100,
            splice_diagnostics["daily_return_correlation"],
            splice_diagnostics["annualized_tracking_error"] * 100,
        )
    )
    print("\n名称                              年化    波动    最大回撤  最差3年  恢复天数  主题合规")
    for name, result in portfolios.items():
        recovery = "未恢复" if result["recovery_days"] is None else str(result["recovery_days"])
        worst = result["worst_rolling_3y_cagr"]
        worst_text = "N/A" if worst is None else "{:+.1f}%".format(worst * 100)
        compliant = result["policy_checks"]["theme_weight_within_limit"]
        print(
            "{:<32s} {:>6.1f}% {:>6.1f}% {:>8.1f}% {:>8s} {:>8s} {:>8s}".format(
                name,
                result["cagr"] * 100,
                result["annualized_volatility"] * 100,
                result["max_drawdown"] * 100,
                worst_text,
                recovery,
                "是" if compliant else "否",
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
