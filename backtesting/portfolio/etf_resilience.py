"""Matched allocation comparisons, risk attribution and spending counterfactuals."""
from itertools import product

import numpy as np
import pandas as pd

from data_access.market.etf_v3 import CASH
from .etf_v3 import simulate


def allocations(policy):
    rows = {}
    for equity, gold, red in product(policy["equity_pct"], policy["gold_pct"],
                                     policy["dividend_share_of_domestic_pct"]):
        domestic = equity * policy["domestic_share_pct"] / 100
        cash = policy["cash_pct"]
        rows[f"E{equity}_G{gold}_D{red}"] = {
            "H00300": domestic * (1 - red / 100), "H20269": domestic * red / 100,
            "SPY_CNY": equity - domestic, "GLD_CNY": gold, CASH: cash,
            "CGB_5_7": 100 - equity - cash - gold,
        }
    w = pd.DataFrame.from_dict(rows, orient="index") / 100
    if w.empty or (w < 0).any().any() or not np.allclose(w.sum(axis=1), 1):
        raise ValueError("invalid allocations")
    return w


def exchange_weights(w):
    result = w.rename(columns={"H00300": "510300", "H20269": "512890",
                               "SPY_CNY": "513500", "GLD_CNY": "518880"}).copy()
    result["511010"] = result["511020"] = result.pop("CGB_5_7") / 2
    return result


def risk_budget(marks, weights, policy):
    """Group domestic funds together. Compute Euler variance shares on trailing returns."""
    groups = {"domestic": ["H00300", "H20269"], "us": ["SPY_CNY"],
              "gold": ["GLD_CNY"], "bond": ["CGB_5_7"], "cash": [CASH]}
    grouped = pd.DataFrame({k: weights[v].sum(axis=1) for k, v in groups.items()})
    result = grouped.copy()
    shock = pd.Series(policy["joint_stress_pct"]) / 100
    losses = -grouped.mul(shock, axis="columns")
    result = result.join(losses.add_prefix("loss_"))
    result["stress_loss"] = losses.sum(axis=1)
    for cap in policy["research_loss_budgets"]:
        result[f"over_{round(100*cap)}pct"] = result.stress_loss > cap + 1e-12

    x = marks[weights.columns].pct_change().iloc[1:]
    window = policy["risk_window_months"]
    if len(x) < window:
        raise ValueError("not enough monthly returns")
    records = []
    for end in range(window, len(x) + 1):
        cov = x.iloc[end-window:end].cov() * 12
        contributions = weights * weights.dot(cov)
        variance = contributions.sum(axis=1)
        if (variance <= 0).any():
            raise ValueError("nonpositive variance")
        shares = pd.DataFrame({k: contributions[v].sum(axis=1) / variance for k, v in groups.items()})
        shares["equity"] = shares.domestic + shares.us
        shares["volatility"] = np.sqrt(variance)
        shares["date"] = x.index[end-1]
        records.append(shares.rename_axis("model").reset_index())
    monthly = pd.concat(records, ignore_index=True)
    stats = monthly.groupby("model").agg(
        median_equity_risk=("equity", "median"), max_equity_risk=("equity", "max"),
        median_volatility=("volatility", "median"), max_volatility=("volatility", "max"))
    return result.join(stats), monthly


def _paths(gross, w, rates, cfg, rule, cash, guardrails=None):
    params = dict(cfg, guardrails=guardrails) if guardrails else cfg
    return simulate(gross, w, rates, np.repeat(rule, len(w)), cash, params)


