"""Historical condition tests and a frozen CSI300 tilt pilot; not a live rule."""
from pathlib import Path
import argparse, hashlib, json, sys
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

ROOT=Path(__file__).resolve().parents[1] if "__file__" in globals() else Path.cwd()
sys.path.insert(0,str(ROOT))
from scripts import research_portfolio_stage2 as m
from data_access.market.choice_valuation import fetch_choice_valuation_history
from data_access.market.shiller_api import _download_ie_data, _parse_ie_data

END=pd.Timestamp("2026-11-30")
H=ROOT/"data/history"
FACTORS_CN=("PE","PB","ERP","PE_PB","PB_ERP")
FACTORS_US=("PE_lagged","CAPE","ERP_lagged","PE_CAPE")
BASE={"china":.09,"us":.21,"bond5":.70}
STATS=[]

def levels(frame,col):
 return pd.to_numeric(frame[col],errors="coerce").replace([np.inf,-np.inf],np.nan).dropna().sort_index().loc[:END]

def read(p,key="date"):
 x=pd.read_csv(H/p);x[key]=pd.to_datetime(x[key]);return x.set_index(key).sort_index().loc[:END]

def month(x):
 if len(x)==0: return x
 y=x.copy();y.index=y.index.to_period("M")
 return y.groupby(level=0).last().reindex(pd.period_range(y.index.min(),y.index.max(),freq="M"))

def pct_rank(x):
 def explicit(v):
  return (np.sum(v[:-1]<v[-1])+0.5*np.sum(v[:-1]==v[-1]))/60
 return x.rolling(61,min_periods=61).apply(explicit,raw=True)

def make_cn(pe,pb,yield10):
 pe=month(pe.where(pe>0));pb=month(pb.where(pb>0))
 pe,pb=pe.align(pb,join="outer");rate=month(yield10).reindex(pe.index)/100
 v=pd.DataFrame({"PE":pct_rank(pe),"PB":pct_rank(pb),"ERP":1-pct_rank(1/pe-rate)})
 v["PE_PB"]=(v.PE+v.PB)/2; v["PB_ERP"]=(v.PB+v.ERP)/2
 return v

def get_csi500(online):
 local=pd.DataFrame(json.loads((ROOT/"data/csi_tr_cache/H00905.json").read_text()))
 local["date"]=pd.to_datetime(local.tradeDate,format="%Y%m%d")
 baseline=levels(local.set_index("date"),"close")
 if not online: return baseline,"project CSI H00905 cached"
 url="https://www.csindex.com.cn/csindex-home/perf/index-perf"
 def year(y):
  p={"indexCode":"H00905","startDate":f"{y}0101","endDate":f"{y}1231"}
  response=requests.get(url,params=p,headers={"Referer":"https://www.csindex.com.cn/","User-Agent":"Mozilla/5.0"},timeout=10)
  response.raise_for_status();return response.json()["data"]
 try:
  with ThreadPoolExecutor(3) as jobs:
   d=pd.DataFrame([a for b in jobs.map(year,range(2007,2016)) for a in b])
  d["date"]=pd.to_datetime(d.tradeDate,format="%Y%m%d")
  # Jan 1 is a vendor anchor, not a trade session.
  d=d.loc[~((d.date.dt.month==1)&(d.date.dt.day==1))]
  s=levels(d.set_index("date"),"close")
  common=s.index.intersection(baseline.index)
  assert s.index.is_unique and len(common)>=200
  assert np.max(np.abs(s.loc[common]-baseline.loc[common]))<.011
  assert min(len(s.loc[str(y)]) for y in range(2007,2016))>=200
  return pd.concat([s.loc[s.index<baseline.index[0]],baseline]),"official CSI H00905 extended plus overlapping verified cache"
 except Exception as error:
  print("CSI500 extension unavailable",type(error).__name__,str(error)[:160]); return baseline,"project CSI H00905 cached"

