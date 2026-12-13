"""Offline portfolio research: predeclared roles, allocations, and cash-funded overlays."""
import numpy as np
import pandas as pd

EQUITY = ("red_low_vol", "csi300", "sp500_cny", "nasdaq100", "chinext")
ASSET = (*EQUITY, "gold", "government_bond", "CASH")
CASH = ASSET.index("CASH")
EQ = [ASSET.index(k) for k in EQUITY]
BUDGETS = (.20, .25, .30)
COSTS = (10, 30, 50)


def substitute(weights, removed, replacement):
    w = dict(weights)
    w[replacement] += w[removed]
    w[removed] = 0.
    return w


def role_candidates(baseline):
    no_n = substitute(baseline, "nasdaq100", "sp500_cny")
    no_c = substitute(baseline, "chinext", "csi300")
    no_both = substitute(no_n, "chinext", "csi300")
    simple = substitute(no_both, "red_low_vol", "csi300")
    return {"current_eight": dict(baseline), "no_nasdaq": no_n, "no_chinext": no_c,
            "no_satellites": no_both, "simple_broad": simple}


def weight_grid(structure):
    eq = sum(structure[k] for k in EQUITY)
    out = {"unchanged": dict(structure)}
    for stock in (.50, .55, .60, .65, .70):
        for gold in (0., .05, .10):
            for bond in (.10, .15, .20):
                cash = 1-stock-gold-bond
                if cash < .099999:
                    continue
                out[f"e{stock:.2f}_g{gold:.2f}_b{bond:.2f}"] = {
                    **{k: structure[k]*stock/eq for k in EQUITY},
                    "gold": gold, "government_bond": bond, "CASH": cash,
                }
    return out


def vec(mapping):
    a = np.array([mapping[k] for k in ASSET], dtype=float)
    if not np.isfinite(a).all() or a.min() < 0 or not np.isclose(a.sum(), 1):
        raise ValueError("invalid portfolio weights")
    return a


def constant(dates, target):
    return pd.DataFrame(np.tile(vec(target), (len(dates), 1)), index=dates, columns=ASSET)


def quarter_dates(index):
    return index[~index.to_period("Q").duplicated()]


def simulate(prices, targets, cost_bps):
    """At each indicated close mark old holdings, deduct costs, then apply new weights."""
    if not prices.index.is_unique or not prices.index.is_monotonic_increasing:
        raise ValueError("prices must be uniquely sorted")
    if (list(prices) != list(ASSET) or len(prices) < 2
            or not np.isfinite(prices.to_numpy()).all() or (prices <= 0).any().any()):
        raise ValueError("invalid common price panel")
    if (list(targets) != list(ASSET) or targets.empty or not targets.index.is_unique
            or not targets.index.is_monotonic_increasing or targets.index[0] != prices.index[0]
            or not targets.index.isin(prices.index).all() or not 0 <= cost_bps < 10000):
        raise ValueError("invalid execution schedule")
    weights = np.vstack([vec(w) for w in targets.to_dict("records")])
    values = prices.to_numpy(dtype=float)
    positions = prices.index.get_indexer(targets.index)
    positions = np.r_[positions, len(prices)]
    nav = np.empty(len(prices))
    current = np.eye(len(ASSET))[CASH]
    capital = 1.
    log = []
    for i, target in enumerate(weights):
        k, stop = positions[i:i+2]
        turnover = .5*np.abs(target-current).sum()
        fee = capital*turnover*cost_bps/10000
        capital -= fee
        log.append((turnover, fee, *target))
        path = target*values[k:stop]/values[k]
        nav[k:stop] = capital*path.sum(axis=1)
        if stop < len(prices):
            marked = target*values[stop]/values[k]
            capital *= marked.sum()
            current = marked/marked.sum()
    ledger = pd.DataFrame(log, index=targets.index, columns=["turnover", "fee", *ASSET])
    return pd.Series(nav, index=prices.index, name="nav"), ledger


