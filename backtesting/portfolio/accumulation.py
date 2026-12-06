from typing import Dict, Mapping, Optional

import numpy as np
import pandas as pd


WEEKS_PER_YEAR = 52


def _annualized_irr(contributions: int, final_value: float) -> Optional[float]:
    if contributions < 1 or final_value <= 0:
        return None

    def npv(rate: float) -> float:
        periods = np.arange(1, contributions + 1, dtype=float)
        flows = -np.ones(contributions, dtype=float)
        flows[-1] += final_value
        return float(np.sum(flows / np.power(1.0 + rate, periods)))

    low, high = -0.20, 1.0
    while npv(high) > 0 and high < 1024:
        high *= 2
    if npv(low) * npv(high) > 0:
        return None
    for _ in range(100):
        middle = (low + high) / 2
        if npv(middle) > 0:
            low = middle
        else:
            high = middle
    weekly = (low + high) / 2
    return float((1.0 + weekly) ** WEEKS_PER_YEAR - 1.0)


def _simulate(
    prices: pd.Series,
    execution_signal: pd.Series,
    strategy: str,
    weekly_contribution: float,
    core_fraction: float,
    annual_cash_yield: float,
    transaction_cost_bps: float,
) -> Dict[str, object]:
    cash = 0.0
    shares = 0.0
    total_contributed = 0.0
    total_purchases = 0.0
    total_fees = 0.0
    previous_value = None
    nav = 1.0
    nav_values = []
    cash_weights = []
    contribution_values = []
    account_values = []
    weekly_cash_return = (1.0 + annual_cash_yield) ** (1.0 / WEEKS_PER_YEAR) - 1.0
    cost_rate = transaction_cost_bps / 10000.0

    for date, price in prices.items():
        cash *= 1.0 + weekly_cash_return
        signal = bool(execution_signal.loc[date])
        total_contributed += weekly_contribution
        cash += weekly_contribution

        if strategy == "weekly_dca":
            purchase = cash
        elif strategy == "j_below_zero_only":
            purchase = min(cash, weekly_contribution) if signal else 0.0
        elif strategy == "core_plus_signal_reserve":
            purchase = min(cash, weekly_contribution * core_fraction)
            if signal:
                purchase = cash
        else:
            raise ValueError("unknown strategy: {}".format(strategy))

        if purchase > 0:
            fee = purchase * cost_rate
            shares += (purchase - fee) / price
            cash -= purchase
            total_purchases += purchase
            total_fees += fee

        value = shares * price + cash
        if previous_value is not None and previous_value > 0:
            nav *= max(0.0, (value - weekly_contribution) / previous_value)
        previous_value = value
        nav_values.append(nav)
        cash_weights.append(0.0 if value <= 0 else cash / value)
        contribution_values.append(total_contributed)
        account_values.append(value)

    nav_series = pd.Series(nav_values, index=prices.index)
    drawdown = nav_series / nav_series.cummax() - 1.0
    account = pd.Series(account_values, index=prices.index)
    contributed = pd.Series(contribution_values, index=prices.index)
    shortfall = account / contributed - 1.0
    mature_shortfall = shortfall.iloc[min(WEEKS_PER_YEAR, len(shortfall) - 1) :]
    final_value = float(account.iloc[-1])
    return {
        "final_value": final_value,
        "total_contributed": float(total_contributed),
        "profit": final_value - total_contributed,
        "profit_rate_on_contributions": final_value / total_contributed - 1.0,
        "annualized_money_weighted_return": _annualized_irr(len(prices), final_value / weekly_contribution),
        "time_weighted_cagr": float(nav_series.iloc[-1] ** (WEEKS_PER_YEAR / len(nav_series)) - 1.0),
        "max_drawdown": float(drawdown.min()),
        "worst_mature_shortfall": float(mature_shortfall.min()),
        "average_cash_weight": float(np.mean(cash_weights)),
        "ending_cash_weight": float(cash_weights[-1]),
        "purchase_to_contribution_ratio": float(total_purchases / total_contributed),
        "transaction_cost": float(total_fees),
    }