def get_chinext(online):
 if not online:return None
 url="https://hq.cnindex.com.cn/market/market/getIndexDailyData"
 def year(y):
  q=requests.get(url,params={"indexCode":"399606","startDate":f"{y}-01-01","endDate":f"{y}-12-31"},
    headers={"Referer":"https://www.cnindex.com.cn/","User-Agent":"Mozilla/5.0"},timeout=10)
  q.raise_for_status();d=q.json()["data"]
  assert d["indexCode"]=="399606" and "TRI" in d["indexEName"]
  assert d["item"][5]=="close"
  return [(r[0],r[5]) for r in d["data"]]
 try:
  with ThreadPoolExecutor(3) as jobs:
   a=pd.DataFrame([r for ys in jobs.map(year,range(2010,2027)) for r in ys],columns=["t","close"])
  a["date"]=pd.to_datetime(a.t,unit="ms",utc=True).dt.tz_convert("Asia/Shanghai").dt.tz_localize(None).dt.normalize()
  x=levels(a.set_index("date"),"close")
  assert x.index.is_unique and x.index[0].year==2010 and x.index[-1]==END
  assert min(len(x.loc[str(y)]) for y in range(2011,2027))>=200
  print("ChiNext official",len(x),x.index[0],x.index[-1],hashlib.sha256(x.to_csv().encode()).hexdigest())
  return x
 except Exception as e:
  print("ChiNext official unavailable",type(e).__name__,str(e)[:160]);return None

def get_us(online,us):
 if not online:return None
 try:
  raw=_download_ie_data()
  print("Shiller sha256",hashlib.sha256(raw).hexdigest())
  d=pd.DataFrame(_parse_ie_data(raw));d.date=pd.to_datetime(d.date);d=month(d.set_index("date"))
  def calculate(lag):
   peg=d.sp500/d.earnings.shift(lag).where(d.earnings.shift(lag)>0)
   v=pd.DataFrame({"PE_lagged":pct_rank(peg),"CAPE":pct_rank(d.cape),
     "ERP_lagged":1-pct_rank(1/peg-d.gs10/100)})
   v["PE_CAPE"]=(v.PE_lagged+v.CAPE)/2
   return v.shift(1) # one extra full month; does not remove historical data revisions
  return calculate(4),calculate(6)
 except Exception as error:
  print("Shiller unavailable",type(error).__name__,str(error)[:160]);return None

def opportunities(price,signals,years):
 s=price.loc[:END].dropna()
 assert s.index.is_unique and (s>0).all()
 entry=s.groupby(s.index.to_period("M")).head(1)
 if entry.index[0].day>8:entry=entry.iloc[1:]
 dates=pd.Series(entry.index,index=entry.index.to_period("M"))
 val=pd.Series(entry.to_numpy(),index=dates.index)
 a=signals.copy(); periods=a.index+1
 a["entry"]=dates.reindex(periods).array
 a["exit"]=dates.reindex(periods+years*12).array
 a["y"]=(val.reindex(periods+years*12).to_numpy()/val.reindex(periods).to_numpy())**(1/years)-1
 return a.dropna(subset=["entry","exit","y"])

def disjoint(a):
 n=0; until=pd.Timestamp.min
 for r in a.sort_values("exit").itertuples():
  if r.entry>=until: n+=1; until=r.exit
 return n

def summarize(idx,fac,term,scope,a):
 a=a[[fac,"entry","exit","y"]].dropna()
 lo=a.loc[a[fac]<=.2];hi=a.loc[a[fac]>=.8]
 corr=a[fac].rank().corr(a.y.rank()) if len(a)>=3 else np.nan
 out={"index":idx,"factor":fac,"years":term,"scope":scope,"n":len(a),
    "low_n":len(lo),"high_n":len(hi),"nonoverlap_cap":disjoint(a),
    "low_nonoverlap_cap":disjoint(lo),"high_nonoverlap_cap":disjoint(hi),
    "low":float(lo.y.median()) if len(lo) else None,
    "high":float(hi.y.median()) if len(hi) else None,
    "spread":float(lo.y.median()-hi.y.median()) if len(lo) and len(hi) else None,
    "rank_corr":float(corr) if np.isfinite(corr) else None,
    "start":str(a.entry.min().date()) if len(a) else None,
    "last_entry":str(a.entry.max().date()) if len(a) else None}
 STATS.append(out)
 return out

