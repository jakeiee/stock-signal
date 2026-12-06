#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import PortfolioBacktestConfig, run_target_weight_backtest, serializable_result
from market_monitor.backtest.conditional import (
    ConditionalAnalysisConfig,
    add_forward_outcomes,
    build_conditional_targets,
    build_csi300_factor_frame,
    summarize_factor,
    summarize_regimes,
)
from market_monitor.backtest.splice import splice_total_return_history
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.index_total_return import XalphaIndexHistory
from market_monitor.data_sources.legulegu_history import LeguleguValuationHistory
from market_monitor.investment.model_portfolios import ASSETS, RECOMMENDED_CANDIDATE


def parse_args():
    parser = argparse.ArgumentParser(description="Validate CSI300 conditional return and risk factors")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "csi300_conditional_analysis.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def load_official_total_return():
    path = PROJECT_ROOT / "data" / "csi_tr_cache" / "H00300.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    frame = pd.DataFrame(rows).rename(columns={"tradeDate": "date"})[["date", "close"]]
    frame["date"] = pd.to_datetime(frame["date"], errors="raise")
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    frame = frame.loc[frame["date"] >= pd.Timestamp("2015-01-05")]
    frame = frame.dropna().sort_values("date").drop_duplicates("date", keep="last")
    return frame.reset_index(drop=True), path


def load_risk_premium():
    path = PROJECT_ROOT / "data" / "history" / "legu_hs300_ebs.csv"
    frame = pd.read_csv(path).rename(columns={"日期": "date", "股债利差": "risk_premium"})
    return frame[["date", "risk_premium"]], path


def load_price_history():
    path = PROJECT_ROOT / "data" / "history" / "csi300.csv"
    frame = pd.read_csv(path, usecols=["date", "close"])
    return frame, path


def risk_premium_crosscheck(valuation, risk_premium):
    bond_path = PROJECT_ROOT / "data" / "history" / "cn10y.csv"
    bond = pd.read_csv(bond_path).rename(columns={"yield10": "yield_10y"})
    values = valuation[["date", "pe"]].copy()
    values["date"] = pd.to_datetime(values["date"])
    bond["date"] = pd.to_datetime(bond["date"])
    risk = risk_premium.copy()
    risk["date"] = pd.to_datetime(risk["date"])
    monthly_values = values.set_index("date").resample(pd.offsets.MonthEnd()).last()
    monthly_bond = bond.set_index("date").resample(pd.offsets.MonthEnd()).last()
    monthly_risk = risk.set_index("date").resample(pd.offsets.MonthEnd()).last()
    joined = monthly_values.join(monthly_bond).join(monthly_risk).dropna()
    joined["computed"] = 1.0 / joined["pe"] - joined["yield_10y"] / 100.0
    difference = joined["computed"] - joined["risk_premium"]
    return {
        "observations": int(len(joined)),
        "rank_correlation": float(joined["computed"].rank().corr(joined["risk_premium"].rank())),
        "mean_absolute_difference": float(difference.abs().mean()),
        "median_difference": float(difference.median()),
        "secondary_source": str(bond_path.relative_to(PROJECT_ROOT)),
    }


def load_portfolio_prices(force_refresh=False):
    funds = PublicFundTotalValue(PROJECT_ROOT / "data" / "history" / "fund_total_value")
    indices = XalphaIndexHistory(PROJECT_ROOT / "data" / "history" / "index_total_return")
    series = {}
    for asset in RECOMMENDED_CANDIDATE:
        if asset == "CASH":
            continue
        fetched = funds.fetch(ASSETS[asset], force=force_refresh)
        series[asset] = fetched.frame.set_index("date")["close"]
    red_index = indices.fetch("ZZH20269", start="20130101", force=force_refresh)
    series["red_low_vol"], splice = splice_total_return_history(
        red_index.frame.set_index("date")["close"], series["red_low_vol"]
    )
    prices = pd.concat(series, axis=1).sort_index()
    common_start = max(prices[column].first_valid_index() for column in prices.columns)
    return prices.loc[common_start:].ffill().dropna(), splice


