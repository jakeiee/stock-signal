#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from backtesting.portfolio import (
    MonthlyExposureConfig,
    matched_buy_and_hold,
    prepare_monthly_signals,
    run_monthly_exposure_backtest,
    target_volatility_exposure,
    valuation_exposure,
)
from data_access.market.choice_valuation import (
    INDEX_FILES,
    fetch_choice_valuation_history,
)


INDEX_NAMES = {
    "H00300.CSI": "沪深300全收益",
    "HSI.HI": "恒生指数",
    "HSTECH.HI": "恒生科技",
    "NDX.GI": "纳斯达克100",
}


def parse_args():
    parser = argparse.ArgumentParser(
        description="Backtest valuation timing and volatility targeting on Choice indices"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT
        / "cache_data"
        / "investment_harness"
        / "choice_valuation_strategy_backtest.json",
    )
    return parser.parse_args()


def serializable(result):
    return {key: value for key, value in result.items() if key != "series"}


def compare(monthly, decision, cost_bps):
    strategy = run_monthly_exposure_backtest(
        monthly["return"], decision, transaction_cost_bps=cost_bps
    )
    benchmark = matched_buy_and_hold(monthly["return"], strategy)
    strategy_clean = serializable(strategy)
    benchmark_clean = serializable(benchmark)
    return {
        "strategy": strategy_clean,
        "matched_buy_and_hold": benchmark_clean,
        "delta": {
            "cagr": strategy_clean["cagr"] - benchmark_clean["cagr"],
            "annualized_volatility": strategy_clean["annualized_volatility"]
            - benchmark_clean["annualized_volatility"],
            "max_drawdown": strategy_clean["max_drawdown"]
            - benchmark_clean["max_drawdown"],
            "calmar": (
                None
                if strategy_clean["calmar"] is None
                or benchmark_clean["calmar"] is None
                else strategy_clean["calmar"] - benchmark_clean["calmar"]
            ),
        },
    }


def main():
    args = parse_args()
    config = MonthlyExposureConfig(
        transaction_cost_bps=10.0,
        percentile_window_months=60,
        percentile_min_history_months=60,
        volatility_lookback_months=12,
    )
    output = {
        "method": {
            "frequency": "monthly",
            "execution": "signals observed at month-end are applied to the next monthly return",
            "comparison": "each strategy is compared with buy-and-hold over the identical start and end months",
            "cash_return": 0.0,
            "transaction_cost_bps": config.transaction_cost_bps,
            "valuation_percentile": "60-month rolling PE percentile, point-in-time",
            "volatility": "12-month realized monthly volatility annualized",
            "return_caliber": {
                code: spec["note"] for code, spec in INDEX_FILES.items()
            },
        },
        "indices": {},
        "warnings": [
            "Cash return is assumed to be zero, so low-exposure strategies do not receive money-market income.",
            "HSI, HSTECH and NDX are price indices; distributions are excluded.",
            "HSTECH has only about 18 investable months after the 60-month valuation warm-up.",
            "These are single-index overlays, not a backtest of the eight-asset recommended portfolio.",
        ],
    }

    for code, name in INDEX_NAMES.items():
        fetched = fetch_choice_valuation_history(code, PROJECT_ROOT / "data" / "choice_import")
        if not fetched.available:
            output["indices"][code] = {"name": name, "error": fetched.error}
            continue

        monthly = prepare_monthly_signals(fetched["df"], config)
        vol10 = target_volatility_exposure(monthly["realized_volatility"], 0.10)
        vol15 = target_volatility_exposure(monthly["realized_volatility"], 0.15)
        vol20 = target_volatility_exposure(monthly["realized_volatility"], 0.20)
        strategies = {
            "valuation_low_30": valuation_exposure(monthly["pe_percentile"], "low_only", 0.30),
            "valuation_low_50": valuation_exposure(monthly["pe_percentile"], "low_only", 0.50),
            "valuation_high_30": valuation_exposure(monthly["pe_percentile"], "high_only", 0.30),
            "valuation_high_50": valuation_exposure(monthly["pe_percentile"], "high_only", 0.50),
            "target_vol_10": vol10,
            "target_vol_15": vol15,
            "target_vol_20": vol20,
            "target_vol_20_valuation_window": vol20.where(monthly["pe_percentile"].notna()),
            "target_vol_20_valuation_half": vol20
            * valuation_exposure(monthly["pe_percentile"], "high_half", 0.70),
            "target_vol_20_valuation_zero": vol20
            * valuation_exposure(monthly["pe_percentile"], "high_zero", 0.70),
            "target_vol_20_valuation_linear": vol20
            * valuation_exposure(monthly["pe_percentile"], "linear", 0.50),
        }
        results = {}
        for strategy_name, decision in strategies.items():
            try:
                results[strategy_name] = compare(
                    monthly, decision, config.transaction_cost_bps
                )
            except ValueError as exc:
                results[strategy_name] = {"error": str(exc)}

        output["indices"][code] = {
            "name": name,
            "source": fetched.source,
            "data_date": fetched.data_date,
            "total_return": fetched["total_return"],
            "months": int(len(monthly)),
            "strategies": results,
        }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.output)
    print("\n同起点、无前视、10bps 月度策略比较")
    print("指数          策略                         CAGR差   回撤差   Calmar差  月数")
    for item in output["indices"].values():
        if "error" in item:
            print(f"{item['name']:<12s} ERROR {item['error']}")
            continue
        for strategy_name in (
            "valuation_low_30",
            "valuation_low_50",
            "target_vol_20",
            "target_vol_20_valuation_half",
            "target_vol_20_valuation_zero",
            "target_vol_20_valuation_linear",
        ):
            result = item["strategies"][strategy_name]
            if "error" in result:
                print(f"{item['name']:<12s} {strategy_name:<28s} {result['error']}")
                continue
            delta = result["delta"]
            calmar = delta["calmar"]
            print(
                f"{item['name']:<12s} {strategy_name:<28s} "
                f"{delta['cagr']:>+7.2%} {delta['max_drawdown']:>+7.2%} "
                f"{'N/A' if calmar is None else f'{calmar:+.2f}':>9s} "
                f"{result['strategy']['months']:>4d}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
