import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.portfolio import CASH, PortfolioBacktestConfig
from market_monitor.backtest.withdrawal import simulate_one_time_withdrawal


class WithdrawalBacktestTest(unittest.TestCase):
    def setUp(self):
        dates = pd.bdate_range("2015-01-01", "2025-12-31")
        self.prices = pd.DataFrame(
            {
                "RISK": 100 * np.power(1.06, np.arange(len(dates)) / 252),
                "government_bond": 100 * np.power(1.025, np.arange(len(dates)) / 252),
            },
            index=dates,
        )
        self.config = PortfolioBacktestConfig(transaction_cost_bps=0)

    def test_withdrawal_uses_cash_and_bond_before_risk_assets(self):
        result = simulate_one_time_withdrawal(
            self.prices,
            {"RISK": 0.60, "government_bond": 0.20, CASH: 0.20},
            self.config,
            start_date=pd.Timestamp("2015-01-01"),
            horizon_years=5,
            withdrawal_year=3,
            withdrawal_fraction_of_initial=0.30,
        )

        self.assertTrue(result["fully_funded"])
        self.assertEqual(result["risk_assets_paid"], 0)
        self.assertGreater(result["safe_funding_share"], 0.99)

    def test_large_withdrawal_can_force_risk_asset_sale(self):
        result = simulate_one_time_withdrawal(
            self.prices,
            {"RISK": 0.80, "government_bond": 0.10, CASH: 0.10},
            self.config,
            start_date=pd.Timestamp("2015-01-01"),
            horizon_years=5,
            withdrawal_year=3,
            withdrawal_fraction_of_initial=0.40,
        )

        self.assertTrue(result["fully_funded"])
        self.assertGreater(result["risk_assets_paid"], 0)


if __name__ == "__main__":
    unittest.main()