def run_dynamic_strategies(prices, factors, config):
    results = {}
    targets = {}
    for strategy in ("fixed", "valuation", "valuation_erp", "valuation_erp_earnings"):
        target = build_conditional_targets(
            prices.index,
            factors,
            RECOMMENDED_CANDIDATE,
            strategy,
        )
        result = run_target_weight_backtest(
            prices,
            RECOMMENDED_CANDIDATE,
            target,
            config,
        )
        results[strategy] = serializable_result(result)
        targets[strategy] = target
    sensitivity = {}
    for low, high in ((0.20, 0.80), (0.30, 0.70)):
        key = "valuation_erp_{}-{}".format(int(low * 100), int(high * 100))
        target = build_conditional_targets(
            prices.index,
            factors,
            RECOMMENDED_CANDIDATE,
            "valuation_erp",
            low=low,
            high=high,
        )
        sensitivity[key] = serializable_result(
            run_target_weight_backtest(prices, RECOMMENDED_CANDIDATE, target, config)
        )
    funding_modes = (
        "cash",
        "red_only",
        "sp500_only",
        "red_sp_equal",
        "red_sp_proportional",
        "all_other_equity_proportional",
    )
    funding_results = {}
    for mode in funding_modes:
        target = build_conditional_targets(
            prices.index,
            factors,
            RECOMMENDED_CANDIDATE,
            "valuation_erp",
            funding_mode=mode,
        )
        funding_results[mode] = serializable_result(
            run_target_weight_backtest(prices, RECOMMENDED_CANDIDATE, target, config)
        )
    funding_subperiods = {}
    for period, (start, end) in {
        "2014_2019": ("2014-01-01", "2019-12-31"),
        "2020_onward": ("2020-01-01", None),
        "2022_onward": ("2022-01-01", None),
    }.items():
        sample = prices.loc[start:] if end is None else prices.loc[start:end]
        funding_subperiods[period] = {}
        for mode in funding_modes:
            target = build_conditional_targets(
                sample.index,
                factors,
                RECOMMENDED_CANDIDATE,
                "valuation_erp",
                funding_mode=mode,
            )
            funding_subperiods[period][mode] = serializable_result(
                run_target_weight_backtest(sample, RECOMMENDED_CANDIDATE, target, config)
            )
    latest_targets = {
        strategy: {asset: float(value) for asset, value in frame.iloc[-1].items()}
        for strategy, frame in targets.items()
        if not frame.empty
    }
    return (
        results,
        sensitivity,
        latest_targets,
        funding_results,
        funding_subperiods,
    )


