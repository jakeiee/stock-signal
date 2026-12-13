#!/usr/bin/env python3
import argparse
import json
import sys
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from data_access.market.paper_portfolio import fetch_paper_portfolio_market
from data_access.paper_ledger import PaperPortfolioLedger
from market_monitor.investment.paper_portfolio_service import update_paper_portfolios
from market_monitor.investment.paper_portfolios import (
    DEFAULT_CONFIG_PATH,
    load_paper_portfolio_config,
)


DEFAULT_DB_PATH = ROOT / "var" / "paper_portfolios.db"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Update the four research-only paper portfolios without order routing."
    )
    parser.add_argument("--as-of", default=date.today().isoformat())
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()

    config = load_paper_portfolio_config(args.config)
    if args.status:
        ledger = PaperPortfolioLedger(args.db)
        print(json.dumps(ledger.status(), ensure_ascii=False, indent=2))
        return 0

    as_of = date.fromisoformat(args.as_of)
    market = fetch_paper_portfolio_market(
        {key: asset.code for key, asset in config.assets.items()},
        config.effective_after,
        as_of,
    )
    if args.check:
        print(
            json.dumps(
                {
                    "available": market.available,
                    "data_date": market.data_date,
                    "is_stale": market.is_stale,
                    "error": market.error,
                    "spec_id": config.spec_id,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if market.available else 2

    ledger = PaperPortfolioLedger(args.db)
    result = update_paper_portfolios(config, ledger, market, as_of)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] in {"updated", "no_new_data"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
