from datetime import date, timedelta
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import requests

from data_access import etf_ledger
from market_monitor.investment.etf_allocation import cents, compare, snapshot, render
from market_monitor.investment.etf_tracker import ASSETS, CASH, MODELS, step
from market_monitor.report.etf_digest import digest, send_digest
from market_monitor.report.portfolio_publish import PortfolioPublishMixin
from scripts.run_etf_v34 import POLICY, notify, update

POL = json.loads(POLICY.read_text())
DAY = date(2026, 12, 28)
FLAT = dict.fromkeys(ASSETS, 1.)
ROOT = POLICY.parents[1]


class AllocationTest(unittest.TestCase):
    def test_example_both_models_and_no_sales(self):
        day, values = snapshot(ROOT / "docs/examples/etf_v34.csv")
        self.assertEqual(values[CASH], 700000)
        plans = compare(POL, values, 1000000)
        self.assertEqual(set(plans), set(MODELS))
        for plan in plans.values():
            self.assertEqual(next(r["add"] for r in plan if r["code"] == CASH), 400000)
            self.assertEqual(sum(r["add"] for r in plan), 1000000)
            self.assertTrue(all(r["add"] >= 0 for r in plan))
        self.assertIn("3,843.75", render(day, plans, 1000000))

    def test_exact_cent_conservation_and_unknown_assets(self):
        rng = random.Random(34)
        for i in range(100):
            actual = {k: rng.randrange(1000000) for k in [*ASSETS, "999999"]}
            deposit = i if i < 5 else rng.randrange(10**7)
            for rows in compare(POL, actual, deposit).values():
                self.assertEqual(sum(r["target"] for r in rows), sum(actual.values()) + deposit)
                self.assertEqual(sum(r["change"] for r in rows), deposit)
                self.assertEqual(sum(r["remaining"] for r in rows), 0)
                for r in rows:
                    self.assertTrue(0 <= r["add"] <= max(r["change"], 0))
                    self.assertEqual(r["current"]+r["change"], r["target"])
                self.assertEqual(rows[-1]["code"], "999999")
                self.assertEqual(rows[-1]["target"], 0)

    def test_zero_opening_and_cash_priority(self):
        rows = next(iter(compare(POL, {CASH: 0}, 12345).values()))
        self.assertEqual(sum(r["add"] for r in rows), 12345)
        rows = next(iter(compare(POL, {"510300": 5000}, 1).values()))
        self.assertEqual(rows[-1]["add"], 1)
        with self.assertRaises(ValueError):
            compare(POL, {CASH: 0}, 0)

    def test_invalid_snapshots(self):
        for amount in ("NaN", "Inf", "-1", "0.001"):
            with self.assertRaises(ValueError):
                cents(amount)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.csv"
            for data in ("2026-11-10,CASH,1\n2026-11-10,CASH,1", "2026-11-10,510300,1",
                         "2026-11-10,510300,1\n2026-11-11,CASH,1", "2026-11-10,CASH,-1"):
                path.write_text("date,code,value\n" + data)
                with self.assertRaises(ValueError):
                    snapshot(path)

    def test_v3_snapshot_compatibility(self):
        day, values = snapshot(ROOT / "docs/examples/etf_account.csv")
        self.assertEqual(day, date(2025, 12, 31))
        self.assertEqual(values[CASH], 3688500)


class NotificationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)
        self.levels = {DAY: FLAT}

    def apply(self, restored=True, enabled=True):
        update(self.dest, max(self.levels), self.levels, {}, restored=restored, enabled=enabled)
        return (self.dest / "preview.txt").read_text()

    def test_month_changes_once_and_delivery_can_retry(self):
        self.apply(False)
        self.levels[date(2027, 1, 4)] = FLAT
        self.assertIn("2026-12 月报", self.apply())
        with patch("scripts.run_etf_v34.send_digest", side_effect=[False, True]) as post:
            notify(self.dest, "test")
            self.assertIn("2026-12 月报", self.apply())
            notify(self.dest, "test")
            notify(self.dest, "test")
            self.assertEqual(post.call_count, 2)
        self.assertNotIn("2026-12 月报", self.apply())
        rows = etf_ledger.read(self.dest / "ledger.db")[1]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1][next(iter(MODELS))]["paid"], 250)

    def test_disabled_does_not_replay_old_notifications(self):
        self.apply(False, False)
        self.levels[date(2027, 1, 4)] = FLAT
        self.assertIn("月报", self.apply(enabled=False))
        self.assertNotIn("2026-12", self.apply())
        with patch("scripts.run_etf_v34.send_digest") as post:
            notify(self.dest, "test")
            post.assert_not_called()

    def test_drawdown_increase_not_downgrade_or_repeat(self):
        rows = []
        for i, dd in enumerate([0, .1, .11, .16, .11, .07, .1]):
            row = {m: step(POL, m, DAY + timedelta(days=i), FLAT, None) for m in MODELS}
            for s in row.values():
                s["drawdown"] = dd
            rows.append(row)
        msg = digest(POL, rows, None)
        self.assertEqual(msg.count("达到 10%"), 4)
        self.assertEqual(msg.count("达到 15%"), 2)
        self.assertNotIn("2026-12-30 30% 权益", msg)
        self.assertNotIn("【风险复核】2027-01-01", msg)
        self.assertEqual(digest(POL, rows, "2027-01-03"), "")

    def test_cash_and_drift_crossings(self):
        rows = [{m: step(POL, m, DAY + timedelta(days=i), FLAT, None) for m in MODELS}
                for i in range(3)]
        for row in rows[1:]:
            for s in row.values():
                s.update(cash_years=1.9, drift=.05)
        msg = digest(POL, rows, None)
        self.assertEqual(msg.count("现金覆盖"), 2)
        self.assertEqual(msg.count("单项偏离"), 2)

    def test_waiting_then_missing_checkpoint_or_database(self):
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.apply()
        freeze = date.fromisoformat(POL["frozen_at"])
        update(self.dest, freeze, {freeze: FLAT}, {}, restored=False, enabled=True)
        self.assertFalse((self.dest / "ledger.db").exists())
        self.apply()
        (self.dest / "ledger.db").rename(self.dest / "archived.db")
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.apply()

    def test_notes_block_cloud_export(self):
        self.apply(False)
        etf_ledger.record_note(self.dest / "ledger.db", next(iter(MODELS)), "hold", "private")
        with self.assertRaisesRegex(ValueError, "personal"):
            self.apply()

    @patch("requests.post")
    def test_webhook_http_and_business_status(self, post):
        self.assertFalse(send_digest("preview", ""))
        post.assert_not_called()
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"code": 0}
        self.assertTrue(send_digest("preview", "https://example.invalid"))
        post.return_value.json.return_value = {"code": 5}
        self.assertFalse(send_digest("preview", "https://example.invalid"))
        post.return_value.status_code = 403
        self.assertFalse(send_digest("preview", "https://example.invalid"))
        post.side_effect = requests.Timeout("sensitive")
        self.assertFalse(send_digest("preview", "https://example.invalid"))


class DisplayTest(unittest.TestCase):
    def test_card_prioritizes_weights(self):
        report = PortfolioPublishMixin()
        report.report_date = "2026-12-15"
        report.results = [dict(etf_name="A", market_value=90, signal="SELL", cost_value=95),
                          dict(etf_name="B", market_value=10, signal="BUY", cost_value=5)]
        card = json.dumps(report.build_feishu_card("https://example.invalid"), ensure_ascii=False)
        self.assertIn("90.0%", card)
        self.assertIn("查看完整报告", card)
        self.assertNotIn("🛑", card)

    def test_workflow_does_not_upload_private_files(self):
        text = (ROOT / ".github/workflows/etf-v34.yml").read_text()
        self.assertIn("actions: read", text)
        self.assertIn("refs/heads/master", text)
        self.assertIn("steps.prior.outputs.id", text)
        self.assertIn("vars.ETF_V34_NOTIFY == 'true'", text)
        self.assertNotIn("plan_etf_v34", text)
        self.assertNotIn("etf_v34_private", text)
        self.assertNotIn("contents: write", text)
