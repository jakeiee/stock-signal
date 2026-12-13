"""Daily ETF close-price execution proxy for independent static candidates (no order routing)."""
from __future__ import annotations

import argparse
from pathlib import Path
import json
import sys

import numpy as np
import pandas as pd

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from scripts.research_portfolio_stage2 import asof, benchmarks, statistics

CODES={"china":"510300","us":"513500","bond3":"511010"}
FOLDER=ROOT/"cache_data/portfolio_stage1/execution_inputs_2026-12-10"


def read(end):
    raw,events={},[]
    for asset,code in CODES.items():
        q=pd.read_csv(FOLDER/f"{code}_ohlcv_raw.csv",parse_dates=["date"]).set_index("date")
        raw[asset]=q.close
        div=pd.read_csv(FOLDER/f"{code}_distributions.csv",parse_dates=["ex_date","payment_date"])
        spl=pd.read_csv(FOLDER/f"{code}_splits.csv",parse_dates=["effective_date"])
        events += [(r.ex_date,asset,"dividend",r.cny_per_share,r.payment_date) for r in div.itertuples()]
        events += [(r.effective_date,asset,"split",r.new_shares_per_old,None) for r in spl.itertuples()]
    q=pd.concat(raw,axis=1).sort_index()
    start=max(q[k].first_valid_index() for k in q)
    stop=min(q[k].last_valid_index() for k in q)
    q=q.loc[start:min(stop,pd.Timestamp(end))]
    money=pd.read_csv(ROOT/"cache_data/portfolio_stage1/fixed_income_2026-12-10/cash_fund_003003.csv",
                      parse_dates=["date"]).set_index("date").cash_wealth_100
    cash=asof(money,q.index,True,16).value
    assert cash.notna().all() and q.index.is_unique
    return q,cash,events


def ledger_run(quotes,cash_mark,events,weights,mode,cost):
    """No trading on missing-quote days. Threshold signals are delayed one session."""
    if mode not in ("quarterly","band"):raise ValueError("invalid rebalance protocol")
    cols=list(quotes); xi={k:i for i,k in enumerate(cols)}
    desired=np.array([weights.get(k,0) for k in cols]+[weights.get("money",0.)])
    assert np.isclose(desired.sum(),1.) and (desired>=0).all()
    full=quotes.dropna().index
    q=quotes.loc[full[0]:]
    quarter=set(full[~full.to_period("Q").duplicated()])
    # Do not treat a truncated final month as having a month-end signal.
    months=set(q.groupby(q.index.to_period("M")).tail(1).index)
    shares=np.zeros(len(cols))
    marks=np.full(len(cols),np.nan)
    cash=1.
    prev_cash_mark=float(cash_mark.loc[q.index[0]])
    receivables={}
    known=set()
    ev=sorted((d,a,k,r,payment) for d,a,k,r,payment in events if d>=q.index[0])
    i=0;nav=[];log=[];signal=None
    rounding=1e-12
    for dt,row in q.iterrows():
        mark=float(cash_mark.loc[dt])
        cash*=mark/prev_cash_mark
        prev_cash_mark=mark
        while i<len(ev) and ev[i][0]<=dt:
            effective,a,kind,value,payment=ev[i]; j=xi[a]
            if kind=="split":
                shares[j]*=value
                marks[j]/=value
            else:
                assert kind=="dividend" and payment>=effective and value>0
                key=(effective,a,payment)
                assert key not in known
                known.add(key)
                receivables[payment]=receivables.get(payment,0.)+value*shares[j]
            i+=1
        for day in [day for day in receivables if day<=dt]:
            cash+=receivables.pop(day)
        observed=row.to_numpy(dtype=float)
        marks=np.where(np.isfinite(observed),observed,marks)
        positions=shares*marks
        available=float(positions.sum()+cash)
        can_trade=bool(np.isfinite(observed).all())
        trade=(dt==q.index[0] or (mode=="quarterly" and dt in quarter)
               or (mode=="band" and signal is not None and dt>signal)) and can_trade
        if trade:
            old=np.r_[positions,cash]/available
            turnover=float(.5*np.abs(desired-old).sum())
            fee=available*turnover*cost/10000
            invested=available-fee
            shares=desired[:-1]*invested/observed
            cash=float(desired[-1]*invested)
            available=invested
            log.append({"date":dt,"triggered_at":signal,
                        "turnover":turnover,"fee":fee,**dict(zip(cols+["money"],desired))})
            signal=None
        if mode=="band" and dt in months and dt.day>=25 and signal is None:
            actual=np.r_[shares*marks,cash]/available
            if np.abs(actual-desired).max()>.05+rounding:
                signal=dt
        nav.append(available+sum(receivables.values()))
    return pd.Series(nav,index=q.index,name="nav"),pd.DataFrame(log)


def run(end,out):
    q,b,events=read(end)
    result={"protocol":{"closing_fill":"Research assumption, not actual trading; cannot transact when any of the three common ETF quotes is missing.",
       "valuation":"RMB unadjusted ETF closes, fractional shares, split on effective day even if market paused; dividend becomes receivable on ex-date and spendable at payment.",
       "trading":"Quarterly rebalance on first common quote; alternative tests at each China month-end for a 5pp absolute deviation in any sleeve, with order only at next common quote. Same targets/cost assumptions.",
       "no_double_costs":"Market prices already reflect fund-level costs; separate assumed turnover fees cover modeled trading only.",
       "limitations":"No historical bid-ask/orders/taxes, limit states or client purchase limits; no trading or strategy deployment."},
      "metrics":{}}
    rows=[]; trades=[]
    for cost in (10,30,50):
        result["metrics"][str(cost)]={}
        for name,w in benchmarks().items():
            for mode in ("quarterly","band"):
                nav,log=ledger_run(q,b,events,w,mode,cost)
                m=statistics(nav,log)
                m.update({"total_return":float(nav.iloc[-1]-1),"number_of_trades":len(log),"weights":w})
                result["metrics"][str(cost)][name+"_"+mode]=m
                ident={"benchmark":name,"mode":mode,"cost_bps":cost}
                rows.append(nav.rename_axis("date").reset_index().assign(**ident))
                trades.append(log.assign(**ident))
    result["dates"]=[str(q.index[0].date()),str(q.index[-1].date())]
    out.mkdir(parents=True,exist_ok=False)
    (out/"comparison.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
    pd.concat(rows,ignore_index=True).to_csv(out/"daily.csv",index=False)
    pd.concat(trades,ignore_index=True).to_csv(out/"trades.csv",index=False)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--as-of",required=True);p.add_argument("--output",required=True,type=Path)
    args=p.parse_args()
    if args.output.exists():p.error("output directory must be new")
    r=run(args.as_of,args.output)
    print(r["dates"])
    for n,m in r["metrics"]["30"].items():
        print(n,round(100*m["cagr"],3),round(100*m["max_dd"],3),round(100*m["annual_turnover"],3))
    print(args.output)

if __name__=="__main__": main()
