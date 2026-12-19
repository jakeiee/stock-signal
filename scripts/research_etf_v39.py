"""Rebuild the small, aggregate-only, offline V3.9 reference table."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backtesting.portfolio.etf_crisis import month_marks, strategic_weights
from backtesting.portfolio.etf_holding import study
from data_access.market.etf_crisis import fetch_crisis_inputs
from data_access.market.etf_v3 import CASH


def run(cache, refresh):
    inputs = fetch_crisis_inputs(ROOT, cache, refresh)
    if not inputs.available:
        raise ValueError(inputs.error)
    prices = month_marks(inputs["long"], "2005-04")
    models = strategic_weights([.30, .35], domestic=.30)
    models.index = ["E30_G5_D50", "E35_G5_D50"]
    fee = json.loads((ROOT / "config/etf_v33.json").read_text())["cost_bps"]
    return dict(first=str(prices.index[0].date()), last=str(prices.index[-1].date()),
                costBps=fee, months=len(prices),
                sources={k: inputs["manifest"][k]["sha256"]
                         for k in ("H00300", "SPY", "fx", "GLD", "bond", CASH)},
                results=study(prices, models, fee))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, default=ROOT / "cache_data")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = run(args.cache, args.refresh)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(data, out, indent=2, allow_nan=False)
        out.write("\n")
