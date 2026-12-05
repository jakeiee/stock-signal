import math
from dataclasses import dataclass
from typing import Dict, Mapping

import numpy as np
import pandas as pd


CASH = "CASH"


@dataclass(frozen=True)
class PortfolioBacktestConfig:
    rebalance_frequency: str = "quarterly"
    transaction_cost_bps: float = 10.0
    annual_cash_yield: float = 0.015
    trading_days_per_year: int = 252

    def __post_init__(self):
        if self.rebalance_frequency not in {"monthly", "quarterly", "annual"}:
            raise ValueError("rebalance_frequency must be monthly, quarterly, or annual")
        if self.transaction_cost_bps < 0:
            raise ValueError("transaction_cost_bps cannot be negative")
        if self.annual_cash_yield < -1:
            raise ValueError("annual_cash_yield must be greater than -100%")


def _period_key(date: pd.Timestamp, frequency: str):
    if frequency == "monthly":
        return date.to_period("M")
    if frequency == "quarterly":
        return date.to_period("Q")
    return date.to_period("Y")


def _validate_weights(weights: Mapping[str, float]):
    if not weights:
        raise ValueError("weights cannot be empty")
    if any(weight < 0 for weight in weights.values()):
        raise ValueError("long-only backtest does not accept negative weights")
    total = sum(weights.values())
    if not math.isclose(total, 1.0, abs_tol=1e-9):
        raise ValueError("weights must sum to 1.0, got {:.12f}".format(total))


def _prepare_prices(prices: pd.DataFrame, assets) -> pd.DataFrame:
    missing = set(assets).difference(prices.columns)
    if missing:
        raise ValueError("missing price columns: " + ", ".join(sorted(missing)))
    frame = prices[list(assets)].copy()
    frame.index = pd.to_datetime(frame.index, errors="raise")
    frame = frame.sort_index().loc[lambda value: ~value.index.duplicated(keep="last")]
    frame = frame.apply(pd.to_numeric, errors="coerce")
    frame = frame.where(frame > 0)
    first_dates = [frame[column].first_valid_index() for column in frame.columns]
    if any(date is None for date in first_dates):
        raise ValueError("at least one asset has no valid prices")
    frame = frame.loc[max(first_dates):].ffill().dropna()
    if len(frame) < 2:
        raise ValueError("not enough synchronized price observations")
    return frame


def _metrics(equity: pd.Series, returns: pd.Series, config: PortfolioBacktestConfig):
    years = (equity.index[-1] - equity.index[0]).days / 365.25
    total_return = equity.iloc[-1] / equity.iloc[0] - 1
    cagr = (equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1 if years > 0 else np.nan
    volatility = returns.std(ddof=1) * math.sqrt(config.trading_days_per_year)
    drawdown = equity / equity.cummax() - 1
    trough = drawdown.idxmin()
    peak = equity.loc[:trough].idxmax()
    peak_value = equity.loc[peak]
    recovered = equity.loc[trough:][equity.loc[trough:] >= peak_value]
    recovery = None if recovered.empty else recovered.index[0]
    rolling_three_year = (
        equity / equity.shift(config.trading_days_per_year * 3)
    ) ** (1 / 3) - 1
    annual = equity.resample(pd.offsets.YearEnd()).last().pct_change().dropna()
    excess_return = returns.mean() * config.trading_days_per_year - config.annual_cash_yield
    sharpe = excess_return / volatility if volatility > 0 else None
    max_drawdown = float(drawdown.min())
    return {
        "start": str(equity.index[0].date()),
        "end": str(equity.index[-1].date()),
        "observations": int(len(equity)),
        "total_return": float(total_return),
        "cagr": float(cagr),
        "annualized_volatility": float(volatility),
        "sharpe": None if sharpe is None else float(sharpe),
        "max_drawdown": max_drawdown,
        "max_drawdown_peak": str(peak.date()),
        "max_drawdown_trough": str(trough.date()),
        "max_drawdown_recovery": None if recovery is None else str(recovery.date()),
        "recovery_days": None if recovery is None else int((recovery - peak).days),
        "worst_rolling_3y_cagr": None if rolling_three_year.dropna().empty else float(rolling_three_year.min()),
        "positive_rolling_3y_share": None if rolling_three_year.dropna().empty else float((rolling_three_year.dropna() > 0).mean()),
        "calmar": float(cagr / abs(max_drawdown)) if max_drawdown < 0 else None,
        "worst_calendar_year": None if annual.empty else float(annual.min()),
        "best_calendar_year": None if annual.empty else float(annual.max()),
        "annual_returns": {str(index.year): float(value) for index, value in annual.items()},
    }


def run_portfolio_backtest(
    prices: pd.DataFrame,
    weights: Mapping[str, float],
    config: PortfolioBacktestConfig = PortfolioBacktestConfig(),
) -> Dict[str, object]:
    _validate_weights(weights)
    market_assets = [asset for asset in weights if asset != CASH]
    frame = _prepare_prices(prices, market_assets)
    market_returns = frame.pct_change().fillna(0.0)
    cash_daily_return = (1 + config.annual_cash_yield) ** (
        1 / config.trading_days_per_year
    ) - 1

    holdings = {asset: float(weight) for asset, weight in weights.items()}
    equity_values = [1.0]
    return_values = [0.0]
    turnover_values = [0.0]
    cost_values = [0.0]
    previous_period = _period_key(frame.index[0], config.rebalance_frequency)
    cost_rate = config.transaction_cost_bps / 10000.0

    for date in frame.index[1:]:
        total_before = sum(holdings.values())
        for asset in holdings:
            asset_return = cash_daily_return if asset == CASH else market_returns.at[date, asset]
            holdings[asset] *= 1 + asset_return

        total_after_returns = sum(holdings.values())
        current_period = _period_key(date, config.rebalance_frequency)
        turnover = 0.0
        cost = 0.0
        if current_period != previous_period:
            current_weights = {
                asset: value / total_after_returns for asset, value in holdings.items()
            }
            turnover = 0.5 * sum(
                abs(weights[asset] - current_weights[asset]) for asset in weights
            )
            cost = total_after_returns * turnover * cost_rate
            investable = total_after_returns - cost
            holdings = {asset: investable * weights[asset] for asset in weights}
            previous_period = current_period

        total_after = sum(holdings.values())
        equity_values.append(total_after)
        return_values.append(total_after / total_before - 1)
        turnover_values.append(turnover)
        cost_values.append(cost)

    equity = pd.Series(equity_values, index=frame.index, name="equity")
    returns = pd.Series(return_values, index=frame.index, name="return")
    result = _metrics(equity, returns, config)
    result.update(
        {
            "weights": dict(weights),
            "rebalance_frequency": config.rebalance_frequency,
            "transaction_cost_bps": config.transaction_cost_bps,
            "annual_cash_yield": config.annual_cash_yield,
            "total_turnover": float(sum(turnover_values)),
            "total_cost_fraction_of_initial": float(sum(cost_values)),
            "equity": equity,
            "returns": returns,
        }
    )
    return result


def serializable_result(result: Mapping[str, object]) -> Dict[str, object]:
    return {
        key: value
        for key, value in result.items()
        if key not in {"equity", "returns"}
    }
