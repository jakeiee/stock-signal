"""Local only. Read CNY market values, never send positions or place orders."""
import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from market_monitor.investment.etf_allocation import cents, compare, render, snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account", type=Path)
    parser.add_argument("--deposit", default="0")
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") == "true":
        parser.error("请在本地运行持仓分析")
    try:
        day, values = snapshot(args.account)
        deposit = cents(args.deposit)
        policy = json.loads((ROOT / "config/etf_v33.json").read_text(encoding="utf-8"))
        report = render(day, compare(policy, values, deposit), deposit)
        directory = ROOT / "var/etf_v34_private"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = directory / f"plan-{day}-{deposit}.md"
        target.write_text(report, encoding="utf-8")
        print(target)
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
