"""Independent asset research for stock-signal. Offline, no production dependencies."""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from data_access.market.choice_valuation import fetch_choice_valuation_history

BASE_KEYS=("china","us","bond1","bond3","bond5","money")
RISK=(15,20,25)
COSTS=(10,30,50)
STRESS={"global_2008":("2007-10-31","2009-03-31"),
        "china_2015":("2015-06-12","2016-01-29"),
        "china_2018":("2018-01-02","2018-12-31"),
        "covid_2020":("2020-02-19","2020-04-30"),
        "joint_2022":("2022-01-01","2022-12-31")}
# Marginal tests use a fixed 60%-stock research comparator, no old portfolio or score enters.
ROLE={
    "china500":("china",.10, "equal stock budget: mid-cap versus large-cap China"),
    "dividend":("china",.10,"equal stock budget: dividend low volatility versus broad China"),
    "nasdaq":("us",.10,"equal stock budget: US growth concentration versus broad US"),
    "chinext":("china",.05,"equal stock budget: China growth versus large-cap China"),
    "hongkong":("us",.10,"equal stock budget: Hong Kong versus broad US; not international ex-US"),
    "gold":("bond3",.05,"equal defence budget: gold versus 3-5y government bonds"),
    "bond1":("bond3",.40,"equal defence budget: short versus intermediate government bonds"),
    "bond5":("bond3",.40,"equal defence budget: longer versus intermediate government bonds"),
    "money":("bond3",.10,"equal defence budget: cash proxy versus bonds"),
}


class Data:
    def __init__(self,root,end):
        self.root,self.end,self.manifest=root,pd.Timestamp(end),{}
        self.h=root/"data/history"
        self.f=root/"cache_data/portfolio_stage1/fixed_income_2026-12-10"
    def csv(self,path):
        data=pd.read_csv(path,parse_dates=["date"]).set_index("date").sort_index().loc[:self.end]
        if not data.index.is_unique or data.empty:
            raise ValueError(f"invalid dates in {path.name}")
        self.note(path,data.index)
        return data
    def note(self,path,index):
        self.manifest[str(path.relative_to(self.root))]={"first":str(index.min().date()),"last":str(index.max().date()),
            "rows_through_cutoff":len(index),"sha256_entire_file":hashlib.sha256(path.read_bytes()).hexdigest()}
    def collect(self):
        imports=self.root/"data/choice_import"
        p=imports/"历史PE PB(H00300.CSI).xlsx"
        rec=fetch_choice_valuation_history("H00300.CSI",import_dir=imports)
        if not rec["total_return"]:raise ValueError("CSI300 must contain reinvested dividends")
        cn=rec["df"].set_index("date").close.sort_index().loc[:self.end]
        self.note(p,cn.index)
        u=self.csv(self.h/"us_total_return/spy_qqq_dia_usdcny.csv")
        cash=self.csv(self.f/"cash_fund_003003.csv").cash_wealth_100
        def bond(term):return self.csv(self.f/f"chinabond_treasury_{term}.csv").wealth_index
        def fund(code):return self.csv(self.h/f"fund_total_value/{code}/history.csv").close
        p500=self.root/"data/csi_tr_cache/H00905.json"
        r500=pd.DataFrame(json.loads(p500.read_text()))
        x500=pd.Series(pd.to_numeric(r500.close).to_numpy(),index=pd.to_datetime(r500.tradeDate,format="%Y%m%d")).sort_index().loc[:self.end]
        self.note(p500,x500.index)
        raw={
            "china":(cn,False,15),
            "us_usd":(u.sp500,True,12),
            "usd_cny":(u.usdcny,True,12),
            "bond1":(bond("1-3"),True,15),
            "bond3":(bond("3-5"),True,15),
            "bond5":(bond("5-7"),True,15),
            "money":(cash,True,16),
            "china500":(x500,False,15),
            "dividend":(self.csv(self.h/"index_total_return/ZZH20269/history.csv").close,False,15),
            "nasdaq_usd":(u.nasdaq100,True,12),
            "gold":(fund("518880"),True,15),
            "chinext":(fund("159915"),True,15),
            "hongkong":(fund("159920"),True,15),
        }
        return cn.index,raw


