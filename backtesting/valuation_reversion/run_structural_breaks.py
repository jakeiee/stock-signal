"""阶段 2：均值稳定性检验。

用法：
    python -m backtesting.valuation_reversion.run_structural_breaks

主结论指标：均值漂移速度（mean_drift）。
断点法（Bai-Perron + BIC）已验证不可用于本序列，详见 structural_breaks.py
模块文档；本入口只把它作为「方法失效证据」打印，不作为结论。

数据源：data_access.market.shiller_api（shillerdata.com 官方 ie_data.xls）。
"""

from typing import Dict, List, Tuple

import numpy as np

from backtesting.valuation_reversion.stationarity import adf_test
from backtesting.valuation_reversion.structural_breaks import (
    detect_breaks,
    mean_drift,
    rolling_mean,
    zivot_andrews_test,
)
from data_access.market.shiller_api import fetch_shiller_stock_data

METRICS = {
    "cape": "CAPE（席勒周期调整市盈率）",
    "tr_cape": "TR CAPE（总回报口径）",
    "pe_ttm": "PE(TTM)",
}

DRIFT_WINDOWS = (120, 180, 240)
POSITION_WINDOWS = (60, 120, 180, 240, 360)


def _series_with_dates(data: List[Dict], field: str) -> Tuple[np.ndarray, List[str]]:
    values: List[float] = []
    dates: List[str] = []
    for row in data:
        v = row.get(field)
        if v is None or not np.isfinite(v):
            continue
        values.append(float(v))
        dates.append(row["date"])
    return np.asarray(values, dtype=float), dates


def _position_table(values: np.ndarray, windows: Tuple[int, ...]) -> List[Dict[str, object]]:
    """当前值相对各窗口均值的位置。"""
    current = float(values[-1])
    table = []
    for win in windows:
        if len(values) < win:
            continue
        seg = values[-win:]
        mean = float(seg.mean())
        sd = float(seg.std())
        table.append({
            "window_months": win,
            "years": win // 12,
            "mean": round(mean, 2),
            "std": round(sd, 2),
            "z": round((current - mean) / sd, 2) if sd > 0 else None,
            "percentile": round(float(np.mean(seg <= current)) * 100, 1),
        })
    return table


def run_structural_breaks(verbose: bool = True) -> Dict[str, object]:
    fetched = fetch_shiller_stock_data()
    if fetched.get("error"):
        return {"error": fetched["error"]}

    data = fetched["data"]
    result: Dict[str, object] = {
        "source": fetched.get("source"),
        "data_range": f"{data[0]['date']} ~ {data[-1]['date']}",
        "metrics": {},
        "error": None,
    }

    for field, label in METRICS.items():
        values, dates = _series_with_dates(data, field)
        if len(values) < 360:
            result["metrics"][field] = {"label": label, "error": f"样本不足：{len(values)}"}
            continue

        entry: Dict[str, object] = {
            "label": label,
            "n_obs": len(values),
            "latest": round(float(values[-1]), 4),
            "latest_date": dates[-1],
        }

        # ── 主结论：均值漂移速度 ──
        entry["drift"] = [mean_drift(values, w) for w in DRIFT_WINDOWS]

        # ── 滚动均值本身是否平稳 ──
        rm = rolling_mean(values, 120)
        entry["rolling_mean_adf"] = {
            "const": adf_test(rm, "const"),
            "trend": adf_test(rm, "trend"),
        }

        # ── 当前值相对各窗口均值 ──
        entry["position"] = _position_table(values, POSITION_WINDOWS)

        # ── Zivot-Andrews：结构突变能否解释不平稳 ──
        entry["zivot_andrews"] = zivot_andrews_test(values)

        # ── 方法失效证据：断点法在随机游走上的表现 ──
        np.random.seed(1)
        rw = np.cumsum(np.random.randn(len(values)))
        rw_det = detect_breaks(rw, max_breaks=6, min_segment=120)
        entry["break_method_invalid_evidence"] = {
            "random_walk_selected_breaks": rw_det["best_bic"]["n_breaks"],
            "note": "纯随机游走应判 0 个断点，实际判出多个 → 断点法不可用于本序列",
        }

        result["metrics"][field] = entry
        if verbose:
            _print_metric(entry)

    return result


def _print_metric(entry: Dict[str, object]) -> None:
    print(f"\n{'=' * 76}")
    print(f"{entry['label']}　样本 {entry['n_obs']} 个月　最新 {entry['latest']}（{entry['latest_date']}）")
    print("=" * 76)

    print("\n  【主结论：均值漂移速度】")
    for d in entry["drift"]:
        if d.get("error"):
            print(f"    {d['error']}")
            continue
        print(f"    滚动{d['window_months']:>3d}月均值  斜率={d['slope_per_year']:+.4f} 倍/年  "
              f"(t={d['t_statistic']:+.2f})  10年漂移={d['drift_per_10y']:+.2f} 倍  "
              f"显著={d['significant']}")

    print("\n  【滚动均值序列是否平稳】")
    for form, tag in (("const", "仅常数项"), ("trend", "含趋势项")):
        a = entry["rolling_mean_adf"][form]
        if a.get("error"):
            print(f"    {tag}：{a['error']}")
        else:
            print(f"    {tag}：ADF={a['statistic']:>8.3f}  "
                  f"{'平稳' if a['stationary'] else '不平稳'}")

    print("\n  【当前值相对各窗口均值】")
    for p in entry["position"]:
        z = f"{p['z']:+.2f}" if p["z"] is not None else "N/A"
        print(f"    近{p['years']:>2d}年  均值={p['mean']:>6.2f}  σ={p['std']:>5.2f}  "
              f"z={z:>6s}  分位={p['percentile']:>5.1f}%")

    za = entry["zivot_andrews"]
    if not za.get("error"):
        print(f"\n  【Zivot-Andrews：结构突变能否解释不平稳】")
        print(f"    最小统计量={za['min_statistic']:.3f}  5%临界={za['critical_5pct']}  "
              f"断点索引={za['break_index']}")
        print(f"    → {za['interpretation']}")
        print(f"    （{za['caveat']}）")

    ev = entry["break_method_invalid_evidence"]
    print(f"\n  【方法失效证据】")
    print(f"    断点法对纯随机游走选出 {ev['random_walk_selected_breaks']} 个断点（应为 0）")
    print(f"    → {ev['note']}")


if __name__ == "__main__":
    run_structural_breaks(verbose=True)
