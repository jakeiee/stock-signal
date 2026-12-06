"""阶段 3：估值分位与未来收益的样本外检验。

回答的问题：低分位买入是否真的带来更高回报？这是唯一能直接验证
「估值回归能否变成收益」的检验。

设计要点：
  1. **分位必须用滚动窗口计算**（point-in-time）。阶段 2 已证明均值持续
     上移，若用全样本分位会引入前视偏差——1990 年的「低分位」在今天看
     可能是高分位。
  2. **收益用真实总回报**（real_tr_price，已含股息再投资与通胀调整）。
     同时报告名义价格收益作对照。
  3. **重叠样本问题**：月度观测的前瞻收益高度重叠，1 年期相邻样本相关
     性极高。因此同时提供年度快照（每年 12 月）与非重叠样本做稳健性检查。
  4. 分 5 档（quintile），而非 3 档，以便观察单调性。

已知局限：
  - 10 年期样本量小（1881 起 CAPE，末期需留 120 个月），且早期制度环境
    与今天差异大。
  - 统计显著不等于可交易：半衰期 3.5–6 年（阶段 1），回归速度慢。
"""

from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np


def rolling_percentile(values: np.ndarray, window: int, min_periods: int) -> np.ndarray:
    """逐点计算滚动分位（point-in-time，无前视偏差）。

    返回位置 i 的值 = 在 [i-window+1, i] 窗口内，values[i] 的分位排名。
    """
    n = len(values)
    out = np.full(n, np.nan)
    for i in range(n):
        start = max(0, i - window + 1)
        seg = values[start : i + 1]
        seg = seg[np.isfinite(seg)]
        if len(seg) < min_periods or not np.isfinite(values[i]):
            continue
        out[i] = float(np.mean(seg <= values[i]))
    return out


def forward_cagr(price: np.ndarray, months: int) -> np.ndarray:
    """未来 months 个月的年化收益率（CAGR）。

    位置 i 的值 = (price[i+months] / price[i]) ** (12/months) - 1
    末期无足够前瞻时为 NaN。
    """
    n = len(price)
    out = np.full(n, np.nan)
    years = months / 12.0
    for i in range(n - months):
        p0, p1 = price[i], price[i + months]
        if not (np.isfinite(p0) and np.isfinite(p1)) or p0 <= 0 or p1 <= 0:
            continue
        out[i] = (p1 / p0) ** (1.0 / years) - 1.0
    return out


def quintile_stats(
    percentile: np.ndarray,
    outcome: np.ndarray,
    n_bins: int = 5,
) -> Dict[str, object]:
    """按分位分 n_bins 档，统计各档未来收益。

    Returns:
        {
            "bins": [ {bin, label, n, mean, median, positive_share, p10, p90}, ... ],
            "monotonic_decreasing": bool,   # 分位越高收益越低
            "spearman": float,              # 分位与收益的秩相关
            "low_minus_high": float,        # 最低档 − 最高档
            "error": str|None,
        }
    """
    mask = np.isfinite(percentile) & np.isfinite(outcome)
    if mask.sum() < n_bins * 5:
        return {"error": f"有效样本不足：{mask.sum()}"}

    p = percentile[mask]
    o = outcome[mask]
    edges = np.linspace(0, 1, n_bins + 1)

    bins: List[Dict[str, object]] = []
    for b in range(n_bins):
        lo, hi = edges[b], edges[b + 1]
        if b == n_bins - 1:
            sel = (p >= lo) & (p <= hi)
        else:
            sel = (p >= lo) & (p < hi)
        seg = o[sel]
        if len(seg) == 0:
            bins.append({"bin": b + 1, "label": f"{lo:.0%}-{hi:.0%}", "n": 0})
            continue
        bins.append({
            "bin": b + 1,
            "label": f"{lo:.0%}-{hi:.0%}",
            "n": int(len(seg)),
            "mean": round(float(seg.mean()) * 100, 2),
            "median": round(float(np.median(seg)) * 100, 2),
            "positive_share": round(float((seg > 0).mean()) * 100, 1),
            "p10": round(float(np.percentile(seg, 10)) * 100, 2),
            "p90": round(float(np.percentile(seg, 90)) * 100, 2),
        })

    means = [b["mean"] for b in bins if b.get("n", 0) > 0]
    monotonic = bool(len(means) >= 3 and all(means[i] >= means[i + 1] for i in range(len(means) - 1)))

    # 秩相关（Spearman）
    from scipy.stats import spearmanr
    rho, pval = spearmanr(p, o)

    low_high = None
    if bins[0].get("n", 0) > 0 and bins[-1].get("n", 0) > 0:
        low_high = round(bins[0]["mean"] - bins[-1]["mean"], 2)

    return {
        "bins": bins,
        "monotonic_decreasing": monotonic,
        "spearman": round(float(rho), 4),
        "spearman_pvalue": round(float(pval), 6),
        "low_minus_high": low_high,
        "n_total": int(mask.sum()),
        "error": None,
    }


def non_overlapping_sample(
    percentile: np.ndarray,
    outcome: np.ndarray,
    months: int,
) -> Tuple[np.ndarray, np.ndarray]:
    """每隔 months 取一个样本，消除前瞻收益重叠。

    起点固定为序列开头，保证结果可复现。
    """
    idx = np.arange(0, len(percentile), months)
    return percentile[idx], outcome[idx]


def annual_snapshot_mask(dates: Sequence[str]) -> np.ndarray:
    """每年只取 12 月的观测（布尔掩码）。"""
    return np.asarray([d[5:7] == "12" for d in dates], dtype=bool)


