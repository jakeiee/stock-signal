"""Monthly research only. Values are fractions of initial capital, not orders."""
import numpy as np
import pandas as pd

from data_access.market.etf_v3 import CASH, CODES

RULES = ("fixed", "inflation", "balance", "flex")


def portfolios(cfg, v2, long=False):
    """V2 weights are controls on the same NAV panel, never read or write its ledger."""
    if tuple(cfg["asset_order"]) != CODES:
        raise ValueError("asset order mismatch")
    funds = {name: v["code"] for name, v in v2["assets"].items()}
    models = {}
    if not long:
        for name, p in v2["portfolios"].items():
            models["v2_" + name] = {funds[k]: w for k, w in p["weights"].items()}
        for name, values in cfg["candidates"].items():
            models[name] = {k: v / 100 for k, v in zip(CODES, values, strict=True)}
    # Constant equity split, gold and cash. Long history uses just the older bond ETF.
    def grid(e, gold=.05, cash=.10, short_share=.5, domestic=.5):
        bond = 1 - e - gold - cash
        w = {"510300": e * domestic, "513500": e * (1 - domestic),
             "518880": gold, CASH: cash, "511010": bond}
        if not long:
            w["511010"] = bond * short_share
            w["511020"] = bond * (1 - short_share)
        return w

    for equity in cfg["equity_grid"]:
        models[f"grid{round(equity * 100)}"] = grid(equity)
    for gold in (0, .10, .15):
        models[f"gold{round(gold * 100)}"] = grid(.6, gold=gold)
    for cash in (.03, .06, .09):
        models[f"reserve{round(cash * 100)}"] = grid(.6, cash=cash)
    for domestic in (.3, .7):
        models[f"china{round(domestic * 100)}"] = grid(.6, domestic=domestic)
    if not long:
        models["bond_short"] = grid(.6, short_share=1)
        models["bond_long"] = grid(.6, short_share=0)
    return pd.DataFrame.from_dict(models, orient="index").fillna(0.0)


def simulate(gross, weights, rates, rules, cash_idx, cfg, interval=3, *, observe=None):
    """Run aligned paths. Rebalance after spending, every interval months from inception.

    gross is [path, month, asset]. Each path has a target, rate and rule.
    NAV is unitized excluding external cash flow. Fees affect NAV and capital.
    Optional observer receives copies of the post-trade state at each monthly mark.
    """
    g = np.asarray(gross, float)
    w = np.asarray(weights, float)
    rate = np.asarray(rates, float)
    rule = np.asarray(rules)
    n, months, assets = g.shape
    fee = cfg["cost_bps"] / 10000
    inflation = cfg["annual_inflation"]
    if (months < 1 or not 0 <= cash_idx < assets or interval < 1
            or w.shape != (n, assets) or not np.isfinite(g).all() or (g <= 0).any()
            or not np.isfinite(w).all() or (w < 0).any()
            or not np.allclose(w.sum(1), 1, atol=1e-10, rtol=0)
            or rate.shape != (n,) or not np.isfinite(rate).all() or (rate < 0).any()
            or rule.shape != (n,) or not np.isin(rule, RULES).all()
            or not 0 <= fee < 1 or not -1 < inflation < 1):
        raise ValueError("invalid simulation inputs")
    hurdles = np.asarray(cfg["guardrails"], float)
    if (hurdles.ndim != 2 or hurdles.shape[1] != 2 or not np.isfinite(hurdles).all()
            or (hurdles < 0).any() or (hurdles > 1).any()
            or (np.diff(hurdles[:, 0]) <= 0).any() or (np.diff(hurdles[:, 1]) > 0).any()):
        raise ValueError("invalid spending guardrails")
    holding = w.copy()
    initial_fee = (1 - w[:, cash_idx]) * fee
    holding *= (1 - initial_fee[:, None])
    fees = initial_fee.copy()
    balance = holding.sum(1)
    nav = balance.copy()
    peak = np.ones(n)
    worst = initial_fee.copy()
    underwater = np.zeros(n, int)
    longest = np.zeros(n, int)
    spent = np.zeros(n)
    unmet = np.zeros(n)
    reduced = np.zeros(n)
    minimum = balance.copy()
    sales = np.zeros(n, int)
    if observe is not None:
        observe(0, holding.copy(), nav.copy())
    for month in range(1, months + 1):
        holding *= g[:, month - 1]
        before = holding.sum(1)
        nav *= np.divide(before, balance, out=np.ones(n), where=balance > 0)
        drawdown = np.maximum(0, 1 - nav / peak)
        factor = np.ones(n)
        for threshold, multiplier in hurdles:
            factor[drawdown >= threshold] = multiplier
        cpi = (1 + inflation) ** (month / 12)
        budget = rate / 12
        request = budget * np.select(
            [rule == "flex", rule == "balance", rule == "inflation"],
            [factor, before, cpi], default=1.0)
        reduced += np.where(rule == "flex", budget - request, 0)
        cash = np.minimum(request, holding[:, cash_idx])
        holding[:, cash_idx] -= cash
        # A shortfall sells other assets pro rata, including the sale fee.
        remainder = np.maximum(0, before - cash)
        sell = np.minimum(remainder, (request - cash) / (1 - fee))
        sales += sell > 1e-12
        holding *= 1 - np.divide(sell, remainder, out=np.zeros(n), where=remainder > 0)[:, None]
        paid = cash + sell * (1 - fee)
        spent += paid
        unmet += np.maximum(request - paid, 0)
        cost = sell * fee
        if month % interval == 0 and month < months:
            capital = holding.sum(1)
            trading = .5 * np.abs(holding - capital[:, None] * w).sum(1)
            cost += trading * fee
            holding = w * (capital - trading * fee)[:, None]
        fees += cost
        nav *= 1 - np.divide(cost, before, out=np.zeros(n), where=before > 0)
        peak = np.maximum(peak, nav)
        worst = np.maximum(worst, 1 - nav / peak)
        underwater = np.where(nav < peak - 1e-12, underwater + 1, 0)
        longest = np.maximum(longest, underwater)
        balance = holding.sum(1)
        minimum = np.minimum(minimum, balance)
        if observe is not None:
            observe(month, holding.copy(), nav.copy())
    return pd.DataFrame(dict(ending=balance, real_ending=balance / cpi, minimum=minimum,
                             spent=spent, cut=reduced, unpaid=unmet, fees=fees,
                             sale_months=sales, max_dd=worst, underwater_months=longest,
                             exhausted=balance < 1e-12, cagr=np.where(
                                 balance > 1e-12, nav ** (12 / months) - 1, np.nan)))


