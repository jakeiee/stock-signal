from typing import Dict, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from .portfolio import CASH, _validate_weights


def rolling_percentile(series: pd.Series, window: int = 60, min_periods: Optional[int] = None) -> pd.Series:
    min_periods = window if min_periods is None else min_periods

    def rank(values):
        current = values[-1]
        valid = values[~np.isnan(values)]
        if np.isnan(current) or len(valid) == 0:
            return np.nan
        return float(np.mean(valid <= current))

    return series.rolling(window=window, min_periods=min_periods).apply(rank, raw=True)


def valuation_percentile_signal(frame: pd.DataFrame, window: int = 60) -> pd.Series:
    required = {"date", "pe", "pb"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError("valuation frame missing: " + ", ".join(sorted(missing)))
    monthly = frame[["date", "pe", "pb"]].copy()
    monthly["date"] = pd.to_datetime(monthly["date"], errors="raise")
    monthly = monthly.sort_values("date").drop_duplicates("date", keep="last")
    monthly = monthly.set_index("date").resample(pd.offsets.MonthEnd()).last()
    pe_pct = rolling_percentile(pd.to_numeric(monthly["pe"], errors="coerce"), window)
    pb_pct = rolling_percentile(pd.to_numeric(monthly["pb"], errors="coerce"), window)
    signal = pd.concat([pe_pct, pb_pct], axis=1).mean(axis=1, skipna=False)
    signal.name = "valuation_percentile"
    return signal.dropna()


def trend_state(series: pd.Series, months: int = 10) -> pd.Series:
    clean = pd.to_numeric(series, errors="coerce").dropna()
    clean.index = pd.to_datetime(clean.index, errors="raise")
    monthly = clean.sort_index().resample(pd.offsets.MonthEnd()).last()
    moving_average = monthly.rolling(months, min_periods=months).mean()
    state = (monthly > moving_average).where(moving_average.notna())
    state.name = "above_moving_average"
    return state.dropna()


def quarterly_rebalance_dates(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    dates = pd.DatetimeIndex(pd.to_datetime(index)).sort_values().unique()
    frame = pd.Series(dates, index=dates)
    first = frame.groupby(dates.to_period("Q")).first()
    return pd.DatetimeIndex(first.iloc[1:].tolist())


def _latest_before(series: pd.Series, date: pd.Timestamp):
    available = series.loc[series.index < date]
    return None if available.empty else available.iloc[-1]


def build_timing_targets(
    prices: pd.DataFrame,
    base_weights: Mapping[str, float],
    strategy: str,
    valuation_signals: Optional[Mapping[str, pd.Series]] = None,
    risky_assets: Sequence[str] = (),
    valuation_low: float = 0.20,
    valuation_high: float = 0.80,
    valuation_tilt: float = 0.20,
    trend_months: int = 10,
    trend_risk_off_multiplier: float = 0.70,
    theme_asset: str = "theme_proxy",
    theme_cap: float = 0.10,
) -> pd.DataFrame:
    _validate_weights(base_weights)
    if strategy not in {"fixed", "valuation", "trend", "combined"}:
        raise ValueError("unknown timing strategy")
    if not 0 <= trend_risk_off_multiplier <= 1:
        raise ValueError("trend risk-off multiplier must be between 0 and 1")
    valuation_signals = valuation_signals or {}
    trend_signals = {
        asset: trend_state(prices[asset], months=trend_months)
        for asset in risky_assets
    }
    rows = []
    dates = quarterly_rebalance_dates(prices.index)

    for date in dates:
        target = dict(base_weights)
        if strategy in {"valuation", "combined"}:
            for asset, signal in valuation_signals.items():
                value = _latest_before(signal, date)
                if value is None:
                    continue
                if value <= valuation_low:
                    target[asset] *= 1 + valuation_tilt
                elif value >= valuation_high:
                    target[asset] *= 1 - valuation_tilt

        if strategy in {"trend", "combined"}:
            for asset, signal in trend_signals.items():
                value = _latest_before(signal, date)
                if value is False or value == 0:
                    target[asset] *= trend_risk_off_multiplier

        if theme_asset in target:
            target[theme_asset] = min(target[theme_asset], theme_cap)
        non_cash = sum(weight for asset, weight in target.items() if asset != CASH)
        target[CASH] = 1.0 - non_cash
        if target[CASH] < -1e-12:
            raise ValueError("timing overlays require more than available cash")
        rows.append(pd.Series(target, name=date))

    return pd.DataFrame(rows, columns=list(base_weights))
