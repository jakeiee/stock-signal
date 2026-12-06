from typing import Dict, Iterable, Mapping, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import minimize

from .portfolio import CASH, PortfolioBacktestConfig, _period_key, _prepare_prices, _validate_weights


def equal_risk_contribution_weights(
    covariance: pd.DataFrame,
    min_weight: float = 0.02,
    max_weight: float = 0.70,
) -> Dict[str, float]:
    if covariance.shape[0] != covariance.shape[1] or covariance.empty:
        raise ValueError("covariance must be a non-empty square matrix")
    if list(covariance.index) != list(covariance.columns):
        raise ValueError("covariance index and columns must match")
    if min_weight < 0 or max_weight <= min_weight:
        raise ValueError("invalid weight bounds")
    count = len(covariance)
    if min_weight * count > 1 or max_weight * count < 1:
        raise ValueError("weight bounds cannot sum to one")

    matrix = covariance.to_numpy(dtype=float)
    if not np.isfinite(matrix).all():
        raise ValueError("covariance contains non-finite values")
    matrix = (matrix + matrix.T) / 2
    ridge = max(float(np.trace(matrix)) / max(count, 1), 1.0) * 1e-10
    matrix = matrix + np.eye(count) * ridge
    volatility = np.sqrt(np.clip(np.diag(matrix), 1e-16, None))
    initial = 1.0 / volatility
    initial /= initial.sum()
    initial = np.clip(initial, min_weight, max_weight)
    initial /= initial.sum()

    def objective(weights):
        marginal = matrix @ weights
        variance = float(weights @ marginal)
        contributions = weights * marginal / variance
        return float(np.sum((contributions - 1.0 / count) ** 2))

    result = minimize(
        objective,
        initial,
        method="SLSQP",
        bounds=[(min_weight, max_weight)] * count,
        constraints=[{"type": "eq", "fun": lambda weights: weights.sum() - 1.0}],
        options={"ftol": 1e-12, "maxiter": 1000},
    )
    if not result.success:
        raise RuntimeError("risk parity optimization failed: {}".format(result.message))
    weights = result.x / result.x.sum()
    return {asset: float(weight) for asset, weight in zip(covariance.columns, weights)}


def build_rolling_risk_parity_targets(
    prices: pd.DataFrame,
    core_assets: Sequence[str],
    fixed_weights: Mapping[str, float],
    core_weight: float,
    lookback_months: int = 60,
    min_history_months: int = 36,
    min_core_share: float = 0.02,
    max_core_share: float = 0.70,
) -> pd.DataFrame:
    if not 0 < core_weight < 1:
        raise ValueError("core_weight must be between zero and one")
    if not np.isclose(sum(fixed_weights.values()) + core_weight, 1.0):
        raise ValueError("fixed weights plus core weight must sum to one")
    if min_history_months > lookback_months:
        raise ValueError("minimum history cannot exceed lookback")

    daily = _prepare_prices(prices, core_assets)
    monthly = daily.resample(pd.offsets.MonthEnd()).last().pct_change().dropna(how="any")
    quarter_starts = daily.groupby(daily.index.to_period("Q")).head(1).index
    rows = []
    dates = []
    for date in quarter_starts:
        available = monthly.loc[monthly.index < date].tail(lookback_months)
        if len(available) < min_history_months:
            continue
        covariance = available.cov() * 12.0
        core_shares = equal_risk_contribution_weights(
            covariance,
            min_weight=min_core_share,
            max_weight=max_core_share,
        )
        row = {asset: core_shares[asset] * core_weight for asset in core_assets}
        row.update(fixed_weights)
        rows.append(row)
        dates.append(date)
    if not rows:
        raise ValueError("insufficient history for risk parity targets")
    return pd.DataFrame(rows, index=pd.DatetimeIndex(dates)).sort_index()


