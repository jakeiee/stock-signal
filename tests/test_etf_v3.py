import json
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

import numpy as np
import pandas as pd

from backtesting.portfolio.attribution import reconstruct, xirr
from backtesting.portfolio.etf_v3 import (
    block_scenarios, daily_risk, portfolios, risk_table, rolling, simulate, summarize,
)
from data_access.market.etf_v3 import CASH, CODES, fetch_fund, monthly_levels, wealth

ROOT = Path(__file__).resolve().parents[1]


class V3ResearchTest(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "config/investment_policy_v3.json").read_text())["assumptions"]
        self.cfg.update(cost_bps=0, annual_inflation=0, horizons=[1, 2])
        self.prices = pd.DataFrame(
            {"510300": np.arange(100, 125), CASH: np.ones(25)},
            index=pd.date_range("2020-01-31", periods=25, freq="ME"))
        self.w = pd.DataFrame([[1., 0.]], columns=self.prices.columns, index=["stocks"])

    def test_v2_is_read_as_weights_only(self):
        v2 = json.loads((ROOT / "config/paper_portfolios.json").read_text())
        models = portfolios(self.cfg, v2)
        np.testing.assert_allclose(models.sum(axis=1), 1)
        self.assertEqual(models.at["v2_research_20", "513500"], .21)
        self.assertAlmostEqual(models.at["grid60", "510300"], .30)
        self.assertEqual(models.at["mix60", "512890"], .15)
        self.assertSetEqual(set(models.columns), set(CODES))
        self.assertNotIn("512890", portfolios(self.cfg, v2, long=True))

    def test_withdrawals_are_not_investment_losses(self):
        r = simulate(np.ones((1, 12, 2)), [[.9, .1]], [.03], ["fixed"], 1, self.cfg).iloc[0]
        self.assertAlmostEqual(r.ending, .97)
        self.assertAlmostEqual(r.spent, .03)
        self.assertAlmostEqual(r.max_dd, 0)
        self.assertAlmostEqual(r.cagr, 0)
        self.assertEqual(r.sale_months, 0)

    def test_order_of_returns_matters(self):
        gross = np.array([[[.5], [2.]], [[2.], [.5]]])
        r = simulate(gross, [[1], [1]], [.12, .12], ["fixed"]*2, 0, self.cfg)
        self.assertLess(r.ending[0], r.ending[1])
        np.testing.assert_allclose(r.cagr, 0, atol=1e-12)

    def test_spending_cut_observed_not_hidden(self):
        r = simulate(np.full((2, 1, 1), .70), [[1], [1]], [.12]*2,
                     ["fixed", "flex"], 0, self.cfg)
        self.assertAlmostEqual(r.spent[1], .005)
        self.assertAlmostEqual(r.cut[1], r.ending[1] - r.ending[0])

    def test_cpi_and_balance_rules(self):
        self.cfg["annual_inflation"] = .05
        r = simulate(np.ones((2, 12, 1)), [[1], [1]], [.12]*2,
                     ["inflation", "balance"], 0, self.cfg)
        self.assertAlmostEqual(r.ending[1], .99**12)
        self.assertAlmostEqual(r.real_ending[0], r.ending[0] / 1.05)
        self.assertGreater(r.spent[0], .12)

    def test_initial_and_sale_costs_conserve_cash(self):
        self.cfg["cost_bps"] = 30
        r = simulate(np.ones((1, 12, 2)), [[1, 0]], [.12], ["fixed"], 1, self.cfg).iloc[0]
        self.assertAlmostEqual(r.ending + r.spent + r.fees, 1)
        self.assertGreater(r.fees, .003)
        self.assertEqual(r.sale_months, 12)

    def test_ruin_is_reported(self):
        r = simulate(np.ones((1, 24, 1)), [[1]], [1.2], ["fixed"], 0, self.cfg).iloc[0]
        self.assertTrue(r.exhausted)
        self.assertAlmostEqual(r.unpaid, 1.4)
        self.assertTrue(np.isnan(r.cagr))

    def test_invalid_paths_and_weights(self):
        for g, w in [(0, 1), (np.nan, 1), (1, .5), (1, -1)]:
            with self.assertRaises(ValueError):
                simulate([[[g]]], [[w]], [.02], ["fixed"], 0, self.cfg)

    def test_all_complete_windows_and_disjoint_bound(self):
        self.cfg["horizons"].append(10)
        paths = rolling(self.prices, self.w, self.cfg)
        stats = summarize(paths)
        self.assertEqual(set(stats.years), {1, 2})
        self.assertTrue((stats.query("years==1").windows == 13).all())
        self.assertTrue((stats.query("years==1").disjoint_max == 2).all())
        self.assertTrue((stats.query("years==2").windows == 1).all())
        with self.assertRaises(ValueError):
            rolling(self.prices.drop(self.prices.index[2]), self.w, self.cfg)

    def test_stress_and_daily_recovery(self):
        risks = risk_table(self.prices, self.w, self.cfg)
        self.assertAlmostEqual(risks.equity_crash.iloc[0], -.4)
        self.assertAlmostEqual(risks.risk_510300.iloc[0], 1)
        p = self.prices.iloc[:3].copy()
        p["510300"] = [100., 75., 100.]
        row = daily_risk(p, self.w, self.cfg).iloc[0]
        self.assertEqual(row.max_drawdown, .25)
        self.assertEqual(row.recovered, p.index[-1])

    def test_bootstrap_reproducible(self):
        self.cfg.update(horizons=[10], withdrawal_rates=[.03])
        a = block_scenarios(self.prices, self.w, self.cfg, samples=5)
        pd.testing.assert_frame_equal(a, block_scenarios(self.prices, self.w, self.cfg, samples=5))

    def test_returns_ignore_nav_split(self):
        data = [{"x": 1, "y": 100, "equityReturn": 0},
                {"x": 86400001, "y": 50, "equityReturn": 2}]
        raw = ('fS_code="510300";Data_netWorthTrend=' + json.dumps(data) + ';').encode()
        self.assertAlmostEqual(wealth("510300", raw).iloc[1], 1.02)
        with self.assertRaises(ValueError):
            wealth("511010", raw)

    def test_missing_cache_fails_and_cash_income_is_scaled(self):
        with TemporaryDirectory() as tmp:
            self.assertFalse(fetch_fund(CASH, Path(tmp)).available)
            (Path(tmp) / "003003.js").write_text(
                'fS_code="003003";Data_millionCopiesIncome=[[1,0],[86400001,1]];')
            result = fetch_fund(CASH, Path(tmp))
            self.assertTrue(result.available)
            self.assertTrue(result.from_cache)
            self.assertAlmostEqual(result["wealth"].iloc[-1], 1.0001)

    def test_bad_price_and_missing_target_rejected(self):
        with self.assertRaises(ValueError):
            rolling(self.prices * -1, self.w, self.cfg)
        with self.assertRaises(ValueError):
            rolling(self.prices, self.w.assign(extra=.1), self.cfg)

    def test_no_stale_month(self):
        s = self.prices["510300"].copy()
        s.index = s.index - pd.Timedelta(days=12)
        with self.assertRaises(ValueError):
            monthly_levels({"a": s}, ["a"], "2020-01", "2020-12")


class AttributionTest(unittest.TestCase):
    def setUp(self):
        self.data = pd.read_csv(ROOT / "docs/examples/etf_account.csv", dtype={"code": str})

    def test_reconciliation(self):
        dates = pd.to_datetime(self.data.date.unique())
        bench = pd.DataFrame({"flat": [1, 1, 1]}, index=dates)
        summary, ledger, groups = reconstruct(self.data, bench)
        self.assertEqual(summary["net_pnl"], 1885)
        self.assertEqual(groups.pnl.sum(), 1885)
        self.assertAlmostEqual(ledger.benchmark_flat.iloc[-1], 98000)
        self.assertAlmostEqual(summary["max_drawdown"], -.0211)
        self.assertAlmostEqual(xirr(pd.to_datetime(["2025-01-01", "2026-01-01"]), [-100, 110]), .1)

    def test_bad_cash_or_incomplete_snapshot_rejected(self):
        with self.assertRaises(ValueError):
            reconstruct(self.data.iloc[:-1])
        self.data.loc[2, "value"] += 1
        with self.assertRaises(ValueError):
            reconstruct(self.data)
