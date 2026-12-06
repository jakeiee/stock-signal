import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.etf_share_events import run_etf_share_event_study
from market_monitor.data_sources.etf_shares import PublicEtfShareHistory


class EtfShareEventStudyTest(unittest.TestCase):
    def test_normalize_share_history(self):
        frame = pd.DataFrame(
            {
                "date": ["2024-01-31", "2024-01-31", "2024-02-29"],
                "code": ["510300", "510300", "510300"],
                "shares": [100, 110, 120],
            }
        )

        result = PublicEtfShareHistory._normalize(frame)

        self.assertEqual(len(result), 2)
        self.assertEqual(result.iloc[0]["shares"], 110)

    def test_event_study_uses_prior_history_for_threshold(self):
        dates = pd.date_range("2015-01-31", periods=72, freq="ME")
        growth = np.full(72, 0.01)
        growth[40] = 0.02
        growth[41] = 0.30
        shares = 100 * np.cumprod(1 + growth)
        prices = pd.Series(np.linspace(100, 150, 72), index=dates)
        prices.iloc[38:42] = [100, 94, 88, 86]
        history = pd.DataFrame(
            {"date": dates, "code": "510300", "shares": shares}
        )

        result = run_etf_share_event_study(
            history,
            {"510300": prices},
            history_months=24,
        )

        self.assertGreaterEqual(result["etfs"]["510300"]["share_surge_events"], 1)
        self.assertGreaterEqual(
            result["etfs"]["510300"]["share_surge_at_bottom_events"], 1
        )
        self.assertEqual(result["method"]["execution"], "Forward return starts after the event month; no future data defines the signal")


if __name__ == "__main__":
    unittest.main()
