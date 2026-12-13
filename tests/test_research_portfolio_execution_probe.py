import unittest

import numpy as np
import pandas as pd

from scripts.research_portfolio_execution_probe import ledger_run


class CloseProbeTests(unittest.TestCase):
    def test_split_during_no_quote_does_not_make_fake_loss(self):
        i=pd.bdate_range("2024-01-01",periods=4)
        q=pd.DataFrame({"x":[100.,np.nan,50.,53.]},index=i)
        cash=pd.Series(1.,index=i)
        nav,log=ledger_run(q,cash,[(i[1],"x","split",2.,None)],{"x":1.},"quarterly",0)
        np.testing.assert_allclose(nav,[1,1,1,1.06])
        self.assertEqual(log.date.tolist(),[i[0]])

    def test_dividend_not_a_second_purchase_and_accrues_once(self):
        i=pd.bdate_range("2024-01-01",periods=4)
        q=pd.DataFrame({"x":[100.,98.,98.,98.]},index=i)
        cash=pd.Series(1.,index=i)
        nav,_=ledger_run(q,cash,[(i[1],"x","dividend",2.,i[3])],{"x":1.},"quarterly",0)
        np.testing.assert_allclose(nav,[1,1,1,1])

    def test_band_executes_on_next_common_quote(self):
        i=pd.to_datetime(["2024-01-29","2024-01-31","2024-02-01","2024-02-02"])
        q=pd.DataFrame({"x":[100.,200.,np.nan,200.]},index=i)
        _,log=ledger_run(q,pd.Series(1.,index=i),[],{"x":.5,"money":.5},"band",0)
        self.assertEqual(log.date.tolist(),[i[0],i[3]])
        self.assertEqual(log.triggered_at.iloc[1],i[1])