def metrics(nav, ledger, detailed=True):
    d = nav.index
    age = (d[-1]-d[0]).days/365.2425
    peak = nav.cummax().clip(lower=1.)
    dd = nav/peak-1
    out = {"cagr": float(nav.iloc[-1]**(1/age)-1),
           "max_drawdown": float(dd.min()),
           "annual_turnover": float(ledger.turnover.sum()/age),
           "positions": int((ledger[list(ASSET)] > 0).sum(axis=1).max())}
    # Calendar lookback, not 756 common trading sessions.
    months = nav.groupby(d.to_period("M")).tail(1)
    # Omit truncated terminal months rather than treating an early-month NAV as month end.
    months = months.loc[months.index.day>=25]
    periods = months.index.to_period("M")
    prior = months.copy()
    prior.index = periods+36
    base = prior.reindex(periods).to_numpy()
    roll = (months.to_numpy()/base)**(1/3)-1
    roll = roll[np.isfinite(roll)]
    out["rolling_3y_months"] = int(len(roll))
    out["p10_rolling_3y_cagr"] = float(np.quantile(roll, .1)) if len(roll) else None
    out["worst_rolling_3y_cagr"] = float(roll.min()) if len(roll) else None
    if detailed:
        trough = dd.idxmin()
        prior_peak = peak.loc[trough]
        before = nav.loc[:trough]
        peak_seen = before[before >= prior_peak-1e-12]
        peak_day = peak_seen.index[-1] if len(peak_seen) else nav.index[0]
        recovered = nav.loc[trough:]
        recovered = recovered[recovered >= prior_peak-1e-12]
        out.update({"total_return": float(nav.iloc[-1]-1),
                    "cost_nav": float(ledger.fee.sum()),
                    "negative_rolling_3y_share": float((roll<0).mean()) if len(roll) else None,
                    "max_drawdown_recovery": str(recovered.index[0].date()) if len(recovered) else None,
                    "max_drawdown_recovery_days": (recovered.index[0]-peak_day).days if len(recovered) else None,
                    "average_target_equity": float(ledger[list(EQUITY)].sum(axis=1).mean())})
    return out


def score_pool(train, pool, cost=30):
    dates = quarter_dates(train.index)
    return {name:metrics(*simulate(train, constant(dates,w), cost), detailed=False)
            for name,w in pool.items()}


def choose(scores, max_dd, tolerance=.002):
    admitted = {k:v for k,v in scores.items()
                if v["p10_rolling_3y_cagr"] is not None and -v["max_drawdown"] <= max_dd}
    if not admitted:
        return None
    best = max(v["p10_rolling_3y_cagr"] for v in admitted.values())
    near = {k:v for k,v in admitted.items() if v["p10_rolling_3y_cagr"] >= best-tolerance}
    return min(near, key=lambda k:(near[k]["positions"], near[k]["annual_turnover"],
                                   -near[k]["cagr"], k))


def fit_year(train, baseline):
    # Roles are compared at 65% stocks. Only then can the grid change total equity.
    structures = role_candidates(baseline)
    role_scores = score_pool(train, structures)
    grid_scores = {}
    staged = {}
    for budget in BUDGETS:
        key = int(round(budget*100))
        role = choose(role_scores, budget)
        gate = "passed" if role is not None else "role_gate_failed"
        grid_origin = role or "simple_broad"
        if grid_origin not in grid_scores:
            grid_scores[grid_origin] = score_pool(train, weight_grid(structures[grid_origin]))
        scores = grid_scores[grid_origin]
        name = choose(scores,budget)
        # No silent promotion: continue the prespecified benchmark if either gate failed.
        if name is None or role is None:
            stage = dict(baseline)
            gate = "allocation_gate_failed" if role is not None else gate
        else:
            stage = weight_grid(structures[role])[name]
        staged[key] = {"role": role,"allocation": name if gate == "passed" else None,
                       "gate":gate,"grid_origin":grid_origin,
                       "weights":stage}
    return staged, role_scores, grid_scores


