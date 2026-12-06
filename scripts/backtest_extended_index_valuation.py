#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import ValuationBacktestConfig, run_valuation_backtest
from market_monitor.data_sources.legulegu_history import LeguleguValuationHistory


INDEXES = {
    "csi300": {"name": "沪深300", "code": "000300.SH", "requested": False},
    "chinext": {"name": "创业板", "code": "399006.SZ", "requested": False},
    "csi_a500": {"name": "中证A500", "code": "000510.SH", "requested": True},
    "csi_a50": {"name": "中证A50", "code": "930050.CSI", "requested": True},
    "csi1000": {"name": "中证1000", "code": "000852.SH", "requested": True},
    "csi2000": {"name": "中证2000", "code": "932000.CSI", "requested": True},
    "star50": {"name": "科创50", "code": "000688.SH", "requested": True},
}


def parse_args():
    parser = argparse.ArgumentParser(description="Compare PE/PB valuation evidence across broad indices")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "extended_index_valuation.json",
    )
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def evidence_grade(result, horizon):
    forward = result["forward"][str(horizon)]
    monthly = forward["monthly_observations"]
    annual = forward["annual_snapshot"]["observations"]
    if monthly >= 24 and annual >= 3:
        return "usable_but_overlapping"
    if monthly >= 3:
        return "exploratory_small_sample"
    return "insufficient"


def metric_summary(frame):
    monthly = frame.copy()
    monthly["date"] = pd.to_datetime(monthly["date"])
    monthly = monthly.set_index("date").resample(pd.offsets.MonthEnd()).last()
    proxy = (monthly["pb"] / monthly["pe"]).replace([np.inf, -np.inf], np.nan).dropna()
    yoy = proxy.pct_change(12).replace([np.inf, -np.inf], np.nan).dropna()
    return {
        "roe_proxy_months": int(len(proxy)),
        "roe_proxy_mean": float(proxy.mean()),
        "roe_proxy_coefficient_of_variation": float(proxy.std() / abs(proxy.mean())),
        "roe_proxy_yoy_change_std": None if len(yoy) < 2 else float(yoy.std()),
    }


def main():
    args = parse_args()
    provider = LeguleguValuationHistory(PROJECT_ROOT / "data" / "history" / "valuation")
    standard_config = ValuationBacktestConfig(
        percentile_method="rolling",
        percentile_window_months=60,
        min_history_months=60,
        horizons_years=(1, 3, 5),
    )
    exploratory_config = ValuationBacktestConfig(
        percentile_method="expanding",
        percentile_window_months=60,
        min_history_months=24,
        horizons_years=(1, 3, 5),
    )

    indices = {}
    hypothesis_rows = []
    for key, definition in INDEXES.items():
        fetched = provider.fetch(definition["code"], force=args.force_refresh)
        standard = run_valuation_backtest(fetched.frame, standard_config)
        exploratory = run_valuation_backtest(fetched.frame, exploratory_config)
        stability = metric_summary(fetched.frame)
        grades = {
            str(horizon): evidence_grade(standard, horizon)
            for horizon in standard_config.horizons_years
        }
        indices[key] = {
            **definition,
            "source": fetched.source,
            "from_cache": fetched.from_cache,
            "stale_cache": fetched.stale_cache,
            "coverage": standard["sample"],
            "profitability_stability": stability,
            "evidence_grade_60m_rolling": grades,
            "standard_60m_rolling": standard,
            "exploratory_24m_expanding": exploratory,
        }

        three_year = standard["forward"]["3"]
        pe_corr = three_year["rank_correlation"]["pe"]
        pb_corr = three_year["rank_correlation"]["pb"]
        if pe_corr is not None and pb_corr is not None:
            hypothesis_rows.append(
                {
                    "index": key,
                    "name": definition["name"],
                    "annual_observations": three_year["annual_snapshot"]["observations"],
                    "roe_proxy_yoy_change_std": stability["roe_proxy_yoy_change_std"],
                    "pe_rank_correlation": pe_corr,
                    "pb_rank_correlation": pb_corr,
                    "pe_predictive_advantage": pb_corr - pe_corr,
                }
            )

    valid_hypothesis = [
        row
        for row in hypothesis_rows
        if row["annual_observations"] >= 3
        and row["roe_proxy_yoy_change_std"] is not None
    ]
    cross_index_correlation = None
    if len(valid_hypothesis) >= 3:
        stability = pd.Series(
            [row["roe_proxy_yoy_change_std"] for row in valid_hypothesis]
        )
        advantage = pd.Series(
            [row["pe_predictive_advantage"] for row in valid_hypothesis]
        )
        value = stability.rank().corr(advantage.rank())
        cross_index_correlation = None if pd.isna(value) else float(value)

    output = {
        "method": {
            "primary": "60-month no-lookahead rolling PE/PB percentiles",
            "exploratory": "24-month expanding percentiles only to expose short-history behavior",
            "return_type": "price return, excluding distributions",
            "hypothesis": "More stable profitability should make PE more predictive than PB",
            "profitability_stability_proxy": "PB divided by PE; lower year-over-year change volatility means more stable",
            "pe_predictive_advantage": "PB rank correlation minus PE rank correlation; positive favors PE because useful valuation correlations should be more negative",
        },
        "indices": indices,
        "stable_earnings_hypothesis": {
            "rows": hypothesis_rows,
            "valid_rows": len(valid_hypothesis),
            "rank_correlation_profitability_instability_vs_pe_advantage": cross_index_correlation,
            "status": "descriptive_only" if len(valid_hypothesis) < 5 else "testable_small_cross_section",
        },
        "warnings": [
            "PB/PE is an earnings-to-book proxy, not reported accounting ROE.",
            "Monthly forward returns overlap; annual snapshots better approximate independent observations.",
            "A500, A50 and CSI2000 valuation histories are too short for a 60-month signal plus 3/5-year forward test.",
            "The 24-month expanding analysis is exploratory and is not directly comparable with the primary 60-month rule.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(args.output)
    print("\n60个月无前视估值检验")
    print("指数          覆盖月数  3年样本(月/年)  5年样本(月/年)  3年PE相关  3年PB相关  证据")
    for key, item in indices.items():
        f3 = item["standard_60m_rolling"]["forward"]["3"]
        f5 = item["standard_60m_rolling"]["forward"]["5"]
        pe = f3["rank_correlation"]["pe"]
        pb = f3["rank_correlation"]["pb"]
        print(
            "{:<12s} {:>7d} {:>5d}/{:<5d} {:>5d}/{:<5d} {:>10s} {:>10s} {}".format(
                item["name"],
                item["coverage"]["months"],
                f3["monthly_observations"],
                f3["annual_snapshot"]["observations"],
                f5["monthly_observations"],
                f5["annual_snapshot"]["observations"],
                "N/A" if pe is None else "{:.3f}".format(pe),
                "N/A" if pb is None else "{:.3f}".format(pb),
                item["evidence_grade_60m_rolling"]["3"],
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
