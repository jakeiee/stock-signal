from dataclasses import dataclass
from typing import Dict, Optional, Sequence, Tuple

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class ValuationBacktestConfig:
    percentile_method: str = "rolling"
    percentile_window_months: int = 60
    min_history_months: int = 60
    horizons_years: Tuple[int, ...] = (1, 3, 5)
    low_percentile: float = 0.25
    high_percentile: float = 0.75

    def __post_init__(self):
        if self.percentile_method not in {"rolling", "expanding"}:
            raise ValueError("percentile_method must be rolling or expanding")
        if self.percentile_window_months < 1 or self.min_history_months < 1:
            raise ValueError("percentile windows must be positive")
        if self.min_history_months > self.percentile_window_months and self.percentile_method == "rolling":
            raise ValueError("min_history_months cannot exceed percentile_window_months")
        if not 0 < self.low_percentile < self.high_percentile < 1:
            raise ValueError("percentile thresholds must satisfy 0 < low < high < 1")


def _percentile_rank(values: np.ndarray) -> float:
    current = values[-1]
    valid = values[~np.isnan(values)]
    if np.isnan(current) or valid.size == 0:
        return np.nan
    return float(np.mean(valid <= current))


def _percentiles(series: pd.Series, config: ValuationBacktestConfig) -> pd.Series:
    if config.percentile_method == "rolling":
        return series.rolling(
            window=config.percentile_window_months,
            min_periods=config.min_history_months,
        ).apply(_percentile_rank, raw=True)
    return series.expanding(min_periods=config.min_history_months).apply(
        _percentile_rank, raw=True
    )


