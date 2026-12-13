"""Weight-grid audit: calendar walk-forward, matched readout, no production changes."""
from itertools import product
from pathlib import Path
import argparse, json, sys
import numpy as np
import pandas as pd
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts import research_portfolio_stage2 as m, research_portfolio_stress_gate as g

END="2026-11-30"
SPECS={"original_7y":(7,"original"),"grid10_7y":(7,"grid10"),"grid5_7y":(7,"grid5"),"grid10_5y":(5,"grid10"),"grid10_10y":(10,"grid10")}
BANDS=(15,20,25)
A={"china":.09,"us":.21,"bond5":.70}
CASH={"money":1.}

def grid(step):
 result={}
 for s,h,b,c in product(range(0,101,step),range(0,101,step),("bond1","bond3","bond5"),(0,10,20)):
  if s+c<=100: result[f"{s}:{h}:{b}:{c}:"]=m.mix(s/100,h/100,b,c/100)
 return result

def batch(px, weights, cost=30, use_p10=True):
 v=px.to_numpy(); n=len(px)
 inds=px.index.get_indexer(m.quarter(px.index))
 nw=len(weights)
 path=np.empty((n,nw)); cap=np.ones(nw); prev=np.zeros(weights.shape)
 prev[:,px.columns.get_loc("money")]=1
 turnover=np.zeros(nw)
 for i,j in zip(inds,np.r_[inds[1:],n]):
  change=.5*np.abs(weights-prev).sum(axis=1)
  turnover+=change;cap*=1-change*cost/10000
  path[i:j]=((v[i:j]/v[i]) @ weights.T)*cap
  if j<n:
   held=(v[j]/v[i])*weights
   amt=held.sum(axis=1)
   cap*=amt;prev=held/amt[:,None]
 age=(px.index[-1]-px.index[0]).days/365.2425
 dd=np.min(path/np.maximum(1.,np.maximum.accumulate(path,axis=0))-1,axis=0)
 ans={"cagr":path[-1]**(1/age)-1,"max_dd":dd,"annual_turnover":turnover/age}
 if use_p10:
  ix=px.index.to_period("M")
  loc=np.flatnonzero(~ix.duplicated(keep="last")&(px.index.day>=25))
  mp=ix[loc]
  before=mp.get_indexer(mp-36)
  has=before>=0
  roll=(path[loc[has]]/path[loc[before[has]]])**(1/3)-1
  ans["low3"]=np.quantile(roll,.1,axis=0)
 return ans

