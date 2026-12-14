"""Crisis windows and daily marks for the ETF V3 withdrawal model."""
import numpy as np
import pandas as pd

from data_access.market.etf_v3 import CASH
from .etf_v3 import simulate

# Last domestic close before the episode through the specified calendar month.
EPISODES = {
    "global_2008": ("2007-09", "2009-03"),
    "china_2015": ("2015-05", "2016-02"),
    "china_2018": ("2017-12", "2018-12"),
    "covid_2020": ("2019-12", "2020-04"),
    "joint_2022": ("2021-12", "2022-12"),
    "tariffs_2025": ("2025-02", "2025-04"),
}


def strategic_weights(equities, domestic=.5, prefix="grid"):
    rows = {}
    for equity in equities:
        rows[f"{prefix}{round(equity * 100)}"] = {
            "H00300": equity * domestic, "SPY_CNY": equity * (1 - domestic), "GLD_CNY": .05,
            "CGB_5_7": .85 - equity, CASH: .10,
        }
    return pd.DataFrame.from_dict(rows, orient="index")


def month_marks(levels, first, last="2026-11", *, convention="last"):
    if (levels.empty or not levels.index.is_monotonic_increasing or not levels.index.is_unique
            or not np.isfinite(levels.to_numpy()).all() or (levels <= 0).any().any()
            or convention not in ("first", "last")):
        raise ValueError("invalid levels or calendar")
    months = levels.index.to_period("M")
    marks = levels.loc[~months.duplicated(keep=convention)]
    if not marks.index.to_period("M").equals(pd.period_range(first, last, freq="M")):
        raise ValueError("incomplete months")
    distances = ((marks.index + pd.offsets.MonthEnd(0) - marks.index).days
                 if convention == "last" else marks.index.day - 1)
    if max(distances) > 14:
        raise ValueError("monthly observation too far from boundary")
    return marks


def delayed_marks(levels, first, delay):
    """Count joint observations from each verified anchor, never spill into a new month."""
    if delay < 0:
        raise ValueError("negative execution lag")
    positions = levels.index.get_indexer(first.index) + delay
    if (not first.index.isin(levels.index).all() or (positions >= len(levels)).any()
            or not levels.index[positions].to_period("M").equals(first.index.to_period("M"))):
        raise ValueError("insufficient common trading dates within month")
    return levels.iloc[positions]


def daily_trace(levels, marks, models, cfg, rate=.03, rule="fixed"):
    """Revalue post-trade holdings between monthly marks. No daily decision feedback."""
    if not marks.index.isin(levels.index).all() or not levels.loc[marks.index].equals(marks):
        raise ValueError("marks must be a subset of the same price panel")
    n = len(models)
    state = []

    def observe(month, holdings, unit_nav):
        state.append((holdings, unit_nav))

    gross = (marks.to_numpy()[1:] / marks.to_numpy()[:-1])
    summary = simulate(np.broadcast_to(gross, (n, *gross.shape)),
                       models.loc[:, levels.columns], np.full(n, rate), np.repeat(rule, n),
                       levels.columns.get_loc(CASH), cfg, observe=observe)
    summary.index = models.index
    if summary.exhausted.any():
        raise ValueError("cannot continue NAV trace after account exhaustion")
    span = levels.loc[marks.index[0]:marks.index[-1]]
    pos = span.index.get_indexer(marks.index)
    prices = span.to_numpy()
    nav = np.empty((len(span), n))
    balances = np.empty_like(nav)
    for k, (i, j) in enumerate(zip(pos, pos[1:])):
        holdings, units = state[k]
        balances[i:j] = (prices[i:j] / prices[i]) @ holdings.T
        nav[i:j] = balances[i:j] * (units / holdings.sum(axis=1))
    balances[-1] = state[-1][0].sum(axis=1)
    nav[-1] = state[-1][1]
    return (pd.DataFrame(nav, index=span.index, columns=models.index),
            pd.DataFrame(balances, index=span.index, columns=models.index), summary)


def drawdown_window(series, through):
    """Locate the trough inside the episode, then look forward for recovery only."""
    window = series.loc[:through]
    if window.empty:
        raise ValueError("empty crisis interval")
    # Cost of initial entry is included by using 1 as the pre-investment high.
    peak = window.cummax().clip(lower=1)
    dd = 1 - window / peak
    trough = dd.idxmax()
    high = peak.at[trough]
    earlier = window.loc[:trough]
    peaks = earlier[earlier >= high].index
    start = peaks[-1] if len(peaks) else window.index[0]
    future = series.loc[trough:]
    recovery = future[future >= high - 1e-12].index
    end = recovery[0] if len(recovery) else None
    return dict(dd=float(dd.max()), peak=start, trough=trough, recovery=end,
                days_to_recover=(end - start).days if end is not None else None)


def episodes(levels, marks, models, cfg, periods=EPISODES):
    records = []
    for event, (start, end) in periods.items():
        selected = marks.loc[start:]
        if selected.empty or str(selected.index[0].to_period("M")) != start:
            continue
        through = selected.loc[:end].index[-1]
        if str(through.to_period("M")) != end:
            raise ValueError("incomplete episode")
        for rule in ("fixed", "flex"):
            nav, balance, _ = daily_trace(levels, selected, models, cfg, rule=rule)
            for name in models.index:
                crisis = drawdown_window(nav[name], through)
                capital = drawdown_window(balance[name], through)
                records.append(dict(event=event, model=name, rule=rule, start=selected.index[0],
                                    end=through, balance_at_end=balance.at[through, name],
                                    min_balance=balance.loc[:through, name].min(),
                                    balance_dd=capital["dd"], balance_recovery=capital["recovery"],
                                    **crisis))
    return pd.DataFrame(records)


def full_path(levels, marks, models, cfg):
    nav, balance, result = daily_trace(levels, marks, models, cfg)
    for name in models.index:
        d = drawdown_window(nav[name], nav.index[-1])
        for key, value in d.items():
            result.loc[name, key] = value
        result.loc[name, "balance_dd"] = drawdown_window(balance[name], nav.index[-1])["dd"]
    return result, nav, balance
