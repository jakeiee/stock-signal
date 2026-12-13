"""Frozen A/B historical test and like-date tradable-bond sensitivity; no live strategy."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts import research_portfolio_stage2 as model
from scripts import research_portfolio_execution_probe as execution

COSTS=(10,30,50)
MODELS={
    "A":{"china":.09,"us":.21,"bond5":.70},
    "B":{"china":.12,"us":.28,"bond5":.60},
    "simple":{"china":.25,"us":.25,"bond3":.50},
}
TERMS={"sse5":"511010","active_5_10":"511020","sse10":"511260"}
DEFENSE={
    "sse5":{"sse5":1.},
    "active_5_10":{"active_5_10":1.},
    "sse10":{"sse10":1.},
    "split_5_and_active":{"sse5":.5,"active_5_10":.5},
}


def move_bond(w,weights):
    weight=w.get("bond3",0)+w.get("bond5",0)
    if not np.isclose(sum(weights.values()),1) or weight<=0:
        raise ValueError("invalid bond substitution")
    v={k:x for k,x in w.items() if k not in ("bond3","bond5")}
    for k,a in weights.items():v[k]=v.get(k,0)+a*weight
    assert np.isclose(sum(v.values()),1) and min(v.values())>0
    return v


def read_supplements(end):
    cache=ROOT/"cache_data/portfolio_stage1"
    folder=cache/"bond_etf_candidates_2026-12-10"
    manifest=json.loads((folder/"manifest.json").read_text())["files"]
    projection,events={},[]
    for name,code in TERMS.items():
        if code=="511010":continue
        def table(stem,fields):
            key=f"{code}_{stem}.csv"
            p=folder/key
            assert hashlib.sha256(p.read_bytes()).hexdigest()==manifest[key]["csv_sha256"]
            return pd.read_csv(p,parse_dates=fields)
        q=table("ohlcv_raw",["date"])
        projection[name]=q.set_index("date").close.loc[:end]
        d=table("distributions",["ex_date","payment_date"])
        s=table("splits",["effective_date"])
        split_diff=[pd.Timestamp(x) for x in manifest[code]["split_date_disagreements"]]
        assert not manifest[code]["dividend_date_disagreements"]
        assert all(x<q.date.iloc[0] for x in split_diff)
        events.extend((r.ex_date,name,"dividend",r.cny_per_share,r.payment_date) for r in d.itertuples())
        events.extend((r.effective_date,name,"split",r.new_shares_per_old,None) for r in s.itertuples())
    return projection,events


def monthly_similarity(nav,index):
    common=pd.concat([nav.rename("fund"),index.rename("index")],axis=1,join="inner").dropna()
    m=common.groupby(common.index.to_period("M")).tail(1)
    m=m.loc[m.index.day>=25]
    r=m.pct_change().dropna()
    rf,ri=r.fund,r["index"]
    return {"n_months":len(r),"correlation":float(rf.corr(ri)),
            "annualized_monthly_return_difference_vol":float((rf-ri).std(ddof=1)*np.sqrt(12)),
            "worst_monthly_difference":float((rf-ri).abs().max()),
            "annualized_compound_difference":float((np.prod(1+rf)**(12/len(r))-np.prod(1+ri)**(12/len(r)))),
            "from":str(m.index[0].date()),"to":str(m.index[-1].date())}


def run(end,out):
    f=model.Data(ROOT,end); cal,raw=f.collect()
    idx=model.common(model.align(cal,raw),model.BASE_KEYS)
    q,money,old_events=execution.read(end)
    q=q.rename(columns={"bond3":"sse5"})
    old_events=[(a,"sse5" if b=="bond3" else b,c,d,e) for a,b,c,d,e in old_events]
    extras,more_events=read_supplements(end)
    all_q=pd.concat([q,*[v.rename(k) for k,v in extras.items()]],axis=1).sort_index()
    all_q=all_q.loc[q.index[0]:q.index[-1]]
    start=all_q.dropna().index[0]
    long_q=q.loc[q.dropna().index[0]:q.dropna().index[-1]]
    all_q=all_q.loc[start:all_q.dropna().index[-1]]
    assert all_q.index[0] in idx.index and all_q.index[-1] in idx.index
    assert long_q.index[0] in idx.index and long_q.index[-1] in idx.index

    result={"protocol":{
        "comparison":"Fixed baskets A/B and simple comparator pre-frozen in stage5. Same input, dates, costs within panels. Long index results are descriptive historical sensitivity, not independent validation of choices made using past history.",
        "stress":"Use existing predetermined event windows, include 2008, 2015, 2020, 2022 when covered.",
        "research":"China all-in dividends, US SPY FX proxy, RMB treasury wealth and historically reported cash. Calendar lag rules from stage2.",
        "execution":"Use raw closes, fund dividends receivable at ex-date and available at payout, split-adjust shares even on no quote days, require actual quote to fill, quarterly rebalance, fractional unit model. No trading, no quote-depth nor order/tax measurement.",
        "bond_side":"511010 shorter duration candidate, 511020 5–10-year active issues, 511260 longer, and mechanically 50/50 bond allocation of 511010/511020; none deemed exact 5–7-year replication. Similarity uses matched ex-post monthly returns without trading fee, not liquidity or fill verification.",
        "cost_bps":list(COSTS),"assets_on_same_dates_not_independent":True},
        "model_weights":MODELS,"index_results":{},"execution_results":{},"bond_similarity":{},
        "long_inputs":f.manifest}
    daily=[];trades=[]
    def record(m,nav,log,n,layer,cost):
        z=model.statistics(nav,log)
        z["total_return"]=float(nav.iloc[-1]-1)
        z["nav_dates"]=[str(nav.index[0].date()),str(nav.index[-1].date())]
        z["weights"]=m
        ident={"panel":layer,"strategy":n,"cost_bps":cost}
        daily.append(nav.rename_axis("date").reset_index().assign(**ident))
        trades.append(log.assign(**ident))
        return z

    icases={**MODELS,"A_bond3":move_bond(MODELS["A"],{"bond3":1.}),
           "B_bond3":move_bond(MODELS["B"],{"bond3":1.}),"cash":{"money":1.}}
    for name,px in (("full_2005",idx),("ETF2014_matched",idx.loc[long_q.index[0]:long_q.index[-1]]),
                    ("ETF2019_matched",idx.loc[all_q.index[0]:all_q.index[-1]])):
        table={}
        for c in COSTS:
            table[str(c)]={k:record(w,*model.fixed(px,w,c),k,name,c) for k,w in icases.items()}
        result["index_results"][name]=table

    # All scenarios within each vendor panel must share calendars, even where a fund is zero weighted.
    for name,quotes,evt,choices in (("ETF2014_matched",long_q,old_events,("sse5",)),
                                    ("ETF2019_matched",all_q,old_events+more_events,tuple(DEFENSE))):
        t={}
        cash=money.reindex(quotes.index)
        assert cash.notna().all()
        for c in COSTS:
            t[str(c)]={}
            for k,w in MODELS.items():
                for b in choices if k!="simple" else ("sse5",):
                    n=k+"_"+b
                    mw=move_bond(w,DEFENSE[b])
                    t[str(c)][n]=record(mw,*execution.ledger_run(quotes,cash,evt,mw,"quarterly",c),n,name+"_exec",c)
        result["execution_results"][name]=t
        detail={}
        for b in choices:
            nav,_=execution.ledger_run(quotes,cash,evt,DEFENSE[b],"quarterly",0)
            ref=raw["bond5"][0]  # actual dated bond wealth levels, not a trade-time mark
            detail[b]={"all":monthly_similarity(nav,ref)}
            if name=="ETF2019_matched":
                for k,s,e in (("2019_2022","2019","2022"),("2023_on","2023","2026")):
                    detail[b][k]=monthly_similarity(nav.loc[s:e],ref)
        result["bond_similarity"][name]=detail
    out.mkdir(parents=True,exist_ok=False)
    (out/"report.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
    pd.concat(daily,ignore_index=True).to_csv(out/"daily.csv",index=False)
    pd.concat(trades,ignore_index=True).to_csv(out/"trades.csv",index=False)
    return result


def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument("--as-of",required=True)
    a.add_argument("--output",type=Path,required=True)
    n=a.parse_args()
    if n.output.exists():a.error("output directory must be new")
    r=run(n.as_of,n.output)
    for layer in ("index_results","execution_results"):
        for panel,stats in r[layer].items():
            print(layer,panel)
            for k,v in stats["30"].items():
                print(k,*[round(v[m]*100,2) if v[m] is not None else None for m in ("cagr","max_dd","worst3")])
    print(n.output)

if __name__=="__main__": main()
