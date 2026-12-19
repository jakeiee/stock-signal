"""Matched rolling windows, including waiting cash, in nominal CNY."""
import numpy as np
import pandas as pd

from data_access.market.etf_v3 import CASH


def paths(prices, weights, months, batches, cost_bps):
    """Deploy equal units of the original cash fund into one quarterly portfolio."""
    p = prices.to_numpy(dtype=float)
    w = weights.loc[prices.columns].to_numpy(dtype=float)
    n = len(p) - months
    if (n < 1 or not 1 <= batches <= months or not 0 <= cost_bps < 10000
            or not np.isfinite(p).all() or (p <= 0).any()
            or not np.isfinite(w).all() or (w < 0).any() or abs(w.sum()-1) > 1e-10
            or not prices.index.to_period("M").equals(pd.period_range(
                prices.index[0], prices.index[-1], freq="M"))):
        raise ValueError("invalid monthly history, weights or schedule")
    cash = prices.columns.get_loc(CASH)
    fee = cost_bps / 10000
    invested = np.zeros((n, len(w)))
    nav = np.empty((n, months+1))
    for m in range(months+1):
        if m:
            invested *= p[m:m+n] / p[m-1:m-1+n]
        cash_unit = p[m:m+n, cash] / p[:n, cash] / batches
        if m < batches:
            invested += cash_unit[:, None] * w * (1 - fee * (1-w[cash]))
        if m and m % 3 == 0 and m < months:
            value = invested.sum(axis=1)
            turnover = np.abs(invested - value[:, None]*w).sum(axis=1)/2
            invested = (value-fee*turnover)[:, None]*w
        nav[:, m] = invested.sum(axis=1) + max(0, batches-1-m)*cash_unit
    return nav


def recovery(nav):
    """Deepest monthly drawdown and elapsed months from peak until first recovery."""
    peak = np.maximum.accumulate(np.maximum(nav, 1), axis=1)
    loss = 1-nav/peak
    trough = loss.argmax(axis=1)
    rows = np.arange(len(nav))
    depth = loss[rows, trough]
    high = peak[rows, trough, None]
    months = np.arange(nav.shape[1])
    at_high = nav >= high-1e-12
    start = np.where(at_high & (months <= trough[:, None]), months, 0).max(axis=1)
    back = at_high & (months >= trough[:, None])
    duration = np.where(back.any(axis=1), back.argmax(axis=1)-start, -1)
    return depth, duration


def summarize(nav, once, dates):
    ending = nav[:, -1]
    depth, duration = recovery(nav)
    done = duration[duration >= 0]
    recovered = nav[:, 1:] >= 1-1e-12
    first = (recovered.argmax(axis=1)+1)[recovered.any(axis=1)]
    worst = ending.argmin()
    return dict(n=len(nav), negative=int((ending < 1-1e-12).sum()),
                better=int((ending > once[:, -1]+1e-12).sum()),
                median=round(float(np.median(ending)-1), 7),
                worst=round(float(ending[worst]-1), 7),
                start=dates[worst].strftime("%Y-%m"),
                drawdown=round(float(depth.max()), 7),
                principal=float(np.median(first)) if len(first) else None,
                below=len(nav)-len(first), open=int((duration < 0).sum()),
                typical=float(np.median(done)) if len(done) else None,
                longest=int(done.max()) if len(done) else None)


def study(prices, models, cost_bps):
    results = {}
    for name, weights in models.iterrows():
        reference = paths(prices, weights, len(prices)-1, 1, cost_bps)[0]
        # Only information available up to the start month defines a record high.
        highs = reference >= np.maximum.accumulate(reference)-1e-12
        results[name] = {}
        for years in (3, 5, 10):
            months = years*12
            runs = {k: paths(prices, weights, months, k, cost_bps) for k in (1, 3, 6, 12)}
            dates = prices.index[:-months]
            for group, mask in (("all", np.ones(len(dates), bool)), ("high", highs[:-months])):
                results[name][f"{group}{years}"] = {
                    k: summarize(path[mask], runs[1][mask], dates[mask]) for k, path in runs.items()
                }
    return results
