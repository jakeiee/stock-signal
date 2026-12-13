"""Static ETF implementation review on identical dates; no live orders."""
import argparse,sys,json
from pathlib import Path
import numpy as np
import pandas as pd

ROOT=Path(__file__).resolve().parents[1] if "__file__" in globals() else Path.cwd()
sys.path.insert(0,str(ROOT))
from scripts import research_portfolio_execution_probe as ex
from scripts import research_portfolio_frozen_ab as fa
from scripts import research_portfolio_stage2 as m

END="2026-11-30"
CASES={"15":(.075,.175),"20":(.09,.21),"25":(.12,.28)}
DEFENSE={"511010":{"sse5":1.},"511010_511020_half":{"sse5":.5,"active_5_10":.5}}
SHOCKS={"china":-.20,"us":-.25,"sse5":-.05,"active_5_10":-.07}

def get_data():
 q,cash,evt=ex.read(END)
 q=q.rename(columns={"bond3":"sse5"})
 evt=[(d,"sse5" if a=="bond3" else a,k,v,p) for d,a,k,v,p in evt]
 supplements,xevt=fa.read_supplements(END)
 q=q.join(supplements["active_5_10"].rename("active_5_10"),how="left")
 full=q.dropna()
 q=q.loc[full.index[0]:full.index[-1]]
 evt+=[x for x in xevt if x[1]=="active_5_10"]
 cash=cash.reindex(q.index); assert cash.notna().all()
 raw=pd.read_csv(ex.FOLDER/"513500_unit_nav.csv",parse_dates=["date"]).set_index("date")
 prem=(q.us/raw.unit_nav_cny.reindex(q.index)-1).dropna()
 assert (prem.abs()<.40).all()
 return q,cash,evt,prem

def simulate(quotes,cash_mark,events,weights,mode,cost,qdii_cost,delay):
 cols=list(quotes); xi={k:i for i,k in enumerate(cols)}; ui=xi["us"]
 want=np.array([weights.get(k,0) for k in cols])
 assert np.isclose(want.sum(),1)
 groups=[[xi["china"]],[xi["us"]],[xi["sse5"],xi["active_5_10"]]]
 full=quotes.dropna().index
 first=full[0]; q=quotes.loc[first:]
 quarter=set(full[~full.to_period("Q").duplicated()])
 months=set(q.groupby(q.index.to_period("M")).tail(1).index)
 following={d:(full[i+delay] if i+delay<len(full) else None) for i,d in enumerate(full)}
 shares=np.zeros(len(cols)); marks=np.full(len(cols),np.nan)
 m_cash=1.; prev=float(cash_mark.loc[first]); rec={}; keys=set()
 ev=sorted((d,a,k,v,p) for d,a,k,v,p in events if d>=first)
 i=0; log=[]; values=[]; pending=None; due=None
 for dt,row in q.iterrows():
  day_cash=float(cash_mark.loc[dt]);m_cash*=day_cash/prev;prev=day_cash
  while i<len(ev) and ev[i][0]<=dt:
   event,a,k,v,p=ev[i]; j=xi[a]
   if k=="split":shares[j]*=v;marks[j]/=v
   else:
    assert k=="dividend" and p>=event and v>0 and (event,a,p) not in keys
    keys.add((event,a,p));rec[p]=rec.get(p,0.)+v*shares[j]
   i+=1
  for d in [d for d in rec if d<=dt]:m_cash+=rec.pop(d)
  observed=row.to_numpy(dtype=float)
  marks=np.where(np.isfinite(observed),observed,marks)
  positions=shares*marks
  avail=float(positions.sum()+m_cash)
  can=dt in full
  if dt==first or (mode=="quarterly" and dt in quarter):
   if pending is None:
    pending=dt;due=dt if dt==first else following[dt]
  if mode=="band" and pending is not None and dt>pending and due is None and can:
   due=following[dt]
  if can and due is not None and dt>=due:
   current=positions/avail
   turnover=float(.5*(np.abs(want-current).sum()+m_cash/avail))
   trade_us=float(abs(want[ui]-current[ui]))
   fee=avail*(turnover*cost+trade_us*qdii_cost)/10000
   invested=avail-fee
   shares=want*invested/observed; m_cash=0.; avail=invested
   log.append({"date":dt,"signal_date":pending,"turnover":turnover,"qdii_trade_fraction":trade_us,
    "qdii_buy_fraction":float(max(want[ui]-current[ui],0.)),"fee":fee,
    **dict(zip(cols,want)),**{a+"_before":current[j] for j,a in enumerate(cols)}})
   pending=None;due=None
  if mode=="band" and dt in months and dt.day>=25 and pending is None:
   w=positions/avail if not log or log[-1]["date"]!=dt else want
   if max(abs(w[g].sum()-want[g].sum()) for g in groups)>.05+1e-12:
    pending=dt
  values.append(avail+sum(rec.values()))
 return pd.Series(values,index=q.index,name="nav"),pd.DataFrame(log)

