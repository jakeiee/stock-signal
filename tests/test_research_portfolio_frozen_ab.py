import unittest

import pandas as pd

from scripts import research_portfolio_frozen_ab as m


class FrozenABTests(unittest.TestCase):
    def test_replacement_preserves_every_equity_weight(self):
        for w in m.MODELS.values():
            v=m.move_bond(w,{"x":.5,"y":.5})
            self.assertAlmostEqual(v["china"],w["china"])
            self.assertAlmostEqual(v["us"],w["us"])
            self.assertAlmostEqual(v["x"]+v["y"],1-w["china"]-w["us"])
        with self.assertRaises(ValueError):m.move_bond(m.MODELS["A"],{"x":.8})

    def test_matched_monthly_statistics_ignore_level_scaling(self):
        d=pd.date_range("2020-01-31",periods=6,freq="ME")
        r=pd.Series([1.,1.02,1.03,1.01,1.04,1.06],index=d)
        z=m.monthly_similarity(r*100,r)
        self.assertEqual(z["n_months"],5)
        self.assertAlmostEqual(z["correlation"],1.)
        self.assertAlmostEqual(z["annualized_compound_difference"],0.)
