from pathlib import Path
import json,sys
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import research_portfolio_stage2 as m, research_portfolio_frozen_ab as fa, research_portfolio_execution_probe as e
root=Path(__file__).resolve().parents[1]; cut="2026-11-30"
f=m.Data(root,cut)
cal,raw=f.collect(); a=m.align(cal,raw)
base={"15":(.075,.175),"20":(.09,.21),"25":(.12,.28)}
costs=(10,30,50); rows=[]; daily=[]; trades=[]
def stats(panel,band,term,share,px,w,cost,runner):
 nav,log=runner(px,w,cost); s=m.statistics(nav,log)
 meta=dict(panel=panel,band=band,term=term,dividend_share_of_china=share,cost_bps=cost)
 rows.append(dict(**meta,from_date=nav.index[0].date().isoformat(),to_date=nav.index[-1].date().isoformat(),days=len(nav),weights=w,**s))
 if len(sys.argv)>1:
  daily.append(nav.rename_axis("date").reset_index().assign(**meta))
  trades.append(log.assign(**meta))
def weight(c,u,term,share):
 return {k:v for k,v in {"china":c*(1-share),"dividend":c*share,"us":u,term:1-c-u}.items() if v>0}
full=m.common(a,m.BASE_KEYS)
for panel,px in [("long",full),("dividend2013",m.common(a,(*m.BASE_KEYS,"dividend")))]:
 for b,(c,u) in base.items():
  for term in ("bond1","bond3","bond5"):
   for share in ((0.,) if panel=="long" else (0.,.25,.5)):
    for fee in costs:stats(panel,b,term,share,px,weight(c,u,term,share),fee,m.fixed)
q,cash,events=e.read(cut)
q=q.rename(columns={"bond3":"sse5"})
events=[(d,"sse5" if k=="bond3" else k,t,r,p) for d,k,t,r,p in events]
ex,more=fa.read_supplements(cut)
q=pd.concat([q,*[ex[k].rename(k) for k in ("active_5_10","sse10")]],axis=1).sort_index().loc[q.index[0]:q.index[-1]]
q=q.loc[q.dropna().index[0]:q.dropna().index[-1]]
cash=cash.reindex(q.index)
assert cash.notna().all()
def run_exec(px,w,cost):return e.ledger_run(px,cash,events+more,w,"quarterly",cost)
for b,(c,u) in base.items():
 for term in ("sse5","split_5_and_active","active_5_10","sse10"):
  for fee in costs:stats("etf_common",b,term,0.,q,fa.move_bond(weight(c,u,"bond5",0.),fa.DEFENSE[term]),fee,run_exec)
def row(panel,b,term,share=0.,cost=30):
 return next(x for x in rows if (x["panel"], x["band"], x["term"],x["dividend_share_of_china"],x["cost_bps"])==(panel,b,term,share,cost))
old=json.loads((root/"outputs/portfolio_research/frozen-ab-2026-11-30/report.json").read_text())
for b,k in [("20","A"),("25","B")]:
 for c in costs:
  for field in ("cagr","max_dd","worst3","recovery_days"):
   assert np.isclose(row("long",b,"bond5",cost=c)[field],old["index_results"]["full_2005"][str(c)][k][field])
def pct(x):return round(100*x,3) if x is not None else None
for r in rows:
 if r["cost_bps"]!=30: continue
 if r["panel"]=="dividend2013" and r["term"]!="bond5":continue
 print(r["panel"],r["band"],r["term"],r["dividend_share_of_china"],[pct(r[k]) for k in ("cagr","max_dd","worst3")],r["recovery_days"],{k:pct(v["max_dd"]) for k,v in r["stress"].items()},r["from_date"],r["to_date"],r["n_roll3"])
print("cost sensitivity retained rankings",[(fee,[(b, pct(row("long",b,"bond3",cost=fee)["max_dd"]),pct(row("long",b,"bond5",cost=fee)["max_dd"]),pct(row("long",b,"bond3",cost=fee)["cagr"]),pct(row("long",b,"bond5",cost=fee)["cagr"])) for b in base]) for fee in costs])
if len(sys.argv)>1:
 out=Path(sys.argv[1]);out.mkdir(parents=True,exist_ok=False)
 (out/"report.json").write_text(json.dumps({"protocol":"Historical fixed allocations; index and price execution panels separate; first common session each quarter; fee per modeled one-way turnover; same dates within panels, 2013 dividend joint sample is not independent of long panel; ETF price does not model depth, trade restrictions, or spreads; no live orders.","inputs":f.manifest,"cases":rows},ensure_ascii=False,indent=2,allow_nan=False)+"\n")
 pd.concat(daily,ignore_index=True).to_csv(out/"daily.csv",index=False)
 pd.concat(trades,ignore_index=True).to_csv(out/"trades.csv",index=False)
print("CHECKED",len(rows))
