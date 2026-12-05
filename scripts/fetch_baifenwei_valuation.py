#!/usr/bin/env python3
"""爬取百分位网站 (baifenwei.com) 指数历史估值百分位数据并做校验。

数据内嵌在页面 HTML 的 <script> 中（var d=[{...}, ...]），字段：
    date    周度采样日期
    pe_pct  PE 近10年滚动百分位（当时视角）
    pb_pct  PB 近10年滚动百分位
    ps_pct  PS 近10年滚动百分位
    point   指数收盘点位（可精确复现真实收盘价）

注意：本数据为「周度采样 + 百分位序列」，不含 PE/PB/PS 绝对值的历史序列。

用法：
    python3 scripts/fetch_baifenwei_valuation.py hs300
    python3 scripts/fetch_baifenwei_valuation.py hs300 --verify-csv data/history/csi300.csv

输出：
    data/history/baifenwei_{code}_valuation.csv
"""

import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data" / "history"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def fetch_html(code: str) -> str:
    url = "https://baifenwei.com/index/{}/".format(code)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8")


def parse_series(html: str) -> pd.DataFrame:
    match = re.search(r"var d=(\[.*?\]);", html, re.S)
    if not match:
        raise ValueError("未在页面中找到内嵌数据 var d=[...]，页面结构可能已变化")
    data = json.loads(match.group(1))
    frame = pd.DataFrame(data)
    frame["date"] = pd.to_datetime(frame["date"])
    frame = frame.sort_values("date").reset_index(drop=True)
    return frame


def verify(frame: pd.DataFrame, verify_csv: Path | None) -> None:
    print("【校验】数据完整性")
    print("  数据点: {}  日期范围: {} ~ {}".format(
        len(frame), frame.date.min().date(), frame.date.max().date()))
    print("  缺省值: {}".format(frame.isna().sum().sum()))
    if not frame.date.is_monotonic_increasing:
        print("  ⚠ 日期非单调递增")

    print("【校验】百分位范围")
    for col in ("pe_pct", "pb_pct", "ps_pct"):
        lo, hi = frame[col].min(), frame[col].max()
        out = ((frame[col] < 0) | (frame[col] > 100)).sum()
        print("  {}: min={:.1f} max={:.1f} 越界={}".format(col, lo, hi, out))

    if verify_csv:
        print("【校验】点位交叉校验 vs {}".format(verify_csv))
        ref = pd.read_csv(verify_csv, parse_dates=["date"])
        close_col = "close" if "close" in ref.columns else ref.columns[1]
        ref = ref[["date", close_col]].rename(columns={close_col: "ref_close"})
        merged = frame.merge(ref, on="date", how="inner")
        if merged.empty:
            print("  ⚠ 无重合日期，无法校验点位")
        else:
            merged["err"] = (merged["point"] - merged["ref_close"]).abs()
            merged["pct_err"] = merged["err"] / merged["ref_close"] * 100
            print("  可比日期: {} 最大偏差: {:.2f} 点 ({:.4f}%)".format(
                len(merged), merged["err"].max(), merged["pct_err"].max()))
            print("  偏差>0.1%样本: {}".format((merged["pct_err"] > 0.1).sum()))


def main() -> int:
    parser = argparse.ArgumentParser(description="爬取 baifenwei.com 指数估值百分位")
    parser.add_argument("code", help="指数代码，如 hs300")
    parser.add_argument("--verify-csv", type=Path, default=None,
                        help="本地日度收盘 CSV 用于点位交叉校验")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    html = fetch_html(args.code)
    frame = parse_series(html)
    verify(frame, args.verify_csv)

    out = args.output or DATA_DIR / "baifenwei_{}_valuation.csv".format(args.code)
    out.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(out, index=False)
    print("\n已保存: {}".format(out))
    print("字段: {}".format(list(frame.columns)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
