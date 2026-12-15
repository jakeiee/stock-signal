from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from backtesting.portfolio.etf_resilience import allocations, exchange_weights
from data_access import etf_ledger
from data_access.market.etf_v3 import CASH
from market_monitor.investment.etf_tracker import ASSETS, MODELS, step, summarize, validate
from market_monitor.report.etf_tracker import export
from scripts.track_etf_v33 import POLICY


DAY = date(2026, 12, 16)
FLAT = dict.fromkeys(ASSETS, 1.)
M = next(iter(MODELS))


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.p = json.loads(POLICY.read_text())
        self.initial = step(self.p, M, DAY, FLAT, None)

    def test_frozen_weights_match_research(self):
        validate(self.p)
        prior = json.loads(POLICY.with_name("etf_v32.json").read_text())
        reference = exchange_weights(allocations(prior))
        for m, weights in self.p["models"].items():
            for c, w in weights.items():
                self.assertAlmostEqual(w, reference.loc[m, c])
        self.p["models"][M][CASH] = float("nan")
        with self.assertRaises(ValueError):
            validate(self.p)

    def test_external_flows_do_not_create_nav_losses(self):
        self.assertAlmostEqual(self.initial["fee"], 270)
        self.assertAlmostEqual(self.initial["cash_years"], 9973 / 3000)
        self.assertEqual(self.initial["next_review"], "2027-03")
        jan = step(self.p, M, date(2027, 1, 4), FLAT, self.initial)
        again = step(self.p, M, date(2027, 1, 5), FLAT, jan)
        self.assertEqual(jan["paid"], 250)
        self.assertEqual(again["paid"], 0)
        self.assertAlmostEqual(jan["nav"], self.initial["nav"])
        self.assertGreater(jan["balance_drawdown"], jan["drawdown"])
        self.assertAlmostEqual(again["balance"], 99480)

    def test_quarterly_only_and_cost_reconciles(self):
        prev = self.initial
        for i in (1, 2, 3, 4):
            state = step(self.p, M, date(2027, i, 5), FLAT, prev)
            self.assertEqual(i == 3, state["rebalance"])
            if i == 3:
                self.assertAlmostEqual(state["turnover"], 675)
                self.assertAlmostEqual(state["drift"], 0.)
                self.assertEqual(state["next_review"], "2027-06")
            self.assertAlmostEqual(prev["balance"] - 250 - state["fee"], state["balance"])
            prev = state

    def test_drawdown_drift_and_cash_reminders_do_not_trade(self):
        crash = {**FLAT, "513500": .01, CASH: .45}
        state = step(self.p, M, DAY + timedelta(days=1), crash, self.initial)
        self.assertEqual(len(state["alerts"]), 3)
        self.assertIn("20%", state["alerts"][0])
        self.assertFalse(state["rebalance"])
        self.assertEqual(state["turnover"], 0)
        self.assertEqual(state["paid"], 0)
        self.assertEqual(state["fee"], 0)

    def test_sell_to_cover_cash_and_reject_exhaustion(self):
        prev = deepcopy(self.initial)
        prev["values"]["511010"] += prev["values"][CASH]
        prev["values"][CASH] = 0.
        state = step(self.p, M, date(2027, 1, 1), FLAT, prev)
        self.assertAlmostEqual(state["fee"], 250 * .003 / .997)
        self.assertAlmostEqual(prev["balance"]-250-state["fee"], state["balance"])
        self.assertEqual(state["values"][CASH], 0.)
        with self.assertRaisesRegex(ValueError, "insufficient"):
            step(self.p, M, date(2027, 1, 1), dict.fromkeys(ASSETS, .0001), prev)

    def test_missing_month_not_silently_skipped(self):
        with self.assertRaisesRegex(ValueError, "skipped"):
            step(self.p, M, date(2027, 2, 1), FLAT, self.initial)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)
        self.db = self.dest / "ledger.db"
        self.p = json.loads(POLICY.read_text())

    def add(self, levels, mode="forward", as_of=None):
        return etf_ledger.append(self.db, self.p, mode, as_of or max(levels), levels, {}, step)

    def test_no_backfill_and_no_repeat_withdrawal(self):
        freeze = DAY - timedelta(days=1)
        self.assertEqual(self.add({freeze: FLAT}), 0)
        self.assertFalse(self.db.exists())
        levels = {freeze: FLAT, DAY: FLAT, date(2026, 12, 22): FLAT}
        self.assertEqual(self.add(levels), 1)
        levels.update({date(2026, 12, 30): FLAT, date(2027, 1, 4): FLAT})
        self.assertEqual(self.add(levels), 2)
        self.assertEqual(self.add(levels), 0)
        _, rows = etf_ledger.read(self.db)
        self.assertEqual(len(rows), 3)
        summary = summarize(rows)
        for m in MODELS:
            self.assertEqual(summary["2027-01"][m]["withdrawn"], 250)
            self.assertAlmostEqual(summary["2027-01"][m]["change"], 0)
            self.assertAlmostEqual(summary["2026-12"][m]["fee"], 270)

    def test_atomicity_of_both_accounts_and_all_dates(self):
        self.add({DAY: FLAT})
        with self.assertRaisesRegex(ValueError, "invalid"):
            self.add({DAY: FLAT, DAY+timedelta(days=1): FLAT,
                      DAY+timedelta(days=2): {**FLAT, CASH: 0.}})
        self.assertEqual(len(etf_ledger.read(self.db)[1]), 1)

    def test_policy_revision_and_old_quotes_rejected(self):
        self.add({DAY: FLAT})
        with self.assertRaisesRegex(ValueError, "revised"):
            self.add({DAY: {**FLAT, CASH: .98}})
        with self.assertRaisesRegex(ValueError, "missing"):
            self.add({DAY + timedelta(days=1): FLAT})
        self.p["cost_bps"] = 50
        with self.assertRaisesRegex(ValueError, "policy"):
            self.add({DAY: FLAT})

    def test_stale_future_and_gap_rejected(self):
        for offset in (-1, 8):
            with self.assertRaisesRegex(ValueError, "stale or future"):
                self.add({DAY: FLAT}, as_of=DAY+timedelta(days=offset))
        self.add({DAY: FLAT})
        with self.assertRaisesRegex(ValueError, "gap"):
            self.add({DAY: FLAT, DAY + timedelta(days=16): FLAT})

    def test_replay_cannot_mix_or_take_personal_notes(self):
        self.add({date(2026, 11, 12): FLAT}, "replay")
        with self.assertRaisesRegex(ValueError, "mode"):
            self.add({DAY: FLAT})
        with self.assertRaisesRegex(ValueError, "forward"):
            etf_ledger.record_note(self.db, M, "hold", "reason")
        with self.assertRaisesRegex(ValueError, "before"):
            self.add({DAY: FLAT}, "replay")

    def test_local_notes_preserved_but_not_exported(self):
        self.add({DAY: FLAT})
        secret = "PRIVATE_NOTE_123"
        etf_ledger.record_note(self.db, M, "hold", secret)
        self.assertEqual(etf_ledger.notes(self.db)[0]["reason"], secret)
        spec, rows = etf_ledger.read(self.db)
        export(self.dest, spec, rows)
        for name in ("daily.csv", "monthly.csv", "report.html", "report.md", "dashboard.html"):
            content = (self.dest / name).read_text()
            self.assertNotIn(secret, content)
            self.assertNotIn("__PAYLOAD__", content)
            self.assertIn(DAY.isoformat(), content)
