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
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.investment import InvestmentPolicy
from market_monitor.investment.model_portfolios import ASSETS, BENCHMARKS, PORTFOLIOS


def parse_args():
    parser = argparse.ArgumentParser(description="Compare core ETF portfolio structures")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "core_portfolios.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--transaction-cost-bps", type=float, default=10.0)
    parser.add_argument("--cash-yield", type=float, default=0.015)
    return parser.parse_args()


def main():
    args = parse_args()
    provider = PublicFundTotalValue(
        PROJECT_ROOT / "data" / "history" / "fund_total_value"
    )
    series = {}
    sources = {}
    for name, symbol in ASSETS.items():
        try:
            result = provider.fetch(symbol, force=args.force_refresh)
        except Exception as error:
            print(
                "Cumulative ETF NAV unavailable for {} ({}): {}. "
                "No price-only fallback was used; retry later to populate the local cache.".format(
                    name, symbol, error
                ),
                file=sys.stderr,
            )
            return 2
        series[name] = result.frame.set_index("date")["close"]
        sources[name] = {
            "symbol": symbol,
            "source": result.source,
            "adjustment": result.adjustment,
            "fetched_at": result.fetched_at,
            "from_cache": result.from_cache,
            "stale_cache": result.stale_cache,
            "start": str(result.frame.iloc[0]["date"].date()),
            "end": str(result.frame.iloc[-1]["date"].date()),
        }

    prices = pd.concat(series, axis=1).sort_index()
    common = prices.dropna()
    if common.empty:
        raise ValueError("candidate assets have no common history")
    prices = prices.loc[common.index[0]:]
    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=args.transaction_cost_bps,
        annual_cash_yield=args.cash_yield,
    )
    portfolios = {
        name: serializable_result(run_portfolio_backtest(prices, weights, config))
        for name, weights in PORTFOLIOS.items()
    }
    policy = InvestmentPolicy.from_ini(PROJECT_ROOT / "config" / "investment_harness.ini")
    for name, result in portfolios.items():
        theme_weight = PORTFOLIOS[name]["theme_proxy"]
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
    benchmarks = {
        name: serializable_result(run_portfolio_backtest(prices, weights, config))
        for name, weights in BENCHMARKS.items()
    }
    common = prices.dropna()
    correlations = common.pct_change().dropna().corr().to_dict()

    sensitivity = {}
    for start in ["2020-01-01", "2022-01-01", "2024-01-01"]:
        sample = prices.loc[prices.index >= pd.Timestamp(start)]
        if len(sample.dropna()) < 252:
            continue
        sensitivity[start] = {
            name: serializable_result(run_portfolio_backtest(sample, weights, config))
            for name, weights in {**PORTFOLIOS, **BENCHMARKS}.items()
        }

    output = {
        "method": {
            "purpose": "Compare core styles across fixed 10%, 20%, and 30% theme scenarios",
            "theme_proxy": "ChiNext ETF is a high-beta stress proxy, not a forecast for the current theme holdings",
            "return_series": "Eastmoney cumulative ETF NAV, including reinvested distributions but excluding exchange premium/discount",
            "rebalance": "quarterly",
            "transaction_cost_bps": args.transaction_cost_bps,
            "cash_yield": args.cash_yield,
            "limitations": [
                "The common sample starts at the red-low-vol ETF inception in 2019.",
                "Current ETF selection creates survivorship and selection bias.",
                "Cross-border ETF NAV returns include RMB exchange rates but exclude exchange premium/discount.",
                "Results do not establish that any future theme selection will match the proxy.",
            ],
        },
        "sources": sources,
        "portfolios": portfolios,
        "benchmarks": benchmarks,
        "start_date_sensitivity": sensitivity,
        "asset_correlations": correlations,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.output)
    print("\n名称                              年化    波动    最大回撤  最差3年  恢复天数  主题合规")
    for name, result in portfolios.items():
        checks = result["policy_checks"]
        recovery = "未恢复" if result["recovery_days"] is None else str(result["recovery_days"])
        worst_three = result["worst_rolling_3y_cagr"]
        worst_three_text = "N/A" if worst_three is None else "{:+.1f}%".format(worst_three * 100)
        print(
            "{:<32s} {:>6.1f}% {:>6.1f}% {:>8.1f}% {:>8s} {:>8s} {:>8s}".format(
                name,
                result["cagr"] * 100,
                result["annualized_volatility"] * 100,
                result["max_drawdown"] * 100,
                worst_three_text,
                recovery,
                "是" if checks["theme_weight_within_limit"] else "否",
            )
        )
    print("\n基准                              年化    波动    最大回撤  最差3年")
    for name, result in benchmarks.items():
        worst_three = result["worst_rolling_3y_cagr"]
        worst_three_text = "N/A" if worst_three is None else "{:+.1f}%".format(worst_three * 100)
        print(
            "{:<32s} {:>6.1f}% {:>6.1f}% {:>8.1f}% {:>8s}".format(
                name,
                result["cagr"] * 100,
                result["annualized_volatility"] * 100,
                result["max_drawdown"] * 100,
                worst_three_text,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
