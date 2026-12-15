"""Independent forward NAV tracking or isolated historical replay. No orders."""
import argparse
from datetime import date, datetime
import json
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from data_access import etf_ledger
from data_access.market.etf_v3 import fetch_fund
from market_monitor.investment.etf_tracker import ASSETS, MODELS, step, validate
from market_monitor.report.etf_tracker import export

HOME = ROOT / "var/etf_v33"
POLICY = ROOT / "config/etf_v33.json"
CUTOFF = date(2026, 11, 30)


def observations(cache, refresh, as_of, replay):
    frames, sources = {}, {}
    for code in ASSETS:
        result = fetch_fund(code, cache, refresh)
        if not result.available:
            raise ValueError(result.error)
        frames[code] = result["wealth"]
        sources[code] = result["manifest"]
    panel = pd.concat(frames, axis=1, join="inner").sort_index().loc[:as_of.isoformat()]
    if replay:
        panel = panel.loc["2019-03-01":]
        if panel.empty or panel.index[0].date() != date(2019, 3, 1) or panel.index[-1].date() != CUTOFF:
            raise ValueError("incomplete historical replay")
    return {dt.date(): row for dt, row in panel.to_dict("index").items()}, sources


def run(args):
    replay = args.command == "replay"
    dest = args.output if replay else HOME
    path = dest / "ledger.db"
    if args.command in ("note", "journal", "report") and not path.is_file():
        raise ValueError("尚无前向账本，请在冻结日之后有共同净值时运行 update")
    if args.command in ("note", "journal"):
        if args.command == "note":
            etf_ledger.record_note(path, args.model, input("复核决定　"), input("依据　"))
        print(json.dumps(etf_ledger.notes(path), ensure_ascii=False, indent=2))
        return
    if args.command != "report":
        policy = json.loads(POLICY.read_text(encoding="utf-8"))
        validate(policy)
        if replay and dest.exists():
            raise ValueError("choose a new output directory")
        if replay and dest.resolve().is_relative_to(HOME.resolve()):
            raise ValueError("replay must be separate from forward tracking")
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        as_of = CUTOFF if replay else today
        levels, sources = observations(args.cache, not args.offline, as_of, replay)
        count = etf_ledger.append(path, policy, "replay" if replay else "forward",
                                  as_of, levels, sources, step)
        print(f"共同净值日 {max(levels)}，新增 {count} 日")
        if not replay and max(levels) <= date.fromisoformat(policy["frozen_at"]):
            if path.exists():
                raise ValueError("source predates the active ledger")
            print(f"等待 {policy['frozen_at']} 之后的完整共同净值，尚未建仓。")
            return
    spec, rows = etf_ledger.read(path, with_prices=True)
    if spec["mode"] != ("replay" if replay else "forward"):
        raise ValueError("wrong ledger mode")
    export(dest, spec, rows)
    print(dest / "report.html")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("update", "replay"):
        sub = commands.add_parser(name)
        sub.add_argument("--cache", type=Path, default=ROOT / "cache_data/v33")
        sub.add_argument("--offline", action="store_true")
        if name == "replay":
            sub.add_argument("--output", type=Path, required=True)
    commands.add_parser("report")
    commands.add_parser("journal")
    commands.add_parser("note").add_argument("model", choices=MODELS)
    try:
        run(parser.parse_args())
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
