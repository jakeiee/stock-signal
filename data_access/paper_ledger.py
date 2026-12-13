import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Dict, Iterable, Mapping, Optional


class PaperPortfolioLedger:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _init_schema(self) -> None:
        with closing(self._connect()) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS paper_accounts (
                    portfolio_id TEXT PRIMARY KEY,
                    spec_id TEXT NOT NULL,
                    initial_nav REAL NOT NULL,
                    inception_date TEXT NOT NULL,
                    last_valuation_date TEXT NOT NULL,
                    last_rebalance_date TEXT NOT NULL,
                    cash REAL NOT NULL,
                    peak_nav REAL NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS paper_positions (
                    portfolio_id TEXT NOT NULL,
                    asset_key TEXT NOT NULL,
                    shares REAL NOT NULL,
                    last_price REAL NOT NULL,
                    PRIMARY KEY (portfolio_id, asset_key),
                    FOREIGN KEY (portfolio_id) REFERENCES paper_accounts(portfolio_id)
                );

                CREATE TABLE IF NOT EXISTS paper_events (
                    portfolio_id TEXT NOT NULL,
                    event_key TEXT NOT NULL,
                    asset_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    effective_date TEXT NOT NULL,
                    value REAL NOT NULL,
                    processed_at TEXT NOT NULL,
                    PRIMARY KEY (portfolio_id, event_key),
                    FOREIGN KEY (portfolio_id) REFERENCES paper_accounts(portfolio_id)
                );

                CREATE TABLE IF NOT EXISTS paper_receivables (
                    portfolio_id TEXT NOT NULL,
                    event_key TEXT NOT NULL,
                    payment_date TEXT NOT NULL,
                    amount REAL NOT NULL,
                    status TEXT NOT NULL,
                    paid_at TEXT,
                    PRIMARY KEY (portfolio_id, event_key),
                    FOREIGN KEY (portfolio_id) REFERENCES paper_accounts(portfolio_id)
                );

                CREATE TABLE IF NOT EXISTS paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    portfolio_id TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    asset_key TEXT NOT NULL,
                    price REAL NOT NULL,
                    shares_delta REAL NOT NULL,
                    notional REAL NOT NULL,
                    fee REAL NOT NULL,
                    target_weight REAL NOT NULL,
                    pre_weight REAL NOT NULL,
                    reason TEXT NOT NULL,
                    FOREIGN KEY (portfolio_id) REFERENCES paper_accounts(portfolio_id)
                );

                CREATE TABLE IF NOT EXISTS paper_valuations (
                    portfolio_id TEXT NOT NULL,
                    valuation_date TEXT NOT NULL,
                    nav REAL NOT NULL,
                    cash REAL NOT NULL,
                    receivables REAL NOT NULL,
                    peak_nav REAL NOT NULL,
                    drawdown REAL NOT NULL,
                    target_weights_json TEXT NOT NULL,
                    actual_weights_json TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    gap_calendar_days INTEGER NOT NULL,
                    max_weight_drift REAL NOT NULL,
                    reconciliation_error REAL NOT NULL,
                    PRIMARY KEY (portfolio_id, valuation_date),
                    FOREIGN KEY (portfolio_id) REFERENCES paper_accounts(portfolio_id)
                );

                CREATE TABLE IF NOT EXISTS paper_attribution (
                    portfolio_id TEXT NOT NULL,
                    valuation_date TEXT NOT NULL,
                    asset_key TEXT NOT NULL,
                    market_pnl REAL NOT NULL,
                    dividend_income REAL NOT NULL,
                    transaction_cost REAL NOT NULL,
                    net_contribution REAL NOT NULL,
                    PRIMARY KEY (portfolio_id, valuation_date, asset_key),
                    FOREIGN KEY (portfolio_id) REFERENCES paper_accounts(portfolio_id)
                );

                CREATE TABLE IF NOT EXISTS paper_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    as_of TEXT NOT NULL,
                    data_date TEXT,
                    spec_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error TEXT,
                    input_manifest_json TEXT NOT NULL
                );
                """
            )

    @contextmanager
    def transaction(self):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def accounts(connection: sqlite3.Connection) -> Dict[str, sqlite3.Row]:
        rows = connection.execute("SELECT * FROM paper_accounts").fetchall()
        return {row["portfolio_id"]: row for row in rows}

    @staticmethod
    def latest_valuation(
        connection: sqlite3.Connection, portfolio_id: str
    ) -> Optional[sqlite3.Row]:
        return connection.execute(
            """SELECT * FROM paper_valuations
               WHERE portfolio_id = ? ORDER BY valuation_date DESC LIMIT 1""",
            (portfolio_id,),
        ).fetchone()

    @staticmethod
    def positions(
        connection: sqlite3.Connection, portfolio_id: str
    ) -> Dict[str, sqlite3.Row]:
        rows = connection.execute(
            "SELECT * FROM paper_positions WHERE portfolio_id = ?",
            (portfolio_id,),
        ).fetchall()
        return {row["asset_key"]: row for row in rows}

    @staticmethod
    def processed_event_keys(
        connection: sqlite3.Connection, portfolio_id: str
    ) -> set:
        rows = connection.execute(
            "SELECT event_key FROM paper_events WHERE portfolio_id = ?",
            (portfolio_id,),
        ).fetchall()
        return {row["event_key"] for row in rows}

    @staticmethod
    def pending_receivables(
        connection: sqlite3.Connection, portfolio_id: str
    ) -> Iterable[sqlite3.Row]:
        return connection.execute(
            """SELECT * FROM paper_receivables
               WHERE portfolio_id = ? AND status = 'pending'
               ORDER BY payment_date, event_key""",
            (portfolio_id,),
        ).fetchall()

    @staticmethod
    def initialize_account(
        connection: sqlite3.Connection,
        portfolio_id: str,
        spec_id: str,
        initial_nav: float,
        valuation_date: str,
        cash: float,
        peak_nav: float,
    ) -> None:
        connection.execute(
            """INSERT INTO paper_accounts
               (portfolio_id, spec_id, initial_nav, inception_date, last_valuation_date,
                last_rebalance_date, cash, peak_nav, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')""",
            (
                portfolio_id,
                spec_id,
                initial_nav,
                valuation_date,
                valuation_date,
                valuation_date,
                cash,
                peak_nav,
            ),
        )

    @staticmethod
    def replace_positions(
        connection: sqlite3.Connection,
        portfolio_id: str,
        positions: Mapping[str, tuple],
    ) -> None:
        connection.execute(
            "DELETE FROM paper_positions WHERE portfolio_id = ?", (portfolio_id,)
        )
        connection.executemany(
            """INSERT INTO paper_positions
               (portfolio_id, asset_key, shares, last_price)
               VALUES (?, ?, ?, ?)""",
            [
                (portfolio_id, asset, float(shares), float(price))
                for asset, (shares, price) in positions.items()
            ],
        )

    @staticmethod
    def add_event(
        connection: sqlite3.Connection,
        portfolio_id: str,
        event: Mapping[str, object],
        processed_at: str,
    ) -> None:
        connection.execute(
            """INSERT INTO paper_events
               (portfolio_id, event_key, asset_key, kind, effective_date, value, processed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                portfolio_id,
                event["event_key"],
                event["asset"],
                event["kind"],
                event["effective_date"],
                float(event["value"]),
                processed_at,
            ),
        )

    @staticmethod
    def add_receivable(
        connection: sqlite3.Connection,
        portfolio_id: str,
        event_key: str,
        payment_date: str,
        amount: float,
    ) -> None:
        connection.execute(
            """INSERT INTO paper_receivables
               (portfolio_id, event_key, payment_date, amount, status)
               VALUES (?, ?, ?, ?, 'pending')""",
            (portfolio_id, event_key, payment_date, amount),
        )

    @staticmethod
    def settle_receivable(
        connection: sqlite3.Connection,
        portfolio_id: str,
        event_key: str,
        paid_at: str,
    ) -> None:
        connection.execute(
            """UPDATE paper_receivables
               SET status = 'paid', paid_at = ?
               WHERE portfolio_id = ? AND event_key = ? AND status = 'pending'""",
            (paid_at, portfolio_id, event_key),
        )

    @staticmethod
    def record_trades(
        connection: sqlite3.Connection,
        rows: Iterable[Mapping[str, object]],
    ) -> None:
        connection.executemany(
            """INSERT INTO paper_trades
               (portfolio_id, trade_date, asset_key, price, shares_delta,
                notional, fee, target_weight, pre_weight, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    row["portfolio_id"],
                    row["trade_date"],
                    row["asset_key"],
                    float(row["price"]),
                    float(row["shares_delta"]),
                    float(row["notional"]),
                    float(row["fee"]),
                    float(row["target_weight"]),
                    float(row["pre_weight"]),
                    row["reason"],
                )
                for row in rows
            ],
        )

    @staticmethod
    def update_account(
        connection: sqlite3.Connection,
        portfolio_id: str,
        valuation_date: str,
        cash: float,
        peak_nav: float,
        rebalanced: bool,
    ) -> None:
        if rebalanced:
            connection.execute(
                """UPDATE paper_accounts
                   SET last_valuation_date = ?, last_rebalance_date = ?, cash = ?,
                       peak_nav = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE portfolio_id = ?""",
                (valuation_date, valuation_date, cash, peak_nav, portfolio_id),
            )
        else:
            connection.execute(
                """UPDATE paper_accounts
                   SET last_valuation_date = ?, cash = ?, peak_nav = ?,
                       updated_at = CURRENT_TIMESTAMP
                   WHERE portfolio_id = ?""",
                (valuation_date, cash, peak_nav, portfolio_id),
            )

    @staticmethod
    def record_attribution(
        connection: sqlite3.Connection,
        portfolio_id: str,
        valuation_date: str,
        rows: Mapping[str, Mapping[str, float]],
    ) -> None:
        connection.executemany(
            """INSERT INTO paper_attribution
               (portfolio_id, valuation_date, asset_key, market_pnl,
                dividend_income, transaction_cost, net_contribution)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    portfolio_id,
                    valuation_date,
                    asset,
                    float(values["market_pnl"]),
                    float(values["dividend_income"]),
                    float(values["transaction_cost"]),
                    float(values["net_contribution"]),
                )
                for asset, values in rows.items()
            ],
        )

    @staticmethod
    def record_valuation(
        connection: sqlite3.Connection,
        portfolio_id: str,
        valuation_date: str,
        nav: float,
        cash: float,
        receivables: float,
        peak_nav: float,
        drawdown: float,
        target_weights: Mapping[str, float],
        actual_weights: Mapping[str, float],
        input_hash: str,
        status: str,
        gap_calendar_days: int,
        max_weight_drift: float,
        reconciliation_error: float,
    ) -> None:
        connection.execute(
            """INSERT INTO paper_valuations
               (portfolio_id, valuation_date, nav, cash, receivables, peak_nav,
                drawdown, target_weights_json, actual_weights_json, input_hash,
                status, gap_calendar_days, max_weight_drift, reconciliation_error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                portfolio_id,
                valuation_date,
                nav,
                cash,
                receivables,
                peak_nav,
                drawdown,
                json.dumps(target_weights, ensure_ascii=False, sort_keys=True),
                json.dumps(actual_weights, ensure_ascii=False, sort_keys=True),
                input_hash,
                status,
                gap_calendar_days,
                max_weight_drift,
                reconciliation_error,
            ),
        )

    @staticmethod
    def record_run(
        connection: sqlite3.Connection,
        as_of: str,
        data_date: Optional[str],
        spec_id: str,
        status: str,
        error: Optional[str],
        input_manifest: Mapping[str, object],
    ) -> None:
        connection.execute(
            """INSERT INTO paper_runs
               (as_of, data_date, spec_id, status, error, input_manifest_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                as_of,
                data_date,
                spec_id,
                status,
                error,
                json.dumps(input_manifest, ensure_ascii=False, sort_keys=True),
            ),
        )

    def status(self) -> Dict[str, object]:
        with closing(self._connect()) as connection:
            accounts = connection.execute(
                """SELECT portfolio_id, spec_id, initial_nav, inception_date,
                          last_valuation_date, last_rebalance_date, cash, peak_nav, status
                   FROM paper_accounts ORDER BY portfolio_id"""
            ).fetchall()
            latest = connection.execute(
                """SELECT v.* FROM paper_valuations v
                   JOIN (
                     SELECT portfolio_id, MAX(valuation_date) AS valuation_date
                     FROM paper_valuations GROUP BY portfolio_id
                   ) x USING (portfolio_id, valuation_date)
                   ORDER BY v.portfolio_id"""
            ).fetchall()
            activity = connection.execute(
                """SELECT p.portfolio_id,
                          (SELECT COUNT(*) FROM paper_trades t
                           WHERE t.portfolio_id = p.portfolio_id) AS trade_rows,
                          (SELECT COALESCE(SUM(t.fee), 0) FROM paper_trades t
                           WHERE t.portfolio_id = p.portfolio_id) AS total_fees,
                          (SELECT COALESCE(SUM(ABS(t.notional)), 0) FROM paper_trades t
                           WHERE t.portfolio_id = p.portfolio_id) AS gross_traded,
                          (SELECT COALESCE(SUM(a.market_pnl), 0) FROM paper_attribution a
                           WHERE a.portfolio_id = p.portfolio_id) AS market_pnl,
                          (SELECT COALESCE(SUM(a.dividend_income), 0) FROM paper_attribution a
                           WHERE a.portfolio_id = p.portfolio_id) AS dividend_income,
                          (SELECT COALESCE(SUM(a.transaction_cost), 0) FROM paper_attribution a
                           WHERE a.portfolio_id = p.portfolio_id) AS attributed_cost,
                          (SELECT COALESCE(SUM(a.net_contribution), 0) FROM paper_attribution a
                           WHERE a.portfolio_id = p.portfolio_id) AS net_contribution
                   FROM paper_accounts p ORDER BY p.portfolio_id"""
            ).fetchall()
            last_run = connection.execute(
                "SELECT * FROM paper_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "accounts": [dict(row) for row in accounts],
            "latest_valuations": [dict(row) for row in latest],
            "activity": [dict(row) for row in activity],
            "last_run": dict(last_run) if last_run else None,
        }
