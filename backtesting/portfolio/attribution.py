"""Local account reconstruction from closing marks, trades and external flows."""
import numpy as np
import pandas as pd
from scipy.optimize import brentq


def xirr(dates, flows):
    """Investor sign convention. Do not select an arbitrary root for ambiguous flows."""
    cash = np.asarray(flows, float)
    t = (pd.DatetimeIndex(dates) - pd.Timestamp(dates[0])).days.to_numpy() / 365
    if not np.isfinite(cash).all() or len(t) != len(cash) or t[-1] <= 0:
        raise ValueError("invalid cash flow history")

    def npv(log_rate):
        return np.dot(cash, np.exp(-t * log_rate))

    grid = np.linspace(-8, 8, 641)
    vals = [npv(x) for x in grid]
    roots = [x for x, y in zip(grid, vals) if y == 0]
    roots += [brentq(npv, a, b) for a, b, left, right in
              zip(grid, grid[1:], vals, vals[1:]) if left * right < 0]
    return float(np.expm1(roots[0])) if len(roots) == 1 else None


def reconstruct(records, benchmarks=None):
    """All dates must have a full mark, including zero rows and CASH.

    Trades are gross signed purchases. Flows occur at close. No imputed cash interest.
    """
    data = records.copy()
    data["date"] = pd.to_datetime(data.date, errors="raise")
    numeric = ["value", "net_buy", "fee", "income", "external"]
    data[numeric] = data[numeric].apply(pd.to_numeric, errors="raise")
    if (data[["date", "code", "group"]].isna().any().any()
            or data.duplicated(["date", "code"]).any()
            or data.groupby("code").group.nunique().max() != 1
            or not np.isfinite(data[numeric]).all().all()
            or (data[["value", "fee"]] < 0).any().any()
            or (data.loc[data.code != "CASH", "external"] != 0).any()
            or (data.loc[data.code == "CASH", "net_buy"] != 0).any()):
        raise ValueError("inconsistent identifiers, amounts or cash flow placement")
    data = data.sort_values(["date", "code"])
    marks = data.pivot(index="date", columns="code", values="value")
    if len(marks) < 2 or "CASH" not in marks or marks.isna().any().any():
        raise ValueError("two or more complete snapshots including CASH required")
    totals = data.groupby("date")[numeric].sum()
    if data.loc[data.date == marks.index[0], numeric[1:]].ne(0).any().any():
        raise ValueError("opening snapshot must be flow-free")
    residual = marks.CASH.diff() + totals.net_buy + totals.fee - totals.income - totals.external
    if (residual.abs() > .011).any():
        raise ValueError(f"cash does not reconcile on {residual.abs().idxmax().date()}")
    start = totals.value.iloc[0]
    if (totals.value <= 0).any() or (totals.value - totals.external <= 0).any():
        raise ValueError("nonpositive capital, check external cash flows")
    data["pnl"] = (data.groupby("code").value.diff().fillna(0)
                   - data.net_buy - data.fee + data.income)
    data.loc[data.code == "CASH", "pnl"] = data.income - data.fee
    data["weight"] = data.value / data.date.map(totals.value)
    nav = ((totals.value - totals.external) / totals.value.shift()).fillna(1).cumprod()
    ledger = pd.DataFrame({"value": totals.value, "flow": totals.external, "nav": nav,
                           "drawdown": nav / nav.cummax() - 1})
    flows = -totals.external.copy()
    flows.iloc[0] = -start
    flows.iloc[-1] += totals.value.iloc[-1]
    stats = dict(twr=float(nav.iloc[-1] - 1), xirr=xirr(nav.index, flows),
                 max_drawdown=float(ledger.drawdown.min()), total_fees=float(totals.fee.sum()),
                 net_pnl=float(totals.value.iloc[-1] - start - totals.external.sum()))
    if benchmarks is not None:
        b = benchmarks.reindex(ledger.index)
        if (not b.index.is_unique or not np.isfinite(b.to_numpy()).all().all()
                or (b <= 0).any().any()):
            raise ValueError("benchmark levels must be positive on every account date")
        for name, series in b.items():
            # Same amounts and dates; negative units imply a funding shortfall.
            units = start / series.iloc[0] + (totals.external / series).cumsum()
            ledger["benchmark_" + name] = (units * series).where(units.cummin() >= 0)
    by_group = data.groupby(["date", "group"])[["pnl", "weight", "fee"]].sum().reset_index()
    return stats, ledger, by_group
