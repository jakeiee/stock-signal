"""
fetch_margin_long.py — 抓取更长历史的沪深两融余额（融资余额/两融余额）日度序列。

数据源：akshare 时间序列接口（比 East Money RPTA 的 500 天分页更全）
  - macro_china_market_margin_sh()  上交所，2010-03-31 起
  - macro_china_market_margin_sz()  深交所，2010 起
两所按交易日 outer-join，逐日求和得到沪深合计，缓存到
  data/history/margin_balance_long.csv

说明：
  - 该接口返回的是"融资余额""融资融券余额"等绝对值（元）。
  - 早期(2010)单位与近年可能不一致，但本脚本只取 >= START 之后的窗口
    （与系统其他信号样本 2020-2026 对齐），该窗口内单位一致。
  - 变化率类信号(rz_chg_*)对单位不敏感，可直接跨窗口比较。
"""
import os
import sys
import json
import time
import datetime as dt

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CACHE = os.path.join(ROOT, "data", "history", "margin_balance_long.csv")
START = "2019-01-01"   # 与系统其他信号样本窗口对齐
END = dt.date.today().strftime("%Y-%m-%d")


def _pull_one(fn_name):
    import akshare as ak
    fn = getattr(ak, fn_name)
    df = fn()
    df = df.rename(columns={
        "日期": "date",
        "融资买入额": "rz_buy",
        "融资余额": "rz_bal",
        "融券卖出量": "rq_sell_vol",
        "融券余量": "rq_vol",
        "融券余额": "rq_bal",
        "融资融券余额": "total_bal",
    })
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")
    return df[["rz_buy", "rz_bal", "rq_bal", "total_bal"]]


def fetch_long(use_cache=True):
    if use_cache and os.path.exists(CACHE):
        d = pd.read_csv(CACHE, parse_dates=["date"]).set_index("date").sort_index()
        if d.index.max() >= pd.Timestamp(END) - pd.Timedelta(days=5):
            print(f"[cache] 命中长历史缓存：{d.index.min().date()} ~ {d.index.max().date()} ({len(d)} 行)")
            return d
    import akshare as ak
    print("[fetch] 拉取上交所两融时间序列...")
    sse = _pull_one("macro_china_market_margin_sh")
    time.sleep(0.5)
    print("[fetch] 拉取深交所两融时间序列...")
    szse = _pull_one("macro_china_market_margin_sz")

    # outer join，逐日求和（某所缺失的极早日期用 0 补齐，后期窗口均两所齐全）
    comb = pd.DataFrame(index=sse.index.union(szse.index))
    for col in ["rz_buy", "rz_bal", "rq_bal", "total_bal"]:
        comb[col] = sse[col].add(szse[col], fill_value=0.0)
    # 记录两所各自余额，便于审计
    comb["rz_bal_sse"] = sse["rz_bal"]
    comb["rz_bal_szse"] = szse["rz_bal"]
    comb["total_bal_sse"] = sse["total_bal"]
    comb["total_bal_szse"] = szse["total_bal"]

    comb = comb.sort_index()
    comb = comb[comb.index >= pd.Timestamp(START)]
    comb = comb[comb.index <= pd.Timestamp(END)]
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    comb.reset_index().to_csv(CACHE, index=False)
    print(f"[fetch] 已合并并缓存：{comb.index.min().date()} ~ {comb.index.max().date()} ({len(comb)} 行) → {CACHE}")
    return comb


if __name__ == "__main__":
    d = fetch_long(use_cache="--no-cache" not in sys.argv)
    # 快速打印首尾，供人工核对
    print("\n=== 头部 ===")
    print(d.head(3))
    print("\n=== 尾部 ===")
    print(d.tail(3))
    print(f"\n合计融资余额最新值：{d['rz_bal'].iloc[-1]/1e12:.3f} 万亿元")
    print(f"合计两融余额最新值：{d['total_bal'].iloc[-1]/1e12:.3f} 万亿元")
