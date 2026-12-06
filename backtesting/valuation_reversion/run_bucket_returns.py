"""阶段 3：按 CAPE 分位分档，比较未来 1/3/5/10 年收益。

用法：
    python -m backtesting.valuation_reversion.run_bucket_returns

设计：
  - 分位用 10 年滚动窗口（point-in-time，无前视偏差）。阶段 2 已证明均值
    持续上移，全样本分位会引入前视偏差。
  - 收益主口径为真实总回报（real_tr_price，含股息再投资与通胀调整），
    同时报告名义价格收益作对照。
  - 稳健性检查：年度快照（每年 12 月）与非重叠样本。
"""

from typing import Dict, List, Tuple

import numpy as np

from backtesting.valuation_reversion.bucket_returns import run_bucket_study
from data_access.market.shiller_api import fetch_shiller_stock_data

HORIZONS = (1, 3, 5, 10)
PERCENTILE_WINDOW = 120
MIN_PERIODS = 120


def _aligned_series(data: List[Dict]) -> Tuple[List[str], np.ndarray, np.ndarray, np.ndarray]:
    """抽取 CAPE 非空的月份，对齐日期、CAPE、真实总回报、名义价格。"""
    dates: List[str] = []
    cape: List[float] = []
    real_tr: List[float] = []
    nominal: List[float] = []
    for row in data:
        c = row.get("cape")
        rt = row.get("real_tr_price")
        nm = row.get("sp500")
        if c is None or rt is None or nm is None:
            continue
        if not (np.isfinite(c) and np.isfinite(rt) and np.isfinite(nm)):
            continue
        dates.append(row["date"])
        cape.append(float(c))
        real_tr.append(float(rt))
        nominal.append(float(nm))
    return dates, np.asarray(cape), np.asarray(real_tr), np.asarray(nominal)


def run(verbose: bool = True) -> Dict[str, object]:
    fetched = fetch_shiller_stock_data()
    if fetched.get("error"):
        return {"error": fetched["error"]}

    dates, cape, real_tr, nominal = _aligned_series(fetched["data"])
    if len(dates) < MIN_PERIODS + 120:
        return {"error": f"样本不足：{len(dates)}"}

    result = run_bucket_study(
        dates=dates,
        cape=cape,
        real_tr_price=real_tr,
        nominal_price=nominal,
        horizons_years=HORIZONS,
        percentile_window=PERCENTILE_WINDOW,
        min_periods=MIN_PERIODS,
    )
    result["source"] = fetched.get("source")
    result["sample"] = {
        "start": dates[0],
        "end": dates[-1],
        "months": len(dates),
        "note": "CAPE 自 1881-01 起有效，故样本起点为 1881 年",
    }

    if verbose:
        _print_result(result)
    return result


def _print_bucket(title: str, stats: Dict[str, object], note: str = "") -> None:
    if stats.get("error"):
        print(f"    {title}：{stats['error']}")
        return
    print(f"\n    【{title}】{note}")
    print(f"      {'档位':<12s} {'n':>5s} {'均值%':>8s} {'中位%':>8s} {'正收益%':>8s} {'P10%':>8s} {'P90%':>8s}")
    for b in stats["bins"]:
        if b.get("n", 0) == 0:
            print(f"      {b['label']:<12s} {0:>5d}")
            continue
        print(f"      {b['label']:<12s} {b['n']:>5d} {b['mean']:>8.2f} {b['median']:>8.2f} "
              f"{b['positive_share']:>8.1f} {b['p10']:>8.2f} {b['p90']:>8.2f}")
    print(f"      单调递减={stats['monotonic_decreasing']}  "
          f"Spearman={stats['spearman']:+.3f} (p={stats['spearman_pvalue']:.4f})  "
          f"最低档−最高档={stats['low_minus_high']:+.2f}pp")


def _print_result(result: Dict[str, object]) -> None:
    s = result["sample"]
    print("=" * 78)
    print(f"阶段 3：CAPE 分位与未来收益　样本 {s['months']} 个月（{s['start']} ~ {s['end']}）")
    print(f"分位窗口 {result['percentile_window_months']} 个月滚动（point-in-time）")
    print("=" * 78)
    print(f"\n当前 CAPE={result.get('current_cape')}　"
          f"滚动分位={result.get('current_percentile')}%（{result.get('current_date')}）")

    for years, entry in result["horizons"].items():
        print(f"\n{'─' * 78}")
        print(f"未来 {years} 年（{entry['months']} 个月）")
        print("─" * 78)
        _print_bucket("真实总回报（主口径）", entry["real_total_return"],
                      "含股息再投资与通胀调整")
        _print_bucket("名义价格收益（对照）", entry["nominal_price_return"])
        _print_bucket("年度快照（稳健性）", entry["annual_snapshot"], "每年 12 月")
        _print_bucket("非重叠样本（稳健性）", entry["non_overlapping"],
                      f"每隔 {entry['months']} 月取样，n={entry['non_overlapping_n']}")

    # ── 期限剖面：估值指标的预测力随期限如何变化 ──
    print(f"\n{'=' * 78}")
    print("期限剖面：分位与未来收益的秩相关（负值=低分位收益更高）")
    print("=" * 78)
    print(f"  {'期限':>6s} {'n':>6s} {'Spearman':>10s} {'p值':>10s} {'显著':>6s}  方向")
    for row in result["horizon_profile"]["profile"]:
        if row.get("error"):
            print(f"  {row['years']:>5d}年 {row['n']:>6d}  {row['error']}")
            continue
        print(f"  {row['years']:>5d}年 {row['n']:>6d} {row['spearman']:>+10.4f} "
              f"{row['pvalue']:>10.4f} {str(row['significant']):>6s}  {row['direction']}")

    # ── 年代稳定性 ──
    print(f"\n{'=' * 78}")
    print("年代稳定性：关系方向是否跨时代一致")
    print("=" * 78)
    for years, block in result["era_stability"].items():
        print(f"\n  【未来 {years} 年】方向稳定={block['direction_stable']}")
        for row in block["eras"]:
            if row.get("error"):
                print(f"    {row['era']}  n={row['n']}  {row['error']}")
                continue
            spread = f"{row['low_minus_high_pp']:+.2f}pp" if row["low_minus_high_pp"] is not None else "N/A"
            print(f"    {row['era']}  n={row['n']:>4d}  Spearman={row['spearman']:+.3f}  "
                  f"p={row['pvalue']:.4f}  低档−高档={spread}")


if __name__ == "__main__":
    run(verbose=True)