def horizon_profile(
    percentile: np.ndarray,
    real_tr_price: np.ndarray,
    horizons_years: Sequence[int] = (1, 3, 5, 10, 15, 20),
) -> Dict[str, object]:
    """各期限下分位与未来收益的秩相关剖面。

    这是阶段 3 最重要的输出：估值指标的预测力随期限单调增强，
    1–5 年几乎无效，15–20 年才稳定显著。
    """
    from scipy.stats import spearmanr

    profile: List[Dict[str, object]] = []
    for years in horizons_years:
        fwd = forward_cagr(real_tr_price, years * 12)
        mask = np.isfinite(percentile) & np.isfinite(fwd)
        if mask.sum() < 30:
            profile.append({"years": years, "n": int(mask.sum()), "error": "样本不足"})
            continue
        rho, pval = spearmanr(percentile[mask], fwd[mask])
        profile.append({
            "years": years,
            "n": int(mask.sum()),
            "spearman": round(float(rho), 4),
            "pvalue": round(float(pval), 6),
            "significant": bool(pval < 0.05),
            "direction": "低分位收益更高" if rho < 0 else "高分位收益更高",
        })
    return {"profile": profile, "error": None}


def era_stability(
    dates: Sequence[str],
    percentile: np.ndarray,
    real_tr_price: np.ndarray,
    years: int,
    eras: Sequence[Tuple[int, int]] = ((1881, 1930), (1930, 1980), (1980, 2026)),
) -> Dict[str, object]:
    """按年代分段检验关系方向是否稳定。

    10 年期在全样本上弱显著，但分年代后方向不一致（1881-1920 为正），
    因此必须做这一步，否则会把不稳健的关系当结论。
    """
    from scipy.stats import spearmanr

    fwd = forward_cagr(real_tr_price, years * 12)
    years_arr = np.asarray([int(d[:4]) for d in dates])
    rows: List[Dict[str, object]] = []
    for lo, hi in eras:
        mask = (years_arr >= lo) & (years_arr < hi) & np.isfinite(percentile) & np.isfinite(fwd)
        if mask.sum() < 30:
            rows.append({"era": f"{lo}-{hi}", "n": int(mask.sum()), "error": "样本不足"})
            continue
        rho, pval = spearmanr(percentile[mask], fwd[mask])
        low = fwd[mask & (percentile <= 0.2)]
        high = fwd[mask & (percentile >= 0.8)]
        spread = None
        if len(low) >= 5 and len(high) >= 5:
            spread = round(float(low.mean() - high.mean()) * 100, 2)
        rows.append({
            "era": f"{lo}-{hi}",
            "n": int(mask.sum()),
            "spearman": round(float(rho), 4),
            "pvalue": round(float(pval), 6),
            "low_minus_high_pp": spread,
            "direction": "负" if rho < 0 else "正",
        })
    directions = [r["direction"] for r in rows if "spearman" in r]
    stable = bool(len(set(directions)) == 1 and len(directions) >= 2)
    return {"years": years, "eras": rows, "direction_stable": stable, "error": None}


def run_bucket_study(
    dates: Sequence[str],
    cape: np.ndarray,
    real_tr_price: np.ndarray,
    nominal_price: np.ndarray,
    horizons_years: Sequence[int] = (1, 3, 5, 10),
    percentile_window: int = 120,
    min_periods: int = 120,
) -> Dict[str, object]:
    """主检验：按滚动 CAPE 分位分 5 档，比较未来各期真实总回报。

    Args:
        dates: 月度日期（YYYY-MM-DD）。
        cape: CAPE 序列。
        real_tr_price: 真实总回报价格（已含股息再投资与通胀调整）。
        nominal_price: 名义价格（对照用）。
        horizons_years: 前瞻年限。
        percentile_window: 滚动分位窗口（月）。
        min_periods: 分位计算所需最小样本。
    """
    pct = rolling_percentile(cape, percentile_window, min_periods)
    result: Dict[str, object] = {
        "percentile_window_months": percentile_window,
        "min_periods": min_periods,
        "horizons": {},
        "error": None,
    }

    annual_mask = annual_snapshot_mask(dates)

    for years in horizons_years:
        months = years * 12
        fwd_real = forward_cagr(real_tr_price, months)
        fwd_nom = forward_cagr(nominal_price, months)

        entry: Dict[str, object] = {
            "months": months,
            "real_total_return": quintile_stats(pct, fwd_real),
            "nominal_price_return": quintile_stats(pct, fwd_nom),
        }

        # 稳健性 1：年度快照
        entry["annual_snapshot"] = quintile_stats(pct[annual_mask], fwd_real[annual_mask])

        # 稳健性 2：非重叠样本
        p_no, o_no = non_overlapping_sample(pct, fwd_real, months)
        entry["non_overlapping"] = quintile_stats(p_no, o_no)
        entry["non_overlapping_n"] = int(np.isfinite(p_no).sum())

        result["horizons"][str(years)] = entry

    # 当前分位
    if np.isfinite(pct[-1]):
        result["current_percentile"] = round(float(pct[-1]) * 100, 1)
        result["current_date"] = dates[-1]
        result["current_cape"] = round(float(cape[-1]), 2)
    else:
        result["current_percentile"] = None

    # ── 期限剖面与年代稳定性（阶段 3 最关键的两个维度）──
    result["horizon_profile"] = horizon_profile(pct, real_tr_price)
    result["era_stability"] = {
        str(y): era_stability(dates, pct, real_tr_price, y) for y in (10, 15, 20)
    }

    return result
