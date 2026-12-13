import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from backtesting.portfolio import research_walk_forward as m
from market_monitor.investment.model_portfolios import RECOMMENDED_CANDIDATE as BASE


def panel():
    dates=pd.bdate_range("2016-01-01","2024-12-31")
    phase=np.arange(len(dates))
    prices=np.column_stack([np.exp(.0001*(j+1)*phase+.08*np.sin(phase/(9+j)))
                            for j in range(len(m.ASSET))])
    return pd.DataFrame(prices,index=dates,columns=m.ASSET)


class PortfolioResearchTests(unittest.TestCase):
    def test_substitution_preserves_budget_and_prespecified_donors(self):
        w=m.role_candidates(BASE)
        self.assertAlmostEqual(w["no_nasdaq"]["sp500_cny"],.30)
        self.assertAlmostEqual(w["no_chinext"]["csi300"],.20)
        for v in w.values():
            self.assertAlmostEqual(sum(v[x] for x in m.EQUITY),.65)
            self.assertAlmostEqual(v["CASH"],BASE["CASH"])
            for x in m.weight_grid(v).values():
                self.assertTrue(np.isclose(m.vec(x).sum(),1))
                self.assertGreaterEqual(x["CASH"]+1e-9,.10)

    def test_ledger_and_execution_timing(self):
        d=pd.bdate_range("2024-01-01",periods=3)
        px=pd.DataFrame(1.,index=d,columns=m.ASSET)
        c=px.columns[0]
        px.loc[d[1]:,c]=2.
        w={k:float(k=="CASH") for k in m.ASSET}
        t=m.constant(d[:2],w)
        t.at[d[1],c]=1.
        t.at[d[1],"CASH"]=0
        nav,log=m.simulate(px,t,30)
        self.assertAlmostEqual(nav.iloc[1],.997)  # Buy at close, miss the move into that close.
        self.assertAlmostEqual(nav.iloc[2],.997)
        self.assertAlmostEqual(log.turnover.sum(),1)
        self.assertAlmostEqual(log.fee.sum(),.003)
        with self.assertRaises(ValueError):
            m.simulate(px,t.iloc[1:],30)

    def test_selection_enforces_risk_then_material_tolerance(self):
        score=lambda p,dd,n,t:dict(p10_rolling_3y_cagr=p,max_drawdown=-dd,
                                  positions=n,annual_turnover=t,cagr=p)
        s={"flashy":score(.15,.39,3,.3),"slightly_higher":score(.054,.18,8,.5),
           "simple":score(.053,.19,5,.1)}
        self.assertEqual(m.choose(s,.20),"simple")
        self.assertIsNone(m.choose(s,.15))

    def test_overlays_preserve_capital_and_funding_contracts(self):
        b=m.vec(BASE)
        n=m.valuation_overlay(b,1)
        self.assertAlmostEqual(n[m.ASSET.index("csi300")],.18)
        self.assertAlmostEqual(n[m.ASSET.index("red_low_vol")],.14)
        self.assertAlmostEqual(n[m.ASSET.index("sp500_cny")],.23)
        self.assertAlmostEqual(n[m.EQ].sum(),b[m.EQ].sum())
        self.assertTrue(np.allclose(n[[m.ASSET.index("gold"),m.CASH]],b[[m.ASSET.index("gold"),m.CASH]]))
        z=m.scale_equity(b,.75)
        self.assertAlmostEqual(z.sum(),1)
        self.assertAlmostEqual(z[m.CASH]-b[m.CASH],.65*.25)

    def test_future_prices_cannot_change_first_year_fit_and_first_execution(self):
        p=panel()
        tail=p.loc[:"2021-12-31"].copy()
        q=tail.copy()
        q.loc["2021-01-01":,list(m.EQUITY)]*=10
        schedules,folds,_=m.walk_forward(tail,lambda _:0,BASE)
        other,folds2,_=m.walk_forward(q,lambda _:0,BASE)
        self.assertEqual(len(folds),1)
        self.assertEqual(folds[0]["risk_bands"],folds2[0]["risk_bands"])
        for name,v in schedules.items():
            np.testing.assert_allclose(v.iloc[0],other[name].iloc[0])
        self.assertLess(folds[0]["train_end"],folds[0]["test_first"])

    def test_failed_gate_is_labelled(self):
        fake={"only":{"p10_rolling_3y_cagr":.1,"max_drawdown":-.8}}
        with patch.object(m,"score_pool",return_value=fake):
            folds,_,_=m.fit_year(panel(),BASE)
        self.assertEqual(folds[20]["gate"],"role_gate_failed")
        self.assertEqual(folds[20]["weights"],BASE)


if __name__=="__main__":
    unittest.main()