def paired_spending(marks, weights, cfg, policy):
    """Compare identical windows and ex-post equal nominal spending. No forecast input."""
    if (not marks.index.to_period("M").equals(pd.period_range(marks.index[0], marks.index[-1], freq="M"))
            or not np.isfinite(marks.values).all() or (marks <= 0).any().any()):
        raise ValueError("invalid monthly panel")
    marks = marks[weights.columns]
    cash = marks.columns.get_loc(CASH)
    gross = marks.to_numpy()[1:] / marks.to_numpy()[:-1]
    design = pd.MultiIndex.from_product([weights.index, cfg["withdrawal_rates"]],
                                        names=["model", "rate"]).to_frame(index=False)
    out = []
    for years in cfg["horizons"]:
        n = years * 12
        if n >= len(marks):
            continue
        count = len(marks) - n
        start = np.repeat(np.arange(count), len(design))
        frame = pd.concat([design] * count, ignore_index=True)
        frame["start"] = marks.index[start]
        frame["end"] = marks.index[start+n]
        frame["years"] = years
        frame["disjoint_max"] = len(gross) // n
        samples = gross[start[:, None] + np.arange(n)]
        w = weights.loc[frame.model].to_numpy()
        fixed = _paths(samples, w, frame.rate, cfg, "fixed", cash)
        for label, ladder in [("gentle", policy["gentle_guardrails"]), ("flex", cfg["guardrails"])]:
            flex = _paths(samples, w, frame.rate, cfg, "flex", cash, ladder)
            # Only for attribution: spread what was actually consumed evenly over this window.
            matched = _paths(samples, w, flex.spent / years, cfg, "fixed", cash)
            valid = ((fixed.unpaid < 1e-10) & (flex.unpaid < 1e-10)
                     & ((matched.spent - flex.spent).abs() < 1e-10))
            result = frame.assign(
                rule=label, fixed_spent=fixed.spent, actual_spent=flex.spent,
                less_spent=fixed.spent-flex.spent, fixed_real=fixed.real_ending,
                flex_real=flex.real_ending, matched_real=matched.real_ending,
                real_gain=flex.real_ending-fixed.real_ending, fully_matched=valid,
                amount_effect=(matched.real_ending-fixed.real_ending).where(valid),
                timing_effect=(flex.real_ending-matched.real_ending).where(valid),
                fixed_unpaid=fixed.unpaid, flex_unpaid=flex.unpaid)
            out.append(result)
    if not out:
        raise ValueError("no complete windows")
    return pd.concat(out, ignore_index=True)


def spending_summary(paths):
    keys = ["model", "rate", "years", "rule"]
    group = paths.groupby(keys)
    summary = group.agg(windows=("start", "size"), disjoint_max=("disjoint_max", "max"),
                        matched=("fully_matched", "sum"), mean_cut=("less_spent", "mean"),
                        median_timing=("timing_effect", "median"), worst_timing=("timing_effect", "min"),
                        best_timing=("timing_effect", "max"), worst_flex_real=("flex_real", "min"))
    # Anchor on the fixed rule's worst start to compare consumption on the same market path.
    anchored = paths.loc[group.fixed_real.idxmin()].set_index(keys)
    cols = ["start", "end", "fixed_spent", "actual_spent", "less_spent", "fixed_real",
            "flex_real", "matched_real", "amount_effect", "timing_effect"]
    return summary.join(anchored[cols].add_prefix("anchor_")).reset_index()


def five_year_pairs(marks, weights, cfg):
    """Matched fixed 3% withdrawals, quarter-end relative to each monthly start."""
    horizon = 60
    if len(marks) <= horizon:
        raise ValueError("at least 61 month marks needed")
    returns = marks[weights.columns].pct_change().iloc[1:].to_numpy() + 1
    rows = []
    for offset in range(0, len(marks)-horizon, 12):
        starts = np.arange(offset, min(offset+12, len(marks)-horizon))
        gross = returns[starts[:, None] + np.arange(horizon)]
        n = len(weights) * len(starts)
        paths = simulate(np.repeat(gross, len(weights), axis=0),
                         np.tile(weights.to_numpy(), (len(starts), 1)),
                         np.full(n, .03), np.repeat("fixed", n), weights.columns.get_loc(CASH), cfg)
        paths["model"] = np.tile(weights.index, len(starts))
        paths["start"] = marks.index[starts].repeat(len(weights))
        paths["end"] = marks.index[starts+horizon].repeat(len(weights))
        rows.append(paths)
    paths = pd.concat(rows, ignore_index=True)
    indexed = paths.set_index(["start", "model"])
    for key, pattern, reference in [("red", r"_D\d+", "_D0"), ("gold", r"_G\d+", "_G0")]:
        ref_key = pd.MultiIndex.from_arrays(
            [paths.start, paths.model.str.replace(pattern, reference, regex=True)])
        for field in ("cagr", "max_dd", "real_ending"):
            paths[f"{key}_delta_{field}"] = paths[field] - indexed.loc[ref_key, field].to_numpy()
    return paths