def _prepare_monthly(frame: pd.DataFrame, roe_column: Optional[str]) -> pd.DataFrame:
    required = {"date", "close", "pe", "pb"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError("missing required columns: " + ", ".join(sorted(missing)))

    columns = ["date", "close", "pe", "pb"]
    if roe_column:
        if roe_column not in frame.columns:
            raise ValueError("ROE column not found: " + roe_column)
        columns.append(roe_column)

    monthly = frame[columns].copy()
    monthly["date"] = pd.to_datetime(monthly["date"], errors="raise")
    for column in columns[1:]:
        monthly[column] = pd.to_numeric(monthly[column], errors="coerce")
    monthly = monthly.sort_values("date").drop_duplicates("date", keep="last")
    monthly["source_date"] = monthly["date"]
    monthly = monthly.set_index("date").resample(pd.offsets.MonthEnd()).last()

    for column in ["close", "pe", "pb"]:
        monthly.loc[monthly[column] <= 0, column] = np.nan

    if roe_column:
        monthly["roe_signal"] = monthly[roe_column].where(monthly[roe_column] > 0)
        roe_source = "reported"
    else:
        monthly["roe_signal"] = monthly["pb"] / monthly["pe"]
        roe_source = "pb_divided_by_pe_proxy"

    monthly.attrs["roe_source"] = roe_source
    return monthly.reset_index()


def _stats(values: pd.Series) -> Dict[str, float]:
    clean = values.dropna()
    if clean.empty:
        return {"n": 0}
    return {
        "n": int(len(clean)),
        "mean_cagr": float(clean.mean()),
        "median_cagr": float(clean.median()),
        "positive_share": float((clean > 0).mean()),
        "p10": float(clean.quantile(0.10)),
        "p90": float(clean.quantile(0.90)),
    }


def _grouped(
    frame: pd.DataFrame,
    signal: str,
    outcome: str,
    config: ValuationBacktestConfig,
) -> Dict[str, Dict[str, float]]:
    valid = frame[[signal, outcome]].dropna()
    low = valid[signal] <= config.low_percentile
    high = valid[signal] >= config.high_percentile
    middle = ~(low | high)
    return {
        "low": _stats(valid.loc[low, outcome]),
        "middle": _stats(valid.loc[middle, outcome]),
        "high": _stats(valid.loc[high, outcome]),
    }


def _quality_value_groups(frame: pd.DataFrame, outcome: str) -> Dict[str, Dict[str, float]]:
    valid = frame[["pb_percentile", "roe_percentile", outcome]].dropna()
    low_pb = valid["pb_percentile"] <= 0.5
    high_roe = valid["roe_percentile"] > 0.5
    return {
        "low_pb_high_roe": _stats(valid.loc[low_pb & high_roe, outcome]),
        "low_pb_low_roe": _stats(valid.loc[low_pb & ~high_roe, outcome]),
        "high_pb_high_roe": _stats(valid.loc[~low_pb & high_roe, outcome]),
        "high_pb_low_roe": _stats(valid.loc[~low_pb & ~high_roe, outcome]),
    }


def _rank_correlation(frame: pd.DataFrame, signal: str, outcome: str) -> Optional[float]:
    valid = frame[[signal, outcome]].dropna()
    if len(valid) < 3:
        return None
    signal_ranks = valid[signal].rank()
    outcome_ranks = valid[outcome].rank()
    if signal_ranks.nunique() < 2 or outcome_ranks.nunique() < 2:
        return None
    value = signal_ranks.corr(outcome_ranks)
    return None if pd.isna(value) else float(value)


def run_valuation_backtest(
    frame: pd.DataFrame,
    config: ValuationBacktestConfig = ValuationBacktestConfig(),
    roe_column: Optional[str] = None,
) -> Dict[str, object]:
    monthly = _prepare_monthly(frame, roe_column)
    roe_source = monthly.attrs.get("roe_source", "unknown")
    monthly["pe_percentile"] = _percentiles(monthly["pe"], config)
    monthly["pb_percentile"] = _percentiles(monthly["pb"], config)
    monthly["roe_percentile"] = _percentiles(monthly["roe_signal"], config)

    usable = monthly.dropna(subset=["close", "pe", "pb"])
    if usable.empty:
        raise ValueError("no usable positive close/PE/PB observations")

    latest = usable.iloc[-1]
    result = {
        "sample": {
            "start": str(usable.iloc[0]["source_date"].date()),
            "end": str(latest["source_date"].date()),
            "months": int(len(monthly)),
            "usable_months": int(len(usable)),
        },
        "method": {
            "percentile": config.percentile_method,
            "window_months": config.percentile_window_months,
            "min_history_months": config.min_history_months,
            "roe_source": roe_source,
            "return_type": "price_return",
        },
        "current": {
            "date": str(latest["source_date"].date()),
            "pe": float(latest["pe"]),
            "pb": float(latest["pb"]),
            "roe_signal": float(latest["roe_signal"]),
            "pe_percentile": None if pd.isna(latest["pe_percentile"]) else float(latest["pe_percentile"]),
            "pb_percentile": None if pd.isna(latest["pb_percentile"]) else float(latest["pb_percentile"]),
            "roe_percentile": None if pd.isna(latest["roe_percentile"]) else float(latest["roe_percentile"]),
        },
        "forward": {},
        "warnings": [
            "Monthly forward returns overlap; annual snapshots are included as a robustness check.",
            "Price returns exclude cash distributions unless the input close series is total-return adjusted.",
        ],
    }

    for years in config.horizons_years:
        outcome = "forward_{}y_cagr".format(years)
        periods = years * 12
        monthly[outcome] = (
            monthly["close"].shift(-periods) / monthly["close"]
        ) ** (1.0 / years) - 1
        annual = monthly.groupby(monthly["date"].dt.year, sort=True).tail(1)
        valid = monthly[["pe_percentile", "pb_percentile", "roe_percentile", outcome]].dropna()
        result["forward"][str(years)] = {
            "monthly_observations": int(len(valid)),
            "pe": _grouped(monthly, "pe_percentile", outcome, config),
            "pb": _grouped(monthly, "pb_percentile", outcome, config),
            "pb_roe": _quality_value_groups(monthly, outcome),
            "annual_snapshot": {
                "observations": int(
                    len(
                        annual[
                            ["pe_percentile", "pb_percentile", "roe_percentile", outcome]
                        ].dropna()
                    )
                ),
                "pe": _grouped(annual, "pe_percentile", outcome, config),
                "pb": _grouped(annual, "pb_percentile", outcome, config),
                "pb_roe": _quality_value_groups(annual, outcome),
            },
            "rank_correlation": {
                "pe": _rank_correlation(monthly, "pe_percentile", outcome),
                "pb": _rank_correlation(monthly, "pb_percentile", outcome),
                "roe": _rank_correlation(monthly, "roe_percentile", outcome),
            },
        }

    return result
