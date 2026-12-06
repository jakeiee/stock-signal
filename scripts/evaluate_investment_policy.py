#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from market_monitor.investment import (
    AssetEvidence,
    AssetRole,
    DataGrade,
    InvestmentPolicy,
    evaluate_portfolio,
)


def parse_args():
    parser = argparse.ArgumentParser(description="Evaluate ETF portfolio policy constraints")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument(
        "--policy",
        type=Path,
        default=PROJECT_ROOT / "config" / "investment_harness.ini",
    )
    parser.add_argument("--output", type=Path)
    return parser.parse_args()


def main():
    args = parse_args()
    frame = pd.read_csv(args.input)
    required = {"code", "role", "weight", "stress_loss", "data_grade"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError("missing input columns: " + ", ".join(sorted(missing)))

    assets = []
    for row in frame.to_dict("records"):
        risk_group = row.get("risk_group")
        if pd.isna(risk_group):
            risk_group = None
        assets.append(
            AssetEvidence(
                code=str(row["code"]),
                role=AssetRole(row["role"]),
                weight=float(row["weight"]),
                stress_loss=float(row["stress_loss"]),
                data_grade=DataGrade(row["data_grade"]),
                risk_group=risk_group,
            )
        )

    policy = InvestmentPolicy.from_ini(args.policy)
    result = evaluate_portfolio(policy, assets)
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output, encoding="utf-8")
        print(args.output)
    else:
        print(output)


if __name__ == "__main__":
    main()
