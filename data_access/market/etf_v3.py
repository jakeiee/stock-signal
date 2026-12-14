"""Public CNY fund returns. Raw responses stay outside version control."""
import hashlib
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from data_access.contracts import DataResult

CASH = "003003"
CODES = ("510300", "512890", "513500", "513100", "511010", "511020", "518880", CASH)


def wealth(code, raw):
    """Chain published daily changes, never compound a split in raw unit NAV."""
    text = raw.decode("utf-8-sig")
    field = "millionCopiesIncome" if code == CASH else "netWorthTrend"
    match = re.search(r"Data_" + field + r"\s*=\s*([^;]+);", text)
    if not match or not re.search(r'fS_code\s*=\s*"' + code + '"', text):
        raise ValueError(f"{code}: missing series or unexpected fund code")
    rows = json.loads(match[1])
    if not isinstance(rows, list) or len(rows) < 2:
        raise ValueError(f"{code}: insufficient history")
    if code == CASH:
        ts, rates = zip(*rows)
        scale = 10000
    else:
        ts, rates = zip(*((r["x"], r["equityReturn"]) for r in rows))
        scale = 100
    dates = pd.to_datetime(ts, unit="ms", utc=True).tz_convert("Asia/Shanghai").tz_localize(None).normalize()
    gross = 1 + np.asarray(rates, float) / scale
    if (not dates.is_unique or not dates.is_monotonic_increasing or dates.hasnans
            or not np.isfinite(gross).all() or (gross <= 0).any()):
        raise ValueError(f"{code}: invalid dates or daily changes")
    return pd.Series(gross.cumprod(), index=dates, name=code)


def fetch_fund(code, cache: Path, refresh=False) -> DataResult:
    if code not in CODES:
        return DataResult.failed("unsupported fund")
    path = cache / (code + ".js")
    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    try:
        if refresh:
            response = requests.get(url, timeout=30)
            response.raise_for_status()
            raw = response.content
        else:
            raw = path.read_bytes()
        s = wealth(code, raw)
        if refresh:
            cache.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(raw)
            tmp.replace(path)
    except (OSError, KeyError, TypeError, ValueError, requests.RequestException) as exc:
        return DataResult.failed(f"{code}: {exc}", source=url)
    info = dict(url=url, sha256=hashlib.sha256(raw).hexdigest(),
                first=str(s.index.min().date()), last=str(s.index.max().date()))
    return DataResult.ok({"wealth": s, "manifest": info}, source=url,
                         from_cache=not refresh, data_date=info["last"])


def fetch_funds(cache: Path, refresh=False) -> DataResult:
    frames, manifest = {}, {}
    for code in CODES:
        result = fetch_fund(code, cache, refresh)
        if not result.available:
            return result
        frames[code], manifest[code] = result["wealth"], result["manifest"]
    return DataResult.ok({"frames": frames, "manifest": manifest}, source="em_fund_wealth",
                         from_cache=not refresh, data_date=min(m["last"] for m in manifest.values()))


def monthly_levels(frames, codes, first, last):
    """Use the last common dated NAV per month. No lookahead or synthetic extension."""
    prices = pd.concat([frames[c] for c in codes], axis=1, join="inner").sort_index()
    prices = prices.loc[first:last]
    months = prices.index.to_period("M")
    prices = prices[~months.duplicated(keep="last")]
    expected = pd.period_range(first, last, freq="M")
    if not prices.index.to_period("M").equals(expected) or len(prices) < 2:
        raise ValueError(f"{first}..{last}: incomplete common monthly history")
    if ((prices.index + pd.offsets.MonthEnd(0) - prices.index).days > 10).any():
        raise ValueError("common month-end observation more than 10 days stale")
    return prices
