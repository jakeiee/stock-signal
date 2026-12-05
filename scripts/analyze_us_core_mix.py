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
    PortfolioBacktestConfig,
    rolling_withdrawal_test,
    run_portfolio_backtest,
    serializable_result,
)
from market_monitor.backtest.splice import splice_total_return_history
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from market_monitor.investment.model_portfolios import (
    ASSETS,
    build_us_core_index_grid,
    build_us_core_mix,
)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Compare S&P500, Nasdaq100 and Dow Jones mixes in the US sleeve"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "us_core_mix.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def run_group(prices, scenarios, config):
    market_assets = sorted(
        {
            asset
            for weights in scenarios.values()
            for asset, weight in weights.items()
            if asset != "CASH" and weight > 0
        }
    )
    common_start = max(prices[asset].first_valid_index() for asset in market_assets)
    sample = prices.loc[prices.index >= common_start]
    results = {
        name: serializable_result(
            run_portfolio_backtest(
                sample,
                {asset: weight for asset, weight in weights.items() if weight > 0},
                config,
            )
        )
        for name, weights in scenarios.items()
    }
    return {
        "common_sample": [str(sample.index[0].date()), str(sample.index[-1].date())],
        "results": results,
    }


def stress_group(prices, scenarios, config, start, end):
    sample = prices.loc[start:end]
    results = {}
    for name, weights in scenarios.items():
        positive = {asset: weight for asset, weight in weights.items() if weight > 0}
        result = run_portfolio_backtest(sample, positive, config)
        results[name] = {
            "total_return": result["total_return"],
            "max_drawdown": result["max_drawdown"],
            "annualized_volatility": result["annualized_volatility"],
        }
    return {
        "sample": [str(sample.index[0].date()), str(sample.index[-1].date())],
        "results": results,
    }


def rolling_relative_summary(
    prices,
    scenarios,
    config,
    benchmark,
    contender,
    horizons=(3, 5, 10),
):
    needed = {benchmark: scenarios[benchmark], contender: scenarios[contender]}
    assets = sorted({asset for weights in needed.values() for asset in weights})
    sample = prices[assets].dropna()
    equity = {
        name: run_portfolio_backtest(sample, weights, config)["equity"]
        for name, weights in needed.items()
    }
    output = {}
    for years in horizons:
        periods = config.trading_days_per_year * years
        returns = pd.concat(
            {
                name: path / path.shift(periods) - 1.0
                for name, path in equity.items()
            },
            axis=1,
        ).dropna()
        annualized_spread = (
            (1.0 + returns[contender]) ** (1.0 / years)
            - (1.0 + returns[benchmark]) ** (1.0 / years)
        )
        output["{}y".format(years)] = {
            "observations": int(len(returns)),
            "contender_outperformance_share": float(
                (returns[contender] > returns[benchmark]).mean()
            ),
            "median_annualized_return_spread": float(annualized_spread.median()),
        }
    return {
        "benchmark": benchmark,
        "contender": contender,
        "overlapping_windows": True,
        "horizons": output,
    }