def pilot(px,ranks):
 def schedule(q,key,up=.02):
  def weight(dt):
   r=ranks[key].get(dt.to_period("M")-1,np.nan)
   bump=up*(int(r<=.2)-int(r>=.8)) if np.isfinite(r) else 0
   return {**BASE,"china":BASE["china"]+bump,"us":BASE["us"]-bump}
  return {d:weight(d) for d in q}
 q=m.quarter(px.index)
 strategies={"static":dict.fromkeys(q,BASE),"PB_fixed":schedule(q,"PB"),
             "PB_inverse_placebo":schedule(q,"PB",-.02)}
 for key in ("PE","ERP","PE_PB","PB_ERP"): strategies[key+"_fixed"]=schedule(q,key)
 results=[]; calendars={}
 # One fixed, protocol-defined hypothesis (PB, 2 percentage points). The others are descriptive comparisons.
 for name,panel in [("full_since_signal",px),("after2015",px.loc["2016":]),("after2020",px.loc["2021":])]:
  ds=m.quarter(panel.index)
  for cost in (10,30,50):
   for k,s in strategies.items():
    z={d:s[d] for d in ds}
    nav,ledger=m.simulate(panel,z,cost)
    results.append(dict(panel=name,rule=k,cost_bps=cost,start=str(panel.index[0].date()),end=str(panel.index[-1].date()),
      n_tilted=int((ledger.china.round(8)!=BASE["china"]).sum()),**m.statistics(nav,ledger)))
     # A distinct preregistered-style protocol, run mechanically and reported as no fresh holdout.
 yearly={}
 for year in range(2016,2027):
  train=px.loc[str(year-5):str(year-1)]
  ticks=m.quarter(train.index)
  assert len(ticks)==20 and train.index[-1].year==year-1
  def marks(k):
   n,l=m.simulate(train,{d:strategies[k][d] for d in ticks},30)
   return m.statistics(n,l),int((l.china.round(8)!=BASE["china"]).sum())
  anchor,_=marks("static")
  scores=[]
  for k in ("PB_fixed","PE_fixed","ERP_fixed","PE_PB_fixed","PB_ERP_fixed"):
   z,n=marks(k)
   if n>=4 and z["cagr"]>=anchor["cagr"]+.001 and z["max_dd"]>=anchor["max_dd"]-.0015:
    scores.append((z["cagr"]-anchor["cagr"],k))
  yearly[year]=max(scores)[1] if scores else "static"
 walk=px.loc["2016":]
 for cost in (10,30,50):
  for rule,s in (("static",{d:BASE for d in m.quarter(walk.index)}),
    ("annual_walk_forward",{d:strategies[yearly[d.year]][d] for d in m.quarter(walk.index)})):
   nav,ledger=m.simulate(walk,s,cost)
   results.append(dict(panel="walk2016",rule=rule,cost_bps=cost,start=str(walk.index[0].date()),end=str(walk.index[-1].date()),
    n_tilted=int((ledger.china.round(8)!=BASE["china"]).sum()), annual_selection=yearly if rule!="static" else None,**m.statistics(nav,ledger)))
 return results

