import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.portfolio import CASH
from market_monitor.backtest.signals import (
    build_timing_targets,
    rolling_percentile,
    trend_state,
)


class TimingSignalsTest(unittest.TestCase):
    def test_rolling_percentile_does_not_use_future_values(self):
        original = pd.Series([1.0, 2.0, 3.0, 2.0, 1.0])
        extended = pd.concat([original, pd.Series([1000.0])], ignore_index=True)

        before = rolling_percentile(original, window=3)
        after = rolling_percentile(extended, window=3).iloc[: len(original)]

        pd.testing.assert_series_equal(before, after, check_names=False)

    def test_trend_state_uses_month_end_prices(self):
        dates = pd.date_range("2020-01-31", periods=12, freq=pd.offsets.MonthEnd())
        prices = pd.Series(np.arange(1, 13), index=dates)

        state = trend_state(prices, months=10)

        self.assertTrue(bool(state.iloc[-1]))
        self.assertEqual(len(state), 3)

    def test_timing_target_moves_reduced_weight_to_cash(self):
        dates = pd.bdate_range("2018-01-01", "2021-12-31")
        decline = pd.Series(np.linspace(100, 50, len(dates)), index=dates)
        prices = pd.DataFrame({"RISK": decline})
        targets = build_timing_targets(
            prices,
            {"RISK": 0.6, CASH: 0.4},
            strategy="trend",
            risky_assets=["RISK"],
            trend_months=10,
            trend_risk_off_multiplier=0.5,
        )

        self.assertAlmostEqual(targets.iloc[-1]["RISK"], 0.3)
        self.assertAlmostEqual(targets.iloc[-1][CASH], 0.7)
        self.assertTrue(((targets.sum(axis=1) - 1).abs() < 1e-9).all())


if __name__ == "__main__":
    unittest.main()
