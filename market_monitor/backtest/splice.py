from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd


def _clean(series: pd.Series) -> pd.Series:
    clean = pd.to_numeric(series, errors="coerce").dropna()
    clean.index = pd.to_datetime(clean.index, errors="raise")
    clean = clean[~clean.index.duplicated(keep="last")].sort_index()
    clean = clean[clean > 0]
    if len(clean) < 2:
        raise ValueError("series has fewer than two positive observations")
    return clean


def splice_total_return_history(
    index_series: pd.Series,
    etf_total_value: pd.Series,
    annual_tracking_difference: Optional[float] = None,
) -> Tuple[pd.Series, Dict[str, object]]:
    index_series = _clean(index_series)
    etf_total_value = _clean(etf_total_value)
    overlap = pd.concat(
        [index_series.rename("index"), etf_total_value.rename("etf")], axis=1
    ).dropna()
    if len(overlap) < 252:
        raise ValueError("overlap must contain at least 252 observations")

    years = (overlap.index[-1] - overlap.index[0]).days / 365.25
    index_growth = overlap.iloc[-1]["index"] / overlap.iloc[0]["index"]
    etf_growth = overlap.iloc[-1]["etf"] / overlap.iloc[0]["etf"]
    observed_difference = (etf_growth / index_growth) ** (1 / years) - 1
    applied_difference = (
        observed_difference
        if annual_tracking_difference is None
        else annual_tracking_difference
    )

    overlap_returns = overlap.pct_change().dropna()
    tracking_difference = overlap_returns["etf"] - overlap_returns["index"]
    correlation = overlap_returns["etf"].corr(overlap_returns["index"])
    tracking_error = tracking_difference.std(ddof=1) * np.sqrt(252)

    etf_start = etf_total_value.index[0]
    index_at_join = index_series.loc[index_series.index <= etf_start]
    if index_at_join.empty:
        raise ValueError("index history does not reach ETF inception")
    join_date = index_at_join.index[-1]
    join_level = index_at_join.iloc[-1]
    etf_join = etf_total_value.iloc[0]
    pre_index = index_series.loc[index_series.index < etf_start]
    years_to_join = (etf_start - pre_index.index).days / 365.25
    tracking_factor = np.power(1 + applied_difference, years_to_join)
    backfilled = etf_join * (pre_index / join_level) / tracking_factor
    combined = pd.concat([backfilled, etf_total_value]).sort_index()
    combined = combined[~combined.index.duplicated(keep="last")]
    combined.name = etf_total_value.name or "spliced_total_return"

    diagnostics = {
        "index_start": str(index_series.index[0].date()),
        "etf_start": str(etf_start.date()),
        "join_index_date": str(join_date.date()),
        "overlap_start": str(overlap.index[0].date()),
        "overlap_end": str(overlap.index[-1].date()),
        "overlap_observations": int(len(overlap)),
        "observed_annual_tracking_difference": float(observed_difference),
        "applied_annual_tracking_difference": float(applied_difference),
        "daily_return_correlation": float(correlation),
        "annualized_tracking_error": float(tracking_error),
    }
    return combined, diagnostics
