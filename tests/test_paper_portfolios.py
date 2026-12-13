import json
import tempfile
import unittest
from pathlib import Path

from market_monitor.investment.paper_portfolios import (
    DEFAULT_CONFIG_PATH,
    load_paper_portfolio_config,
)


class PaperPortfolioConfigTests(unittest.TestCase):
    def test_frozen_v2_defines_exactly_four_research_accounts(self):
        config = load_paper_portfolio_config()
        self.assertEqual(config.schema_version, 2)
        self.assertEqual(config.status, "research_only_no_orders")
        self.assertEqual(
            set(config.portfolios),
            {"research_15", "research_20", "research_25", "mechanical_50_50"},
        )
        for portfolio in config.portfolios.values():
            self.assertAlmostEqual(sum(portfolio.weights.values()), 1.0)
        self.assertEqual(config.portfolios["mechanical_50_50"].purpose, "benchmark_only")
        self.assertEqual(config.transaction_cost_bps, 30)

    def test_invalid_or_backfillable_config_is_rejected(self):
        raw = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        raw["execution"]["historical_backfill_allowed"] = True
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "paper.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "backfill"):
                load_paper_portfolio_config(path)

    def test_unknown_asset_is_rejected(self):
        raw = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        raw["portfolios"]["research_15"]["weights"] = {"unknown": 1.0}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "paper.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unknown assets"):
                load_paper_portfolio_config(path)


if __name__ == "__main__":
    unittest.main()