def valuation_overlay(weights, signal):
    w = np.asarray(weights, dtype=float).copy()
    if signal not in (-1, 0, 1):
        raise ValueError("valuation signal must be -1, 0, or 1")
    i,j,k = map(ASSET.index, ("csi300","red_low_vol","sp500_cny"))
    delta = .2*w[i]*signal
    # Same stock budget; redistribute using available donors, no implicit cash funding.
    if delta > 0:
        available = w[j]+w[k]
        delta = min(delta,available)
        red = min(w[j], max(delta/3, delta-w[k])) if available else 0.
        shares = np.array([red,delta-red])/delta if delta else np.zeros(2)
    elif delta < 0:
        shares = np.array([1/3,2/3]) if w[j]>0 else np.array([0.,1.])
    else:
        return w
    w[i] += delta
    w[[j,k]] -= delta*shares
    return w.clip(min=0)


def vol_multiplier(prices, date, weights):
    # The day of execution is deliberately excluded.
    trailing = prices.loc[prices.index < date].tail(253)
    if len(trailing) < 253: return 1.
    w = np.asarray(weights)[EQ]
    if w.sum()<=0: return 1.
    realized = (trailing[list(EQUITY)].pct_change().dropna().to_numpy() @ (w/w.sum())).std(ddof=1)*np.sqrt(252)
    return float(np.clip(.20/realized, .75, 1.)) if realized>0 else 1.


def scale_equity(weights, multiplier):
    w = np.asarray(weights, dtype=float).copy()
    w[CASH] += w[EQ].sum()*(1-multiplier)
    w[EQ] *= multiplier
    return w


def walk_forward(prices, signal_at, baseline, train_years=5):
    dates = quarter_dates(prices.index)
    output = {k: [] for k in (20,25,30)}
    folds = []
    variants = {"valuation": [], "volatility": [], "train_matched_equity": []}
    coverage = []
    for year in sorted(set(dates.year)):
        a,b = pd.Timestamp(year-train_years,1,1), pd.Timestamp(year,1,1)
        train = prices.loc[(prices.index>=a)&(prices.index<b)]
        test_dates = dates[dates.year==year]
        if (train.empty or train.index[0]>a+pd.Timedelta(days=15)
                or train.index[-1]<b-pd.Timedelta(days=15) or not len(test_dates)):
            continue
        assert train.index[-1]<test_dates[0]
        staged, roles, grids = fit_year(train, baseline)
        folds.append({"year":int(year),"train_start":str(train.index[0].date()),
                      "train_end":str(train.index[-1].date()),"test_first":str(test_dates[0].date()),
                      "risk_bands":staged,"role_scores":roles,"allocation_grid_scores":grids})
        for risk,row in staged.items():
            output[risk].append(constant(test_dates,row["weights"]))
        # Compare predeclared overlays on the 25% research lane only; never select on test results.
        w=vec(staged[25]["weights"])
        history = prices.loc[prices.index < b]
        vt = [vol_multiplier(history,d,w) for d in quarter_dates(train.index)
              if int((history.index<d).sum())>=253]
        avg = float(np.mean(vt)) if vt else 1.
        signals = [signal_at(d) for d in test_dates]
        coverage.extend({"date":str(d.date()),"valuation_signal":v} for d,v in zip(test_dates,signals))
        variants["valuation"].append(pd.DataFrame([valuation_overlay(w,v or 0) for v in signals],index=test_dates,columns=ASSET))
        variants["volatility"].append(pd.DataFrame([scale_equity(w,vol_multiplier(prices,d,w)) for d in test_dates],index=test_dates,columns=ASSET))
        variants["train_matched_equity"].append(pd.DataFrame([scale_equity(w,avg) for d in test_dates],index=test_dates,columns=ASSET))
    if not folds: return {}, [], []
    return ({**{f"rolling_risk_{k}":pd.concat(v) for k,v in output.items()},
             **{k:pd.concat(v) for k,v in variants.items()}},folds,coverage)