def run_portfolio_weight_grid(
    prices: pd.DataFrame,
    candidates: Mapping[str, Mapping[str, float]],
    config: PortfolioBacktestConfig = PortfolioBacktestConfig(),
) -> Tuple[pd.DataFrame, Dict[str, object]]:
    if not candidates:
        raise ValueError("candidates cannot be empty")
    names = list(candidates)
    assets = list(candidates[names[0]])
    for name in names:
        _validate_weights(candidates[name])
        if list(candidates[name]) != assets:
            raise ValueError("all candidates must use the same ordered assets")

    market_assets = [asset for asset in assets if asset != CASH]
    frame = _prepare_prices(prices, market_assets)
    market_returns = frame.pct_change().fillna(0.0)
    cash_return = (1.0 + config.annual_cash_yield) ** (
        1.0 / config.trading_days_per_year
    ) - 1.0
    gross_returns = np.ones((len(frame), len(assets)), dtype=float)
    for column, asset in enumerate(assets):
        if asset == CASH:
            gross_returns[:, column] = 1.0 + cash_return
        else:
            gross_returns[:, column] = 1.0 + market_returns[asset].to_numpy()

    target_weights = np.asarray(
        [[float(candidates[name][asset]) for asset in assets] for name in names],
        dtype=float,
    )
    holdings = target_weights.copy()
    equity = np.empty((len(names), len(frame)), dtype=float)
    equity[:, 0] = 1.0
    total_turnover = np.zeros(len(names), dtype=float)
    total_cost = np.zeros(len(names), dtype=float)
    cost_rate = config.transaction_cost_bps / 10000.0
    previous_period = _period_key(frame.index[0], config.rebalance_frequency)

    for position in range(1, len(frame)):
        holdings *= gross_returns[position]
        totals = holdings.sum(axis=1)
        current_period = _period_key(frame.index[position], config.rebalance_frequency)
        if current_period != previous_period:
            current_weights = holdings / totals[:, None]
            turnover = 0.5 * np.abs(target_weights - current_weights).sum(axis=1)
            cost = totals * turnover * cost_rate
            holdings = (totals - cost)[:, None] * target_weights
            total_turnover += turnover
            total_cost += cost
            totals = holdings.sum(axis=1)
            previous_period = current_period
        equity[:, position] = totals

    daily_returns = np.zeros_like(equity)
    daily_returns[:, 1:] = equity[:, 1:] / equity[:, :-1] - 1.0
    years = (frame.index[-1] - frame.index[0]).days / 365.25
    cagr = np.power(equity[:, -1], 1.0 / years) - 1.0
    volatility = daily_returns.std(axis=1, ddof=1) * np.sqrt(config.trading_days_per_year)
    running_max = np.maximum.accumulate(equity, axis=1)
    max_drawdown = np.min(equity / running_max - 1.0, axis=1)
    rolling_periods = config.trading_days_per_year * 3
    if len(frame) > rolling_periods:
        rolling = np.power(
            equity[:, rolling_periods:] / equity[:, :-rolling_periods], 1.0 / 3.0
        ) - 1.0
        worst_rolling = np.min(rolling, axis=1)
        positive_rolling = np.mean(rolling > 0, axis=1)
    else:
        worst_rolling = np.full(len(names), np.nan)
        positive_rolling = np.full(len(names), np.nan)
    annualized_return = daily_returns.mean(axis=1) * config.trading_days_per_year
    sharpe = np.divide(
        annualized_return - config.annual_cash_yield,
        volatility,
        out=np.full(len(names), np.nan),
        where=volatility > 0,
    )
    calmar = np.divide(
        cagr,
        np.abs(max_drawdown),
        out=np.full(len(names), np.nan),
        where=max_drawdown < 0,
    )

    metrics = pd.DataFrame(
        {
            "cagr": cagr,
            "annualized_volatility": volatility,
            "sharpe": sharpe,
            "max_drawdown": max_drawdown,
            "worst_rolling_3y_cagr": worst_rolling,
            "positive_rolling_3y_share": positive_rolling,
            "calmar": calmar,
            "total_turnover": total_turnover,
            "total_cost_fraction_of_initial": total_cost,
        },
        index=names,
    )
    metadata = {
        "sample": [str(frame.index[0].date()), str(frame.index[-1].date())],
        "observations": int(len(frame)),
        "candidate_count": int(len(names)),
    }
    return metrics, metadata
