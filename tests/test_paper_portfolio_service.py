import tempfile
import unittest
from datetime import date
from pathlib import Path

from data_access.contracts import DataResult
from data_access.paper_ledger import PaperPortfolioLedger
from market_monitor.investment.paper_portfolio_service import update_paper_portfolios
from market_monitor.investment.paper_portfolios import load_paper_portfolio_config


QUOTES = {
    "china": 4.0,
    "us": 2.0,
    "bond_sse5": 130.0,
    "bond_active_5_10": 120.0,
}


def market(day, quotes=None, events=None):
    return DataResult.ok(
        {
            "quote_date": day,
            "quotes": quotes or QUOTES,
            "events": events or [],
            "input_manifest": {"quote_date": day},
            "input_hash": f"hash-{day}",
        },
        source="test",
        data_date=day,
    )


class PaperPortfolioServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = PaperPortfolioLedger(Path(self.tmp.name) / "paper.db")
        self.config = load_paper_portfolio_config()

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_post_freeze_quote_initializes_four_accounts_once(self):
        result = update_paper_portfolios(
            self.config, self.ledger, market("2026-12-15"), date(2026, 12, 15)
        )
        self.assertEqual(result["status"], "updated")
        self.assertEqual(set(result["portfolios"]), set(self.config.portfolios))
        for row in result["portfolios"].values():
            self.assertEqual(row["status"], "initialized")
            self.assertAlmostEqual(row["nav"], 0.997)
            self.assertAlmostEqual(row["fee"], 0.003)

        again = update_paper_portfolios(
            self.config, self.ledger, market("2026-12-15"), date(2026, 12, 15)
        )
        self.assertEqual(again["status"], "no_new_data")
        status = self.ledger.status()
        self.assertEqual(len(status["accounts"]), 4)
        self.assertEqual(len(status["latest_valuations"]), 4)
        for valuation in status["latest_valuations"]:
            self.assertAlmostEqual(valuation["reconciliation_error"], 0.0)
            self.assertAlmostEqual(valuation["max_weight_drift"], 0.0)
        for activity in status["activity"]:
            self.assertAlmostEqual(activity["attributed_cost"], 0.003)
            self.assertAlmostEqual(activity["net_contribution"], -0.003)

    def test_weight_drift_is_visible_without_midquarter_trade(self):
        update_paper_portfolios(
            self.config, self.ledger, market("2026-12-15"), date(2026, 12, 15)
        )
        changed = dict(QUOTES)
        changed["china"] = 8.0
        result = update_paper_portfolios(
            self.config,
            self.ledger,
            market("2026-12-16", quotes=changed),
            date(2026, 12, 16),
        )
        self.assertTrue(
            all("drift_alert" in row["status"] for row in result["portfolios"].values())
        )
        self.assertTrue(
            all(abs(row["reconciliation_error"]) < 1e-10 for row in result["portfolios"].values())
        )
        connection = self.ledger._connect()
        try:
            quarterly = connection.execute(
                "SELECT COUNT(*) FROM paper_trades WHERE reason = 'quarterly'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(quarterly, 0)

    def test_quote_on_frozen_date_is_rejected_without_accounts(self):
        result = update_paper_portfolios(
            self.config, self.ledger, market("2026-12-12"), date(2026, 12, 12)
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.ledger.status()["accounts"], [])

    def test_dividend_receivable_settles_only_on_payment_date(self):
        update_paper_portfolios(
            self.config, self.ledger, market("2026-12-15"), date(2026, 12, 15)
        )
        event = {
            "event_key": "510300:dividend:2026-12-16:2026-12-18",
            "asset": "china",
            "code": "510300",
            "kind": "dividend",
            "effective_date": "2026-12-16",
            "payment_date": "2026-12-18",
            "value": 0.1,
        }
        before_payment = update_paper_portfolios(
            self.config,
            self.ledger,
            market("2026-12-16", events=[event]),
            date(2026, 12, 16),
        )
        self.assertEqual(before_payment["status"], "updated")
        connection = self.ledger._connect()
        try:
            pending = connection.execute(
                "SELECT COUNT(*) FROM paper_receivables WHERE status = 'pending'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(pending, 4)

        after_payment = update_paper_portfolios(
            self.config,
            self.ledger,
            market("2026-12-18", events=[event]),
            date(2026, 12, 18),
        )
        self.assertEqual(after_payment["status"], "updated")
        connection = self.ledger._connect()
        try:
            paid = connection.execute(
                "SELECT COUNT(*) FROM paper_receivables WHERE status = 'paid'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(paid, 4)

    def test_first_quote_in_new_quarter_rebalances(self):
        update_paper_portfolios(
            self.config, self.ledger, market("2026-12-15"), date(2026, 12, 15)
        )
        changed = dict(QUOTES)
        changed["china"] = 5.0
        result = update_paper_portfolios(
            self.config,
            self.ledger,
            market("2027-01-04", quotes=changed),
            date(2027, 1, 4),
        )
        self.assertTrue(
            all(row["status"] == "rebalanced_with_gap" for row in result["portfolios"].values())
        )
        connection = self.ledger._connect()
        try:
            trades = connection.execute(
                "SELECT COUNT(*) FROM paper_trades WHERE reason = 'quarterly'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(trades, 15)


if __name__ == "__main__":
    unittest.main()
