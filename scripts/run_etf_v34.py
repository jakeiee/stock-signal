"""Maintain an isolated simulated ledger on the scheduled master workflow."""
import argparse
from datetime import date, datetime
import json
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from data_access import etf_ledger
from market_monitor.investment.etf_tracker import step, validate
from market_monitor.report.etf_digest import digest, send_digest
from market_monitor.report.etf_tracker import export
from scripts.track_etf_v33 import POLICY, observations

DEST = ROOT / "var/etf_v34_cloud"


def save(dest, state):
    tmp = dest / "state.tmp"
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(dest / "state.json")


def update(dest, today, levels, sources, *, restored, enabled):
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / "ledger.db"
    marker = dest / "state.json"
    if restored and not marker.is_file():
        raise ValueError("previous checkpoint missing")
    state = json.loads(marker.read_text()) if marker.exists() else {"last": None, "cursor": None}
    if path.exists() != (state["last"] is not None):
        raise ValueError("ledger and checkpoint disagree")
    policy = json.loads(POLICY.read_text())
    validate(policy)
    if path.exists():
        if etf_ledger.notes(path):
            raise ValueError("refusing a ledger containing personal notes")
        old, rows = etf_ledger.read(path)
        if old["mode"] != "forward" or next(iter(rows[-1].values()))["date"] != state["last"]:
            raise ValueError("unexpected ledger or checkpoint")
    last = max(levels)
    if path.exists() and last < date.fromisoformat(state["last"]):
        raise ValueError("source predates the current ledger")
    count = etf_ledger.append(path, policy, "forward", today, levels, sources, step)
    if path.exists():
        spec, rows = etf_ledger.read(path, with_prices=True)
        export(dest, spec, rows)
        state["last"] = last.isoformat()
        message = digest(policy, rows, state["cursor"])
        if not message or not enabled:
            state["cursor"] = state["last"]
        text = message or "没有新增月报或风险提醒。"
    else:
        text = "等待冻结日后的首个可用净值。"
    (dest / "preview.txt").write_text(text + "\n", encoding="utf-8")
    save(dest, state)
    print(f"共同净值日 {last}，新增 {count} 日。{text}")


def notify(dest, webhook):
    state = json.loads((dest / "state.json").read_text())
    if state["cursor"] == state["last"]:
        return
    path = dest / "ledger.db"
    spec, rows = etf_ledger.read(path)
    if spec["mode"] != "forward" or etf_ledger.notes(path):
        raise ValueError("only the isolated paper ledger can be used")
    message = digest(spec["policy"], rows, state["cursor"])
    if not send_digest(message, webhook):
        # Preserve the ledger and old cursor in the artifact even if delivery fails.
        print("::warning::飞书未确认送达。保留本次账本，下次启用推送时重试。")
        return
    state["cursor"] = state["last"]
    save(dest, state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["update", "notify"])
    args = parser.parse_args()
    enabled = os.getenv("ETF_V34_NOTIFY") == "true"
    if args.command == "notify":
        if not enabled:
            parser.error("推送未启用")
        notify(DEST, os.getenv("FEISHU_WEBHOOK"))
        return
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    levels, sources = observations(ROOT / "cache_data/v34", True, today, False)
    update(DEST, today, levels, sources, restored=bool(os.getenv("PREVIOUS_RUN")), enabled=enabled)


if __name__ == "__main__":
    main()
