import unittest

import numpy as np
import pandas as pd

from market_monitor.backtest.conditional import (
    ConditionalAnalysisConfig,
    add_forward_outcomes,
    build_conditional_targets,
    build_csi300_factor_frame,
    csi300_target_weights,
    summarize_factor,
)


class ConditionalAnalysisTest(unittest.TestCase):
    def setUp(self):
        self.base = {
            "red_low_vol": 0.15,
            "csi300": 0.15,
            "sp500_cny": 0.30,
            "chinext": 0.05,
            "gold": 0.05,
            "government_bond": 0.125,
            "CASH": 0.175,
        }

    def test_csi300_target_weights_preserve_defense_and_total(self):
        target = csi300_target_weights(self.base, 0.18)

        self.assertAlmostEqual(sum(target.values()), 1.0)
        self.assertAlmostEqual(target["csi300"], 0.18)
        self.assertAlmostEqual(target["red_low_vol"], 0.14)
        self.assertAlmostEqual(target["sp500_cny"], 0.28)
        self.assertAlmostEqual(target["chinext"], 0.05)
        self.assertAlmostEqual(target["government_bond"] + target["CASH"], 0.30)

    def test_csi300_funding_modes_are_distinct_and_complete(self):
        modes = (
            "cash",
            "red_only",
            "sp500_only",
            "red_sp_equal",
            "red_sp_proportional",
            "all_other_equity_proportional",
        )
        targets = {
            mode: csi300_target_weights(self.base, 0.18, funding_mode=mode)
            for mode in modes
        }

        for mode, target in targets.items():
            self.assertAlmostEqual(sum(target.values()), 1.0, msg=mode)
            self.assertAlmostEqual(target["csi300"], 0.18, msg=mode)
        self.assertAlmostEqual(targets["cash"]["CASH"], 0.145)
        self.assertAlmostEqual(targets["red_only"]["red_low_vol"], 0.12)
        self.assertAlmostEqual(targets["sp500_only"]["sp500_cny"], 0.27)
        self.assertAlmostEqual(targets["all_other_equity_proportional"]["chinext"], 0.047)

    def test_factor_percentiles_require_full_history(self):
        dates = pd.date_range("2010-01-31", periods=72, freq="ME")
        valuation = pd.DataFrame(
            {
                "date": dates,
                "close": np.linspace(1000, 1600, len(dates)),
                "pe": np.linspace(10, 16, len(dates)),
                "pb": np.linspace(1, 2, len(dates)),
            }
        )
        total_return = pd.DataFrame(
            {"date": dates, "close": np.linspace(1000, 1750, len(dates))}
        )
        risk_premium = pd.DataFrame(
            {"date": dates, "risk_premium": np.linspace(0.04, 0.08, len(dates))}
        )

        factors = build_csi300_factor_frame(
            valuation,
            total_return,
            risk_premium,
            ConditionalAnalysisConfig(percentile_window_months=60),
        )

        self.assertTrue(factors["valuation_percentile"].iloc[:59].isna().all())
        self.assertAlmostEqual(factors["pe_percentile"].iloc[-1], 1.0)
        self.assertAlmostEqual(factors["risk_premium_percentile"].iloc[-1], 1.0)
        self.assertTrue((factors["dividend_contribution_12m"].dropna() > 0).all())

    def test_forward_outcomes_use_only_complete_horizons(self):
        dates = pd.date_range("2018-01-01", "2024-12-31", freq="B")
        daily = pd.DataFrame(
            {"date": dates, "close": 100 * (1.0002 ** np.arange(len(dates)))}
        )
        factors = pd.DataFrame(index=pd.date_range("2018-01-31", "2024-12-31", freq="ME"))

        result = add_forward_outcomes(
            factors,
            daily,
            ConditionalAnalysisConfig(horizon_months=36),
        )

        self.assertGreater(result.loc[pd.Timestamp("2018-01-31"), "forward_cagr"], 0)
        self.assertEqual(result.loc[pd.Timestamp("2018-01-31"), "forward_max_drawdown"], 0)
        self.assertTrue(pd.isna(result.loc[pd.Timestamp("2024-01-31"), "forward_cagr"]))

    def test_summarize_factor_accepts_same_factor_and_percentile_column(self):
        dates = pd.date_range("2010-01-31", periods=18, freq="YE")
        frame = pd.DataFrame(
            {
                "valuation_percentile": np.linspace(0.05, 0.95, len(dates)),
                "forward_cagr": np.linspace(0.15, -0.05, len(dates)),
                "forward_max_drawdown": np.linspace(-0.10, -0.30, len(dates)),
                "forward_volatility": np.linspace(0.12, 0.25, len(dates)),
            },
            index=dates,
        )

        result = summarize_factor(
            frame,
            "valuation_percentile",
            "valuation_percentile",
        )

        self.assertEqual(result["annual_observations"], 18)
        self.assertLess(result["annual_rank_correlation"]["forward_cagr"], 0)

    def test_conditional_target_uses_prior_signal(self):
        trading = pd.bdate_range("2020-01-01", "2020-07-10")
        factors = pd.DataFrame(
            {
                "valuation_percentile": [0.10, 0.95],
                "risk_premium_percentile": [0.90, 0.10],
                "earnings_growth_yoy": [0.05, -0.05],
            },
            index=[pd.Timestamp("2020-03-31"), pd.Timestamp("2020-06-30")],
        )

        targets = build_conditional_targets(
            trading,
            factors,
            self.base,
            "valuation_erp",
        )

        april = targets.loc[targets.index.to_period("Q") == pd.Period("2020Q2")].iloc[0]
        july = targets.loc[targets.index.to_period("Q") == pd.Period("2020Q3")].iloc[0]
        self.assertAlmostEqual(april["csi300"], 0.18)
        self.assertAlmostEqual(july["csi300"], 0.12)


if __name__ == "__main__":
    unittest.main()
