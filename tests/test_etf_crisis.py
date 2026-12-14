import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from backtesting.portfolio.etf_crisis import (
    daily_trace, delayed_marks, drawdown_window, episodes, month_marks, strategic_weights,
)
from backtesting.portfolio.etf_v3 import simulate
from data_access.market.etf_crisis import _parse, fetch_series, prior
from data_access.market.etf_v3 import CASH


class SourceTest(unittest.TestCase):
    def test_no_same_day_us_close(self):
        s = pd.Series([1, 5], index=pd.to_datetime(["2008-09-12", "2008-09-15"]))
        days = pd.to_datetime(["2008-09-15", "2008-09-16"])
        self.assertEqual(prior(s, days).tolist(), [1, 5])
        with self.assertRaises(ValueError):
            prior(s, pd.to_datetime(["2008-10-25"]))
        with self.assertRaises(ValueError):
            prior(s, s.index)

    def test_bond_dates_are_china_local(self):
        s = _parse("bond", b'{"CFZS_04":{"1010073600000":99.9515}}')
        self.assertEqual(str(s.index[0].date()), "2002-01-04")

    def test_chart_uses_adjusted_price_and_positive_volume(self):
        chart = {"meta": {"symbol": "510300.SS", "currency": "CNY"},
                 "timestamp": [1546392600, 1546479000, 1546565400],
                 "indicators": {"adjclose": [{"adjclose": [1, 2, 3]}],
                                "quote": [{"volume": [5, 0, 2]}]}}
        raw = json.dumps({"chart": {"result": [chart]}})
        self.assertEqual(_parse("510300.SS", raw).tolist(), [1, 3])
        with self.assertRaises(ValueError):
            _parse("SPY", raw)

    def test_no_automatic_network_or_silent_fallback(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(fetch_series("fx", root).available)
            (root / "fx.csv").write_text("observation_date,DEXCHUS\n2008-01-02,-1\n")
            self.assertFalse(fetch_series("fx", root).available)
            (root / "fx.csv").write_text("observation_date,DEXCHUS\n2008-01-02,7.3\n")
            self.assertTrue(fetch_series("fx", root).from_cache)


class CrisisTest(unittest.TestCase):
    def setUp(self):
        self.dates = pd.to_datetime(["2007-09-28", "2007-10-16", "2007-10-31",
                                     "2007-11-10", "2007-11-30", "2007-12-31"])
        self.levels = pd.DataFrame({"stock": [100, 125, 100, 50, 100, 130],
                                    CASH: [1.] * 6}, index=self.dates)
        self.marks = month_marks(self.levels, "2007-09", "2007-12")
        self.w = pd.DataFrame([[1., 0]], index=["stock"], columns=["stock", CASH])
        self.cfg = dict(cost_bps=0, annual_inflation=.02, guardrails=[[.1, .5]])

    def test_intra_month_low_and_recovery(self):
        nav, _, result = daily_trace(self.levels, self.marks, self.w, self.cfg, rate=0)
        self.assertAlmostEqual(result.iloc[0].max_dd, 0)
        window = drawdown_window(nav.stock, "2007-11-30")
        self.assertAlmostEqual(window["dd"], .6)
        self.assertEqual(window["peak"], self.dates[1])
        self.assertEqual(window["trough"], self.dates[3])
        self.assertEqual(window["recovery"], self.dates[-1])

    def test_later_crash_does_not_replace_episode_trough(self):
        result = drawdown_window(self.levels.stock / 100, "2007-10-31")
        self.assertEqual(result["trough"], self.dates[2])
        self.assertIsNone(drawdown_window(self.levels.stock.iloc[:-1] / 100, "2007-11-30")["recovery"])

    def test_trace_agrees_with_original_simulation(self):
        self.cfg["cost_bps"] = 30
        nav, wealth, result = daily_trace(self.levels, self.marks, self.w, self.cfg)
        raw = simulate(np.array([1 + self.marks.pct_change().dropna().values]),
                       self.w.values, [.03], ["fixed"], 1, self.cfg)
        pd.testing.assert_frame_equal(raw, result.reset_index(drop=True))
        self.assertAlmostEqual(wealth.stock.iloc[-1], raw.ending.iloc[0])
        self.assertAlmostEqual(nav.stock.iloc[-1], (1 + raw.cagr.iloc[0]) ** .25)
        self.assertGreater(nav.stock.iloc[-1], wealth.stock.iloc[-1])

    def test_flat_withdrawal_decreases_balance_only(self):
        panel = self.levels * 0 + 1
        nav, wealth, _ = daily_trace(panel, panel.loc[self.marks.index], self.w, self.cfg)
        np.testing.assert_allclose(nav, 1)
        self.assertAlmostEqual(wealth.stock.iloc[-1], 1 - .03 / 4)

    def test_no_partial_windows(self):
        with self.assertRaises(ValueError):
            month_marks(self.marks.iloc[[0, 2, 3]], "2007-09", "2007-12")
        with self.assertRaises(ValueError):
            episodes(self.levels, self.marks, self.w, self.cfg, {"a": ("2007-09", "2008-02")})

    def test_lag_must_stay_in_same_month(self):
        panel = self.levels.iloc[1:5]
        anchor = panel.iloc[[0, 2]]
        pd.testing.assert_frame_equal(delayed_marks(panel, anchor, 1), panel.iloc[[1, 3]])
        with self.assertRaises(ValueError):
            delayed_marks(panel, anchor, 2)

    def test_equity_exposure_and_allocation(self):
        w = strategic_weights([.3, .6], domestic=.3)
        np.testing.assert_allclose(w.sum(axis=1), 1.)
        self.assertAlmostEqual(w.loc["grid60", "SPY_CNY"], .42)
        self.assertAlmostEqual(w.loc["grid30", "CGB_5_7"], .55)
