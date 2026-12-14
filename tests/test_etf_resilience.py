import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import pandas as pd

from data_access.market.dividend_total_return import _parse, fetch_dividend_total_return
from backtesting.portfolio.etf_resilience import (
    allocations, exchange_weights, five_year_pairs, paired_spending, risk_budget, spending_summary,
)
from scripts.research_etf_resilience import five_year_counts, paired_allocations

ROOT = Path(__file__).resolve().parents[1]


class DividendTests(unittest.TestCase):
    def setUp(self):
        self.frame = pd.DataFrame(dict(
            tradeDate=pd.date_range("2005-12-30", "2026-11-30").strftime("%Y%m%d"),
            indexCode="H20269", indexNameCnAll="中证红利低波动全收益指数", close=1000.))

    def test_cache_and_full_return_code(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            self.assertFalse(fetch_dividend_total_return(path).available)
            (path / "crisis").mkdir()
            (path / "crisis/H20269.json").write_text(self.frame.to_json(orient="table"))
            result = fetch_dividend_total_return(path)
            self.assertTrue(result.available)
            self.assertEqual(result["manifest"]["launch"], "2013-12-19")

    def test_price_code_cannot_replace_total_return(self):
        self.frame.indexCode = "H30269"
        with self.assertRaises(ValueError):
            _parse(self.frame.to_json(orient="table"))

    def test_missing_dates_stop_research(self):
        with self.assertRaises(ValueError):
            _parse(self.frame.drop(range(50, 70)).to_json(orient="table"))


class ResilienceTest(unittest.TestCase):
    def setUp(self):
        self.policy = json.loads((ROOT / "config/etf_v32.json").read_text())
        self.cfg = json.loads((ROOT / "config/investment_policy_v3.json").read_text())["assumptions"]
        self.w = allocations(self.policy)
        self.cfg.update(horizons=[5], withdrawal_rates=[.03], annual_inflation=0., cost_bps=0)
        self.frame = pd.DataFrame(1., index=pd.date_range("2006-01-31", periods=63, freq="ME"),
                                  columns=self.w.columns)

    def test_all_models_and_only_the_intended_substitutions(self):
        self.assertEqual(len(self.w), 36)
        np.testing.assert_allclose(self.w.sum(axis=1), 1)
        original = self.w.loc["E35_G5_D0"]
        other = self.w.loc["E35_G10_D50"]
        self.assertAlmostEqual(other.H20269, .0525)
        self.assertAlmostEqual(original.SPY_CNY, other.SPY_CNY)
        self.assertAlmostEqual(original.H00300, other.H00300 + other.H20269)
        self.assertAlmostEqual(original.CGB_5_7 - other.CGB_5_7, .05)
        market = exchange_weights(self.w)
        np.testing.assert_allclose(market.sum(axis=1), 1)
        self.assertAlmostEqual(market.at["E35_G5_D0", "511010"], .25)
        self.assertAlmostEqual(market.at["E35_G10_D50", "512890"], .0525)

    def test_no_leverage(self):
        with self.assertRaises(ValueError):
            allocations(dict(self.policy, equity_pct=[99]))

    def test_risk_contributions_and_budget_equality(self):
        self.frame["H00300"] = np.arange(1., 64.)
        self.frame["H20269"] = self.frame.H00300
        b, trace = risk_budget(self.frame, self.w, self.policy)
        self.assertAlmostEqual(b.loc["E35_G5_D50", "stress_loss"], .175)
        self.assertFalse(b.loc["E30_G0_D0","over_15pct"])
        self.assertTrue(b.loc["E30_G5_D0","over_15pct"])
        np.testing.assert_allclose(trace.equity, 1)
        self.assertEqual(len(trace), (62 - 36 + 1) * 36)
        self.assertEqual(trace.date.min(), self.frame.index[36])

    def test_flat_market_no_cut_or_false_timing_gain(self):
        paths = paired_spending(self.frame, self.w.iloc[:1], self.cfg, self.policy)
        self.assertEqual(len(paths), 6)
        self.assertTrue(paths.fully_matched.all())
        np.testing.assert_allclose(paths.actual_spent, .15)
        np.testing.assert_allclose(paths.timing_effect, 0, atol=1e-12)

    def test_equal_spending_attribution_closes(self):
        self.frame.iloc[2:30, :] = .7
        paths = paired_spending(self.frame, self.w.iloc[:2], self.cfg, self.policy)
        self.assertTrue((paths.less_spent > 0).any())
        np.testing.assert_allclose(paths.real_gain, paths.amount_effect + paths.timing_effect)
        self.assertTrue(paths.fully_matched.all())
        stats = spending_summary(paths)
        self.assertEqual(len(stats), 4)
        self.assertTrue((stats.groupby("model").anchor_start.nunique() == 1).all())
        self.assertEqual(stats.disjoint_max.max(), 1)

    def test_depleted_window_excluded_from_attribution(self):
        self.cfg["withdrawal_rates"] = [.4]
        paths = paired_spending(self.frame, self.w.iloc[:1], self.cfg, self.policy)
        self.assertFalse(paths.fully_matched.any())
        self.assertTrue(paths.timing_effect.isna().all())

    def test_identical_assets_and_all_complete_starts(self):
        paths = five_year_pairs(self.frame, self.w, self.cfg)
        self.assertEqual(len(paths), 3 * len(self.w))
        np.testing.assert_allclose(paths.red_delta_cagr, 0, atol=1e-12)
        np.testing.assert_allclose(paths.gold_delta_max_dd, 0, atol=1e-12)
        counts = five_year_counts(paths.assign(period="test"))["test"]
        self.assertEqual(counts["E35_G5_D50"]["red_up"], 0)

    def test_comparisons_hold_other_weights_fixed(self):
        self.frame["H20269"] = 1.01 ** np.arange(len(self.frame))
        out, _ = paired_allocations(self.frame, self.w, self.cfg, "2006-01", "2011-03", "last")
        self.assertGreater(out.loc["E35_G5_D50", "red_delta_cagr"], 0)
        self.assertAlmostEqual(out.loc["E35_G5_D50", "gold_delta_cagr"], 0)
        self.assertAlmostEqual(out.loc["E35_G5_D0", "red_delta_cagr"], 0)

    def test_missing_month_rejected(self):
        with self.assertRaises(ValueError):
            paired_spending(self.frame.drop(self.frame.index[20]), self.w, self.cfg, self.policy)
