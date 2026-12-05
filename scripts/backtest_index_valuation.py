#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.backtest import ValuationBacktestConfig, run_valuation_backtest
from market_monitor.data_sources.legulegu_history import LeguleguValuationHistory


def parse_args():
    parser = argparse.ArgumentParser(description="Backtest index PE/PB/ROE signals")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path, help="CSV with date,close,pe,pb columns")
    source.add_argument("--index-code", help="Legulegu index code, for example 399006.SZ")
    parser.add_argument("--roe-column", help="Optional point-in-time reported ROE column")
    parser.add_argument("--method", choices=["rolling", "expanding"], default="rolling")
    parser.add_argument("--window", type=int, default=60)
    parser.add_argument("--min-history", type=int, default=60)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--force-refresh", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    source_metadata = {}
    if args.input:
        frame = pd.read_csv(args.input)
        source_metadata = {"type": "csv", "path": str(args.input.resolve())}
    else:
        provider = LeguleguValuationHistory(
            PROJECT_ROOT / "data" / "history" / "valuation"
        )
        fetched = provider.fetch(args.index_code, force=args.force_refresh)
        frame = fetched.frame
        source_metadata = {
            "type": "legulegu",
            "index_code": args.index_code,
            "source": fetched.source,
            "fetched_at": fetched.fetched_at,
            "from_cache": fetched.from_cache,
            "stale_cache": fetched.stale_cache,
        }

    config = ValuationBacktestConfig(
        percentile_method=args.method,
        percentile_window_months=args.window,
        min_history_months=args.min_history,
    )
    result = run_valuation_backtest(frame, config, roe_column=args.roe_column)
    result["source"] = source_metadata
    output = json.dumps(result, ensure_ascii=False, indent=2)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output, encoding="utf-8")
        print(args.output)
    else:
        print(output)


if __name__ == "__main__":
    main()
