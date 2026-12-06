import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.accumulation import run_weekly_accumulation_backtest


class WeeklyAccumulationBacktestTest(unittest.TestCase):
    def setUp(self):
        self.index = pd.date_range("2010-01-08", periods=312, freq="W-FRI")
        self.prices = pd.Series(np.linspace(100.0, 220.0, len(self.index)), index=self.index)

    def test_strategies_receive_equal_external_contributions(self):
        j_values = pd.Series(20.0, index=self.index)
        j_values.iloc[::20] = -5.0

        result = run_weekly_accumulation_backtest(self.prices, j_values)

        totals = {
            metrics["total_contributed"]
            for metrics in result["strategies"].values()
        }
        self.assertEqual(totals, {312.0})
        self.assertEqual(result["signal"]["weeks"], 16)
        self.assertEqual(result["rolling_5y"]["weekly_dca"]["windows"], 5)

    def test_signal_only_retains_cash_without_signal(self):
        j_values = pd.Series(20.0, index=self.index)
        j_values.iloc[0] = -5.0

        result = run_weekly_accumulation_backtest(self.prices, j_values)
        signal_only = result["strategies"]["j_below_zero_only"]
        dca = result["strategies"]["weekly_dca"]

        self.assertGreater(signal_only["ending_cash_weight"], 0.90)
        self.assertEqual(dca["ending_cash_weight"], 0.0)
        self.assertGreater(dca["final_value"], signal_only["final_value"])

    def test_invalid_core_fraction_is_rejected(self):
        j_values = pd.Series(-5.0, index=self.index)

        with self.assertRaisesRegex(ValueError, "core_fraction"):
            run_weekly_accumulation_backtest(
                self.prices,
                j_values,
                core_fraction=1.2,
            )


if __name__ == "__main__":
    unittest.main()
