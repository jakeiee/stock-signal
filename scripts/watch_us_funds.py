"""Build a read-only local preview and public fund status history. Never sends messages."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from data_access.market.us_funds import ETFS, ZONE, fetch_etf, fetch_purchase, get
from market_monitor.report.us_funds import report


def run(dest, today, read=get):
    names = json.loads((ROOT / "config/us_funds.json").read_text(encoding="utf-8"))
    dest.mkdir(exist_ok=True, parents=True)
    state = dest / "previous.json"
    try:
        previous = json.loads(state.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        previous = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = {k: pool.submit(fetch_etf, k, today, read) for k in ETFS}
        purchase = fetch_purchase(names, today, read)
        etfs = {k: task.result() for k, task in tasks.items()}
    summary, details, snapshot = report(today, names, etfs, purchase, previous)
    (dest / "summary.txt").write_text(summary, encoding="utf-8")
    (dest / "report.md").write_text(details, encoding="utf-8")
    if snapshot:
        tmp = state.with_suffix(".tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        tmp.replace(state)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "var/us_funds")
    args = parser.parse_args()
    print(run(args.output, datetime.now(ZONE).date()))