def asof(series, calendar, strict_prior, maximum_age):
    # Reindex by timestamp, not row-shifting across unequal trading calendars.
    src=pd.to_numeric(series,errors="coerce").dropna()
    if not src.index.is_unique or (src<=0).any() or not np.isfinite(src).all():
        raise ValueError("invalid input levels")
    x=pd.DataFrame({"date":pd.DatetimeIndex(calendar).as_unit("ns")})
    y=pd.DataFrame({"source_date":src.index.as_unit("ns"),"value":src.to_numpy()})
    o=pd.merge_asof(x,y,left_on="date",right_on="source_date",allow_exact_matches=not strict_prior,
                    tolerance=pd.Timedelta(days=maximum_age)).set_index("date")
    active=o.source_date.notna()
    assert (o.loc[active,"source_date"]<=o.index[active]).all()
    if strict_prior: assert (o.loc[active,"source_date"]<o.index[active]).all()
    return o


def align(calendar, raw):
    a=pd.concat({k:asof(s,calendar,lag,age).value for k,(s,lag,age) in raw.items()},axis=1)
    a["us"]=a.pop("us_usd")*a.usd_cny
    a["nasdaq"]=a.pop("nasdaq_usd")*a.pop("usd_cny")
    # Do not extend candidate histories after the last published observation.
    for k in ["china500","gold","chinext","hongkong","dividend","bond1","bond3","bond5","money"]:
        a.loc[a.index>raw[k][0].dropna().index.max(),k]=np.nan
    for k,src in [("us","us_usd"),("nasdaq","nasdaq_usd")]:
        end=min(raw[src][0].dropna().index.max(),raw["usd_cny"][0].dropna().index.max())
        a.loc[a.index>end,k]=np.nan
    return a


def common(a,keys):
    x=a.loc[:,list(keys)]
    spans=[(x[k].first_valid_index(),x[k].last_valid_index()) for k in x]
    if any(y is None for pair in spans for y in pair): raise ValueError("no coverage")
    # Never skip internal bad dates, which can understate daily drawdown.
    x=x.loc[max(y[0] for y in spans):min(y[1] for y in spans)]
    if len(x)<2 or x.isna().any().any(): raise ValueError("common panel empty or has internal stale gaps")
    return x


def mix(stock=.60,china=.50,bond="bond3",money=0.,add=None):
    w={"china":round(stock*china,10),"us":round(stock*(1-china),10),
       bond:round(1-stock-money,10),"money":money}
    if add:
        new,old,amount=add
        if new=="gold":old=bond
        if w.get(old,0)+1e-9<amount:return None
        w[old]=round(w[old]-amount,10); w[new]=round(w.get(new,0)+amount,10)
    return {k:v for k,v in w.items() if v>0}


def benchmarks():
    return {"cash_only":{"money":1.},
            **{f"cn_us_{s}":mix(s/100) for s in (50,60,70)},
            "china_only_60":mix(china=1.),
            "us_only_60":mix(china=0.)}


def grid(sleeves=()):
    d={}
    for s,a,b,c,add in itertools.product(range(20,81,10),(30,50,70),
                            ("bond1","bond3","bond5"),(0,10,20),(None,*sleeves)):
        w=mix(s/100,a/100,b,c/100,add)
        if w is None:continue
        key=(s,a,b,c,add[0] if add else "")
        d[":".join(map(str,key))]=w
    return d


def quarter(index):
    return index[~index.to_period("Q").duplicated()]


def simulate(px, schedule, cost):
    assert schedule and px.index[0]==next(iter(schedule))
    columns=list(px)
    assert set().union(*(set(w) for w in schedule.values()))<=set(columns)
    points=px.index.get_indexer(list(schedule))
    assert points[0]==0 and (np.diff(points)>0).all() and min(points)>=0
    v=px.to_numpy()
    path=np.empty(len(px)); capital=1.
    ledger=[]; current=np.zeros(v.shape[1]);current[columns.index("money")]=1.
    for (dt,w),i,j in zip(schedule.items(),points,np.r_[points[1:],len(v)]):
        weights=np.array([w.get(k,0) for k in columns])
        assert (weights>=0).all() and np.isclose(weights.sum(),1)
        fee_basis=.5*np.abs(weights-current).sum()
        fee=capital*fee_basis*cost/10000
        capital-=fee
        # Positions at this anchor apply after the existing portfolio has been marked.
        path[i:j]=capital*((v[i:j]/v[i])@weights)
        ledger.append({"date":dt,"turnover":float(fee_basis),"fee":float(fee),**dict(zip(columns,weights))})
        if j<len(v):
            marked=v[j]/v[i]*weights
            capital*=marked.sum()
            current=marked/marked.sum()
    return pd.Series(path,index=px.index,name="nav"),pd.DataFrame(ledger)


def fixed(px,w,cost):
    return simulate(px,dict.fromkeys(quarter(px.index),w),cost)


