import unittest
from datetime import date
from unittest.mock import patch

import pandas as pd

from data_access.contracts import DataResult
from data_access.market.paper_portfolio import fetch_paper_portfolio_market


ASSETS = {
    "china": "510300",
    "us": "513500",
    "bond_sse5": "511010",
    "bond_active_5_10": "511020",
}


def quote_result(code, **_kwargs):
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-12-15"]),
            "close": [float(code[-2:]) + 1.0],
        }
    )
    return DataResult.ok({"df": frame}, source="test", data_date="2026-12-15")


def event_result(code):
    return DataResult.ok(
        {"distributions": pd.DataFrame(), "splits": pd.DataFrame()},
        source="test events",
    )


class PaperPortfolioMarketTests(unittest.TestCase):
    @patch("data_access.market.paper_portfolio.fetch_etf_events", side_effect=event_result)
    @patch("data_access.market.paper_portfolio.fetch_etf_ohlcv", side_effect=quote_result)
    def test_builds_complete_post_freeze_bundle(self, _quotes, _events):
        result = fetch_paper_portfolio_market(
            ASSETS, date(2026, 12, 12), date(2026, 12, 15)
        )
        self.assertTrue(result.available)
        self.assertEqual(result.data_date, "2026-12-15")
        self.assertEqual(set(result["quotes"]), set(ASSETS))
        self.assertEqual(len(result["input_hash"]), 64)

    @patch("data_access.market.paper_portfolio.fetch_etf_events", side_effect=event_result)
    @patch("data_access.market.paper_portfolio.fetch_etf_ohlcv", side_effect=quote_result)
    def test_refuses_data_without_post_freeze_quote(self, _quotes, _events):
        result = fetch_paper_portfolio_market(
            ASSETS, date(2026, 12, 15), date(2026, 12, 15)
        )
        self.assertFalse(result.available)
        self.assertIn("strictly after", result.error)


if __name__ == "__main__":
    unittest.main()