def clean_json(value):
    if isinstance(value, dict):
        return {key: clean_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean_json(item) for item in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return None if not np.isfinite(value) else float(value)
    return value


def main():
    args = parse_args()
    valuation_provider = LeguleguValuationHistory(PROJECT_ROOT / "data" / "history" / "valuation")
    valuation_result = valuation_provider.fetch("000300.SH", force=args.force_refresh)
    valuation = valuation_result.frame
    total_return, total_return_path = load_official_total_return()
    risk_premium, risk_premium_path = load_risk_premium()
    price_history, price_path = load_price_history()
    analysis_config = ConditionalAnalysisConfig()

    factors = build_csi300_factor_frame(
        valuation,
        total_return,
        risk_premium,
        analysis_config,
    )
    primary = add_forward_outcomes(factors, total_return, analysis_config)
    price_sensitivity = add_forward_outcomes(factors, price_history, analysis_config)

    factor_specs = {
        "valuation": ("valuation_percentile", "valuation_percentile"),
        "pe": ("pe", "pe_percentile"),
        "pb": ("pb", "pb_percentile"),
        "risk_premium": ("risk_premium", "risk_premium_percentile"),
        "earnings_growth": ("earnings_growth_yoy", "earnings_growth_percentile"),
        "roe_proxy": ("roe_proxy", "roe_percentile"),
        "dividend_contribution": ("dividend_contribution_12m", "dividend_percentile"),
        "trend": ("trend_ratio_10m", "trend_percentile"),
    }
    primary_factors = {
        name: summarize_factor(primary, factor, percentile, analysis_config)
        for name, (factor, percentile) in factor_specs.items()
    }
    price_factor_specs = {
        name: factor_specs[name]
        for name in ("valuation", "pe", "pb", "risk_premium", "earnings_growth", "roe_proxy", "trend")
    }
    price_factors = {
        name: summarize_factor(price_sensitivity, factor, percentile, analysis_config)
        for name, (factor, percentile) in price_factor_specs.items()
    }

    prices, splice = load_portfolio_prices(args.force_refresh)
    portfolio_config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=10.0,
        annual_cash_yield=0.015,
    )
    (
        strategies,
        sensitivity,
        latest_targets,
        funding_results,
        funding_subperiods,
    ) = run_dynamic_strategies(prices, factors, portfolio_config)

    current = factors.dropna(subset=["valuation_percentile", "risk_premium_percentile"]).iloc[-1]
    valuation_source_date = pd.to_datetime(valuation.iloc[-1]["date"])
    total_return_source_date = pd.to_datetime(total_return.iloc[-1]["date"])
    current_fields = {
        column: float(current[column])
        for column in (
            "pe",
            "pb",
            "valuation_percentile",
            "risk_premium",
            "risk_premium_percentile",
            "earnings_growth_yoy",
            "roe_proxy",
            "trend_ratio_10m",
        )
        if pd.notna(current[column])
    }
    if abs((valuation_source_date - total_return_source_date).days) <= 7 and pd.notna(
        current["dividend_contribution_12m"]
    ):
        current_fields["dividend_contribution_12m"] = float(
            current["dividend_contribution_12m"]
        )
    output = {
        "method": {
            "primary_outcome": "Official CSI300 total-return index, future 36-month CAGR, daily max drawdown and volatility",
            "primary_sample": [
                str(total_return.iloc[0]["date"].date()),
                str(total_return.iloc[-1]["date"].date()),
            ],
            "long_sensitivity_outcome": "CSI300 price index excluding dividends",
            "factor_percentiles": "60-month no-lookahead rolling percentiles",
            "annual_snapshots": "Last monthly observation of each year",
            "nonoverlap_check": "Annual snapshots split into three offsets with starts three years apart",
            "dynamic_weights": "CSI300 12/15/18%; funding alternatives are tested separately",
            "funding_modes": [
                "cash",
                "red_only",
                "sp500_only",
                "red_sp_equal",
                "red_sp_proportional",
                "all_other_equity_proportional",
            ],
            "execution": "Quarterly targets use only the latest completed signal strictly before rebalance",
        },
        "sources": {
            "valuation": valuation_result.source,
            "risk_premium": str(risk_premium_path.relative_to(PROJECT_ROOT)),
            "official_total_return": str(total_return_path.relative_to(PROJECT_ROOT)),
            "price_sensitivity": str(price_path.relative_to(PROJECT_ROOT)),
        },
        "risk_premium_crosscheck": risk_premium_crosscheck(valuation, risk_premium),
        "current": {
            "date": str(valuation_source_date.date()),
            "official_total_return_latest_date": str(total_return_source_date.date()),
            **current_fields,
        },
        "primary_total_return_factor_results": primary_factors,
        "primary_regimes": summarize_regimes(primary),
        "long_price_return_sensitivity": price_factors,
        "portfolio": {
            "sample": [str(prices.index[0].date()), str(prices.index[-1].date())],
            "base_weights": RECOMMENDED_CANDIDATE,
            "strategies": strategies,
            "threshold_sensitivity": sensitivity,
            "funding_source_comparison": funding_results,
            "funding_source_subperiods": funding_subperiods,
            "latest_targets": latest_targets,
        },
        "splice_diagnostics": splice,
        "warnings": [
            "Official total-return history starts in 2015, leaving few annual observations after a three-year forward horizon.",
            "The price-return sensitivity has a longer history but excludes dividends.",
            "PB/PE and price/PE are index-level proxies, not reported constituent ROE or accounting earnings growth.",
            "Realized total-return minus price-return contribution is not a starting dividend yield.",
            "Macroeconomic and liquidity caches lack historical release dates and are excluded to avoid look-ahead bias.",
            "All thresholds are heuristic robustness rules, not optimizer-derived optima.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    factor_path = args.output.with_name("csi300_conditional_factors.csv")
    factors.to_csv(factor_path, index_label="date")
    args.output.write_text(
        json.dumps(clean_json(output), ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )

    print(args.output)
    print("\n主样本：未来3年全收益条件结果")
    print("因子                  年度样本  年度相关  非重叠中位相关  低组年化  高组年化")
    for name, result in primary_factors.items():
        low = result["annual_groups"]["low"]
        high = result["annual_groups"]["high"]
        print(
            "{:<21s} {:>8d} {:>9s} {:>14s} {:>9s} {:>9s}".format(
                name,
                result["annual_observations"],
                "N/A" if result["annual_rank_correlation"]["forward_cagr"] is None else "{:.3f}".format(result["annual_rank_correlation"]["forward_cagr"]),
                "N/A" if result["nonoverlap_cohort_median_correlation"] is None else "{:.3f}".format(result["nonoverlap_cohort_median_correlation"]),
                "N/A" if not low.get("n") else "{:.2%}".format(low["median_cagr"]),
                "N/A" if not high.get("n") else "{:.2%}".format(high["median_cagr"]),
            )
        )
    print("\n组合规则")
    for name, result in strategies.items():
        print(
            "{:<28s} CAGR={:>6.2%} DD={:>7.2%} worst3={:>7.2%} turnover={:.2f}".format(
                name,
                result["cagr"],
                result["max_drawdown"],
                result["worst_rolling_3y_cagr"],
                result["total_turnover"],
            )
        )
    print("\n沪深300调权资金来源")
    for name, result in funding_results.items():
        print(
            "{:<30s} CAGR={:>6.2%} DD={:>7.2%} worst3={:>7.2%} turnover={:.2f}".format(
                name,
                result["cagr"],
                result["max_drawdown"],
                result["worst_rolling_3y_cagr"],
                result["total_turnover"],
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
