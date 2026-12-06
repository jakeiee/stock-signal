"""阶段 1：估值序列平稳性检验（ADF / AR(1) 半衰期 / 方差比）。

用法：
    python -m backtesting.valuation_reversion.run_stationarity

数据源：data_access.market.shiller_api（shillerdata.com 官方 ie_data.xls）。
检验对象：CAPE、TR CAPE、PE(TTM)、股权风险溢价（ERP）。

关键设计：
  - 主检验用「滚动均值去趋势」序列，而非原始水平值。原因：学术结论是
    标普500 PE 在多重结构突变下平稳（回复到多个长期均值），直接对水平值
    做 ADF 会被结构突变干扰，功效低。
  - 同时报告原始水平值结果，供对照。
"""

from typing import Dict, List, Optional

import numpy as np

from backtesting.valuation_reversion.stationarity import (
    adf_test,
    ar1_half_life,
)
from data_access.market.shiller_api import fetch_shiller_stock_data

# 检验的指标：字段名 → 中文名
METRICS = {
    "cape": "CAPE（席勒周期调整市盈率）",
    "tr_cape": "TR CAPE（总回报口径）",
    "pe_ttm": "PE(TTM)",
}


def _series(data: List[Dict], field: str) -> np.ndarray:
    """抽取指定字段的有效值（按时间升序，已由数据源排序）。"""
    values = [row.get(field) for row in data]
    return np.asarray([v for v in values if v is not None and np.isfinite(v)], dtype=float)


def _rolling_detrend(values: np.ndarray, window: int = 120) -> np.ndarray:
    """减去滚动均值（默认 120 个月 = 10 年），得到偏离序列。

    这样检验的是「相对当前 10 年中枢的偏离是否回归」，而非「绝对水平是否平稳」。
    """
    n = len(values)
    if n < window:
        return np.asarray([])
    out = np.empty(n - window + 1)
    for i in range(window - 1, n):
        out[i - window + 1] = values[i] - values[i - window + 1 : i + 1].mean()
    return out


def _log_detrend(values: np.ndarray, window: int = 120) -> np.ndarray:
    """对数口径的滚动去趋势，用于比率型指标。"""
    if np.any(values <= 0):
        return np.asarray([])
    return _rolling_detrend(np.log(values), window)


def run_stationarity(verbose: bool = True) -> Dict[str, object]:
    """对各估值指标跑平稳性检验，返回结构化结果。"""
    fetched = fetch_shiller_stock_data()
    if fetched.get("error"):
        return {"error": fetched["error"]}

    data = fetched["data"]
    result: Dict[str, object] = {
        "source": fetched.get("source"),
        "data_range": f"{data[0]['date']} ~ {data[-1]['date']}",
        "n_months": len(data),
        "metrics": {},
        "error": None,
    }

    for field, label in METRICS.items():
        values = _series(data, field)
        if len(values) < 60:
            result["metrics"][field] = {"label": label, "error": f"有效样本不足：{len(values)}"}
            continue

        entry: Dict[str, object] = {
            "label": label,
            "n_obs": len(values),
            "latest": round(float(values[-1]), 4),
        }

        # ── 原始水平值（对照用）──
        # 方差比只适用于价格/收益率序列，对估值比率会给出误导性结论
        # （实测 CAPE 水平值 VR 全部 >1 判为动量，与 ADF/AR(1) 矛盾，属口径误用），
        # 因此这里不调用 variance_ratio。
        entry["level"] = {
            "adf_const": adf_test(values, "const"),
            "adf_trend": adf_test(values, "trend"),
            "ar1": ar1_half_life(values),
        }

        # ── 滚动去趋势偏离（主检验）──
        for window, tag in ((120, "10y"), (60, "5y")):
            detrended = _log_detrend(values, window)
            if len(detrended) < 60:
                continue
            entry[f"detrend_{tag}"] = {
                "window_months": window,
                "n_obs": len(detrended),
                "adf_const": adf_test(detrended, "const"),
                "ar1": ar1_half_life(detrended),
            }

        result["metrics"][field] = entry

        if verbose:
            _print_metric(entry)

    return result


def _print_metric(entry: Dict[str, object]) -> None:
    print(f"\n{'=' * 72}")
    print(f"{entry['label']}　有效样本 {entry['n_obs']} 个月　最新值 {entry['latest']}")
    print("=" * 72)

    for tag, title in (("level", "原始水平值（对照）"), ("detrend_10y", "10年滚动去趋势（主检验）"),
                       ("detrend_5y", "5年滚动去趋势")):
        block = entry.get(tag)
        if not block:
            continue
        print(f"\n  【{title}】")
        adf = block.get("adf_const", {})
        if adf.get("error"):
            print(f"    ADF 失败：{adf['error']}")
        else:
            crit = adf["critical"]
            print(f"    ADF(const) 统计量={adf['statistic']:8.3f}  滞后={adf['used_lag']:2d}  n={adf['n_obs']}")
            print(f"      临界值 1%={crit['1%']}  5%={crit['5%']}  10%={crit['10%']}")
            print(f"      拒绝单位根：1%={adf['reject']['1%']}  5%={adf['reject']['5%']}  10%={adf['reject']['10%']}")
            print(f"      → {'平稳（均值回复）' if adf['stationary'] else '不平稳（单位根）'}")

        ar1 = block.get("ar1", {})
        if not ar1.get("error"):
            hl = ar1.get("half_life_months")
            hl_txt = f"{hl} 个月（{ar1['half_life_years']} 年）" if hl is not None else "无意义"
            print(f"    AR(1) ρ={ar1['rho']:.4f}  半衰期={hl_txt}  {ar1['interpretation']}")


if __name__ == "__main__":
    run_stationarity(verbose=True)