def paired_block_bootstrap(
    prices,
    scenarios,
    config,
    benchmark,
    contender,
    block_months=(6, 12, 24),
    replications=5000,
    seed=20261130,
):
    assets = sorted(
        {
            asset
            for name in (benchmark, contender)
            for asset, weight in scenarios[name].items()
            if asset != "CASH" and weight > 0
        }
    )
    common_start = max(prices[asset].first_valid_index() for asset in assets)
    sample = prices.loc[prices.index >= common_start]
    monthly = {}
    for name in (benchmark, contender):
        equity = run_portfolio_backtest(sample, scenarios[name], config)["equity"]
        monthly[name] = equity.resample(pd.offsets.MonthEnd()).last().pct_change()
    paired = pd.concat(monthly, axis=1).dropna()
    rng = np.random.default_rng(seed)
    output = {}

    def metrics(values):
        equity = np.cumprod(1.0 + values)
        cagr = equity[-1] ** (12.0 / len(values)) - 1.0
        volatility = np.std(values, ddof=1) * np.sqrt(12.0)
        max_drawdown = np.min(equity / np.maximum.accumulate(equity) - 1.0)
        return cagr, volatility, max_drawdown

    values = paired[[benchmark, contender]].to_numpy()
    observations = len(values)
    for block in block_months:
        differences = np.empty((replications, 3))
        blocks_needed = int(np.ceil(observations / block))
        for replication in range(replications):
            starts = rng.integers(0, observations, size=blocks_needed)
            indices = np.concatenate(
                [
                    (np.arange(start, start + block) % observations)
                    for start in starts
                ]
            )[:observations]
            sampled = values[indices]
            benchmark_metrics = metrics(sampled[:, 0])
            contender_metrics = metrics(sampled[:, 1])
            differences[replication] = np.subtract(
                contender_metrics, benchmark_metrics
            )
        output["{}m".format(block)] = {
            "replications": replications,
            "cagr_difference": {
                "median": float(np.median(differences[:, 0])),
                "ci95": [float(value) for value in np.quantile(differences[:, 0], [0.025, 0.975])],
                "contender_better_share": float((differences[:, 0] > 0).mean()),
            },
            "volatility_difference": {
                "median": float(np.median(differences[:, 1])),
                "ci95": [float(value) for value in np.quantile(differences[:, 1], [0.025, 0.975])],
                "contender_lower_share": float((differences[:, 1] < 0).mean()),
            },
            "max_drawdown_difference": {
                "median": float(np.median(differences[:, 2])),
                "ci95": [float(value) for value in np.quantile(differences[:, 2], [0.025, 0.975])],
                "contender_better_share": float((differences[:, 2] > 0).mean()),
            },
        }
    return {
        "benchmark": benchmark,
        "contender": contender,
        "monthly_observations": observations,
        "seed": seed,
        "method": "Paired circular block bootstrap of monthly portfolio returns",
        "results": output,
    }


def withdrawal_comparison(prices, scenarios, config, candidates):
    market_assets = sorted(
        {
            asset
            for candidate in candidates
            for asset, weight in scenarios[candidate].items()
            if asset != "CASH" and weight > 0
        }
    )
    common_start = max(prices[asset].first_valid_index() for asset in market_assets)
    sample = prices.loc[prices.index >= common_start]
    output = {}
    for candidate in candidates:
        output[candidate] = {}
        for withdrawal_year in (3, 5):
            for amount in (0.10, 0.20, 0.30):
                key = "year{}_amount{}".format(
                    withdrawal_year, int(round(amount * 100))
                )
                output[candidate][key] = rolling_withdrawal_test(
                    sample,
                    scenarios[candidate],
                    config,
                    horizon_years=5,
                    withdrawal_year=withdrawal_year,
                    withdrawal_fraction_of_initial=amount,
                )
    return output


def load_prices(force_refresh=False):
    funds = PublicFundTotalValue(PROJECT_ROOT / "data" / "history" / "fund_total_value")
    indices = XalphaIndexHistory(PROJECT_ROOT / "data" / "history" / "index_total_return")
    needed = (
        "red_low_vol",
        "csi300",
        "sp500_cny",
        "nasdaq100",
        "dow_jones",
        "chinext",
        "gold",
        "government_bond",
    )
    series = {
        asset: funds.fetch(ASSETS[asset], force=force_refresh).frame.set_index("date")["close"]
        for asset in needed
    }
    red_index = indices.fetch("ZZH20269", start="20130101", force=force_refresh)
    series["red_low_vol"], splice = splice_total_return_history(
        red_index.frame.set_index("date")["close"], series["red_low_vol"]
    )
    return pd.concat(series, axis=1).sort_index(), splice


