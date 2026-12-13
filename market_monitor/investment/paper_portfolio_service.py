from datetime import date
from typing import Dict, Mapping, Tuple

from data_access.contracts import DataResult
from data_access.paper_ledger import PaperPortfolioLedger
from market_monitor.investment.paper_portfolios import PaperPortfolioConfig


def _quarter(value: date) -> Tuple[int, int]:
    return value.year, (value.month - 1) // 3 + 1


def _portfolio_values(
    positions: Mapping[str, Tuple[float, float]],
) -> Dict[str, float]:
    return {asset: shares * price for asset, (shares, price) in positions.items()}


def _rebalance(
    portfolio_id: str,
    trade_date: str,
    positions: Mapping[str, Tuple[float, float]],
    cash: float,
    receivables: float,
    quotes: Mapping[str, float],
    targets: Mapping[str, float],
    cost_bps: float,
    reason: str,
):
    values = _portfolio_values(positions)
    available = sum(values.values()) + cash
    if available <= 0:
        raise ValueError(f"{portfolio_id} has no investable value")
    current = {asset: values.get(asset, 0.0) / available for asset in targets}
    current_cash = cash / available
    turnover = 0.5 * (
        sum(abs(targets[asset] - current[asset]) for asset in targets)
        + abs(current_cash)
    )
    fee = available * turnover * cost_bps / 10000.0
    invested = available - fee
    if invested <= 0:
        raise ValueError(f"{portfolio_id} transaction cost exhausted account")

    new_positions = {
        asset: (targets[asset] * invested / quotes[asset], quotes[asset])
        for asset in targets
    }
    deltas = {
        asset: new_positions[asset][0] - positions.get(asset, (0.0, quotes[asset]))[0]
        for asset in targets
    }
    gross = sum(abs(deltas[asset] * quotes[asset]) for asset in targets)
    trades = []
    for asset in targets:
        notional = deltas[asset] * quotes[asset]
        allocated_fee = fee * abs(notional) / gross if gross else 0.0
        trades.append(
            {
                "portfolio_id": portfolio_id,
                "trade_date": trade_date,
                "asset_key": asset,
                "price": quotes[asset],
                "shares_delta": deltas[asset],
                "notional": notional,
                "fee": allocated_fee,
                "target_weight": targets[asset],
                "pre_weight": current[asset],
                "reason": reason,
            }
        )
    return new_positions, 0.0, receivables + invested, turnover, fee, trades


def _attribution_rows(
    assets,
    market_pnl: Mapping[str, float],
    dividend_income: Mapping[str, float],
    trades,
):
    transaction_cost = {asset: 0.0 for asset in assets}
    for trade in trades:
        transaction_cost[trade["asset_key"]] += float(trade["fee"])
    rows = {}
    for asset in assets:
        pnl = float(market_pnl.get(asset, 0.0))
        income = float(dividend_income.get(asset, 0.0))
        cost = float(transaction_cost.get(asset, 0.0))
        rows[asset] = {
            "market_pnl": pnl,
            "dividend_income": income,
            "transaction_cost": cost,
            "net_contribution": pnl + income - cost,
        }
    return rows


def _record_failed_run(
    ledger: PaperPortfolioLedger,
    config: PaperPortfolioConfig,
    as_of: date,
    market: DataResult,
    error: str,
) -> Dict[str, object]:
    with ledger.transaction() as connection:
        ledger.record_run(
            connection,
            as_of.isoformat(),
            market.data_date,
            config.spec_id,
            "failed",
            error,
            market.get("input_manifest", {}),
        )
    return {"status": "failed", "error": error, "data_date": market.data_date}


