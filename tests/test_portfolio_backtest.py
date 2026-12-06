import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.portfolio import (
    CASH,
    PortfolioBacktestConfig,
    run_portfolio_backtest,
)


class PortfolioBacktestTest(unittest.TestCase):
    def setUp(self):
        dates = pd.bdate_range("2020-01-02", "2024-12-31")
        self.prices = pd.DataFrame(
            {
                "GROWTH": 100 * np.power(1.10, np.arange(len(dates)) / 252.0),
                "FLAT": 100.0,
            },
            index=dates,
        )

    def test_quarterly_rebalanced_portfolio_runs(self):
        result = run_portfolio_backtest(
            self.prices,
            {"GROWTH": 0.5, "FLAT": 0.3, CASH: 0.2},
            PortfolioBacktestConfig(transaction_cost_bps=0),
        )

        self.assertGreater(result["cagr"], 0.04)
        self.assertLess(result["cagr"], 0.07)
        self.assertGreater(result["total_turnover"], 0)
        self.assertEqual(result["rebalance_frequency"], "quarterly")
        self.assertIn("worst_rolling_3y_cagr", result)
        self.assertIn("max_drawdown_recovery", result)

    def test_transaction_cost_reduces_ending_value(self):
        weights = {"GROWTH": 0.5, "FLAT": 0.5}
        free = run_portfolio_backtest(
            self.prices,
            weights,
            PortfolioBacktestConfig(transaction_cost_bps=0),
        )
        costly = run_portfolio_backtest(
            self.prices,
            weights,
            PortfolioBacktestConfig(transaction_cost_bps=100),
        )

        self.assertLess(costly["total_return"], free["total_return"])
        self.assertGreater(costly["total_cost_fraction_of_initial"], 0)

    def test_missing_pre_inception_values_use_common_sample(self):
        prices = self.prices.copy()
        prices.loc[prices.index[:100], "FLAT"] = np.nan

        result = run_portfolio_backtest(
            prices,
            {"GROWTH": 0.5, "FLAT": 0.5},
        )

        self.assertEqual(result["start"], str(prices.index[100].date()))

    def test_invalid_weights_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "sum to 1.0"):
            run_portfolio_backtest(self.prices, {"GROWTH": 0.8})


if __name__ == "__main__":
    unittest.main()