def load_long_us_total_returns(force_refresh=False):
    cache_path = (
        PROJECT_ROOT
        / "data"
        / "history"
        / "us_total_return"
        / "spy_qqq_dia_usdcny.csv"
    )
    required = {"sp500", "nasdaq100", "dow_jones", "usdcny"}
    if cache_path.exists() and not force_refresh:
        frame = pd.read_csv(cache_path, parse_dates=["date"]).set_index("date")
        if required.issubset(frame.columns):
            return frame, True, cache_path
    import yfinance as yf

    raw = yf.download(
        ["SPY", "QQQ", "DIA", "CNY=X"],
        period="max",
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    frame = raw["Adj Close"].rename(
        columns={
            "SPY": "sp500",
            "QQQ": "nasdaq100",
            "DIA": "dow_jones",
            "CNY=X": "usdcny",
        }
    ).sort_index()
    if not required.issubset(frame.columns):
        raise ValueError("Yahoo Finance did not return all US index and FX series")
    frame = frame.loc[:, sorted(required)]
    frame.index.name = "date"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    frame.reset_index().to_csv(cache_path, index=False)
    return frame, False, cache_path


def build_synthetic_cny_us_prices(long_prices):
    required = ["sp500", "nasdaq100", "dow_jones", "usdcny"]
    common = long_prices[required].dropna()
    if common.empty:
        raise ValueError("US total-return and USD/CNY histories do not overlap")
    return pd.DataFrame(
        {
            "sp500_cny": common["sp500"] * common["usdcny"],
            "nasdaq100": common["nasdaq100"] * common["usdcny"],
            "dow_jones": common["dow_jones"] * common["usdcny"],
        },
        index=common.index,
    )


def main():
    args = parse_args()
    prices, splice = load_prices(args.force_refresh)
    two_index_scenarios = build_us_core_mix()
    three_index_scenarios = build_us_core_index_grid()
    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=10.0,
        annual_cash_yield=0.015,
    )
    long_prices, long_from_cache, long_cache_path = load_long_us_total_returns(
        args.force_refresh
    )
    long_us_prices = long_prices[["sp500", "nasdaq100", "dow_jones"]].dropna()
    long_scenarios = {}
    asset_names = {
        "sp500_cny": "sp500",
        "nasdaq100": "nasdaq100",
        "dow_jones": "dow_jones",
    }
    for name, weights in three_index_scenarios.items():
        sleeve = {
            long_name: weights.get(portfolio_name, 0.0) / 0.30
            for portfolio_name, long_name in asset_names.items()
            if weights.get(portfolio_name, 0.0) > 0
        }
        long_scenarios[name] = sleeve
    long_full = run_group(long_us_prices, long_scenarios, config)
    rolling_dow_comparison = rolling_relative_summary(
        long_us_prices,
        long_scenarios,
        config,
        benchmark="sp500_25_nasdaq_05_dow_00",
        contender="sp500_20_nasdaq_05_dow_05",
    )
    long_periods = {
        "dotcom_and_recovery_1999_2003": run_group(
            long_us_prices.loc["1999-03-10":"2003-12-31"], long_scenarios, config
        ),
        "lost_decade_2000_2009": run_group(
            long_us_prices.loc["2000-01-01":"2009-12-31"], long_scenarios, config
        ),
        "2010_2019": run_group(
            long_us_prices.loc["2010-01-01":"2019-12-31"], long_scenarios, config
        ),
        "2020_onward": run_group(
            long_us_prices.loc["2020-01-01":], long_scenarios, config
        ),
    }
    long_stresses = {
        "dotcom_bust": stress_group(
            long_us_prices, long_scenarios, config, "2000-03-24", "2002-10-09"
        ),
        "global_financial_crisis": stress_group(
            long_us_prices, long_scenarios, config, "2007-10-09", "2009-03-09"
        ),
        "rate_shock_2022": stress_group(
            long_us_prices, long_scenarios, config, "2022-01-03", "2022-10-14"
        ),
    }
    synthetic_us_cny = build_synthetic_cny_us_prices(long_prices)
    non_us_prices = prices.drop(
        columns=["sp500_cny", "nasdaq100", "dow_jones"], errors="ignore"
    )
    synthetic_cny_prices = pd.concat(
        [non_us_prices, synthetic_us_cny], axis=1
    ).sort_index()
    synthetic_cny_full = run_group(
        synthetic_cny_prices, three_index_scenarios, config
    )
    synthetic_cny_periods = {
        "2014_2019": run_group(
            synthetic_cny_prices.loc["2014-01-01":"2019-12-31"],
            three_index_scenarios,
            config,
        ),
        "2020_onward": run_group(
            synthetic_cny_prices.loc["2020-01-01":], three_index_scenarios, config
        ),
        "2022_onward": run_group(
            synthetic_cny_prices.loc["2022-01-01":], three_index_scenarios, config
        ),
    }
    synthetic_cny_stresses = {
        "us_selloff_2018q4": stress_group(
            synthetic_cny_prices,
            three_index_scenarios,
            config,
            "2018-09-20",
            "2018-12-24",
        ),
        "covid_2020": stress_group(
            synthetic_cny_prices,
            three_index_scenarios,
            config,
            "2020-02-19",
            "2020-03-23",
        ),
        "rate_shock_2022": stress_group(
            synthetic_cny_prices,
            three_index_scenarios,
            config,
            "2022-01-03",
            "2022-10-14",
        ),
    }
    candidate_names = (
        "sp500_25_nasdaq_05_dow_00",
        "sp500_20_nasdaq_05_dow_05",
    )
    synthetic_cny_withdrawals = withdrawal_comparison(
        synthetic_cny_prices,
        three_index_scenarios,
        config,
        candidate_names,
    )
    synthetic_cny_bootstrap = paired_block_bootstrap(
        synthetic_cny_prices,
        three_index_scenarios,
        config,
        benchmark=candidate_names[0],
        contender=candidate_names[1],
    )

    scenarios = two_index_scenarios
    full = run_group(prices, scenarios, config)
    dow_cny_full = run_group(prices, three_index_scenarios, config)
    periods = {
        "2014_2019": run_group(prices.loc["2014-01-01":"2019-12-31"], scenarios, config),
        "2020_onward": run_group(prices.loc["2020-01-01":], scenarios, config),
        "2022_onward": run_group(prices.loc["2022-01-01":], scenarios, config),
    }
    stresses = {
        "us_selloff_2018q4": stress_group(prices, scenarios, config, "2018-09-20", "2018-12-24"),
        "covid_2020": stress_group(prices, scenarios, config, "2020-02-19", "2020-03-23"),
        "rate_shock_2022": stress_group(prices, scenarios, config, "2022-01-03", "2022-10-14"),
        "ai_boom_2023_onward": stress_group(prices, scenarios, config, "2023-01-03", str(prices.index[-1].date())),
    }

    common_start = pd.Timestamp(full["common_sample"][0])
    common = prices.loc[
        prices.index >= common_start,
        ["sp500_cny", "nasdaq100", "csi300", "chinext"],
    ].ffill().dropna()
    monthly_returns = common.resample(pd.offsets.MonthEnd()).last().pct_change().dropna()
    dow_common_start = pd.Timestamp(dow_cny_full["common_sample"][0])
    dow_common = prices.loc[
        prices.index >= dow_common_start,
        ["sp500_cny", "nasdaq100", "dow_jones"],
    ].ffill().dropna()
    dow_monthly_returns = (
        dow_common.resample(pd.offsets.MonthEnd()).last().pct_change().dropna()
    )
    output = {
        "method": {
            "us_sleeve": "Fixed at 30% of the portfolio; all S&P500/Nasdaq100/Dow Jones mixes tested in 5-point increments",
            "return_measure": "CNY ETF cumulative NAV including distributions",
            "rebalance": "quarterly",
            "transaction_cost_bps": 10.0,
            "cash_yield": 0.015,
            "selection": "No mix is selected before reviewing full sample, subperiods, stress periods and data limitations",
            "long_robustness": "SPY, QQQ and DIA adjusted-close total returns in USD from their common 1999 start, quarterly rebalanced",
            "synthetic_cny": "SPY/QQQ/DIA adjusted close multiplied by CNY=X USD/CNY for a same-methodology whole-portfolio comparison",
            "dow_cny_role": "The domestic Dow ETF starts in 2024, so its CNY result is implementation evidence rather than long-horizon selection evidence",
        },
        "weights": two_index_scenarios,
        "three_index_weights": three_index_scenarios,
        "full_sample": full,
        "subperiods": periods,
        "stress_periods": stresses,
        "dow_cny_implementation_sample": dow_cny_full,
        "synthetic_cny_full_portfolio": {
            "source": "SPY/QQQ/DIA adjusted close multiplied by Yahoo Finance CNY=X USD/CNY",
            "interpretation": "Same-methodology CNY total-return proxy for index selection; excludes domestic QDII tracking and premiums",
            "full_sample": synthetic_cny_full,
            "subperiods": synthetic_cny_periods,
            "stress_periods": synthetic_cny_stresses,
            "withdrawal_comparison": synthetic_cny_withdrawals,
            "paired_block_bootstrap": synthetic_cny_bootstrap,
        },
        "long_us_total_return": {
            "source": "Yahoo Finance adjusted close via yfinance",
            "cache": str(long_cache_path.relative_to(PROJECT_ROOT)),
            "from_cache": long_from_cache,
            "full_sample": long_full,
            "subperiods": long_periods,
            "stress_periods": long_stresses,
            "rolling_dow_vs_current": rolling_dow_comparison,
        },
        "monthly_return_correlation": monthly_returns.corr().to_dict(),
        "dow_cny_monthly_return_correlation": dow_monthly_returns.corr().to_dict(),
        "splice_diagnostics": splice,
        "warnings": [
            "The common CNY S&P500/Nasdaq100 sample is dominated by the post-2013 US technology bull market.",
            "The domestic Dow ETF sample begins in 2024 and is too short for strategic selection.",
            "The 1999+ SPY/QQQ/DIA adjusted-close check includes dividends but remains one US equity history and uses revised adjustment factors.",
            "The synthetic CNY series aligns all three US indices but does not model QDII fees, tracking error, premiums or purchase limits.",
            "ETF CNY returns include USD/CNY changes and fund tracking differences.",
            "Exchange premiums and purchase limits are not modeled.",
            "The grid is an exploratory historical comparison, not an out-of-sample optimizer.",
            "No role-level loss budget is used to select a mix.",
            "Comparable point-in-time valuation histories for all three indices are handled separately and must not be inferred from this return grid.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.output)
    print("\n全样本")
    for name, result in full["results"].items():
        print(
            "{:<24s} CAGR={:>6.2%} vol={:>6.2%} DD={:>7.2%} worst3={:>7.2%}".format(
                name,
                result["cagr"],
                result["annualized_volatility"],
                result["max_drawdown"],
                result["worst_rolling_3y_cagr"],
            )
        )
    print("\n分阶段年化")
    for period, group in periods.items():
        print(period, {name: round(result["cagr"] * 100, 2) for name, result in group["results"].items()})
    print("\n1999年以来SPY/QQQ/DIA含分红稳健性")
    for name, result in long_full["results"].items():
        print(
            "{:<24s} CAGR={:>6.2%} vol={:>6.2%} DD={:>7.2%} worst3={:>7.2%}".format(
                name,
                result["cagr"],
                result["annualized_volatility"],
                result["max_drawdown"],
                result["worst_rolling_3y_cagr"],
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
