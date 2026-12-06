#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import PortfolioBacktestConfig, run_portfolio_backtest, serializable_result
from market_monitor.data_sources.etf_history import PublicFundTotalValue


CANDIDATES = {
    "a_core_mature": {
        "csi300": {"symbol": "510300", "name": "沪深300", "status": "selected"},
        "csi500": {"symbol": "510500", "name": "中证500", "status": "alternative"},
        "csi1000": {"symbol": "512100", "name": "中证1000", "status": "alternative"},
        "chinext": {"symbol": "159915", "name": "创业板", "status": "growth_satellite"},
    },
    "a_core_new": {
        "csi_a500": {"symbol": "563360", "name": "中证A500", "status": "watch"},
        "csi_a50": {"symbol": "159595", "name": "中证A50", "status": "watch"},
        "csi2000": {"symbol": "563300", "name": "中证2000", "status": "theme_not_core"},
        "star50": {"symbol": "588000", "name": "科创50", "status": "theme_not_core"},
    },
    "dividend": {
        "red_low_vol": {"symbol": "512890", "name": "中证红利低波", "status": "selected"},
        "csi_dividend": {"symbol": "515080", "name": "中证红利", "status": "alternative"},
        "sse_dividend": {"symbol": "510880", "name": "上证红利", "status": "alternative"},
        "dividend_low_vol_50": {"symbol": "515450", "name": "标普中国A股大盘红利低波50", "status": "alternative"},
    },
    "us_core": {
        "sp500": {"symbol": "513500", "name": "标普500", "status": "selected"},
        "nasdaq100": {"symbol": "513100", "name": "纳斯达克100", "status": "theme_not_core"},
    },
    "hk_core": {
        "hang_seng": {"symbol": "159920", "name": "恒生指数", "status": "selected_optional"},
        "hscei": {"symbol": "510900", "name": "恒生中国企业", "status": "alternative"},
        "hstech": {"symbol": "513180", "name": "恒生科技", "status": "theme_not_core"},
    },
    "defensive": {
        "gold": {"symbol": "518880", "name": "国内黄金现货", "status": "different_role"},
        "gov_bond_5y": {"symbol": "511010", "name": "上证5年期国债", "status": "selected"},
        "gov_bond_10y": {"symbol": "511260", "name": "上证10年期国债", "status": "alternative"},
    },
}


def parse_args():
    parser = argparse.ArgumentParser(description="Compare index candidates before portfolio selection")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "index_universe_comparison.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def metric(series, config):
    result = run_portfolio_backtest(
        series.rename("asset").to_frame(),
        {"asset": 1.0},
        config,
    )
    return serializable_result(result)


def main():
    args = parse_args()
    provider = PublicFundTotalValue(PROJECT_ROOT / "data" / "history" / "fund_total_value")
    config = PortfolioBacktestConfig(
        rebalance_frequency="quarterly",
        transaction_cost_bps=0.0,
        annual_cash_yield=0.015,
    )
    series = {}
    source = {}
    for group in CANDIDATES.values():
        for key, definition in group.items():
            symbol = definition["symbol"]
            if key in series:
                continue
            fetched = provider.fetch(symbol, force=args.force_refresh)
            values = fetched.frame.set_index("date")["close"].sort_index()
            series[key] = values
            source[key] = {
                "symbol": symbol,
                "start": str(values.index[0].date()),
                "end": str(values.index[-1].date()),
                "observations": int(len(values)),
                "source": fetched.source,
                "from_cache": fetched.from_cache,
                "stale_cache": fetched.stale_cache,
            }

    output_groups = {}
    for group_name, definitions in CANDIDATES.items():
        keys = list(definitions)
        frame = pd.concat([series[key].rename(key) for key in keys], axis=1).sort_index()
        common = frame.dropna()
        individual = {key: metric(series[key], config) for key in keys}
        common_metrics = {
            key: metric(common[key], config) for key in keys
        } if len(common) >= 2 else {}
        monthly_returns = common.resample(pd.offsets.MonthEnd()).last().pct_change().dropna()
        output_groups[group_name] = {
            "definitions": definitions,
            "coverage": {key: source[key] for key in keys},
            "common_sample": None if common.empty else [
                str(common.index[0].date()), str(common.index[-1].date())
            ],
            "common_observations": int(len(common)),
            "individual_full_history_metrics": individual,
            "common_sample_metrics": common_metrics,
            "monthly_return_correlation": monthly_returns.corr().to_dict(),
        }

    output = {
        "method": {
            "return_measure": "ETF cumulative NAV including distributions",
            "individual_metrics": "Each proxy's full live history; not directly comparable across start dates",
            "common_metrics": "Same dates within each candidate group",
            "metrics": ["cagr", "annualized_volatility", "max_drawdown", "worst_rolling_3y_cagr"],
            "selection_principle": "Role fit, live history, drawdown/volatility, valuation testability, and overlap with existing theme risk; not highest return alone",
        },
        "groups": output_groups,
        "warnings": [
            "ETF histories begin at different dates and do not prove future index superiority.",
            "A500, A50 and CSI2000 have short live ETF histories; backfilled index history would introduce backfill bias.",
            "CNY returns on overseas ETFs include exchange-rate effects.",
            "Cumulative NAV does not model exchange premium or discount paid by an investor.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(args.output)
    for group_name, group in output_groups.items():
        print("\n{} common {}".format(group_name, group["common_sample"]))
        for key, definition in group["definitions"].items():
            coverage = group["coverage"][key]
            metrics = group["common_sample_metrics"].get(key)
            if metrics:
                print(
                    "{:<22s} {:<18s} start={} CAGR={:>7.2%} vol={:>7.2%} DD={:>7.2%} worst3={}".format(
                        key,
                        definition["name"],
                        coverage["start"],
                        metrics["cagr"],
                        metrics["annualized_volatility"],
                        metrics["max_drawdown"],
                        "N/A" if metrics["worst_rolling_3y_cagr"] is None else "{:.2%}".format(metrics["worst_rolling_3y_cagr"]),
                    )
                )
            else:
                print("{:<22s} {:<18s} start={}".format(key, definition["name"], coverage["start"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
