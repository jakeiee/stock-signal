import unittest

import numpy as np
import pandas as pd

from backtesting.portfolio.monthly_exposure import (
    MonthlyExposureConfig,
    matched_buy_and_hold,
    prepare_monthly_signals,
    run_monthly_exposure_backtest,
    target_volatility_exposure,
    valuation_exposure,
)


class MonthlyExposureBacktestTest(unittest.TestCase):
    def test_decision_is_applied_one_month_later(self):
        dates = pd.date_range("2020-01-31", periods=5, freq="ME")
        returns = pd.Series([0.0, 0.0, 1.0, 0.0, 0.0], index=dates)
        decision = pd.Series([1.0, 0.0, 1.0, 1.0, 1.0], index=dates)

        result = run_monthly_exposure_backtest(returns, decision, 0.0)

        applied = result["series"]["exposure"]
        self.assertEqual(0.0, applied.loc[dates[2]])
        self.assertEqual(1.0, result["ending_value"])

    def test_transaction_cost_reduces_ending_value(self):
        dates = pd.date_range("2020-01-31", periods=6, freq="ME")
        returns = pd.Series(0.01, index=dates)
        decision = pd.Series([1.0, 0.0, 1.0, 0.0, 1.0, 0.0], index=dates)

        free = run_monthly_exposure_backtest(returns, decision, 0.0)
        costly = run_monthly_exposure_backtest(returns, decision, 100.0)

        self.assertLess(costly["ending_value"], free["ending_value"])

    def test_matched_benchmark_uses_same_start_and_months(self):
        dates = pd.date_range("2010-01-31", periods=80, freq="ME")
        returns = pd.Series(0.01, index=dates)
        decision = pd.Series(np.nan, index=dates)
        decision.iloc[59:] = 0.5
        strategy = run_monthly_exposure_backtest(returns, decision, 0.0)

        benchmark = matched_buy_and_hold(returns, strategy)

        self.assertEqual(strategy["start"], benchmark["start"])
        self.assertEqual(strategy["months"], benchmark["months"])

    def test_prepare_signals_requires_full_percentile_history(self):
        dates = pd.date_range("2015-01-01", periods=72, freq="ME")
        frame = pd.DataFrame(
            {"date": dates, "close": np.arange(72) + 100.0, "pe": np.arange(72) + 10.0}
        )
        config = MonthlyExposureConfig(
            percentile_window_months=60,
            percentile_min_history_months=60,
            volatility_lookback_months=12,
        )

        monthly = prepare_monthly_signals(frame, config)

        self.assertTrue(monthly["pe_percentile"].iloc[:59].isna().all())
        self.assertAlmostEqual(1.0, monthly["pe_percentile"].iloc[59])

    def test_target_volatility_exposure_is_capped(self):
        realized = pd.Series([0.05, 0.20, np.nan])
        exposure = target_volatility_exposure(realized, 0.10)
        self.assertEqual(1.0, exposure.iloc[0])
        self.assertEqual(0.5, exposure.iloc[1])
        self.assertTrue(pd.isna(exposure.iloc[2]))

    def test_valuation_exposure_preserves_missing_history(self):
        percentile = pd.Series([np.nan, 0.2, 0.8])
        exposure = valuation_exposure(percentile, "low_only", 0.3)
        self.assertTrue(pd.isna(exposure.iloc[0]))
        self.assertEqual([1.0, 0.0], exposure.iloc[1:].tolist())


if __name__ == "__main__":
    unittest.main()