def run_weekly_accumulation_backtest(
    total_return_prices: pd.Series,
    j_values: pd.Series,
    weekly_contribution: float = 1.0,
    core_fraction: float = 0.70,
    annual_cash_yield: float = 0.015,
    transaction_cost_bps: float = 10.0,
    j_threshold: float = 0.0,
    rolling_years: int = 5,
    rolling_step_weeks: int = 13,
) -> Dict[str, object]:
    if weekly_contribution <= 0:
        raise ValueError("weekly_contribution must be positive")
    if not 0 <= core_fraction <= 1:
        raise ValueError("core_fraction must be between zero and one")

    frame = pd.concat(
        [
            pd.to_numeric(total_return_prices, errors="coerce").rename("price"),
            pd.to_numeric(j_values, errors="coerce").rename("j"),
        ],
        axis=1,
        join="inner",
    ).dropna(subset=["price"])
    frame = frame.loc[frame["price"] > 0].sort_index()
    first_signal = frame["j"].first_valid_index()
    if first_signal is None:
        raise ValueError("J series contains no valid signals")
    frame = frame.loc[first_signal:]
    if len(frame) < WEEKS_PER_YEAR:
        raise ValueError("fewer than 52 weekly observations")

    raw_signal = (frame["j"] < j_threshold).fillna(False)
    execution_signal = raw_signal.shift(1, fill_value=False)
    strategies = (
        "weekly_dca",
        "j_below_zero_only",
        "core_plus_signal_reserve",
    )
    results = {
        strategy: _simulate(
            frame["price"],
            execution_signal,
            strategy,
            weekly_contribution,
            core_fraction,
            annual_cash_yield,
            transaction_cost_bps,
        )
        for strategy in strategies
    }

    rolling_weeks = rolling_years * WEEKS_PER_YEAR
    rolling = {strategy: [] for strategy in strategies}
    for start in range(0, len(frame) - rolling_weeks + 1, rolling_step_weeks):
        sample = frame.iloc[start : start + rolling_weeks]
        sample_signal = execution_signal.loc[sample.index]
        sample_results = {
            strategy: _simulate(
                sample["price"],
                sample_signal,
                strategy,
                weekly_contribution,
                core_fraction,
                annual_cash_yield,
                transaction_cost_bps,
            )
            for strategy in strategies
        }
        baseline = sample_results["weekly_dca"]["final_value"]
        for strategy in strategies:
            rolling[strategy].append(
                sample_results[strategy]["final_value"] / baseline - 1.0
            )

    rolling_summary = {}
    for strategy, values in rolling.items():
        array = np.asarray(values, dtype=float)
        rolling_summary[strategy] = {
            "windows": int(len(array)),
            "median_final_value_advantage_vs_weekly_dca": float(np.median(array)),
            "outperformance_share_vs_weekly_dca": float(np.mean(array > 0)),
            "p10_advantage": float(np.quantile(array, 0.10)),
            "p90_advantage": float(np.quantile(array, 0.90)),
        }

    return {
        "sample": {
            "start": str(frame.index[0].date()),
            "end": str(frame.index[-1].date()),
            "weeks": int(len(frame)),
        },
        "method": {
            "signal": "weekly KDJ(9,3,3) J below {}".format(j_threshold),
            "execution": "next weekly close after signal; no selling",
            "weekly_contribution": weekly_contribution,
            "core_fraction": core_fraction,
            "reserve_fraction": 1.0 - core_fraction,
            "annual_cash_yield": annual_cash_yield,
            "transaction_cost_bps": transaction_cost_bps,
            "return_series": "total return index",
        },
        "signal": {
            "weeks": int(raw_signal.sum()),
            "share": float(raw_signal.mean()),
        },
        "strategies": results,
        "rolling_{}y".format(rolling_years): rolling_summary,
    }