def rolling(prices, models, cfg, interval=3):
    """Evaluate all complete monthly starts. Report the upper bound on disjoint samples."""
    if (prices.empty or not np.isfinite(prices.to_numpy()).all() or (prices <= 0).any().any()
            or set(prices.columns) != set(models.columns) or not prices.columns.is_unique):
        raise ValueError("incomplete or invalid fund levels")
    if not prices.index.to_period("M").equals(pd.period_range(
            prices.index[0], prices.index[-1], freq="M")):
        raise ValueError("expected consecutive monthly observations")
    returns = prices.to_numpy()[1:] / prices.to_numpy()[:-1]
    design = pd.MultiIndex.from_product(
        [models.index, cfg["withdrawal_rates"], RULES], names=["model", "rate", "rule"]
    ).to_frame(index=False)
    w = models.loc[design.model, prices.columns].to_numpy()
    rows = []
    for years in cfg["horizons"]:
        months = years * 12
        starts = len(prices) - months
        if starts < 1:
            continue
        # Batch starting months to bound memory on longer panels.
        for begin in range(0, starts, 12):
            offsets = np.arange(begin, min(starts, begin + 12))
            batch = pd.concat([design] * len(offsets), ignore_index=True)
            paths = returns[offsets[:, None] + np.arange(months)]
            result = simulate(np.repeat(paths, len(design), axis=0), np.tile(w, (len(offsets), 1)),
                              batch.rate, batch.rule, prices.columns.get_loc(CASH), cfg, interval)
            batch["start"] = prices.index[offsets].repeat(len(design))
            batch["end"] = prices.index[offsets + months].repeat(len(design))
            batch["years"] = years
            batch["disjoint_max"] = len(returns) // months
            rows.append(pd.concat([batch, result], axis=1))
    if not rows:
        raise ValueError("no completed holding periods")
    return pd.concat(rows, ignore_index=True)


def summarize(paths):
    return paths.assign(
        loss=paths.ending < 1, real_loss=paths.real_ending < 1,
        below90=paths.ending < .9, below80=paths.ending < .8, below70=paths.ending < .7,
        shortfall=paths.unpaid > 1e-10,
    ).groupby(["model", "rate", "rule", "years"], as_index=False).agg(
        windows=("start", "size"), disjoint_max=("disjoint_max", "max"),
        median_end=("ending", "median"), worst_end=("ending", "min"),
        worst_real_end=("real_ending", "min"), loss_share=("loss", "mean"),
        real_loss_share=("real_loss", "mean"), below90=("below90", "mean"),
        below80=("below80", "mean"), below70=("below70", "mean"),
        exhausted=("exhausted", "mean"), shortfall=("shortfall", "mean"),
        median_spent=("spent", "median"), mean_cut=("cut", "mean"),
        worst_dd=("max_dd", "max"), longest_underwater=("underwater_months", "max"),
        median_cagr=("cagr", "median"), mean_fees=("fees", "mean"))


