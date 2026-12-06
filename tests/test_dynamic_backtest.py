import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.dynamic import run_target_weight_backtest
from market_monitor.backtest.portfolio import CASH, PortfolioBacktestConfig


class DynamicBacktestTest(unittest.TestCase):
    def test_target_weights_are_applied_without_lookahead(self):
        dates = pd.bdate_range("2020-01-01", "2022-12-31")
        prices = pd.DataFrame(
            {"RISK": 100 * np.power(1.10, np.arange(len(dates)) / 252)},
            index=dates,
        )
        rebalance_date = dates[252]
        targets = pd.DataFrame(
            [{"RISK": 0.5, CASH: 0.5}],
            index=[rebalance_date],
        )

        result = run_target_weight_backtest(
            prices,
            {"RISK": 1.0, CASH: 0.0},
            targets,
            PortfolioBacktestConfig(transaction_cost_bps=0),
        )

        self.assertEqual(result["rebalance_count"], 1)
        self.assertAlmostEqual(result["average_target_weights"]["RISK"], 0.5)
        self.assertGreater(result["cagr"], 0.05)
        self.assertLess(result["cagr"], 0.10)

    def test_invalid_target_sum_is_rejected(self):
        dates = pd.bdate_range("2020-01-01", "2021-12-31")
        prices = pd.DataFrame({"RISK": 100.0}, index=dates)
        targets = pd.DataFrame([{"RISK": 0.5, CASH: 0.4}], index=[dates[100]])

        with self.assertRaisesRegex(ValueError, "sum to 1.0"):
            run_target_weight_backtest(
                prices,
                {"RISK": 0.5, CASH: 0.5},
                targets,
            )


if __name__ == "__main__":
    unittest.main()
