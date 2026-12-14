"""Local, offline analysis of user-provided snapshots and aggregated broker trades."""
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backtesting.portfolio.attribution import reconstruct


def review(path, benchmark, output):
    records = pd.read_csv(path, dtype={"code": str, "group": str})
    levels = None
    if benchmark:
        levels = pd.read_csv(benchmark, parse_dates=["date"], index_col="date")
    stats, ledger, groups = reconstruct(records, levels)
    output.mkdir(parents=True, exist_ok=False)
    (output / "summary.json").write_text(json.dumps(stats, indent=2, allow_nan=False))
    ledger.to_csv(output / "account.csv")
    groups.to_csv(output / "groups.csv", index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--benchmark", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    review(args.input, args.benchmark, args.output)