def main(out):
 data=m.Data(ROOT,END); cal,raw=data.collect(); px=m.common(m.align(cal,raw),m.BASE_KEYS)
 old=json.loads((ROOT/"outputs/portfolio_research/stress-gate-2026-11-30/report.json").read_text())
 specs={"original":m.grid(),"grid10":grid(10),"grid5":grid(5)}
 weights=list(dict.fromkeys(tuple(sorted(w.items())) for s in specs.values() for w in s.values()))
 index={w:i for i,w in enumerate(weights)}
 def wi(w): return index[tuple(sorted(w.items()))]
 wm=np.array([[dict(w).get(k,0.) for k in px.columns] for w in weights])
 shocks={}; picks=[]; schedules={}; full_grid=[]
 begins={}; grid_hist={}
 for y in range(2013,2027):
  cut=pd.Timestamp(y,1,1)
  ep=g.available_shocks(px,cut)
  for name,z in ep.items():
   if name not in shocks:shocks[name]=batch(z,wm,use_p10=False)["max_dd"]
  stress=np.minimum.reduce([shocks[k] for k in ep])
  for lookback in (5,7,10):
   if y-lookback<2006:continue
   tr=px.loc[str(y-lookback):str(y-1)]
   assert tr.index[-1]<cut
   x=batch(tr,wm)
   if y==2026 and lookback==7:
    for id,w in specs["original"].items():
     z=m.statistics(*m.fixed(tr,w,30),full=False)
     for k in ("cagr","max_dd","low3","annual_turnover"):assert abs(z[k]-x[k][wi(w)])<1e-11
   guard=np.minimum(x["max_dd"],stress)
   for name,(lb,gs) in SPECS.items():
    if lb!=lookback:continue
    c=specs[gs]
    sc=[(k,w,{"max_dd":float(guard[wi(w)]),**{key:float(x[key][wi(w)]) for key in ("low3","cagr","annual_turnover")}}) for k,w in c.items()]
    for band in BANDS:
     choice=m.choose(sc,band/100)
     if name=="original_7y":
      expect=next(v for v in old["folds"] if v["year"]==y)["bands"][str(band)].get("key")
      assert (choice[0] if choice else None)==expect,(name,band,y,choice,expect)
     k,w,s=choice if choice else (None,CASH,{})
     schedules.setdefault((name,band),{}).update(dict.fromkeys(m.quarter(px.loc[str(y)].index),w))
     test=px.loc[str(y)];nav,ld=m.fixed(test,w,30)
     st=m.statistics(nav,ld,full=False)
     picks.append(dict(variant=name,band=band,test_year=y,training_first=str(tr.index[0].date()),training_last=str(tr.index[-1].date()),test_last=str(test.index[-1].date()),candidate=k,**s,cash_placeholder=choice is None,next_year_return=float(nav.iloc[-1]-1),next_year_max_dd=st["max_dd"],**{key:w.get(key,0.) for key in px.columns}))
    if y==2026 and lookback==7 and gs=="grid5":
     for k,w,s in sc:
      full_grid.append({"candidate":k,**s,**{key:w.get(key,0.) for key in px.columns},"train_max_dd":float(x["max_dd"][wi(w)]),"pass_15":s["max_dd"]>=-.15,"pass_20":s["max_dd"]>=-.2,"pass_25":s["max_dd"]>=-.25})
 summ=[];daily=[];ledger=[]
 for period,start in (("2013on","2013"),("2016_common","2016")):
  for key,s in schedules.items():
   if not any(d.year==int(start) for d in s):continue
   sch={d:w for d,w in s.items() if d.year>=int(start)}
   begins[key]=next(iter(sch))
   for fee in (10,30,50):
    nav,tr=m.simulate(px.loc[next(iter(sch)):],sch,fee)
    z=m.statistics(nav,tr)
    tag={"period":period,"variant":key[0],"band":key[1],"cost_bps":fee}
    summ.append(dict(**tag,**z,ever_above_band=bool(-z["max_dd"]>key[1]/100)))
    if out:
     daily.append(nav.rename_axis("date").reset_index().assign(**tag));ledger.append(tr.assign(**tag))
  for fee in (10,30,50):
   nav,tr=m.fixed(px.loc[start:],A,fee)
   tag=dict(period=period,variant="fixed_9_21_70",band=0,cost_bps=fee)
   summ.append(dict(**tag,**m.statistics(nav,tr),ever_above_band=None))
   if out:
    daily.append(nav.rename_axis("date").reset_index().assign(**tag));ledger.append(tr.assign(**tag))
 table=pd.DataFrame(picks)
 for s in summ:
  if s["cost_bps"]!=30:continue
  beg=2013 if s["period"]=="2013on" else 2016
  t=table.loc[(table.variant==s["variant"])&(table.band==s["band"])&(table.test_year>=beg)]
  print(s["period"],s["variant"],s["band"],*[round(100*s[k],2) for k in ("cagr","max_dd","worst3","annual_turnover")],
   "china0years",int((t.china==0).sum()),"years",len(t),"stocks",list(zip(t.test_year.tolist(),(100*(t.china+t.us)).round(3).tolist(),(100*t.china).round(3).tolist())))
 if out:
  out.mkdir(parents=True,exist_ok=False)
  (out/"report.json").write_text(json.dumps({
   "cutoff":END,"protocol":"Same asset inputs and score; each calendar year target is frozen from earlier observed complete calendar years and prior completed crises. No new country assets are included. Historical pseudo-out-of-sample, not untouched holdout. 2026 truncated on November 30. Annual stand-alone rows include initialization cost separately; continuous paths carry positions.",
   "specs":SPECS,"portfolio_count":len(weights),"grid_entries":{k:len(v) for k,v in specs.items()},"summary":summ},ensure_ascii=False,indent=2,allow_nan=False)+"\n")
  table.to_csv(out/"annual_choices.csv",index=False)
  pd.DataFrame(full_grid).to_csv(out/"2026_expanded_grid.csv",index=False)
  pd.concat(daily,ignore_index=True).to_csv(out/"daily.csv",index=False)
  pd.concat(ledger,ignore_index=True).to_csv(out/"trades.csv",index=False)

if __name__=="__main__":
 a=argparse.ArgumentParser();a.add_argument("--out",type=Path);main(a.parse_args().out)
