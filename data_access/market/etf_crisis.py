"""Fixed-date ETF research inputs. Never use later observations to fill gaps."""
import hashlib
import io
import json
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from data_access.contracts import DataResult
from .choice_valuation import INDEX_FILES, fetch_choice_valuation_history
from .etf_v3 import CASH, CODES, fetch_funds

BOND = ("https://yield.chinabond.com.cn/cbweb-mn/indices/singleIndexQueryResult"
        "?indexid=2c9081e50e8767dc010e879acb220021&qxlxt=04&ltcslx=&zslxt=CFZS"
        "&zslxt1=CFZS&lx=1&locale=zh_CN")
FX = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXCHUS"
CUTOFF = "2026-11-30"


def _chart_url(symbol):
    start = 1546300800 if symbol.endswith(".SS") else 1104537600
    return (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
            f"?period1={start}&period2=1796083200&interval=1d")


SOURCES = {"bond": BOND, "fx": FX, **{
    name: _chart_url(name) for name in ["SPY", "GLD"] + [c + ".SS" for c in CODES if c != CASH]
}}


def _parse(name, raw):
    if name == "fx":
        df = pd.read_csv(io.BytesIO(raw), parse_dates=["observation_date"])
        s = df.set_index("observation_date").DEXCHUS.dropna()
    elif name == "bond":
        values = json.loads(raw)["CFZS_04"]
        dates = pd.to_datetime([int(k) for k in values], unit="ms", utc=True)
        s = pd.Series(values.values(), index=dates.tz_convert("Asia/Shanghai").tz_localize(None))
    else:
        chart = json.loads(raw)["chart"]["result"][0]
        cn = name.endswith(".SS")
        if chart["meta"]["symbol"] != name or chart["meta"]["currency"] != ("CNY" if cn else "USD"):
            raise ValueError(f"{name}: wrong instrument or currency")
        dates = pd.to_datetime(chart["timestamp"], unit="s", utc=True)
        zone = "Asia/Shanghai" if cn else "America/New_York"
        idx = dates.tz_convert(zone).tz_localize(None).normalize()
        s = pd.Series(chart["indicators"]["adjclose"][0]["adjclose"], index=idx)
        if cn:
            volume = pd.Series(chart["indicators"]["quote"][0]["volume"], index=idx)
            s = s[volume > 0]
        s = s.dropna()
    s = s.astype(float).sort_index().loc[:CUTOFF]
    if (s.empty or not s.index.is_unique or s.index.hasnans
            or (s <= 0).any() or not np.isfinite(s).all()):
        raise ValueError(f"{name}: invalid time series")
    return s


def fetch_series(name, cache: Path, refresh=False) -> DataResult:
    if name not in SOURCES:
        return DataResult.failed("unknown crisis instrument")
    url = SOURCES[name]
    path = cache / (name + (".csv" if name == "fx" else ".json"))
    try:
        if refresh:
            response = requests.request("POST" if name == "bond" else "GET", url,
                                        timeout=40, headers={"User-Agent": "Mozilla/5.0"})
            response.raise_for_status()
            raw = response.content
        else:
            raw = path.read_bytes()
        s = _parse(name, raw)
        if refresh:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(raw)
            tmp.replace(path)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        return DataResult.failed(f"{name}: {error}", source=url)
    return DataResult.ok({"series": s, "sha256": hashlib.sha256(raw).hexdigest()},
                         source=url, from_cache=not refresh, data_date=str(s.index[-1].date()))


def prior(series, dates, limit_days=15):
    """Strictly earlier date on the domestic trading calendar, with an age limit."""
    idx = series.index.searchsorted(dates, side="left") - 1
    if (idx < 0).any() or ((dates - series.index[idx]).days > limit_days).any():
        raise ValueError("missing or stale lagged observations")
    return pd.Series(series.to_numpy()[idx], index=dates)


def long_panel(china, sources, cash):
    cn = china.loc["2005-04-08":CUTOFF]
    fx = prior(sources["fx"], cn.index)
    panel = pd.DataFrame({
        "H00300": cn,
        "SPY_CNY": prior(sources["SPY"], cn.index) * fx,
        "GLD_CNY": prior(sources["GLD"], cn.index) * fx,
        "CGB_5_7": prior(sources["bond"], cn.index),
        CASH: prior(cash, cn.index),
    })
    if (not panel.index.is_unique or not panel.index.is_monotonic_increasing
            or panel.index.to_series().diff().max() > pd.Timedelta(days=15)):
        raise ValueError("invalid domestic calendar")
    return panel


def paired_panels(sources, nav):
    """Use positive-volume observations and compare NAV on exactly the same dates."""
    quotes = {code: sources[code + ".SS"] for code in CODES if code != CASH}
    quotes[CASH] = nav[CASH]
    panels = [pd.concat(data, axis=1, join="inner").sort_index().loc["2019-03":CUTOFF]
              for data in (quotes, nav)]
    dates = panels[0].index.intersection(panels[1].index)
    if (dates.to_series().diff().max() > pd.Timedelta(days=15)
            or dates.empty or dates[-1] < pd.Timestamp("2026-11-25")):
        raise ValueError("insufficient common quote coverage")
    return tuple(frame.loc[dates, list(CODES)] for frame in panels)


def fetch_crisis_inputs(root, cache, refresh=False) -> DataResult:
    imports = root / "data/choice_import"
    cn = fetch_choice_valuation_history("H00300.CSI", import_dir=imports)
    if not cn.available or not cn["total_return"]:
        return DataResult.failed(cn.error or "CSI300 total return required")
    funds = fetch_funds(cache / "etf_v3", refresh)
    if not funds.available:
        return funds
    workbook = imports / INDEX_FILES["H00300.CSI"]["filename"]
    manifest = {"H00300": {"sha256": hashlib.sha256(workbook.read_bytes()).hexdigest(),
                            "file": workbook.name}, **funds["manifest"]}
    sources = {}
    for name in SOURCES:
        result = fetch_series(name, cache / "crisis", refresh)
        if not result.available:
            return result
        sources[name] = result["series"]
        manifest[name] = {"sha256": result["sha256"], "url": result.source,
                          "last_used_or_available": result.data_date}
    try:
        long = long_panel(cn["df"].set_index("date").close, sources, funds["frames"][CASH])
        price, nav = paired_panels(sources, funds["frames"])
    except ValueError as exc:
        return DataResult.failed(str(exc))
    return DataResult.ok({"long": long, "exchange": price, "nav": nav, "manifest": manifest},
                         source="etf_crisis", data_date=CUTOFF, from_cache=not refresh)
