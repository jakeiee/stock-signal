"""Red low-vol valuation extension using the supplied Choice workbook."""
import argparse, json, hashlib, sys
from pathlib import Path
import numpy as np
import pandas as pd

ROOT=Path(__file__).resolve().parents[1] if "__file__" in globals() else Path.cwd()
sys.path.insert(0,str(ROOT))
from scripts import research_portfolio_valuation_stage as v, research_portfolio_stage2 as m
from data_access.market.choice_valuation import _validate

def run(path):
 raw=pd.read_excel(path); f=_validate(raw,"H30269.CSI").set_index("date").loc[:v.END]
 data=m.Data(ROOT,v.END);cal,allraw=data.collect()
 h=allraw["dividend"][0]
 official_price=v.levels(v.read("dividend_kdj_H30269.csv"),"close")
 price_match=pd.concat([official_price.rename("csi"),f.close.rename("choice")],axis=1,join="inner").dropna()
 match=float((price_match.csi-price_match.choice).abs().median())
 assert len(price_match)>1000 and match<.03
 bond=v.levels(v.read("cn10y.csv"),"yield10")
 rank=v.make_cn(f.pe,f.pb,bond)
 rank["Choice_ERP"]=1-v.pct_rank(v.month(f.erp))
 rates=v.month(f.erp).dropna().to_frame("choice").join((1/v.month(f.pe)-v.month(bond)/100).mul(100).rename("local")).dropna()
 rates_diff=float((rates.choice-rates.local).abs().median())
 ranks=[]
 for term in (3,5,10):
  o=v.opportunities(h,rank,term)
  for key in rank:
   for a,lo,hi in (("full",None,None),("fully_2020_to_2023","2020-01-01","2023-12-31"),("fully_2023_to_end","2023-01-01",None)):
    q=o
    if lo:q=q.loc[q.entry>=lo]
    if hi:q=q.loc[q.exit<=hi]
    s=v.summarize("H30269_ZZH20269",key,term,a,q)
    if a=="full":
     print(term,key,[s[x] for x in ("n","low_n","high_n","nonoverlap_cap","low","high","spread","start","last_entry")])
    ranks.append(s)
 # Same domestic equity budget; test redistribution between red and CSI300, not new risk.
 aligned=m.common(m.align(cal,allraw),(*m.BASE_KEYS,"dividend"))
 first=max((rank.PE.first_valid_index()+1).start_time,(rank.PB.first_valid_index()+1).start_time)
 quarter=m.quarter(aligned.index);px=aligned.loc[quarter[quarter>=first][0]:]
 basket={"china":.045,"dividend":.045,"us":.21,"bond5":.70}
 cases=[]
 for fee in (10,30,50):
  for k in ("static","PE","PB","ERP","PB_ERP","Choice_ERP"):
   s={}
   for d in m.quarter(px.index):
    r=rank[k].get(d.to_period("M")-1,np.nan) if k!="static" else np.nan
    bump=.02*(int(r<=.2)-int(r>=.8)) if np.isfinite(r) else 0
    s[d]={**basket,"china":.045-bump,"dividend":.045+bump}
   n,l=m.simulate(px,s,fee)
   a={"rule":k,"cost_bps":fee,"start":str(n.index[0].date()),"end":str(n.index[-1].date()),
       "n_tilted":int((l.dividend.round(6)!=.045).sum()),**m.statistics(n,l)}
   cases.append(a)
   if fee==30:print("PILOT",k,list(a[x] for x in ("start","cagr","max_dd","worst3","annual_turnover","n_tilted")))
 return dict(input_name=path.name,sha256=hashlib.sha256(path.read_bytes()).hexdigest(),as_of=str(v.END.date()),
   input_days=len(f), range=[str(f.index[0].date()),str(f.index[-1].date())],price_match_days=len(price_match),median_price_discrepancy=match,
   observed_valuation_months={k:int(v.month(f[k]).notna().sum()) for k in ("pe","pb","erp")},
   computed_vs_choice_erp_median_absolute_difference_pp=rates_diff,has_dividend_yield=any("股息率" in c for c in map(str,raw.columns)),
   return_series="ZZH20269 total return, not the Choice H30269 price series",summary=ranks,portfolio=cases)

if __name__=="__main__":
 p=argparse.ArgumentParser(description=__doc__)
 p.add_argument("file",type=Path);p.add_argument("--out",type=Path);a=p.parse_args()
 report=run(a.file)
 print("DATA", {k:v for k,v in report.items() if k not in ("summary","portfolio")})
 if a.out:
  a.out.mkdir(parents=True,exist_ok=False)
  (a.out/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
  pd.DataFrame(report["summary"]).to_csv(a.out/"factor_summary.csv",index=False)
