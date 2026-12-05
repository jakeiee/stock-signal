#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import run_etf_share_event_study
from market_monitor.data_sources.etf_history import PublicFundTotalValue
from market_monitor.data_sources.etf_shares import PublicEtfShareHistory


ETF_NAMES = {
    "510300": "沪深300ETF",
    "510500": "中证500ETF",
    "512890": "红利低波ETF",
    "159901": "深证100ETF",
    "159915": "创业板ETF",
}
SSE_CODES = ("510300", "510500", "512890")
SZSE_CODES = ("159901", "159915")


def parse_args():
    parser = argparse.ArgumentParser(description="Test whether ETF share surges identify stage bottoms")
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "cache_data" / "investment_harness" / "etf_share_event_study.json",
    )
    parser.add_argument("--start", default="2015-01-01")
    parser.add_argument("--end", default="2026-11-26")
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    share_provider = PublicEtfShareHistory(
        PROJECT_ROOT / "data" / "history" / "etf_shares"
    )
    sse = share_provider.fetch_sse_monthly(
        SSE_CODES, args.start, args.end, force=args.force_refresh
    )
    szse = share_provider.fetch_szse_monthly(
        SZSE_CODES, args.start, args.end, force=args.force_refresh
    )
    share_history = pd.concat([sse.frame, szse.frame], ignore_index=True)

    fund_provider = PublicFundTotalValue(
        PROJECT_ROOT / "data" / "history" / "fund_total_value"
    )
    prices = {}
    sources = {}
    for code, name in ETF_NAMES.items():
        fetched = fund_provider.fetch(code, force=args.force_refresh)
        prices[code] = fetched.frame.set_index("date")["close"]
        sources[code] = {
            "name": name,
            "source": fetched.source,
            "start": str(fetched.frame.iloc[0]["date"].date()),
            "end": str(fetched.frame.iloc[-1]["date"].date()),
            "from_cache": fetched.from_cache,
            "stale_cache": fetched.stale_cache,
        }

    sensitivity = {}
    for quantile in (0.90, 0.95):
        sensitivity[str(quantile)] = run_etf_share_event_study(
            share_history,
            prices,
            surge_quantile=quantile,
        )

    output = {
        "sources": {
            "shares": {
                "sse": sse.source,
                "szse": szse.source,
                "measure": "actual ETF share count, not assets under management",
                "frequency": "month-end",
                "from_cache": sse.from_cache and szse.from_cache,
            },
            "returns": sources,
        },
        "primary_95pct": sensitivity["0.95"],
        "sensitivity": sensitivity,
        "warnings": [
            "Share growth can reflect market-making, creations for arbitrage, or share-class mechanics; it is not automatically bullish demand.",
            "Fund splits and conversions can mechanically change shares; extreme events require manual review before trading use.",
            "The local-low label uses future prices only as an evaluation outcome, never as a signal input.",
            "Events are sparse and overlapping forward-return horizons are not independent observations.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(args.output)
    primary = output["primary_95pct"]
    print("\n95分位份额猛增事件")
    print("ETF              月数  事件  底部事件")
    for code, item in primary["etfs"].items():
        print("{:<6s} {:<10s} {:>5d} {:>5d} {:>8d}".format(
            code,
            ETF_NAMES[code],
            item["months"],
            item["share_surge_events"],
            item["share_surge_at_bottom_events"],
        ))
    print("\n组别                         事件  近局部低点  3月中位  6月中位  12月中位")
    for name, group in primary["groups"].items():
        local = group["near_local_low_share"]
        values = [group["forward"][str(h)]["median_return"] if group["forward"][str(h)]["n"] else None for h in (3, 6, 12)]
        print("{:<29s} {:>4d} {:>10s} {:>9s} {:>9s} {:>10s}".format(
            name,
            group["events"],
            "N/A" if local is None else "{:.1%}".format(local),
            "N/A" if values[0] is None else "{:.1%}".format(values[0]),
            "N/A" if values[1] is None else "{:.1%}".format(values[1]),
            "N/A" if values[2] is None else "{:.1%}".format(values[2]),
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
