from dataclasses import dataclass
from typing import Dict, Iterable, Mapping, Tuple

import numpy as np
import pandas as pd

from .portfolio import CASH
from .signals import rolling_percentile


@dataclass(frozen=True)
class ConditionalAnalysisConfig:
    percentile_window_months: int = 60
    horizon_months: int = 36
    low_percentile: float = 0.25
    high_percentile: float = 0.75


def _monthly_last(frame: pd.DataFrame, columns: Iterable[str]) -> pd.DataFrame:
    monthly = frame[["date", *columns]].copy()
    monthly["date"] = pd.to_datetime(monthly["date"], errors="raise")
    monthly = monthly.sort_values("date").drop_duplicates("date", keep="last")
    monthly = monthly.set_index("date").resample(pd.offsets.MonthEnd()).last()
    return monthly.apply(pd.to_numeric, errors="coerce")


def build_csi300_factor_frame(
    valuation: pd.DataFrame,
    total_return: pd.DataFrame,
    risk_premium_history: pd.DataFrame,
    config: ConditionalAnalysisConfig = ConditionalAnalysisConfig(),
) -> pd.DataFrame:
    values = _monthly_last(valuation, ["close", "pe", "pb"]).rename(
        columns={"close": "price_close"}
    )
    total = _monthly_last(total_return, ["close"]).rename(
        columns={"close": "total_return_close"}
    )
    risk_premium = _monthly_last(risk_premium_history, ["risk_premium"])
    frame = values.join(risk_premium, how="left").join(total, how="left")
    frame["risk_premium"] = frame["risk_premium"].ffill(limit=2)

    for column in ["price_close", "pe", "pb"]:
        frame.loc[frame[column] <= 0, column] = np.nan
    frame.loc[frame["total_return_close"] <= 0, "total_return_close"] = np.nan

    frame["earnings_yield"] = 1.0 / frame["pe"]
    frame["roe_proxy"] = frame["pb"] / frame["pe"]
    frame["earnings_proxy"] = frame["price_close"] / frame["pe"]
    frame["book_value_proxy"] = frame["price_close"] / frame["pb"]
    frame["earnings_growth_yoy"] = frame["earnings_proxy"].pct_change(12)
    frame["book_growth_yoy"] = frame["book_value_proxy"].pct_change(12)
    frame["dividend_contribution_12m"] = (
        frame["total_return_close"].pct_change(12).add(1.0)
        / frame["price_close"].pct_change(12).add(1.0)
        - 1.0
    )
    frame["trend_ratio_10m"] = (
        frame["price_close"]
        / frame["price_close"].rolling(10, min_periods=10).mean()
        - 1.0
    )

    window = config.percentile_window_months
    percentile_inputs = {
        "pe_percentile": "pe",
        "pb_percentile": "pb",
        "risk_premium_percentile": "risk_premium",
        "roe_percentile": "roe_proxy",
        "earnings_growth_percentile": "earnings_growth_yoy",
        "dividend_percentile": "dividend_contribution_12m",
        "trend_percentile": "trend_ratio_10m",
    }
    for output, source in percentile_inputs.items():
        frame[output] = rolling_percentile(frame[source], window=window)
    frame["valuation_percentile"] = frame[["pe_percentile", "pb_percentile"]].mean(
        axis=1, skipna=False
    )
    return frame


def add_forward_outcomes(
    factors: pd.DataFrame,
    daily_total_return: pd.DataFrame,
    config: ConditionalAnalysisConfig = ConditionalAnalysisConfig(),
) -> pd.DataFrame:
    daily = daily_total_return[["date", "close"]].copy()
    daily["date"] = pd.to_datetime(daily["date"], errors="raise")
    daily["close"] = pd.to_numeric(daily["close"], errors="coerce")
    daily = daily.dropna().sort_values("date").drop_duplicates("date", keep="last")
    daily = daily.loc[daily["close"] > 0].set_index("date")["close"]
    output = factors.copy()
    cagr = []
    drawdown = []
    volatility = []
    observations = []

    for start in output.index:
        start_values = daily.loc[daily.index <= start]
        end_target = start + pd.DateOffset(months=config.horizon_months)
        future = daily.loc[(daily.index > start) & (daily.index <= end_target)]
        if start_values.empty or future.empty or daily.index[-1] < end_target - pd.Timedelta(days=7):
            cagr.append(np.nan)
            drawdown.append(np.nan)
            volatility.append(np.nan)
            observations.append(0)
            continue
        path = pd.concat(
            [pd.Series([start_values.iloc[-1]], index=[start]), future]
        ).loc[lambda value: ~value.index.duplicated(keep="last")]
        years = config.horizon_months / 12.0
        cagr.append(float((path.iloc[-1] / path.iloc[0]) ** (1.0 / years) - 1.0))
        drawdown.append(float((path / path.cummax() - 1.0).min()))
        returns = path.pct_change().dropna()
        volatility.append(float(returns.std(ddof=1) * np.sqrt(252)))
        observations.append(int(len(path)))

    output["forward_cagr"] = cagr
    output["forward_max_drawdown"] = drawdown
    output["forward_volatility"] = volatility
    output["forward_observations"] = observations
    return output