def review(out):
 q,cash,events,prem=get_data()
 daily=[];logs=[];rows=[]; stress={}
 specs=[("quarterly",x,0,0) for x in (10,30,50)]+[("band",x,0,0) for x in (10,30,50)]+[
   ("quarterly",30,0,3),("band",30,0,2),("quarterly",30,100,0),("band",30,100,0),
   ("quarterly",30,100,3),("band",30,100,2)]
 yr=(q.index[-1]-q.index[0]).days/365.2425
 for band,(a,b) in CASES.items():
  for sleeve,mix in DEFENSE.items():
   w=fa.move_bond({"china":a,"us":b,"bond5":1-a-b},mix)
   stress[f"{band}_{sleeve}"]=float(sum(w[k]*SHOCKS[k] for k in w))
   for mode,cost,us_cost,delay in specs:
    nav,log=simulate(q,cash,events,w,mode,cost,us_cost,delay)
    if mode=="quarterly" and not us_cost and not delay:
     old,l=ex.ledger_run(q,cash,events,w,mode,cost)
     assert np.max(np.abs(old-nav))<1e-10 and np.allclose(l.fee,log.fee)
    assert (log.signal_date<=log.date).all() and (nav>0).all()
    if mode=="band":assert (log.signal_date.iloc[1:]<log.date.iloc[1:]).all()
    if delay and mode=="quarterly":assert (log.signal_date.iloc[1:]<log.date.iloc[1:]).all()
    ids=dict(band=band,bond_sleeve=sleeve,mode=mode,cost_bps=cost,extra_qdii_bps=us_cost,extra_common_sessions=delay)
    executed=prem.reindex(log.date)
    m_buy=log.qdii_buy_fraction.to_numpy()>1e-10
    filtered=executed[m_buy].dropna()
    rows.append(dict(**ids,**m.statistics(nav,log),trades=len(log),weights=w,
      qdii_buys=int(m_buy.sum()),yearly_us_traded=float(log.qdii_trade_fraction.sum()/yr),
      qdii_buy_median_observed_same_date_price_nav_gap=float(filtered.median()) if len(filtered) else None,
      qdii_buys_with_observation=len(filtered)))
    if out:
     daily.append(nav.rename_axis("date").reset_index().assign(**ids))
     logs.append(log.assign(**ids))
 gap={"n":len(prem),"quotes":int(q.us.notna().sum()),"median":float(prem.median()),"p95":float(prem.quantile(.95)),
      "above_2pct":float((prem>.02).mean()),"above_5pct":float((prem>.05).mean()),
      "largest":float(prem.max()),"largest_day":str(prem.idxmax().date()),
      "median_absolute_daily_change":float(prem.diff().abs().median())}
 report={"from":str(q.index[0].date()),"to":str(q.index[-1].date()),"quote_days":len(q),"common_days":len(q.dropna()),
    "rows":rows,"qdii_price_nav_gap":gap,"shock":{"one_step_leg_returns":SHOCKS,"weighted_drops":stress},
    "not_live":"Fractional shares and common close, no actual depth/tax/limits; delay uses common quote sessions; one-way basket turnover fee plus optional extra fee on full QDII traded notional; gap uses retrospective same-date NAV, not an instantaneous premium or an added execution cost."}
 print("PANEL",report["from"],report["to"],len(q),len(q.dropna()),gap,stress)
 for s in rows:
  if s["cost_bps"]!=30:continue
  d=[round(100*s[k],3) if s[k] is not None else None for k in ("cagr","max_dd","worst3","annual_turnover","qdii_buy_median_observed_same_date_price_nav_gap")]
  print(s["band"],s["bond_sleeve"],s["mode"],s["extra_qdii_bps"],s["extra_common_sessions"],*d,s["trades"],s["recovery_days"])
 if out:
  out.mkdir(parents=True,exist_ok=False)
  (out/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
  pd.concat(daily,ignore_index=True).to_csv(out/"daily.csv",index=False)
  pd.concat(logs,ignore_index=True).to_csv(out/"trades.csv",index=False)
 return report

if __name__=="__main__":
 a=argparse.ArgumentParser(description=__doc__);a.add_argument("--output",type=Path);s=a.parse_args()
 review(s.output)
