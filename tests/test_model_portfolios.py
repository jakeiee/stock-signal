import unittest

import pandas as pd

from scripts.analyze_us_core_mix import build_synthetic_cny_us_prices
from market_monitor.investment.model_portfolios import (
    PORTFOLIOS,
    RECOMMENDED_CANDIDATE,
    build_defense_theme_grid,
    build_red_low_vol_sensitivity,
    build_us_core_index_grid,
    build_us_core_mix,
)


class ModelPortfoliosTest(unittest.TestCase):
    def test_all_portfolios_sum_to_one(self):
        for name, weights in PORTFOLIOS.items():
            self.assertAlmostEqual(sum(weights.values()), 1.0, msg=name)

    def test_each_core_style_has_three_theme_scenarios(self):
        self.assertEqual(len(PORTFOLIOS), 9)
        scenarios = sorted({weights["theme_proxy"] for weights in PORTFOLIOS.values()})
        self.assertEqual(scenarios, [0.10, 0.20, 0.30])

    def test_defense_theme_grid_has_27_valid_portfolios(self):
        grid = build_defense_theme_grid()

        self.assertEqual(len(grid), 27)
        for name, weights in grid.items():
            self.assertAlmostEqual(sum(weights.values()), 1.0, msg=name)
            defense = weights["gold"] + weights["government_bond"] + weights["CASH"]
            self.assertIn(round(defense, 2), [0.30, 0.35, 0.40])
            self.assertIn(weights["theme_proxy"], [0.05, 0.10, 0.15])

    def test_recommended_candidate_is_complete_and_has_chinext_satellite(self):
        self.assertAlmostEqual(sum(RECOMMENDED_CANDIDATE.values()), 1.0)
        self.assertNotIn("theme_proxy", RECOMMENDED_CANDIDATE)
        self.assertNotIn("hang_seng", RECOMMENDED_CANDIDATE)
        self.assertAlmostEqual(RECOMMENDED_CANDIDATE["chinext"], 0.05)
        self.assertAlmostEqual(RECOMMENDED_CANDIDATE["sp500_cny"], 0.25)
        self.assertAlmostEqual(RECOMMENDED_CANDIDATE["nasdaq100"], 0.05)
        self.assertNotIn("dow_jones", RECOMMENDED_CANDIDATE)
        self.assertAlmostEqual(
            RECOMMENDED_CANDIDATE["CASH"]
            + RECOMMENDED_CANDIDATE["government_bond"],
            0.30,
        )

    def test_us_core_mix_preserves_total_us_and_portfolio_weight(self):
        portfolios = build_us_core_mix()

        self.assertEqual(len(portfolios), 7)
        for name, weights in portfolios.items():
            self.assertAlmostEqual(sum(weights.values()), 1.0, msg=name)
            self.assertAlmostEqual(
                weights.get("sp500_cny", 0.0) + weights.get("nasdaq100", 0.0),
                0.30,
                msg=name,
            )
            self.assertAlmostEqual(
                weights["CASH"] + weights["government_bond"],
                0.30,
                msg=name,
            )

    def test_us_core_index_grid_covers_all_three_index_combinations(self):
        portfolios = build_us_core_index_grid()

        self.assertEqual(len(portfolios), 28)
        self.assertIn("sp500_25_nasdaq_05_dow_00", portfolios)
        self.assertIn("sp500_20_nasdaq_05_dow_05", portfolios)
        self.assertIn("sp500_00_nasdaq_00_dow_30", portfolios)
        for name, weights in portfolios.items():
            self.assertAlmostEqual(sum(weights.values()), 1.0, msg=name)
            self.assertAlmostEqual(
                sum(
                    weights.get(asset, 0.0)
                    for asset in ("sp500_cny", "nasdaq100", "dow_jones")
                ),
                0.30,
                msg=name,
            )
            self.assertAlmostEqual(
                weights["CASH"] + weights["government_bond"],
                0.30,
                msg=name,
            )

    def test_synthetic_cny_us_prices_use_same_fx_conversion(self):
        frame = pd.DataFrame(
            {
                "sp500": [100.0, 110.0],
                "nasdaq100": [200.0, 220.0],
                "dow_jones": [300.0, 315.0],
                "usdcny": [7.0, 7.2],
            },
            index=pd.to_datetime(["2025-01-02", "2025-01-03"]),
        )

        result = build_synthetic_cny_us_prices(frame)

        self.assertEqual(result.loc[pd.Timestamp("2025-01-02"), "sp500_cny"], 700.0)
        self.assertEqual(result.loc[pd.Timestamp("2025-01-03"), "nasdaq100"], 1584.0)
        self.assertEqual(result.loc[pd.Timestamp("2025-01-03"), "dow_jones"], 2268.0)

    def test_red_low_vol_sensitivity_preserves_buckets(self):
        portfolios = build_red_low_vol_sensitivity()

        self.assertEqual(len(portfolios), 6)
        for name, weights in portfolios.items():
            self.assertAlmostEqual(sum(weights.values()), 1.0, msg=name)
            self.assertAlmostEqual(weights["theme_proxy"], 0.05)
            self.assertAlmostEqual(
                weights["gold"] + weights["government_bond"] + weights["CASH"],
                0.35,
            )


if __name__ == "__main__":
    unittest.main()