def _stats(frame: pd.DataFrame) -> Dict[str, float]:
    valid = frame[["forward_cagr", "forward_max_drawdown", "forward_volatility"]].dropna()
    if valid.empty:
        return {"n": 0}
    return {
        "n": int(len(valid)),
        "median_cagr": float(valid["forward_cagr"].median()),
        "positive_share": float((valid["forward_cagr"] > 0).mean()),
        "median_max_drawdown": float(valid["forward_max_drawdown"].median()),
        "median_volatility": float(valid["forward_volatility"].median()),
    }


def _rank_correlation(frame: pd.DataFrame, factor: str, outcome: str):
    valid = frame[[factor, outcome]].dropna()
    if len(valid) < 3 or valid[factor].nunique() < 2 or valid[outcome].nunique() < 2:
        return None
    value = valid[factor].rank().corr(valid[outcome].rank())
    return None if pd.isna(value) else float(value)


def summarize_factor(
    frame: pd.DataFrame,
    factor: str,
    percentile: str,
    config: ConditionalAnalysisConfig = ConditionalAnalysisConfig(),
) -> Dict[str, object]:
    columns = list(
        dict.fromkeys(
            [factor, percentile, "forward_cagr", "forward_max_drawdown", "forward_volatility"]
        )
    )
    usable = frame[columns].dropna()
    annual = usable.groupby(usable.index.year, sort=True).tail(1)
    cohort_correlations = []
    step = max(1, config.horizon_months // 12)
    for offset in range(step):
        cohort = annual.iloc[offset::step]
        value = _rank_correlation(cohort, factor, "forward_cagr")
        if value is not None:
            cohort_correlations.append(value)
    low = annual.loc[annual[percentile] <= config.low_percentile]
    high = annual.loc[annual[percentile] >= config.high_percentile]
    middle = annual.loc[
        (annual[percentile] > config.low_percentile)
        & (annual[percentile] < config.high_percentile)
    ]
    return {
        "monthly_observations": int(len(usable)),
        "annual_observations": int(len(annual)),
        "monthly_rank_correlation": {
            outcome: _rank_correlation(usable, factor, outcome)
            for outcome in ("forward_cagr", "forward_max_drawdown", "forward_volatility")
        },
        "annual_rank_correlation": {
            outcome: _rank_correlation(annual, factor, outcome)
            for outcome in ("forward_cagr", "forward_max_drawdown", "forward_volatility")
        },
        "nonoverlap_cohort_cagr_correlations": cohort_correlations,
        "nonoverlap_cohort_median_correlation": (
            None if not cohort_correlations else float(np.median(cohort_correlations))
        ),
        "annual_groups": {
            "low": _stats(low),
            "middle": _stats(middle),
            "high": _stats(high),
        },
    }


def summarize_regimes(frame: pd.DataFrame) -> Dict[str, Dict[str, float]]:
    valid = frame.dropna(
        subset=[
            "valuation_percentile",
            "risk_premium_percentile",
            "earnings_growth_yoy",
            "forward_cagr",
            "forward_max_drawdown",
            "forward_volatility",
        ]
    )
    annual = valid.groupby(valid.index.year, sort=True).tail(1)
    cheap = annual["valuation_percentile"] <= 0.25
    high_erp = annual["risk_premium_percentile"] >= 0.75
    expensive = annual["valuation_percentile"] >= 0.75
    low_erp = annual["risk_premium_percentile"] <= 0.25
    earnings_ok = annual["earnings_growth_yoy"] >= 0
    return {
        "cheap_high_erp": _stats(annual.loc[cheap & high_erp]),
        "cheap_high_erp_earnings_nonnegative": _stats(
            annual.loc[cheap & high_erp & earnings_ok]
        ),
        "cheap_high_erp_earnings_negative": _stats(
            annual.loc[cheap & high_erp & ~earnings_ok]
        ),
        "expensive_or_low_erp": _stats(annual.loc[expensive | low_erp]),
        "other": _stats(annual.loc[~(cheap & high_erp) & ~(expensive | low_erp)]),
    }


def csi300_target_weights(
    base_weights: Mapping[str, float],
    csi300_weight: float,
    funding_mode: str = "red_sp_proportional",
) -> Dict[str, float]:
    target = dict(base_weights)
    delta = csi300_weight - float(base_weights["csi300"])
    target["csi300"] = csi300_weight
    other_equity_assets = [
        asset
        for asset in ("red_low_vol", "sp500_cny", "nasdaq100", "chinext")
        if float(base_weights.get(asset, 0.0)) > 0
    ]
    other_equity_total = sum(float(base_weights[asset]) for asset in other_equity_assets)
    funding_shares = {
        "cash": {CASH: 1.0},
        "red_only": {"red_low_vol": 1.0},
        "sp500_only": {"sp500_cny": 1.0},
        "red_sp_equal": {"red_low_vol": 0.5, "sp500_cny": 0.5},
        "red_sp_proportional": {"red_low_vol": 1.0 / 3.0, "sp500_cny": 2.0 / 3.0},
        "all_other_equity_proportional": {
            asset: float(base_weights[asset]) / other_equity_total
            for asset in other_equity_assets
        },
    }
    if funding_mode not in funding_shares:
        raise ValueError("unknown CSI300 funding mode")
    for asset, share in funding_shares[funding_mode].items():
        target[asset] -= delta * share
    if min(target.values()) < 0 or not np.isclose(sum(target.values()), 1.0):
        raise ValueError("conditional target weights are invalid")
    return target


def build_conditional_targets(
    trading_index: pd.DatetimeIndex,
    factor_frame: pd.DataFrame,
    base_weights: Mapping[str, float],
    strategy: str,
    low: float = 0.20,
    high: float = 0.80,
    funding_mode: str = "red_sp_proportional",
) -> pd.DataFrame:
    if strategy not in {"fixed", "valuation", "valuation_erp", "valuation_erp_earnings"}:
        raise ValueError("unknown CSI300 conditional strategy")
    dates = pd.DatetimeIndex(pd.to_datetime(trading_index)).sort_values().unique()
    first_by_quarter = pd.Series(dates, index=dates).groupby(dates.to_period("Q")).first()
    rebalance_dates = pd.DatetimeIndex(first_by_quarter.iloc[1:].tolist())
    rows = []
    for date in rebalance_dates:
        available = factor_frame.loc[factor_frame.index < date]
        csi_weight = float(base_weights["csi300"])
        if strategy != "fixed" and not available.empty:
            latest = available.iloc[-1]
            valuation = latest.get("valuation_percentile")
            erp = latest.get("risk_premium_percentile")
            earnings = latest.get("earnings_growth_yoy")
            if strategy == "valuation":
                if pd.notna(valuation) and valuation <= low:
                    csi_weight = 0.18
                elif pd.notna(valuation) and valuation >= high:
                    csi_weight = 0.12
            else:
                cheap = pd.notna(valuation) and pd.notna(erp) and valuation <= low and erp >= high
                expensive = pd.notna(valuation) and valuation >= high
                low_erp = pd.notna(erp) and erp <= low
                if cheap and (
                    strategy == "valuation_erp"
                    or (pd.notna(earnings) and earnings >= 0)
                ):
                    csi_weight = 0.18
                elif expensive or low_erp:
                    csi_weight = 0.12
        rows.append(
            pd.Series(
                csi300_target_weights(base_weights, csi_weight, funding_mode=funding_mode),
                name=date,
            )
        )
    return pd.DataFrame(rows, columns=list(base_weights))
