from typing import Dict, Mapping

import pandas as pd

from .portfolio import (
    CASH,
    PortfolioBacktestConfig,
    _metrics,
    _prepare_prices,
    _validate_weights,
)


def run_target_weight_backtest(
    prices: pd.DataFrame,
    initial_weights: Mapping[str, float],
    target_weights: pd.DataFrame,
    config: PortfolioBacktestConfig = PortfolioBacktestConfig(),
) -> Dict[str, object]:
    _validate_weights(initial_weights)
    market_assets = [asset for asset in initial_weights if asset != CASH]
    frame = _prepare_prices(prices, market_assets)
    targets = target_weights.copy()
    targets.index = pd.to_datetime(targets.index, errors="raise")
    targets = targets.sort_index().loc[lambda value: ~value.index.duplicated(keep="last")]
    targets = targets[list(initial_weights)].apply(pd.to_numeric, errors="raise")
    if (targets < 0).any().any():
        raise ValueError("target weights cannot be negative")
    sums = targets.sum(axis=1)
    if not ((sums - 1.0).abs() <= 1e-9).all():
        raise ValueError("every target row must sum to 1.0")

    market_returns = frame.pct_change().fillna(0.0)
    cash_return = (1 + config.annual_cash_yield) ** (1 / config.trading_days_per_year) - 1
    cost_rate = config.transaction_cost_bps / 10000.0
    holdings = {asset: float(weight) for asset, weight in initial_weights.items()}
    equity_values = [1.0]
    return_values = [0.0]
    total_turnover = 0.0
    total_cost = 0.0
    applied_targets = []

    targets_by_date = {date: row for date, row in targets.iterrows() if date in frame.index}
    for date in frame.index[1:]:
        total_before = sum(holdings.values())
        for asset in holdings:
            asset_return = cash_return if asset == CASH else market_returns.at[date, asset]
            holdings[asset] *= 1 + asset_return

        total_after_returns = sum(holdings.values())
        if date in targets_by_date:
            target = targets_by_date[date]
            current = {asset: value / total_after_returns for asset, value in holdings.items()}
            turnover = 0.5 * sum(
                abs(float(target[asset]) - current[asset]) for asset in holdings
            )
            cost = total_after_returns * turnover * cost_rate
            investable = total_after_returns - cost
            holdings = {
                asset: investable * float(target[asset]) for asset in holdings
            }
            total_turnover += turnover
            total_cost += cost
            applied_targets.append(target)

        total_after = sum(holdings.values())
        equity_values.append(total_after)
        return_values.append(total_after / total_before - 1)

    equity = pd.Series(equity_values, index=frame.index, name="equity")
    returns = pd.Series(return_values, index=frame.index, name="return")
    result = _metrics(equity, returns, config)
    if applied_targets:
        target_frame = pd.DataFrame(applied_targets)
        average_targets = {
            column: float(target_frame[column].mean()) for column in target_frame.columns
        }
    else:
        average_targets = dict(initial_weights)
    result.update(
        {
            "initial_weights": dict(initial_weights),
            "average_target_weights": average_targets,
            "rebalance_count": len(applied_targets),
            "total_turnover": float(total_turnover),
            "total_cost_fraction_of_initial": float(total_cost),
            "equity": equity,
            "returns": returns,
        }
    )
    return result
