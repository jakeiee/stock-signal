"""Retrospective guardrail: candidate allocations must survive already-completed shocks."""
from pathlib import Path
import argparse
import json

import pandas as pd

from scripts import research_portfolio_stage2 as model


def available_shocks(px, cutoff):
    out={}
    for name,(start,end) in model.STRESS.items():
        if pd.Timestamp(end)>=cutoff or px.index[0]>pd.Timestamp(start):
            continue
        sample=px.loc[start:end]
        if len(sample)>=15 and sample.index[-1]>=pd.Timestamp(end)-pd.Timedelta(days=10):
            out[name]=sample
    return out


def validate(end, out):
    d=model.Data(model.ROOT,end)
    calendar,raw=d.collect()
    px=model.common(model.align(calendar,raw),model.BASE_KEYS)
    targets={r:{} for r in model.RISK}
    folds=[]
    # Same grid, same score, same 7-year windows and 30bp fit cost as the core study.
    candidates=model.grid()
    stress_scores={}
    for year in sorted(set(px.index.year)):
        start,cut=pd.Timestamp(year-7,1,1),pd.Timestamp(year,1,1)
        train=px.loc[(px.index>=start)&(px.index<cut)]
        dates=model.quarter(px.loc[str(year)].index)
        if train.empty or train.index[0]>start+pd.Timedelta(days=15) or train.index[-1]<cut-pd.Timedelta(days=12):
            continue
        episodes=available_shocks(px,cut)
        for n,x in episodes.items():
            if n not in stress_scores:
                stress_scores[n]={k:model.statistics(*model.fixed(x,w,30),full=False)["max_dd"] for k,w in candidates.items()}
        sc=[]
        for k,w in candidates.items():
            m=model.statistics(*model.fixed(train,w,30),full=False)
            dd={n:stress_scores[n][k] for n in episodes}
            guard=min([m["max_dd"],*dd.values()])
            sc.append((k,w,{**m,"max_dd":guard,"train_dd":m["max_dd"],"known_shock_dd":dd}))
        fold={"year":int(year),"train_end":str(train.index[-1].date()),
              "available_completed_shocks":list(episodes),"bands":{}}
        for band in model.RISK:
            chosen=model.choose(sc,band/100)
            if chosen is None:
                rule={"money":1.}
                row={"status":"no_candidate_cash_placeholder"}
            else:
                key,rule,m=chosen
                row={"status":"candidate","key":key,"training":m}
            fold["bands"][band]={**row,"weights":rule}
            targets[band].update(dict.fromkeys(dates,rule))
        folds.append(fold)
    tables={}
    rows=[]; logs=[]
    for fee in model.COSTS:
        tables[str(fee)]={}
        for band,sch in targets.items():
            nav,log=model.simulate(px.loc[next(iter(sch)):],sch,fee)
            m=model.statistics(nav,log)
            tables[str(fee)][band]={**m,"exceeded_band":-m["max_dd"]>band/100}
            rows.append(nav.rename_axis("date").reset_index().assign(band=band,cost_bps=fee))
            logs.append(log.assign(band=band,cost_bps=fee))
    result={"status":"experimental_revision_after_examining_initial_results_not_independent", "folds":folds,"metrics":tables,
            "protocol":"Adds historical shock guardrail to same core allocation grid. At each year only use shock episodes ended by prior year. Optimizing or passing this historical screen cannot guarantee a risk cap."}
    out.mkdir(parents=True,exist_ok=False)
    (out/"report.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
    pd.concat(rows,ignore_index=True).to_csv(out/"daily.csv",index=False)
    pd.concat(logs,ignore_index=True).to_csv(out/"trades.csv",index=False)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--as-of",required=True)
    p.add_argument("--output",type=Path,required=True)
    a=p.parse_args()
    if a.output.exists():p.error("output directory must be new")
    r=validate(a.as_of,a.output)
    for dd,x in r["metrics"]["30"].items():
        print(dd,*[round(x[k]*100,2) for k in ("cagr","max_dd","low3")],x["exceeded_band"])

if __name__=="__main__":main()