def risk_table(prices, models, cfg):
    """Ex-post covariance attribution and hypothetical stress, without return forecasts."""
    w = models.loc[:, prices.columns]
    cov = prices.pct_change().dropna().cov() * 12
    contribution = w * w.dot(cov)
    variance = contribution.sum(axis=1)
    result = contribution.div(variance.replace(0, np.nan), axis=0).add_prefix("risk_")
    result["annual_vol"] = variance ** .5
    result["us_weight"] = w.reindex(columns=["513500", "513100"], fill_value=0).sum(axis=1)
    result["cash_months_at_3pct"] = w[CASH] * 12 / .03
    result["max_asset_weight"] = w.max(axis=1)
    for name, shocks in cfg["stress_scenarios"].items():
        result[name] = w.dot(pd.Series(shocks, index=CODES)[w.columns]) / 100
    return result


def block_scenarios(prices, models, cfg, samples=1000, seed=20261212, block=12):
    """Same random contiguous blocks across all funds, candidates, rates and rules."""
    returns = prices.to_numpy()[1:] / prices.to_numpy()[:-1]
    if block > len(returns) or min(block, samples) < 1:
        raise ValueError("invalid block or sample count")
    max_months = max(cfg["horizons"]) * 12
    starts = np.random.default_rng(seed).integers(
        len(returns) - block + 1, size=(samples, (max_months + block - 1) // block))
    paths = returns[(starts[:, :, None] + np.arange(block)).reshape(samples, -1)]
    rows = []
    for years in cfg["horizons"]:
        if years < 10:
            continue
        for name, weights in models[prices.columns].iterrows():
            w = np.tile(weights.to_numpy(), (samples, 1))
            for rate in cfg["withdrawal_rates"]:
                for rule in ("fixed", "flex"):
                    r = simulate(paths[:, :years * 12], w, np.full(samples, rate),
                                 np.repeat(rule, samples), prices.columns.get_loc(CASH), cfg)
                    rows.append(dict(model=name, rule=rule, years=years, rate=rate, samples=samples,
                                     seed=seed, block=block, real_p05=r.real_ending.quantile(.05),
                                     real_median=r.real_ending.median(), real_loss=(r.real_ending < 1).mean(),
                                     dd_p95=r.max_dd.quantile(.95), spent_mean=r.spent.mean(),
                                     cut_mean=r.cut.mean(), exhausted=r.exhausted.mean()))
    return pd.DataFrame(rows)


def daily_risk(levels, models, cfg):
    """Separate full-period no-withdrawal portfolio on common NAV dates."""
    w = models.loc[:, levels.columns].to_numpy()
    fee = cfg["cost_bps"] / 10000
    initial = 1 - (1 - w[:, levels.columns.get_loc(CASH)]) * fee
    holdings = initial[:, None] * w
    values = [initial]
    periods = levels.index.to_period("M")
    end_of_month = ~periods.duplicated(keep="last")
    change = levels.to_numpy()[1:] / levels.to_numpy()[:-1]
    for i, gross in enumerate(change, 1):
        holdings *= gross
        nav = holdings.sum(1)
        if end_of_month[i] and (periods[i].ordinal - periods[0].ordinal) % 3 == 0 and i < len(change):
            nav -= fee * .5 * np.abs(holdings - nav[:, None] * w).sum(1)
            holdings = w * nav[:, None]
        values.append(nav)
    nav = pd.DataFrame(values, columns=models.index, index=levels.index)
    dd = nav / nav.cummax().clip(lower=1) - 1
    rows = []
    for name in nav:
        trough = dd[name].idxmin()
        high = nav[name].loc[:trough].idxmax()
        recovered = dd.loc[trough:, name].ge(-1e-12)
        end = recovered.idxmax() if recovered.any() else None
        rows.append(dict(model=name, max_drawdown=-dd[name].min(), peak=high, trough=trough,
                         recovered=end, days_to_recover=(end-high).days if end else None,
                         underwater_share=(dd[name] < -1e-12).mean(),
                         ulcer_index=np.sqrt((dd[name] ** 2).mean())))
    return pd.DataFrame(rows).set_index("model")
