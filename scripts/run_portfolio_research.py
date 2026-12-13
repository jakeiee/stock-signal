#!/usr/bin/env python3
"""Run offline research from a recorded stock-signal data snapshot."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from backtesting.portfolio.research_walk_forward import (
    ASSET, COSTS, constant, metrics, quarter_dates, role_candidates, simulate,
    walk_forward,
)
from market_monitor.investment.model_portfolios import ASSETS, RECOMMENDED_CANDIDATE

BASE = dict(RECOMMENDED_CANDIDATE)

STRESS = {"2015_a_share": ("2015-06-12", "2016-01-29"),
          "2018_a_share": ("2018-01-02", "2018-12-31"),
          "covid_2020": ("2020-02-19", "2020-04-30"),
          "2022_joint_selloff": ("2022-01-01", "2022-12-31"),
          "2024_china_rebound": ("2024-09-24", "2024-11-29")}
# Compare role substitutions on the identical candidate and intersection within each group.
SUBSTITUTES = {
    "red_low_vol": {"csi_dividend":"515080","sse_dividend":"510880","dividend_low_vol_50":"515450"},
    "csi300": {"csi500":"510500","csi1000":"512100"},
    "sp500_cny": {"dow_jones":"513400"},
    "government_bond": {"government_bond_10y":"511260"},
}


def cagr_diff(a,b): return a["cagr"]-b["cagr"]


class Snapshot:
    def __init__(self, root, cutoff):
        self.root, self.cutoff, self.manifest = root, cutoff, {}
        self.used = {}

    def csv(self, name, date="date"):
        key=(name,date)
        if key in self.used:return self.used[key].copy()
        p=self.root/name
        data=pd.read_csv(p)
        data[date]=pd.to_datetime(data[date],format="mixed",errors="raise")
        data=data.set_index(date).sort_index().loc[:self.cutoff]
        if data.empty or not data.index.is_unique:
            raise ValueError(f"{name}: empty or duplicate dates")
        self.manifest[name]={"sha256_entire_file":hashlib.sha256(p.read_bytes()).hexdigest(),
                             "first":str(data.index[0].date()),"last":str(data.index[-1].date()),
                             "rows_through_cutoff":len(data)}
        self.used[key]=data
        return data.copy()

    def fund(self, code):
        return self.csv(f"fund_total_value/{code}/history.csv").close

    def signal(self):
        path="valuation/000300.SH/history.csv"
        erp_path="legu_hs300_ebs.csv"
        if not all((self.root/file).is_file() for file in (path,erp_path)):
            return lambda _:None
        v=self.csv(path).loc[:,["pe","pb"]].where(lambda f:f>0)
        erp=self.csv(erp_path,"日期")["股债利差"]
        v["erp"]=erp.reindex(v.index,method="ffill",tolerance=pd.Timedelta(days=8))
        v.index=v.index.to_period("M")
        v=v.groupby(level=0).tail(1).reindex(pd.period_range(v.index.min(),v.index.max(),freq="M"))
        r=v.rolling(60,min_periods=60).apply(lambda x:np.mean(x<=x[-1]),raw=True)
        def at(date):
            row=r.reindex([date.to_period("M")-1]).iloc[0]
            if row.isna().any():return None
            val=(row.pe+row.pb)/2
            if val<=.20 and row.erp>=.80:return 1
            if val>=.80 or row.erp<=.20:return -1
            return 0
        return at


def panel(prices, cash_rate):
    x=pd.concat(prices,axis=1,join="inner").dropna().sort_index()
    if len(x)<2:raise ValueError("not enough common observations")
    x["CASH"]=(1+cash_rate)**((x.index-x.index[0]).days/365.2425)
    return x.loc[:,list(ASSET)]


def proxy_prices(snap, live):
    result=dict(live)
    red=live["red_low_vol"]
    tri=snap.csv("index_total_return/ZZH20269/history.csv").close
    # Anchor on same date, without estimating and backfilling ex-post tracking drag.
    start=red.index[0]
    if start not in tri.index:
        raise ValueError("red-low-vol total-return series lacks exact splice date")
    result["red_low_vol"]=pd.concat([tri.loc[tri.index<start]*red.loc[start]/tri.loc[start],red])
    return result


def segment_drawdowns(nav):
    out={}
    for name,(start,end) in STRESS.items():
        x=nav.loc[start:end]
        if len(x) < 15 or (x.index[-1]-x.index[0]).days<.8*(pd.Timestamp(end)-pd.Timestamp(start)).days:
            continue
        # Use mark immediately before the stress period where already invested.
        before=nav.loc[nav.index<x.index[0]]
        ref=before.iloc[-1] if len(before) else x.iloc[0]
        p=x.cummax().clip(lower=ref)
        out[name]={"return":float(x.iloc[-1]/ref-1),"max_drawdown":float((x/p-1).min())}
    return out


def collect(prices, schedules, costs, layer, slice_key, paths):
    rows={}
    a=next(iter(schedules.values())).index[0]
    x=prices.loc[a:]
    for cost in costs:
        bucket={}
        for name,target in schedules.items():
            y,log=simulate(x,target,cost)
            row=metrics(y,log)
            row.update({"stress":segment_drawdowns(y)})
            if name.startswith("rolling_risk_"):
                row["exceeds_drawdown_research_band"]=(-row["max_drawdown"]>int(name.rsplit("_",1)[-1])/100)
            bucket[name]=row
            ident={"layer":layer,"sample":slice_key,"strategy":name,"cost_bps":cost}
            paths["daily"].append(y.rename("nav").rename_axis("date").reset_index().assign(**ident))
            paths["trades"].append(log.rename_axis("date").reset_index().assign(**ident))
        base=bucket.get("current_eight",bucket.get("rolling_risk_25"))
        if base:
            for row in bucket.values():row["cagr_delta_vs_reference"]=cagr_diff(row,base)
        rows[str(cost)]=bucket
    return {"start":str(x.index[0].date()),"end":str(x.index[-1].date()),"sessions":len(x),"metrics":rows}


def replace_price(base, old, new):
    return {**base,old:new}


def complete_years(first,last):
    return [y for y in range(first.year,last.year+1)
            if first<=pd.Timestamp(y,1,15) and last>=pd.Timestamp(y,12,26)]


def role_pairs(row):
    comps={"nasdaq_when_chinext_present":("current_eight","no_nasdaq"),
           "nasdaq_without_chinext":("no_chinext","no_satellites"),
           "chinext_when_nasdaq_present":("current_eight","no_chinext"),
           "chinext_without_nasdaq":("no_nasdaq","no_satellites"),
           "red_low_vol_without_satellites":("no_satellites","simple_broad")}
    return {name:{"cagr_delta":row[a]["cagr"]-row[b]["cagr"],
                  "max_drawdown_delta":row[a]["max_drawdown"]-row[b]["max_drawdown"]}
            for name,(a,b) in comps.items()}


def run(args):
    snap=Snapshot(args.data_root,pd.Timestamp(args.as_of))
    live={asset:snap.fund(ASSETS[asset]) for asset in ASSET if asset!="CASH"}
    layers={"live_nav_proxy":live}
    if (args.data_root/"index_total_return/ZZH20269/history.csv").is_file():
        layers["extended_red_tr_splice"]=proxy_prices(snap,live)
    files={"daily":[],"trades":[]}
    result={"protocol":{"cash_rate_assumption":args.cash_rate,"cost_bps":list(COSTS),
        "as_of":args.as_of,"training_complete_calendar_years":5,
        "selection_cost_bps":30,"risk_bands_are_research_not_promises":[.20,.25,.30],
        "score":"gate on training max drawdown; within 20 annualized bp of best training p10 rolling 3y, prefer fewer holdings, lower turnover, higher CAGR",
        "selection":"predeclare roles/grid; choose role at 65% stocks, then grid, each year using only prices through prior year; report all outer folds",
        "nav_limitation":"ETF cumulative NAV is an indicative distribution-inclusive series, not a reinvested execution price, fee/discount/tax or depth simulation; costs are assumptions",
        "execution_data_ready":False,
        "execution_data_missing":"Synchronized executable ETF prices and corporate actions, market spreads or an explicitly validated execution proxy",
        "proxy_limitation":"Extended sample replaces only pre-inception red-low-vol with same-day anchored total-return; no retrospective ETF tracking drag; overlaps live sample and is not independent",
        "report_limits":"Historical retrospective walk-forward, not an untouched holdout; not every risk shock is in the sample. 3y monthly windows overlap. Recovery uses common NAV dates.",
        "overlay":"25% lane only. Valuation: CSI300 monthly PB/PE + ERP 20/80, lag one completed month, maximum 20% relative tilt; funded within China dividend/SP500 equity. Volatility: trailing 252 common returns equity-sleeve target 20%, 75–100% equity multiplier, remainder cash; comparison uses a constant multiplier estimated from past training quarters. No combined overlay or production change.",
        "allocation_if_no_candidate":"fall back to current research benchmark and record failure (not a risk-limit pass).",
        "initial_cost":"Each comparison enters from cash and includes opening turnover. Later paths continue across years without restarting."
        },"status":"research_only","layers":{},"proxy_substitutions":{}}
    at=snap.signal()
    for layer,prices in layers.items():
        frame=panel(prices,args.cash_rate)
        q=quarter_dates(frame.index)
        studies={k:constant(q,w) for k,w in role_candidates(BASE).items()}
        main=collect(frame,studies,COSTS,layer,"role_full",files)
        main["paired_role_effects"]={c:role_pairs(v) for c,v in main["metrics"].items()}
        targets,folds,coverage=walk_forward(frame,at,BASE)
        item={"role_screen":main,"folds":folds,"valuation_signal_coverage":coverage}
        if targets:
            t=targets["rolling_risk_25"].index
            fixed={k:constant(t,w) for k,w in role_candidates(BASE).items()}
            wf=collect(frame,{**fixed,**targets},COSTS,layer,"outer",files)
            wf["full_calendar_years"]=complete_years(pd.Timestamp(wf["start"]),pd.Timestamp(wf["end"]))
            wf["paired_role_effects"]={c:role_pairs(v) for c,v in wf["metrics"].items()}
            wf["overlays_vs_25"]={}
            for c,m in wf["metrics"].items():
                wf["overlays_vs_25"][c]={k:{"vs_rolling_risk_25_cagr":cagr_diff(m[k],m["rolling_risk_25"]),
                    "vs_exposure_control_cagr":cagr_diff(m[k],m["train_matched_equity"]) if k=="volatility" else None,
                    "max_drawdown_delta":m[k]["max_drawdown"]-m["rolling_risk_25"]["max_drawdown"]}
                    for k in ("valuation","volatility")}
            item["outer"]=wf
        result["layers"][layer]=item
    for asset,alternatives in SUBSTITUTES.items():
        available={n:snap.fund(c) for n,c in alternatives.items()
                   if (args.data_root/f"fund_total_value/{c}/history.csv").is_file()}
        missing=sorted(set(alternatives)-set(available))
        row={"excluded_missing_cache":missing,"fixed_weight":BASE[asset],"role_preserved":True}
        if available:
            common=pd.concat({**live,**available},axis=1,join="inner").dropna().index
            reports={}
            for name,series in {"base":live[asset],**available}.items():
                frame=panel(replace_price(live,asset,series),args.cash_rate).reindex(common)
                report=collect(frame,{name:constant(quarter_dates(frame.index),BASE)},COSTS,
                               "live_nav_proxy",f"substitute_{asset}",files)
                reports[name]=report
            for name,rep in reports.items():
                for c,m in rep["metrics"].items():
                    m[name]["cagr_delta_vs_same_dates_base"]=cagr_diff(m[name],reports["base"]["metrics"][c]["base"])
            row["reports"]=reports
        result["proxy_substitutions"][asset]=row
    result["input_manifest"]=snap.manifest
    args.output.mkdir(parents=True,exist_ok=False)
    for kind,rows in files.items():
        pd.concat(rows,ignore_index=True).to_csv(args.output/f"{kind}.csv",index=False)
    (args.output/"report.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
    return result


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-root",type=Path,default=ROOT/"data/history")
    p.add_argument("--as-of",required=True,help="snapshot cutoff YYYY-MM-DD")
    p.add_argument("--cash-rate",default=.015,type=float,help="scenario assumption, not a historical cash series")
    p.add_argument("--output",type=Path,required=True,help="new directory only")
    args=p.parse_args(argv)
    if not np.isfinite(args.cash_rate) or args.cash_rate<=-1:p.error("cash rate must be finite and greater than -1")
    if args.output.exists():p.error("output must be a new directory")
    r=run(args)
    for name,row in r["layers"].items():
        s=row["role_screen"]
        print(f"{name}: {s['start']}..{s['end']} ({s['sessions']} common sessions)")
        if "outer" not in row:
            print("  insufficient strictly prior full training years");continue
        o=row["outer"]
        print(f"  outer: {o['start']}..{o['end']}")
        for k,m in o["metrics"]["30"].items():
            print(f"  {k:22s} CAGR {m['cagr']:7.2%} DD {m['max_drawdown']:7.2%}")
    print(args.output)


if __name__=="__main__":
    main()
