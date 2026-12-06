import math
import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.valuation import (
    ValuationBacktestConfig,
    _percentiles,
    run_valuation_backtest,
)


class ValuationBacktestTest(unittest.TestCase):
    def test_rolling_percentile_does_not_change_when_future_is_appended(self):
        config = ValuationBacktestConfig(
            percentile_window_months=3,
            min_history_months=3,
            horizons_years=(1,),
        )
        original = pd.Series([1.0, 2.0, 3.0, 2.0, 1.0])
        extended = pd.concat([original, pd.Series([1000.0])], ignore_index=True)

        before = _percentiles(original, config)
        after = _percentiles(extended, config).iloc[: len(original)]

        pd.testing.assert_series_equal(before, after, check_names=False)
        self.assertTrue(math.isnan(before.iloc[1]))
        self.assertEqual(before.iloc[2], 1.0)
        self.assertAlmostEqual(before.iloc[4], 1 / 3)

    def test_forward_cagr_and_reported_roe_are_calculated(self):
        months = 96
        dates = pd.date_range("2015-01-31", periods=months, freq=pd.offsets.MonthEnd())
        frame = pd.DataFrame(
            {
                "date": dates,
                "close": 100 * np.power(2.0, np.arange(months) / 12.0),
                "pe": np.linspace(10, 30, months),
                "pb": np.linspace(1, 3, months),
                "reported_roe": np.linspace(0.10, 0.20, months),
            }
        )
        config = ValuationBacktestConfig(
            percentile_window_months=24,
            min_history_months=24,
            horizons_years=(1,),
        )

        result = run_valuation_backtest(frame, config, roe_column="reported_roe")

        self.assertEqual(result["method"]["roe_source"], "reported")
        self.assertGreater(result["forward"]["1"]["monthly_observations"], 0)
        high_pe = result["forward"]["1"]["pe"]["high"]
        self.assertAlmostEqual(high_pe["mean_cagr"], 1.0, places=10)

    def test_pb_over_pe_proxy_is_explicit(self):
        dates = pd.date_range("2018-01-31", periods=72, freq=pd.offsets.MonthEnd())
        frame = pd.DataFrame(
            {
                "date": dates,
                "close": np.linspace(100, 200, len(dates)),
                "pe": 20.0,
                "pb": 2.0,
            }
        )
        config = ValuationBacktestConfig(
            percentile_window_months=12,
            min_history_months=12,
            horizons_years=(1,),
        )

        result = run_valuation_backtest(frame, config)

        self.assertEqual(result["method"]["roe_source"], "pb_divided_by_pe_proxy")
        self.assertAlmostEqual(result["current"]["roe_signal"], 0.1)

    def test_latest_date_preserves_source_observation_date(self):
        dates = pd.date_range("2020-01-15", periods=72, freq=pd.offsets.MonthEnd())
        dates = dates[:-1].append(pd.DatetimeIndex([pd.Timestamp("2025-12-15")]))
        frame = pd.DataFrame(
            {
                "date": dates,
                "close": np.linspace(100, 200, len(dates)),
                "pe": np.linspace(10, 20, len(dates)),
                "pb": np.linspace(1, 2, len(dates)),
            }
        )
        config = ValuationBacktestConfig(
            percentile_window_months=12,
            min_history_months=12,
            horizons_years=(1,),
        )

        result = run_valuation_backtest(frame, config)

        self.assertEqual(result["current"]["date"], "2025-12-15")
        self.assertEqual(result["sample"]["end"], "2025-12-15")

    def test_missing_required_column_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "missing required columns"):
            run_valuation_backtest(
                pd.DataFrame({"date": ["2020-01-01"], "close": [1], "pe": [10]})
            )


if __name__ == "__main__":
    unittest.main()