def update_paper_portfolios(
    config: PaperPortfolioConfig,
    ledger: PaperPortfolioLedger,
    market: DataResult,
    as_of: date,
) -> Dict[str, object]:
    if not market.available:
        return _record_failed_run(
            ledger, config, as_of, market, market.error or "paper market unavailable"
        )

    quote_date = date.fromisoformat(market["quote_date"])
    if quote_date <= config.effective_after:
        return _record_failed_run(
            ledger,
            config,
            as_of,
            market,
            "paper quote date must be strictly after the frozen effective date",
        )

    quotes = {key: float(value) for key, value in market["quotes"].items()}
    expected_assets = set(config.assets)
    if set(quotes) != expected_assets or any(value <= 0 for value in quotes.values()):
        return _record_failed_run(
            ledger, config, as_of, market, "paper quote bundle is incomplete or invalid"
        )

    valuation_date = quote_date.isoformat()
    events = list(market.get("events", []))
    input_hash = str(market["input_hash"])
    results = {}

    try:
        with ledger.transaction() as connection:
            accounts = ledger.accounts(connection)
            configured = set(config.portfolios)
            if accounts and set(accounts) != configured:
                raise ValueError("paper ledger accounts do not match frozen v2 configuration")
            if any(row["spec_id"] != config.spec_id for row in accounts.values()):
                raise ValueError("paper ledger spec_id differs from frozen configuration")

            if accounts:
                latest_dates = {row["last_valuation_date"] for row in accounts.values()}
                if len(latest_dates) != 1:
                    raise ValueError("paper account valuation dates diverged")
                latest = date.fromisoformat(next(iter(latest_dates)))
                if quote_date <= latest:
                    ledger.record_run(
                        connection,
                        as_of.isoformat(),
                        valuation_date,
                        config.spec_id,
                        "no_new_data",
                        None,
                        market["input_manifest"],
                    )
                    return {
                        "status": "no_new_data",
                        "data_date": valuation_date,
                        "portfolios": {},
                    }

            for portfolio_id, spec in config.portfolios.items():
                account = accounts.get(portfolio_id)
                if account is None:
                    ledger.initialize_account(
                        connection,
                        portfolio_id,
                        config.spec_id,
                        config.initial_nav,
                        valuation_date,
                        config.initial_nav,
                        config.initial_nav,
                    )
                    for event in events:
                        ledger.add_event(
                            connection, portfolio_id, event, valuation_date
                        )
                    positions = {}
                    cash = config.initial_nav
                    receivables = 0.0
                    previous_nav = config.initial_nav
                    market_pnl = {}
                    dividend_income = {}
                    previous_date = quote_date
                    peak_nav = config.initial_nav
                    new_positions, cash, nav, turnover, fee, trades = _rebalance(
                        portfolio_id,
                        valuation_date,
                        positions,
                        cash,
                        receivables,
                        quotes,
                        spec.weights,
                        config.transaction_cost_bps,
                        "initial",
                    )
                    rebalanced = True
                    status = "initialized"
                    gap_days = 0
                else:
                    previous_date = date.fromisoformat(account["last_valuation_date"])
                    inception = date.fromisoformat(account["inception_date"])
                    peak_nav = float(account["peak_nav"])
                    cash = float(account["cash"])
                    previous_valuation = ledger.latest_valuation(
                        connection, portfolio_id
                    )
                    if previous_valuation is None:
                        raise ValueError(f"missing prior valuation for {portfolio_id}")
                    previous_nav = float(previous_valuation["nav"])
                    position_rows = ledger.positions(connection, portfolio_id)
                    positions = {
                        asset: (float(row["shares"]), float(row["last_price"]))
                        for asset, row in position_rows.items()
                    }
                    market_pnl = {}
                    dividend_income = {}
                    processed = ledger.processed_event_keys(connection, portfolio_id)
                    for event in events:
                        if event["event_key"] in processed:
                            continue
                        effective = date.fromisoformat(str(event["effective_date"]))
                        if effective <= inception:
                            ledger.add_event(
                                connection, portfolio_id, event, valuation_date
                            )
                            continue
                        if effective <= previous_date:
                            raise ValueError(
                                f"late event for {portfolio_id}: {event['event_key']}"
                            )
                        if effective > quote_date:
                            continue
                        asset = str(event["asset"])
                        shares, last_price = positions.get(
                            asset, (0.0, quotes[asset])
                        )
                        if event["kind"] == "split":
                            ratio = float(event["value"])
                            positions[asset] = (
                                shares * ratio,
                                last_price / ratio,
                            )
                        elif event["kind"] == "dividend":
                            amount = shares * float(event["value"])
                            dividend_income[asset] = (
                                dividend_income.get(asset, 0.0) + amount
                            )
                            ledger.add_receivable(
                                connection,
                                portfolio_id,
                                str(event["event_key"]),
                                str(event["payment_date"]),
                                amount,
                            )
                        else:
                            raise ValueError(f"unknown paper event kind: {event['kind']}")
                        ledger.add_event(
                            connection, portfolio_id, event, valuation_date
                        )

                    for asset, (shares, last_price) in list(positions.items()):
                        market_pnl[asset] = shares * (quotes[asset] - last_price)
                        positions[asset] = (shares, quotes[asset])

                    for row in ledger.pending_receivables(connection, portfolio_id):
                        if date.fromisoformat(row["payment_date"]) <= quote_date:
                            cash += float(row["amount"])
                            ledger.settle_receivable(
                                connection,
                                portfolio_id,
                                row["event_key"],
                                valuation_date,
                            )
                    pending = ledger.pending_receivables(connection, portfolio_id)
                    receivables = sum(float(row["amount"]) for row in pending)
                    last_rebalance = date.fromisoformat(account["last_rebalance_date"])
                    rebalanced = _quarter(last_rebalance) != _quarter(quote_date)
                    if rebalanced:
                        new_positions, cash, nav, turnover, fee, trades = _rebalance(
                            portfolio_id,
                            valuation_date,
                            positions,
                            cash,
                            receivables,
                            quotes,
                            spec.weights,
                            config.transaction_cost_bps,
                            "quarterly",
                        )
                        status = "rebalanced"
                    else:
                        new_positions = positions
                        nav = sum(_portfolio_values(new_positions).values()) + cash + receivables
                        turnover = 0.0
                        fee = 0.0
                        trades = []
                        status = "updated"
                    gap_days = (quote_date - previous_date).days
                    if gap_days > 7:
                        status = f"{status}_with_gap"

                if trades:
                    ledger.record_trades(connection, trades)
                ledger.replace_positions(
                    connection, portfolio_id, new_positions
                )
                values = _portfolio_values(new_positions)
                nav = sum(values.values()) + cash + receivables
                peak_nav = max(peak_nav, nav)
                drawdown = nav / peak_nav - 1.0
                actual = {
                    asset: value / nav for asset, value in values.items()
                }
                actual["CASH"] = cash / nav
                actual["RECEIVABLES"] = receivables / nav
                max_weight_drift = max(
                    abs(actual.get(asset, 0.0) - target)
                    for asset, target in spec.weights.items()
                )
                if max_weight_drift > 0.05 + 1e-12:
                    status = f"{status}_drift_alert"

                attribution = _attribution_rows(
                    expected_assets, market_pnl, dividend_income, trades
                )
                attributed_change = sum(
                    row["net_contribution"] for row in attribution.values()
                )
                reconciliation_error = (nav - previous_nav) - attributed_change
                tolerance = max(1e-10, abs(previous_nav) * 1e-9)
                if abs(reconciliation_error) > tolerance:
                    raise ValueError(
                        f"NAV attribution mismatch for {portfolio_id}: "
                        f"{reconciliation_error:.12g}"
                    )
                ledger.record_attribution(
                    connection, portfolio_id, valuation_date, attribution
                )
                ledger.update_account(
                    connection,
                    portfolio_id,
                    valuation_date,
                    cash,
                    peak_nav,
                    rebalanced,
                )
                ledger.record_valuation(
                    connection,
                    portfolio_id,
                    valuation_date,
                    nav,
                    cash,
                    receivables,
                    peak_nav,
                    drawdown,
                    spec.weights,
                    actual,
                    input_hash,
                    status,
                    gap_days,
                    max_weight_drift,
                    reconciliation_error,
                )
                results[portfolio_id] = {
                    "status": status,
                    "nav": nav,
                    "drawdown": drawdown,
                    "turnover": turnover,
                    "fee": fee,
                    "max_weight_drift": max_weight_drift,
                    "reconciliation_error": reconciliation_error,
                    "gap_calendar_days": gap_days,
                }

            ledger.record_run(
                connection,
                as_of.isoformat(),
                valuation_date,
                config.spec_id,
                "updated",
                None,
                market["input_manifest"],
            )
    except Exception as exc:
        return _record_failed_run(ledger, config, as_of, market, str(exc))

    return {
        "status": "updated",
        "data_date": valuation_date,
        "portfolios": results,
    }
