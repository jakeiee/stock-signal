import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.portfolio import CASH, PortfolioBacktestConfig, run_portfolio_backtest
from market_monitor.backtest.risk_parity import (
    build_rolling_risk_parity_targets,
    equal_risk_contribution_weights,
    run_portfolio_weight_grid,
)


class RiskParityTest(unittest.TestCase):
    def test_uncorrelated_assets_use_inverse_volatility_weights(self):
        covariance = pd.DataFrame(
            np.diag([0.01, 0.04, 0.16]),
            index=["A", "B", "C"],
            columns=["A", "B", "C"],
        )

        result = equal_risk_contribution_weights(
            covariance,
            min_weight=0.0,
            max_weight=1.0,
        )

        expected = np.array([10.0, 5.0, 2.5])
        expected /= expected.sum()
        np.testing.assert_allclose(list(result.values()), expected, atol=1e-5)

    def test_vectorized_grid_matches_single_backtest(self):
        dates = pd.bdate_range("2018-01-01", "2024-12-31")
        prices = pd.DataFrame(
            {
                "A": 100 * np.power(1.08, np.arange(len(dates)) / 252),
                "B": 100 * np.power(1.03, np.arange(len(dates)) / 252),
            },
            index=dates,
        )
        weights = {"A": 0.45, "B": 0.35, CASH: 0.20}
        config = PortfolioBacktestConfig(transaction_cost_bps=10.0)

        grid, _ = run_portfolio_weight_grid(prices, {"candidate": weights}, config)
        single = run_portfolio_backtest(prices, weights, config)

        for metric in (
            "cagr",
            "annualized_volatility",
            "max_drawdown",
            "worst_rolling_3y_cagr",
            "total_turnover",
        ):
            self.assertAlmostEqual(grid.at["candidate", metric], single[metric], places=10)

    def test_rolling_targets_use_only_prior_months(self):
        dates = pd.bdate_range("2015-01-01", "2021-12-31")
        rng = np.random.default_rng(7)
        returns = rng.normal([0.0002, 0.0002], [0.005, 0.015], (len(dates), 2))
        prices = pd.DataFrame(
            100 * np.cumprod(1 + returns, axis=0),
            index=dates,
            columns=["LOW", "HIGH"],
        )

        targets = build_rolling_risk_parity_targets(
            prices,
            ["LOW", "HIGH"],
            {CASH: 0.30},
            core_weight=0.70,
            lookback_months=36,
            min_history_months=24,
            min_core_share=0.0,
            max_core_share=1.0,
        )

        self.assertTrue((targets.index.day <= 7).all())
        np.testing.assert_allclose(targets.sum(axis=1), 1.0)
        self.assertGreater(targets["LOW"].mean(), targets["HIGH"].mean())


if __name__ == "__main__":
    unittest.main()
