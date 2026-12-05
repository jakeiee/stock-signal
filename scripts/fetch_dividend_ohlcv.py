#!/usr/bin/env python3
"""
三只红利指数（H30269/931468/931446）中证官网全量 OHLC 抓取 + 本地缓存。

特点：
  - 对中证官网 WAF 限流做探测：未解封前每 3 分钟探测一次，不硬撞。
  - 解封后分块抓取（每段约 4 年），每请求间隔 3 秒，写盘前不重复。
  - 缓存到 data/history/dividend_kdj_{code}.csv。

用法：
    python scripts/fetch_dividend_ohlcv.py            # 前台（含 WAF 等待）
    python scripts/fetch_dividend_ohlcv.py --force    # 强制重抓
"""

import os
import sys
import time
import argparse
from datetime import datetime, timedelta

import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

import requests

INDEXES = ["H30269", "931468", "931446"]
DATA_DIR = os.path.join(_ROOT, "data", "history")
API = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://www.csindex.com.cn/",
    "Accept": "application/json",
}
_CHUNK_YEARS = 4
_REQ_DELAY = 3.0
_PROBE_INTERVAL = 180  # 未解封时探测间隔（秒）


def _is_blocked(text: str) -> bool:
    return ("jinxibei" in text) or ("<html" in text.lower() and "{" not in text)


def fetch_window(code: str, start: str, end: str) -> list:
    params = {"indexCode": code, "startDate": start, "endDate": end}
    for attempt in range(4):
        try:
            resp = requests.get(API, params=params, headers=HEADERS, timeout=30)
            text = resp.text
            if _is_blocked(text):
                raise RuntimeError("WAF blocked")
            data = resp.json().get("data", [])
            if not isinstance(data, list):
                data = []
            out = []
            for r in data:
                close = r.get("close") or r.get("closePri")
                if close is None:
                    continue
                try:
                    out.append({
                        "date": str(r.get("tradeDate", "")),
                        "open": float(r.get("open", 0) or 0),
                        "high": float(r.get("high", 0) or 0),
                        "low": float(r.get("low", 0) or 0),
                        "close": float(close),
                        "volume": float(r.get("tradingVol", 0) or 0),
                    })
                except (ValueError, TypeError):
                    continue
            return out
        except Exception:
            time.sleep(8 * (attempt + 1))
    return []


def wait_until_unblocked(probe_code: str = "H30269", interval: int = _PROBE_INTERVAL) -> None:
    """探测 WAF 是否解封，未解封则每隔 interval 秒重试一次。"""
    print(f"[fetch] 探测中证官网 WAF 状态（每 {interval//60} 分钟一次）...", flush=True)
    while True:
        try:
            params = {"indexCode": probe_code, "startDate": "20260101", "endDate": "20260201"}
            resp = requests.get(API, params=params, headers=HEADERS, timeout=20)
            text = resp.text
            if not _is_blocked(text) and resp.json().get("data") is not None:
                print("[fetch] WAF 已解封，开始抓取。", flush=True)
                return
        except Exception:
            pass
        print(f"[fetch] 仍被限流，{interval//60} 分钟后重试...", flush=True)
        time.sleep(interval)


def fetch_all(force: bool = False) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    for code in INDEXES:
        cache_file = os.path.join(DATA_DIR, f"dividend_kdj_{code}.csv")
        if os.path.exists(cache_file) and not force:
            print(f"[fetch] {code} 已有缓存，跳过。")
            continue
        all_rows = []
        cursor = datetime(2005, 1, 1)
        today = datetime.now()
        print(f"[fetch] 抓取 {code} ...", flush=True)
        while cursor < today:
            seg_start = cursor
            seg_end = min(cursor + timedelta(days=365 * _CHUNK_YEARS), today)
            rows = fetch_window(code, seg_start.strftime("%Y%m%d"), seg_end.strftime("%Y%m%d"))
            if rows:
                all_rows.extend(rows)
                print(f"[fetch]   {code} {seg_start.date()}~{seg_end.date()}: {len(rows)} 行", flush=True)
            else:
                print(f"[fetch]   {code} {seg_start.date()}~{seg_end.date()}: 空（可能无数据或重试失败）", flush=True)
            cursor = seg_end + timedelta(days=1)
            time.sleep(_REQ_DELAY)

        if not all_rows:
            print(f"[fetch] {code} 无任何数据，跳过缓存写入。", flush=True)
            continue

        df = pd.DataFrame(all_rows)
        df = df[df["close"] > 0].drop_duplicates(subset="date").sort_values("date")
        df["date"] = pd.to_datetime(df["date"], format="%Y%m%d")
        df = df[["date", "open", "high", "low", "close", "volume"]].reset_index(drop=True)
        df.to_csv(cache_file, index=False)
        print(f"[fetch] {code} 完成：{len(df)} 行，{df['date'].min().date()} ~ {df['date'].max().date()}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="强制重抓")
    ap.add_argument("--no-wait", action="store_true", help="不等待 WAF 解封，直接抓")
    args = ap.parse_args()

    if not args.no_wait:
        wait_until_unblocked()
    fetch_all(force=args.force)
    print("[fetch] 全部完成。")


if __name__ == "__main__":
    main()
