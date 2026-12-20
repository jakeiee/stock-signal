from pathlib import Path
import json
import unittest

import numpy as np
import pandas as pd

from backtesting.portfolio.etf_holding import paths, recovery, study
from backtesting.portfolio.etf_v3 import simulate
from data_access.market.etf_v3 import CASH


class HoldingTest(unittest.TestCase):
    def setUp(self):
        self.prices = pd.DataFrame({"stock": [1, 2, 3, 4, 5], CASH: [1, 1.1, 1.1, 1.1, 1.1]},
                                   index=pd.date_range("2020-01-31", periods=5, freq="ME"))
        self.weights = pd.Series({"stock": 1., CASH: 0.})

    def test_waiting_cash_earns_income_and_is_not_new_capital(self):
        result = paths(self.prices, self.weights, 2, 2, 0)
        np.testing.assert_allclose(result[0], [1., 1.55, 2.325])
        np.testing.assert_allclose(result[1], [1., 1.25, 1 + 2/3])
        self.assertEqual(result.shape, (3, 3))
        self.assertAlmostEqual(paths(self.prices, self.weights, 2, 2, 30)[0, -1], 2.325*.997)

    def test_once_matches_existing_quarterly_engine(self):
        w = pd.Series({"stock": .3, CASH: .7})
        actual = paths(self.prices, w, 4, 1, 30)
        p = self.prices.to_numpy()
        cfg = dict(cost_bps=30, annual_inflation=.02, guardrails=[[.1, .8]])
        expected = simulate((p[1:]/p[:-1])[None, :, :], [w.to_numpy()], [0], ["fixed"], 1, cfg)
        self.assertAlmostEqual(actual[0, -1], expected.ending.iloc[0])

    def test_equal_peaks_and_unrecovered_drawdowns(self):
        dd, months = recovery(np.array([[1., 1.2, 1.2, .8, 1.2], [1., 1.2, 1.3, .9, 1.1],
                                        [.99, .8, 1., 1., 1.1]]))
        np.testing.assert_allclose(dd, [1/3, 1-0.9/1.3, .2])
        np.testing.assert_array_equal(months, [2, -1, 2])

    def test_missing_month_fails(self):
        with self.assertRaises(ValueError):
            paths(self.prices.drop(self.prices.index[2]), self.weights, 2, 2, 0)

    def test_highs_use_only_preceding_observations(self):
        p = pd.DataFrame({"stock": [1., 2., 1., 3.]+[4.]*120, CASH: 1.},
                         index=pd.date_range("2005-01-31", periods=124, freq="ME"))
        r = study(p, pd.DataFrame([self.weights], index=["model"]), 0)["model"]
        self.assertEqual(r["high10"][1]["n"], 3)
        self.assertEqual(r["all10"][12]["n"], 4)

    def test_snapshot_windows_are_paired(self):
        path = Path(__file__).resolve().parents[1]/"market_monitor/report/etf_v39_reference.json"
        reference = json.loads(path.read_text())
        for model in reference["results"].values():
            for years in (3, 5, 10):
                total = reference["months"]-years*12
                self.assertEqual(model[f"all{years}"]["1"]["n"], total)
                for mode in ("all", "high"):
                    group = model[f"{mode}{years}"]
                    self.assertEqual(len({o["n"] for o in group.values()}), 1)
                    self.assertLessEqual(group["1"]["n"], total)
