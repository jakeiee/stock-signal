from dataclasses import dataclass
from typing import Dict

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class MonthlyExposureConfig:
    transaction_cost_bps: float = 10.0
    percentile_window_months: int = 60
    percentile_min_history_months: int = 60
    volatility_lookback_months: int = 12

    def __post_init__(self):
        if self.transaction_cost_bps < 0:
            raise ValueError("transaction_cost_bps must be non-negative")
        if self.percentile_window_months < 2:
            raise ValueError("percentile_window_months must be at least two")
        if not 2 <= self.percentile_min_history_months <= self.percentile_window_months:
            raise ValueError("percentile history must be between two and the window")
        if self.volatility_lookback_months < 2:
            raise ValueError("volatility_lookback_months must be at least two")


def _percentile_rank(values: np.ndarray) -> float:
    current = values[-1]
    valid = values[~np.isnan(values)]
    if np.isnan(current) or valid.size == 0:
        return np.nan
    return float(np.mean(valid <= current))


def prepare_monthly_signals(
    frame: pd.DataFrame,
    config: MonthlyExposureConfig = MonthlyExposureConfig(),
) -> pd.DataFrame:
    required = {"date", "close", "pe"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError("missing required columns: " + ", ".join(sorted(missing)))

    monthly = frame[["date", "close", "pe"]].copy()
    monthly["date"] = pd.to_datetime(monthly["date"], errors="raise")
    monthly["close"] = pd.to_numeric(monthly["close"], errors="coerce")
    monthly["pe"] = pd.to_numeric(monthly["pe"], errors="coerce")
    monthly = monthly.sort_values("date").drop_duplicates("date", keep="last")
    monthly = monthly.set_index("date").resample(pd.offsets.MonthEnd()).last()
    monthly.loc[monthly["close"] <= 0, "close"] = np.nan
    monthly.loc[monthly["pe"] <= 0, "pe"] = np.nan
    monthly["return"] = monthly["close"].pct_change(fill_method=None)
    monthly["pe_percentile"] = monthly["pe"].rolling(
        config.percentile_window_months,
        min_periods=config.percentile_min_history_months,
    ).apply(_percentile_rank, raw=True)
    monthly["realized_volatility"] = (
        monthly["return"]
        .rolling(
            config.volatility_lookback_months,
            min_periods=config.volatility_lookback_months,
        )
        .std(ddof=1)
        * np.sqrt(12)
    )
    return monthly


def valuation_exposure(
    percentile: pd.Series,
    mode: str,
    threshold: float,
) -> pd.Series:
    if not 0 < threshold < 1:
        raise ValueError("threshold must be between zero and one")
    valid = percentile.notna()
    exposure = pd.Series(np.nan, index=percentile.index, dtype="float64")
    if mode == "low_only":
        exposure.loc[valid] = (percentile.loc[valid] <= threshold).astype(float)
    elif mode == "high_only":
        exposure.loc[valid] = (percentile.loc[valid] >= threshold).astype(float)
    elif mode == "high_half":
        exposure.loc[valid] = np.where(percentile.loc[valid] > threshold, 0.5, 1.0)
    elif mode == "high_zero":
        exposure.loc[valid] = np.where(percentile.loc[valid] > threshold, 0.0, 1.0)
    elif mode == "linear":
        exposure.loc[valid] = (1.0 - percentile.loc[valid]).clip(0.0, 1.0)
    else:
        raise ValueError("unknown valuation exposure mode: " + mode)
    return exposure


def target_volatility_exposure(
    realized_volatility: pd.Series,
    target_volatility: float,
) -> pd.Series:
    if target_volatility <= 0:
        raise ValueError("target_volatility must be positive")
    exposure = target_volatility / realized_volatility
    return exposure.replace([np.inf, -np.inf], np.nan).clip(0.0, 1.0)


def run_monthly_exposure_backtest(
    monthly_returns: pd.Series,
    decision_exposure: pd.Series,
    transaction_cost_bps: float = 10.0,
) -> Dict[str, object]:
    if transaction_cost_bps < 0:
        raise ValueError("transaction_cost_bps must be non-negative")

    aligned = pd.concat(
        [monthly_returns.rename("return"), decision_exposure.rename("decision")],
        axis=1,
    )
    aligned["exposure"] = aligned["decision"].shift(1)
    aligned = aligned.dropna(subset=["return", "exposure"])
    if len(aligned) < 2:
        raise ValueError("fewer than two investable monthly observations")

    aligned["turnover"] = aligned["exposure"].diff().abs().fillna(0.0)
    aligned["strategy_return"] = (
        aligned["exposure"] * aligned["return"]
        - aligned["turnover"] * transaction_cost_bps / 10000.0
    )
    aligned["equity"] = (1.0 + aligned["strategy_return"]).cumprod()

    elapsed_years = max(
        (aligned.index[-1] - aligned.index[0]).days / 365.25,
        len(aligned) / 12.0,
    )
    ending_value = float(aligned["equity"].iloc[-1])
    cagr = ending_value ** (1.0 / elapsed_years) - 1.0
    volatility = float(aligned["strategy_return"].std(ddof=1) * np.sqrt(12))
    sharpe = (
        float(aligned["strategy_return"].mean() / aligned["strategy_return"].std(ddof=1) * np.sqrt(12))
        if aligned["strategy_return"].std(ddof=1) > 0
        else 0.0
    )
    drawdown = aligned["equity"] / aligned["equity"].cummax() - 1.0
    max_drawdown = float(drawdown.min())

    return {
        "start": str(aligned.index[0].date()),
        "end": str(aligned.index[-1].date()),
        "months": int(len(aligned)),
        "ending_value": ending_value,
        "cagr": float(cagr),
        "annualized_volatility": volatility,
        "max_drawdown": max_drawdown,
        "sharpe_zero_cash_rate": sharpe,
        "calmar": None if max_drawdown == 0 else float(cagr / abs(max_drawdown)),
        "annual_turnover": float(aligned["turnover"].mean() * 12),
        "average_exposure": float(aligned["exposure"].mean()),
        "series": aligned,
    }


def matched_buy_and_hold(
    monthly_returns: pd.Series,
    strategy_result: Dict[str, object],
    transaction_cost_bps: float = 0.0,
) -> Dict[str, object]:
    start = pd.Timestamp(str(strategy_result["start"]))
    decision = pd.Series(1.0, index=monthly_returns.index, dtype="float64")
    decision.loc[decision.index < start - pd.offsets.MonthEnd(1)] = np.nan
    return run_monthly_exposure_backtest(
        monthly_returns,
        decision,
        transaction_cost_bps=transaction_cost_bps,
    )
