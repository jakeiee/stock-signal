from typing import Dict, Mapping, Sequence

import pandas as pd

from .portfolio import CASH, PortfolioBacktestConfig, _period_key, _prepare_prices, _validate_weights


def simulate_one_time_withdrawal(
    prices: pd.DataFrame,
    weights: Mapping[str, float],
    config: PortfolioBacktestConfig,
    start_date: pd.Timestamp,
    horizon_years: int,
    withdrawal_year: int,
    withdrawal_fraction_of_initial: float,
    safe_asset_order: Sequence[str] = (CASH, "government_bond"),
) -> Dict[str, object]:
    _validate_weights(weights)
    if not 0 < withdrawal_fraction_of_initial < 1:
        raise ValueError("withdrawal fraction must be between 0 and 1")
    if not 0 < withdrawal_year <= horizon_years:
        raise ValueError("withdrawal year must be within the test horizon")

    market_assets = [asset for asset in weights if asset != CASH]
    frame = _prepare_prices(prices, market_assets)
    start_date = pd.Timestamp(start_date)
    end_target = start_date + pd.DateOffset(years=horizon_years)
    withdrawal_target = start_date + pd.DateOffset(years=withdrawal_year)
    end_limit = end_target + pd.Timedelta(days=7)
    sample = frame.loc[(frame.index >= start_date) & (frame.index <= end_limit)]
    if sample.empty or sample.index[-1] < end_target - pd.Timedelta(days=7):
        raise ValueError("insufficient history for requested horizon")

    returns = sample.pct_change().fillna(0.0)
    cash_return = (1 + config.annual_cash_yield) ** (1 / config.trading_days_per_year) - 1
    cost_rate = config.transaction_cost_bps / 10000.0
    holdings = {asset: float(weight) for asset, weight in weights.items()}
    previous_period = _period_key(sample.index[0], config.rebalance_frequency)
    withdrawn = False
    withdrawal_record = None
    post_withdrawal_balances = []

    for date in sample.index[1:]:
        for asset in holdings:
            asset_return = cash_return if asset == CASH else returns.at[date, asset]
            holdings[asset] *= 1 + asset_return

        if not withdrawn and date >= withdrawal_target:
            requested = withdrawal_fraction_of_initial
            balance_before = sum(holdings.values())
            remaining = min(requested, balance_before)
            safe_paid = 0.0
            for asset in safe_asset_order:
                if asset not in holdings or remaining <= 0:
                    continue
                paid = min(holdings[asset], remaining)
                holdings[asset] -= paid
                remaining -= paid
                safe_paid += paid

            risk_paid = 0.0
            if remaining > 0:
                available = sum(
                    value for asset, value in holdings.items() if asset not in safe_asset_order
                )
                risk_paid = min(remaining, available)
                if risk_paid > 0 and available > 0:
                    fraction = risk_paid / available
                    for asset in holdings:
                        if asset not in safe_asset_order:
                            holdings[asset] *= 1 - fraction
                remaining -= risk_paid

            paid_total = safe_paid + risk_paid
            withdrawal_record = {
                "target_date": str(withdrawal_target.date()),
                "actual_date": str(date.date()),
                "requested": float(requested),
                "paid": float(paid_total),
                "fully_funded": bool(paid_total >= requested - 1e-12),
                "safe_assets_paid": float(safe_paid),
                "risk_assets_paid": float(risk_paid),
                "safe_funding_share": float(safe_paid / requested),
                "balance_before": float(balance_before),
                "balance_after": float(sum(holdings.values())),
            }
            withdrawn = True

        total = sum(holdings.values())
        current_period = _period_key(date, config.rebalance_frequency)
        if current_period != previous_period and total > 0:
            current_weights = {asset: value / total for asset, value in holdings.items()}
            turnover = 0.5 * sum(
                abs(weights[asset] - current_weights[asset]) for asset in weights
            )
            investable = total * (1 - turnover * cost_rate)
            holdings = {asset: investable * weights[asset] for asset in weights}
            previous_period = current_period
            total = sum(holdings.values())

        if withdrawn:
            post_withdrawal_balances.append(total)

    if withdrawal_record is None:
        raise ValueError("withdrawal date was not reached")
    ending_balance = sum(holdings.values())
    return {
        "start_date": str(sample.index[0].date()),
        "end_date": str(sample.index[-1].date()),
        "horizon_years": horizon_years,
        "withdrawal_year": withdrawal_year,
        "withdrawal_fraction_of_initial": float(withdrawal_fraction_of_initial),
        **withdrawal_record,
        "ending_balance": float(ending_balance),
        "minimum_post_withdrawal_balance": float(min(post_withdrawal_balances)),
    }


def rolling_withdrawal_test(
    prices: pd.DataFrame,
    weights: Mapping[str, float],
    config: PortfolioBacktestConfig,
    horizon_years: int,
    withdrawal_year: int,
    withdrawal_fraction_of_initial: float,
) -> Dict[str, object]:
    index = pd.DatetimeIndex(pd.to_datetime(prices.index)).sort_values().unique()
    monthly_starts = pd.Series(index=index, data=index).groupby(index.to_period("M")).first()
    latest_start = index[-1] - pd.DateOffset(years=horizon_years)
    starts = [date for date in monthly_starts if date <= latest_start]
    rows = [
        simulate_one_time_withdrawal(
            prices,
            weights,
            config,
            start_date=date,
            horizon_years=horizon_years,
            withdrawal_year=withdrawal_year,
            withdrawal_fraction_of_initial=withdrawal_fraction_of_initial,
        )
        for date in starts
    ]
    frame = pd.DataFrame(rows)
    worst_ending = frame.loc[frame["ending_balance"].idxmin()]
    worst_post = frame.loc[frame["minimum_post_withdrawal_balance"].idxmin()]
    return {
        "observations": int(len(frame)),
        "fully_funded_share": float(frame["fully_funded"].mean()),
        "safe_assets_only_share": float((frame["risk_assets_paid"] <= 1e-12).mean()),
        "median_safe_funding_share": float(frame["safe_funding_share"].median()),
        "minimum_safe_funding_share": float(frame["safe_funding_share"].min()),
        "median_balance_after_withdrawal": float(frame["balance_after"].median()),
        "minimum_balance_after_withdrawal": float(frame["balance_after"].min()),
        "median_ending_balance": float(frame["ending_balance"].median()),
        "minimum_ending_balance": float(frame["ending_balance"].min()),
        "minimum_post_withdrawal_balance": float(frame["minimum_post_withdrawal_balance"].min()),
        "worst_ending_start_date": str(worst_ending["start_date"]),
        "worst_post_withdrawal_start_date": str(worst_post["start_date"]),
        "paths": rows,
    }