def statistics(nav,ledger,full=True):
    age=(nav.index[-1]-nav.index[0]).days/365.2425
    v=nav.to_numpy()
    dd=v/np.maximum.accumulate(np.r_[1.,v])[1:]-1
    ms=nav.groupby(nav.index.to_period("M")).tail(1)
    ms=ms.loc[ms.index.day>=25]
    prior=ms.copy();prior.index=ms.index.to_period("M")+36
    y0=prior.reindex(ms.index.to_period("M")).to_numpy()
    rolls=(ms.to_numpy()/y0)**(1/3)-1
    rolls=rolls[np.isfinite(rolls)]
    m={"cagr":float(v[-1]**(1/age)-1),"max_dd":float(dd.min()),
        "low3":float(np.quantile(rolls,.1)) if len(rolls) else None,
        "worst3":float(rolls.min()) if len(rolls) else None,
        "negative3_share":float((rolls<0).mean()) if len(rolls) else None,
        "n_roll3":len(rolls),"annual_turnover":float(ledger.turnover.sum()/age)}
    if full:
        end=dd.argmin();peak=max(1.,v[:end+1].max())
        tops=np.flatnonzero(v[:end+1]>=peak-1e-12)
        recovered=np.flatnonzero(v[end:]>=peak-1e-12)
        m["recovery_days"]=int((nav.index[end+recovered[0]]-nav.index[tops[-1] if len(tops) else 0]).days) if len(recovered) else None
        m["stress"]={}
        for label,(s,e) in STRESS.items():
            a=nav.loc[s:e]
            if len(a)<15 or (a.index[-1]-a.index[0]).days<.80*(pd.Timestamp(e)-pd.Timestamp(s)).days:continue
            before=nav.loc[nav.index<a.index[0]]
            prior=float(before.iloc[-1]) if len(before) else float(a.iloc[0])
            m["stress"][label]={"max_dd":float((a/a.cummax().clip(lower=prior)-1).min()),
                               "total_return":float(a.iloc[-1]/prior-1)}
    return m


def choose(scored,budget):
    ok=[(k,w,m) for k,w,m in scored if m["low3"] is not None and m["max_dd"]>=-budget]
    if not ok:return None
    best=max(m["low3"] for _,_,m in ok)
    return min((row for row in ok if row[2]["low3"]>=best-.002),
               key=lambda r:(len(r[1]),r[2]["annual_turnover"],-r[2]["cagr"],r[0]))


def diagnose(frame):
    comp={}
    for n,(old,amount,hyp) in ROLE.items():
        w0=mix()
        w1=mix(add=(n,old,amount))
        keys=tuple(sorted(set(w0)|set(w1)|{"money"}))
        px=common(frame,keys)
        report={}
        windows={"all":px,"pre_2018":px.loc[:"2017-12-31"],
                 "2018_2022":px.loc["2018":"2022"],"2023_on":px.loc["2023":]}
        for label,x in windows.items():
            if len(x)<250:continue
            a,b=(statistics(*fixed(x,w,30)) for w in (w0,w1))
            report[label]={"ref":a,"test":b,"cagr_delta":b["cagr"]-a["cagr"],"dd_delta":b["max_dd"]-a["max_dd"],
                            "sample":[str(x.index[0].date()),str(x.index[-1].date())]}
        comp[n]={"hypothesis":hyp,"base_weights":w0,"replacement_weights":w1,"matched_windows":report}
    return comp


def eligibility(train,sleeves):
    chosen=[]
    for add in sleeves:
        k,old,amt=add
        a=statistics(*fixed(train,mix(),30),full=False)
        b=statistics(*fixed(train,mix(add=add),30),full=False)
        # Allow broader testing only if downside improves without losing >20bp CAGR,
        # or CAGR improves >20bp without >1pp extra max drawdown.
        if ((b["low3"]>=a["low3"]+.001 and b["cagr"]>=a["cagr"]-.002)
            or (b["cagr"]>=a["cagr"]+.002 and b["max_dd"]>=a["max_dd"]-.01)):
            chosen.append(add)
    return chosen


def backtest(px,train_years,sleeves):
    schedules={k:{} for k in RISK}; folds=[]
    for year in sorted(set(px.index.year)):
        s=pd.Timestamp(year-train_years,1,1); t=pd.Timestamp(year,1,1)
        tr=px.loc[(px.index>=s)&(px.index<t)]
        dates=quarter(px.loc[str(year)].index)
        if not len(tr) or tr.index[0]>s+pd.Timedelta(days=15) or tr.index[-1]<t-pd.Timedelta(days=12):continue
        assert tr.index[-1]<dates[0]
        admitted=eligibility(tr,sleeves)
        sc=[]
        for k,w in grid(admitted).items():
            sc.append((k,w,statistics(*fixed(tr,w,30),full=False)))
        record={"test_year":int(year),"train":[str(tr.index[0].date()),str(tr.index[-1].date())],
         "test_first":str(dates[0].date()),"admitted_in_train":[x[0] for x in admitted],"n_grid":len(sc),"bands":{}}
        for dd in RISK:
            row=choose(sc,dd/100)
            if row:
                k,w,m=row
                record["bands"][dd]={"status":"candidate","key":k,"weights":w,"training":m}
            else:
                w={"money":1.}
                record["bands"][dd]={"status":"no_candidate_cash_placeholder","weights":w}
            schedules[dd].update(dict.fromkeys(dates,w))
        folds.append(record)
    if not folds:raise ValueError("insufficient full training years")
    return folds,schedules


