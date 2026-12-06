#!/usr/bin/env python3
"""korea_conduit regime 在位验证（方案 A 第一步）。

目标：确认"韩股半导体→全球科技→A股半导体"传导链当前是否在位，
而非简单拉长样本。核心用 60 日滚动相关性看近阶段稳定性。

数据：
  - 513310 中韩半导体ETF（新浪，代码已有，含三星/海力士代理）
  - 159995 芯片ETF（新浪，A股半导体代理）
  - SOXX 费城半导体ETF / IXIC 纳指（akshare 美股，若可用）
  - 国证A指 sz399317 日收益（系统基准，韩→全A 传导）

输出：
  - 各配对 60 日滚动相关：最新值 / 近120日均值 / 全样本均值 / 近120日最低
  - 韩→全A 的近期（近1年/近半年）IC，看原 korea 传导近端是否仍强
  - regime 判断：当前相关性是否维持高位稳定
"""
import sys, os, json
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from market_monitor.backtest_data import BacktestData

START = "2023-01-01"
END = "2026-07-31"
HORIZON = 5
OUT = ROOT / "data" / "korea_regime_health.json"

bd = BacktestData()

# ---- 1. 513310 代理 ----
ko = bd.series("kospi", force=True).copy()
ko["ret"] = ko["close"].astype(float).pct_change() * 100
ko = ko[(ko["date"] >= pd.to_datetime(START)) & (ko["date"] <= pd.to_datetime(END))]
ko = ko.sort_values("date").set_index("date")["ret"]

# ---- 2. A股半导体 159995 ----
def etf_sina(code):
    import akshare as ak
    df = ak.fund_etf_hist_sina(symbol=code)
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index()
    df["ret"] = df["close"].astype(float).pct_change() * 100
    return df["ret"]

series_list = {"513310": ko}
try:
    series_list["159995_Asemi"] = etf_sina("sz159995")
    print("[ok] 159995 芯片ETF 已加载")
except Exception as e:
    print(f"[warn] 159995 失败: {e}")

# ---- 3. 美股 SOXX / IXIC ----
def us_hist(sym):
    import akshare as ak
    df = None
    for fnname, kwargs in [("stock_us_daily", {"symbol": sym, "adjust": ""}),
                            ("stock_us_hist", {"symbol": sym, "period": "daily", "adjust": ""})]:
        try:
            f = getattr(ak, fnname)
            df = f(**kwargs)
            break
        except Exception as e:
            print(f"  [{fnname} for {sym} 失败: {e}]")
    if df is None or df.empty:
        raise RuntimeError(f"无法获取 {sym}")
    df = df.rename(columns={c: str(c).lower() for c in df.columns})
    if "date" not in df.columns:
        for c in df.columns:
            if "date" in str(c).lower() or "日期" in str(c):
                df = df.rename(columns={c: "date"}); break
    if "close" not in df.columns:
        for c in df.columns:
            if "close" in str(c).lower() or "收盘" in str(c):
                df = df.rename(columns={c: "close"}); break
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index()
    df["ret"] = df["close"].astype(float).pct_change() * 100
    return df["ret"]

for sym, key in [("SOXX", "SOXX"), ("IXIC", "IXIC")]:
    try:
        series_list[key] = us_hist(sym)
        print(f"[ok] {sym} 已加载")
    except Exception as e:
        print(f"[warn] {sym} 失败: {e}")

# ---- 4. 国证A指日收益（韩→全A 传导近端）----
fwd = bd.target_returns(START, END)
aidx = pd.Series(fwd.values, index=pd.to_datetime(fwd.index)).rename("Aindex_ret")
series_list["Aindex"] = aidx

# ---- 5. 对齐 ----
all_df = pd.DataFrame(series_list).dropna(how="any")
print(f"\n对齐交易日: {len(all_df)}  ({all_df.index.min().date()}~{all_df.index.max().date()})")
print(f"可用序列: {list(all_df.columns)}")

# ---- 6. 60日滚动相关 ----
def regime_report(a, b, w=60):
    c = a.rolling(w).corr(b)
    last = c.iloc[-1]
    rec120 = c.iloc[-120:]
    return {
        "last": round(float(last), 3),
        "mean_120d": round(float(rec120.mean()), 3),
        "min_120d": round(float(rec120.min()), 3),
        "mean_all": round(float(c.mean()), 3),
    }

results = {}
print("\n=== 60日滚动相关性（传导链健康度）===")
for key in ["159995_Asemi", "SOXX", "IXIC", "Aindex"]:
    if key in all_df.columns:
        r = regime_report(all_df["513310"], all_df[key])
        results[f"513310_vs_{key}"] = r
        print(f"  513310 vs {key:14s}: 最新 {r['last']:+.3f} | 近120日均 {r['mean_120d']:+.3f} "
              f"(最低 {r['min_120d']:+.3f}) | 全样本均 {r['mean_all']:+.3f}")

# 额外：全球→A股（SOXX vs 159995 / SOXX vs Aindex）看 A股是否跟全球科技
for a, b in [("SOXX", "159995_Asemi"), ("SOXX", "Aindex")]:
    if a in all_df.columns and b in all_df.columns:
        r = regime_report(all_df[a], all_df[b])
        results[f"{a}_vs_{b}"] = r
        print(f"  {a:5s} vs {b:14s}: 最新 {r['last']:+.3f} | 近120日均 {r['mean_120d']:+.3f} | 全样本均 {r['mean_all']:+.3f}")

# ---- 7. 韩→全A 近期 IC（原 korea 传导近端强度）----
def fwd_ret_5d(series_ret, idx):
    s = series_ret.reindex(idx)
    return s

aidx_full = pd.Series(fwd.values, index=pd.to_datetime(fwd.index))
cum = (1 + aidx_full / 100).rolling(HORIZON).apply(np.prod, raw=True) - 1
cum = cum.shift(-1) * 100
aligned = pd.DataFrame({"ret": all_df["513310"]})
aligned["fwd5"] = cum.reindex(aligned.index)
aligned = aligned.dropna()
def ic(a, b):
    m = np.isfinite(a) & np.isfinite(b)
    return float(np.corrcoef(a[m], b[m])[0, 1]), int(m.sum())
for label, cut in [("近1年", 365), ("近半年", 182), ("近3月", 90)]:
    mask = aligned.index >= (aligned.index.max() - pd.Timedelta(days=cut))
    icv, n = ic(aligned["ret"][mask].values, aligned["fwd5"][mask].values)
    results[f"korea_IC_{label}"] = {"ic": round(icv, 3), "n": n}
    print(f"\n  韩→全A IC {label}: IC={icv:+.3f} (n={n})")

# ---- 8. regime 判断 ----
ko_vs_semi = results.get("513310_vs_159995_Asemi", {})
ko_vs_soxx = results.get("513310_vs_SOXX", {})
ko_ic_1y = results.get("korea_IC_近1年", {}).get("ic")
inplace = (
    ko_vs_semi.get("mean_120d", -9) > 0.5
    and (ko_ic_1y or 0) > 0.1
)
if "SOXX" in all_df.columns:  # 有美股数据则要求全球维度也在位
    inplace = inplace and ko_vs_soxx.get("mean_120d", -9) > 0.5
results["regime_verdict"] = "IN_PLACE（传导链在位，可启用韩涨→偏多）" if inplace else "UNCERTAIN（需复核）"
print(f"\n=== regime 判断: {results['regime_verdict']} ===")

json.dump(results, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print(f"→ 结果已写入 {OUT}")
