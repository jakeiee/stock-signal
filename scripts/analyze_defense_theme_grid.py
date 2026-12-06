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
from market_monitor.investment.model_portfolios import ASSETS, build_defense_theme_grid


START_DATES = ("2014-01-01", "2015-01-01", "2018-01-01", "2020-01-01", "2022-01-01")
STRESS_PERIODS = {
    "china_2015_2016": ("2015-06-12", "2016-02-29"),
    "a_share_2018": ("2018-01-01", "2019-01-01"),
    "covid_2020": ("2020-02-01", "2020-04-30"),
    "growth_bear_2021_2022": ("2021-02-18", "2022-10-31"),
}


def parse_args():
    parser = argparse.ArgumentParser(description="Test defense and theme allocation grid")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "defense_theme_grid.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--cash-yield", type=float, default=0.015)
    return parser.parse_args()


def risk_band(max_drawdown):
    loss = abs(max_drawdown)
    if loss <= 0.20:
        return "within_20pct"
    if loss <= 0.25:
        return "within_soft_25pct"
    if loss <= 0.30:
        return "within_hard_30pct"
    return "above_30pct"


def pareto_frontier(results, names):
    frontier = []
    for name in names:
        candidate = results[name]
        candidate_worst = candidate["worst_rolling_3y_cagr"]
        dominated = False
        for other_name in names:
            if other_name == name:
                continue
            other = results[other_name]
            other_worst = other["worst_rolling_3y_cagr"]
            no_worse = (
                other["cagr"] >= candidate["cagr"]
                and other["max_drawdown"] >= candidate["max_drawdown"]
                and other_worst >= candidate_worst
            )
            strictly_better = (
                other["cagr"] > candidate["cagr"]
                or other["max_drawdown"] > candidate["max_drawdown"]
                or other_worst > candidate_worst
            )
            if no_worse and strictly_better:
                dominated = True
                break
        if not dominated:
            frontier.append(name)
    return frontier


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
            fetched = fund_provider.fetch(symbol, force=args.force_refresh)
        except Exception as error:
            print("Cumulative ETF NAV unavailable for {}: {}".format(symbol, error), file=sys.stderr)
            return 2
        series[name] = fetched.frame.set_index("date")["close"]
        sources[name] = {
            "symbol": symbol,
            "source": fetched.source,
            "start": str(fetched.frame.iloc[0]["date"].date()),
            "end": str(fetched.frame.iloc[-1]["date"].date()),
            "from_cache": fetched.from_cache,
            "stale_cache": fetched.stale_cache,
        }

    index_result = index_provider.fetch("ZZH20269", start="20130101", force=args.force_refresh)
    red_series, splice_diagnostics = splice_total_return_history(
        index_result.frame.set_index("date")["close"], series["red_low_vol"]
    )
    series["red_low_vol"] = red_series
    prices = pd.concat(series, axis=1).sort_index()
    common_start = max(prices[column].first_valid_index() for column in prices.columns)
    prices = prices.loc[common_start:]

    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=args.transaction_cost_bps,
        annual_cash_yield=args.cash_yield,
    )
    grid = build_defense_theme_grid()
    full_results = {
        name: serializable_result(run_portfolio_backtest(prices, weights, config))
        for name, weights in grid.items()
    }

    start_results = {}
    for start in START_DATES:
        sample = prices.loc[prices.index >= pd.Timestamp(start)]
        start_results[start] = {
            name: serializable_result(run_portfolio_backtest(sample, weights, config))
            for name, weights in grid.items()
        }

    stress_results = {}
    for label, (start, end) in STRESS_PERIODS.items():
        sample = prices.loc[
            (prices.index >= pd.Timestamp(start)) & (prices.index <= pd.Timestamp(end))
        ]
        stress_results[label] = {
            name: serializable_result(run_portfolio_backtest(sample, weights, config))
            for name, weights in grid.items()
        }

    validation = {}
    soft_candidates = []
    hard_candidates = []
    buffer_candidates = []
    for name, result in full_results.items():
        start_drawdowns = {
            start: start_results[start][name]["max_drawdown"] for start in START_DATES
        }
        stress_drawdowns = {
            label: stress_results[label][name]["max_drawdown"] for label in STRESS_PERIODS
        }
        full_soft_pass = abs(result["max_drawdown"]) <= 0.25
        starts_soft_pass = all(abs(value) <= 0.25 for value in start_drawdowns.values())
        stresses_soft_pass = all(abs(value) <= 0.25 for value in stress_drawdowns.values())
        soft_pass = full_soft_pass and starts_soft_pass and stresses_soft_pass
        full_hard_pass = abs(result["max_drawdown"]) <= 0.30
        starts_hard_pass = all(abs(value) <= 0.30 for value in start_drawdowns.values())
        stresses_hard_pass = all(abs(value) <= 0.30 for value in stress_drawdowns.values())
        hard_pass = full_hard_pass and starts_hard_pass and stresses_hard_pass
        buffer_pass = (
            abs(result["max_drawdown"]) <= 0.20
            and starts_soft_pass
            and stresses_soft_pass
        )
        validation[name] = {
            "risk_band": risk_band(result["max_drawdown"]),
            "full_sample_soft_pass": full_soft_pass,
            "all_start_dates_soft_pass": starts_soft_pass,
            "all_stress_periods_soft_pass": stresses_soft_pass,
            "soft_pass": soft_pass,
            "full_sample_hard_pass": full_hard_pass,
            "all_start_dates_hard_pass": starts_hard_pass,
            "all_stress_periods_hard_pass": stresses_hard_pass,
            "hard_pass": hard_pass,
            "buffer_pass": buffer_pass,
            "start_date_drawdowns": start_drawdowns,
            "stress_period_drawdowns": stress_drawdowns,
        }
        if soft_pass:
            soft_candidates.append(name)
        if hard_pass:
            hard_candidates.append(name)
        if buffer_pass:
            buffer_candidates.append(name)

    frontier = pareto_frontier(full_results, hard_candidates)
    output = {
        "method": {
            "sample": [str(prices.index[0].date()), str(prices.index[-1].date())],
            "theme_scenarios": [0.05, 0.10, 0.15],
            "defense_scenarios": [0.30, 0.35, 0.40],
            "defense_composition": "Gold fixed at 5%; remaining defense split equally between government bond ETF and cash",
            "core_styles": ["red_low_vol_core", "global_broad_core", "balanced_core"],
            "rebalance": "quarterly",
            "transaction_cost_bps": args.transaction_cost_bps,
            "cash_yield": args.cash_yield,
            "soft_pass": "Full sample, every start-date sample, and every stress period each stay within 25% drawdown",
            "hard_pass": "Full sample, every start-date sample, and every stress period each stay within 30% drawdown",
            "buffer_pass": "Soft pass plus full-sample drawdown within 20%",
        },
        "sources": {
            **sources,
            "red_low_vol_backfill_index": {
                "code": "ZZH20269",
                "source": index_result.source,
                "start": str(index_result.frame.iloc[0]["date"].date()),
                "end": str(index_result.frame.iloc[-1]["date"].date()),
            },
        },
        "splice_diagnostics": splice_diagnostics,
        "portfolios": full_results,
        "validation": validation,
        "soft_candidates": soft_candidates,
        "hard_candidates": hard_candidates,
        "buffer_candidates": buffer_candidates,
        "pareto_frontier_among_hard": frontier,
        "start_date_sensitivity": start_results,
        "stress_periods": stress_results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.output)
    print(
        "软约束通过: {} / 27，硬上限通过: {} / 27，留有20%回撤缓冲: {} / 27".format(
            len(soft_candidates), len(hard_candidates), len(buffer_candidates)
        )
    )
    print("\n30%硬上限通过候选")
    print("名称                                           年化    最大回撤  最差3年  恢复天数  风险带")
    for name in sorted(hard_candidates):
        result = full_results[name]
        recovery = "未恢复" if result["recovery_days"] is None else str(result["recovery_days"])
        print(
            "{:<46s} {:>6.1f}% {:>8.1f}% {:>8.1f}% {:>8s} {:>12s}".format(
                name,
                result["cagr"] * 100,
                result["max_drawdown"] * 100,
                result["worst_rolling_3y_cagr"] * 100,
                recovery,
                validation[name]["risk_band"],
            )
        )
    print("\n硬上限候选中的多指标非支配集合")
    for name in frontier:
        print(name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