def run(root,end,output):
    data=Data(root,end); calendar,raw=data.collect()
    frame=align(calendar,raw)
    report={"protocol":{"cutoff":end,"calendar":"China index dates, China-close labels; overseas prices, FX, wealth bonds and money use strictly earlier timestamp; TTL by series, missing internal common input fails.",
        "valuation":"non-executable proxy marks, returns model rebalancing at scheduled anchor; first session of each quarter; end-of-day equity holding drift; cash value path from actual fund reported series",
        "training":"prior full 7 calendar years core, 5 expansion; fixed candidates and criteria; each test year locked; 30bp entry and turnover; test fees 10/30/50bp",
        "grid":"20..80% stock by 10pp; China 30/50/70% of stock; bond durations 1–3/3–5/5–7; cash 0/10/20%; one optional sleeve after training gate only; no old model",
        "scoring":"max drawdown gate in training; maximize p10 of monthly rolling 3y CAGR; near-tie 20bp prefers fewer assets then lower turnover; outside the training window no reselection",
        "limits":"Retrospective walk-forward; history and rolling windows overlap; regime samples not independent. 15/20/25% are research bands, not personal risk tolerances. Missing developed ex-US proxy remains explicit. Gold NAV is not spot or executable trading. S&P proxy is SPY adjusted × FX. Offshore-sleeve trading constraints not modeled.",
        "implementation":"No trading or production mutation. Tests on turnover, strict as-of and future-blind decisions only."},
      "candidate_proxies":data.manifest,"role_checks":diagnose(frame),"cohorts":{}}
    daily=[]; trades=[]
    for name,keys,years,sleeves in [
      ("long_core",BASE_KEYS,7,()),
      ("expansion_common",(*BASE_KEYS,"china500","dividend","nasdaq","chinext","hongkong","gold"),5,
       tuple((k,ROLE[k][0],ROLE[k][1]) for k in ("china500","dividend","nasdaq","chinext","hongkong","gold")))]:
        px=common(frame,keys)
        folds,sh=backtest(px,years,sleeves)
        a=next(iter(sh[20]))
        oos=px.loc[a:];dates=quarter(oos.index)
        comparisons={**{f"risk{k}":v for k,v in sh.items()},
                     **{k:dict.fromkeys(dates,w) for k,w in benchmarks().items()}}
        result={}
        for cost in COSTS:
            result[str(cost)]={}
            for k,schedule in comparisons.items():
                nav,log=simulate(oos,schedule,cost)
                m=statistics(nav,log)
                if k.startswith("risk"):
                    risk=int(k[4:]);m["exceeded_band_oos"]=-m["max_dd"]>risk/100
                    m["failed_training_years"]=[f["test_year"] for f in folds if f["bands"][risk]["status"]!="candidate"]
                result[str(cost)][k]=m
                idf={"cohort":name,"strategy":k,"cost_bps":cost}
                daily.append(nav.rename_axis("date").reset_index().assign(**idf))
                trades.append(log.assign(**idf))
        report["cohorts"][name]={"full":[str(px.index[0].date()),str(px.index[-1].date()),len(px)],
                                 "oos":[str(oos.index[0].date()),str(oos.index[-1].date()),len(oos)],
                                 "folds":folds,"metrics":result}
    output.mkdir(parents=True,exist_ok=False)
    pd.concat(daily,ignore_index=True).to_csv(output/"daily.csv",index=False)
    pd.concat(trades,ignore_index=True).to_csv(output/"trades.csv",index=False)
    (output/"research.json").write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--as-of",required=True)
    p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    if args.output.exists():p.error("output directory must be new")
    r=run(ROOT,args.as_of,args.output)
    for name,obj in r["cohorts"].items():
        print(name,obj["full"],obj["oos"])
        for k,m in obj["metrics"]["30"].items():
            print(k,*[round(m[c]*100,2) if m[c] is not None else None for c in ("cagr","max_dd","low3","worst3")])
    print(args.output)

if __name__=="__main__":main()
