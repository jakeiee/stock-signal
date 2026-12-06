import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.splice import splice_total_return_history


class SpliceTotalReturnHistoryTest(unittest.TestCase):
    def test_splice_is_continuous_and_estimates_tracking_difference(self):
        dates = pd.bdate_range("2015-01-01", "2024-12-31")
        daily_pattern = 0.00035 + 0.0015 * np.sin(np.arange(len(dates)) / 17.0)
        index = pd.Series(100 * np.cumprod(1 + daily_pattern), index=dates)
        etf_dates = dates[dates >= pd.Timestamp("2019-01-01")]
        etf_pattern = daily_pattern[-len(etf_dates):] - 0.00004
        etf = pd.Series(np.cumprod(1 + etf_pattern), index=etf_dates)

        combined, diagnostics = splice_total_return_history(index, etf)

        self.assertEqual(combined.index[0], dates[0])
        self.assertAlmostEqual(combined.loc[etf_dates[0]], etf.iloc[0])
        self.assertLess(diagnostics["observed_annual_tracking_difference"], 0)
        self.assertGreater(diagnostics["daily_return_correlation"], 0.99)

    def test_zero_drag_sensitivity_is_supported(self):
        dates = pd.bdate_range("2015-01-01", "2024-12-31")
        index = pd.Series(np.linspace(100, 200, len(dates)), index=dates)
        etf_dates = dates[dates >= pd.Timestamp("2019-01-01")]
        etf = pd.Series(np.linspace(1, 1.5, len(etf_dates)), index=etf_dates)

        _, diagnostics = splice_total_return_history(index, etf, annual_tracking_difference=0.0)

        self.assertEqual(diagnostics["applied_annual_tracking_difference"], 0.0)


if __name__ == "__main__":
    unittest.main()