def run(online):
 STATS.clear()
 x=pd.Series(np.arange(62,dtype=float))
 assert pd.isna(pct_rank(x).iloc[59]) and pct_rank(x).iloc[60]==1.
 flat=pd.Series(np.ones(62)); assert pct_rank(flat).iloc[-1]==.5
 val=fetch_choice_valuation_history("H00300.CSI",import_dir=ROOT/"data/choice_import")
 assert val["total_return"]
 f=val["df"].set_index("date").sort_index().loc[:END]
 bond=levels(read("cn10y.csv"),"yield10")
 cn=make_cn(f.pe,f.pb,bond)
 x5,src500=get_csi500(online)
 p5=levels(read("legu_zz500_pe.csv","日期"),"滚动市盈率")
 b5=levels(read("legu_zz500_pb.csv","日期"),"市净率")
 a={"CSI300":(levels(f,"close"),cn,FACTORS_CN),"CSI500":(x5,make_cn(p5,b5,bond),FACTORS_CN)}
 cy=read("valuation/399006.SZ/history.csv")
 xc=get_chinext(online)
 if xc is not None:
  a["ChiNext_399606"]=(xc,make_cn(cy.pe,cy.pb,bond),FACTORS_CN)
 elif (H/"fund_total_value/159915/history.csv").exists():
  a["ChiNext_ETF_NAV_proxy"]=(levels(read("fund_total_value/159915/history.csv"),"close"),make_cn(cy.pe,cy.pb,bond),FACTORS_CN)
 redfile=H/"valuation/H30269.CSI/history.csv"
 if redfile.exists():
  rd=read("valuation/H30269.CSI/history.csv")
  rr=make_cn(rd.pe,rd.pb,bond)
  if "dividend_yield" in rd:
   rr["DY"]=1-pct_rank(month(rd.dividend_yield.where(rd.dividend_yield>0)))
  a["Red_Low_Volatility"]=(levels(read("index_total_return/ZZH20269/history.csv"),"close"),rr,tuple(rr.columns))
 us=read("us_total_return/spy_qqq_dia_usdcny.csv")
 uv=get_us(online,us)
 if uv is not None:
  spot=levels(us,"sp500")
  us_rmb=spot*m.asof(levels(us,"usdcny"),spot.index,True,12).value
  a["SP500_SPY_RMB_lag4"]=(us_rmb,uv[0],FACTORS_US)
  a["SP500_SPY_RMB_lag6"]=(us_rmb,uv[1],FACTORS_US)
 for term in (3,5,10):
  opp={k:opportunities(p,v,term) for k,(p,v,facs) in a.items()}
  domestic=("CSI300","CSI500")
  both=opp[domestic[0]].dropna(subset=list(FACTORS_CN)).index.intersection(opp[domestic[1]].dropna(subset=list(FACTORS_CN)).index)
  for k,(p,v,facs) in a.items():
   o=opp[k]
   for fac in facs:
    rr=summarize(k,fac,term,"native",o)
    withins=[]
    for label,start,end in (("through2014",None,"2014-12-31"),("2015to2020","2015-01-01","2020-12-31"),("from2021","2021-01-01",None)):
     y=o
     if start:y=y.loc[y.entry>=start]
     if end:y=y.loc[y.exit<=end]
     withins.append(summarize(k,fac,term,label,y))
    if k in domestic:summarize(k,fac,term,"matched_CSI300_500",o.loc[both])
    print(k,term,fac,rr["n"],rr["low_n"],rr["high_n"],rr["nonoverlap_cap"],rr["start"],rr["last_entry"], [round(100*rr[z],2) if rr[z] is not None else None for z in ("low","high","spread")],[(z["scope"],z["low_n"],z["high_n"],round(100*z["spread"],2) if z["spread"] is not None else None) for z in withins])
 # Same calendar/same starting capital for every rule; no production model imported or changed.
 fd=m.Data(ROOT,END); cal,raw=fd.collect(); px=m.common(m.align(cal,raw),m.BASE_KEYS)
 first=(cn.PB.first_valid_index()+1).start_time
 first_quarter=m.quarter(px.index)
 px=px.loc[first_quarter[first_quarter>=first][0]:]
 pr=pilot(px,cn)
 for s in pr:
  if s["cost_bps"]==30:
   print("PILOT",s["panel"],s["rule"],s["start"],[round(100*s[x],3) for x in ("cagr","max_dd","worst3","annual_turnover")],s["n_tilted"],s.get("annual_selection"))
 return {"protocol":"Latest revised histories; monthly past-60 empirical percentiles exclude signal month from reference; first close of next month on local return calendar, exit first close exact horizon later; no overlapping-window independence presumed. China compare exact signal anchor months for CSI300/500. US Shiller revised, earnings 4 or 6 months lag plus one extra signal month; CNY SPY adjusted proxy; exploratory, not as originally published. ChiNext uses official 399606 if history validates, else 159915 cumulative NAV explicitly labeled. Pilot weights fixed before simulation within this research run, no cutoff optimization, no live trades; result is historical not a pristine holdout.", "csi500_source":src500,"index_level_hashes":{k:hashlib.sha256(p.to_csv().encode()).hexdigest() for k,(p,v,facs) in a.items()},"red_low_vol":"Paired to supplied historical valuations." if "Red_Low_Volatility" in a else "Missing contiguous PE/PB/dividend yield as observed by month, despite ZZH20269 total-return input.", "summary":STATS,"pilot":pr}

if __name__=="__main__":
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument("--offline",action="store_true")
 parser.add_argument("--out",type=Path)
 args=parser.parse_args()
 r=run(not args.offline)
 if args.out:
  args.out.mkdir(parents=True,exist_ok=False)
  (args.out/"report.json").write_text(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
  pd.DataFrame(r["summary"]).to_csv(args.out/"factor_summary.csv",index=False)
