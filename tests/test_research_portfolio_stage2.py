import unittest
from unittest.mock import patch

import pandas as pd

from scripts import research_portfolio_stage2 as m


class ResearchStageTwoTests(unittest.TestCase):
    def test_overseas_and_fx_cannot_read_execution_date(self):
        dates=pd.to_datetime(["2024-01-02","2024-01-03","2024-01-04","2024-01-12"])
        p=pd.Series([100.,200.,300.],index=dates[:3])
        out=m.asof(p,dates,True,4)
        self.assertTrue(pd.isna(out.value.iloc[0]))
        self.assertEqual(out.value.iloc[1],100)
        self.assertEqual(out.value.iloc[2],200)
        self.assertTrue(pd.isna(out.value.iloc[3]))

    def test_stale_internal_marks_are_not_dropped(self):
        frame=pd.DataFrame({"a":[1,None,2],"b":[1,2,3]},index=pd.date_range("2024-01-01",periods=3))
        with self.assertRaises(ValueError):m.common(frame,("a","b"))

    def test_equal_risk_role_budget_and_grid(self):
        w=m.mix(add=("nasdaq","us",.1))
        self.assertAlmostEqual(w["us"]+w["nasdaq"],.3)
        g=m.mix(bond="bond1",add=("gold","bond3",.05))
        self.assertAlmostEqual(g["bond1"]+g["gold"],.4)
        for w in m.grid().values():
            self.assertAlmostEqual(sum(w.values()),1.)
            self.assertTrue(all(x>=0 for x in w.values()))

    def test_trade_follows_mark_and_charges_cost(self):
        idx=pd.bdate_range("2024-01-02",periods=3)
        px=pd.DataFrame({"china":[1.,3.,6.],"money":[1.,1.,1.]},index=idx)
        nav,ledger=m.simulate(px,{idx[0]:{"money":1.},idx[1]:{"china":1.}},10)
        self.assertAlmostEqual(nav.iloc[1],.999)
        self.assertAlmostEqual(nav.iloc[2],1.998)
        self.assertAlmostEqual(ledger.turnover.sum(),1.)

    def test_risk_gate_may_return_no_candidate(self):
        r=[("x",{"money":1.},{"low3":.1,"max_dd":-.16,"annual_turnover":0,"cagr":.1})]
        self.assertIsNone(m.choose(r,.15))
        self.assertEqual(m.choose(r,.20)[0][0],"x")

    def test_folds_do_not_fit_with_future_prices(self):
        i=pd.bdate_range("2017-01-01","2022-12-31")
        f=pd.DataFrame({"china":1., "money":1.},index=i)
        g=f.copy();g.loc["2022", "china"]=100.
        candidate={"cash":{"money":1.},"asset":{"china":1.}}
        with patch.object(m,"grid",return_value=candidate):
            a,s=m.backtest(f,5,())
            b,t=m.backtest(g,5,())
        self.assertEqual(a,b)
        self.assertEqual(s,t)
        self.assertLess(a[0]["train"][1],a[0]["test_first"])

if __name__=="__main__":unittest.main()
