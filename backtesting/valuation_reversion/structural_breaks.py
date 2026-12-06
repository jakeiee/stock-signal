"""阶段 2：均值稳定性与结构突变检验。

回答的问题：估值的「长期均值」是否稳定，漂移速度是多少。

方法与结论（2026-12-06 实测后修正）：
  1. Bai-Perron 风格动态规划分段 + BIC/LWZ 准则 —— **已验证不可用于本序列**。
     诊断证据：对纯随机游走同样切出 6 个断点（应判 0 个），且 BIC 随断点数
     单调下降不收敛、断点 0（序列起点）反复出现。原因是估值序列高度持续
     （ρ≈0.99）且非平稳，切段可持续降低 RSS，ln(n) 惩罚相对太弱。
     因此本模块保留该实现但**不用于估值序列**，仅作方法留档。
  2. Zivot-Andrews 思路（带断点哑变量的单位根检验）—— 实测最小统计量
     −3.865，未达 5% 临界值（约 −5.08），**仍不拒绝单位根**。
     即：无法证明「水平值不平稳是由结构突变造成」。
  3. **均值漂移量化（主结论）**：对滚动均值序列拟合线性趋势，
     给出可解释的漂移速度。三个窗口结果一致（约 +0.085 倍/年）。

已知局限（如实标注）：
  - 「结构突变」与「持续漂移」在统计上无法区分：两者都表现为水平值不平稳。
    本模块报告的是漂移速度，而非断点日期。
  - 断点位置是统计意义上的，不等于政策或制度事件。

参考：
  - Bai & Perron (1998, 2003), Estimating and testing linear models with
    multiple structural changes.
  - Andrews (1993), Tests for parameter instability and structural change
    with unknown change point.
  - Zivot & Andrews (1992), Further evidence on the great crash, the oil-price
    shock, and the unit-root hypothesis.
"""

from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np


def _segment_rss(values: np.ndarray, start: int, end: int) -> float:
    """区间 [start, end) 相对自身均值的残差平方和。"""
    if end - start < 2:
        return 0.0
    seg = values[start:end]
    mean = seg.mean()
    return float(((seg - mean) ** 2).sum())


def _prefix_sums(values: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """一阶与二阶前缀和，用于 O(1) 计算区间 RSS。"""
    s1 = np.concatenate([[0.0], np.cumsum(values)])
    s2 = np.concatenate([[0.0], np.cumsum(values ** 2)])
    return s1, s2


def _rss_from_prefix(s1: np.ndarray, s2: np.ndarray, start: int, end: int) -> float:
    """用前缀和计算区间 [start, end) 的 RSS。"""
    n = end - start
    if n < 2:
        return 0.0
    total = s1[end] - s1[start]
    sq = s2[end] - s2[start]
    rss = sq - (total * total) / n
    return float(max(rss, 0.0))


def detect_breaks(
    series: Sequence[float],
    max_breaks: int = 5,
    min_segment: int = 60,
) -> Dict[str, object]:
    """用动态规划求最优分段点（Bai-Perron 风格）。

    Args:
        series: 时间序列（按时间升序）。
        max_breaks: 最多断点数。
        min_segment: 每段最短月数（默认 60 = 5 年）。

    Returns:
        {
            "n_obs": int,
            "candidates": [ {n_breaks, rss, bic, lwz, break_indices}, ... ],
            "best_bic": {...},
            "error": str|None,
        }
    """
    values = np.asarray([v for v in series if v is not None], dtype=float)
    values = values[np.isfinite(values)]
    n = len(values)

    if n < min_segment * 2:
        return {"error": f"样本不足以分段：n={n}, min_segment={min_segment}"}

    max_breaks = int(max(0, min(max_breaks, n // min_segment - 1)))
    s1, s2 = _prefix_sums(values)

    # 预计算 cost[i][j] = RSS(i, j)
    cost = np.full((n + 1, n + 1), np.inf)
    for i in range(0, n - min_segment + 1):
        for j in range(i + min_segment, n + 1):
            cost[i, j] = _rss_from_prefix(s1, s2, i, j)

    candidates: List[Dict[str, object]] = []
    # dp[k][j] = 前 j 个点分成 k+1 段的最小 RSS；back[k][j] = 最后一段起点
    dp_prev = cost[0].copy()
    back_prev = np.zeros(n + 1, dtype=int)

    rss0 = float(cost[0, n])
    candidates.append(_criterion(0, rss0, [], n))

    for k in range(1, max_breaks + 1):
        dp_cur = np.full(n + 1, np.inf)
        back_cur = np.zeros(n + 1, dtype=int)
        for j in range((k + 1) * min_segment, n + 1):
            best_val = np.inf
            best_i = -1
            for i in range(k * min_segment, j - min_segment + 1):
                if dp_prev[i] == np.inf or cost[i, j] == np.inf:
                    continue
                val = dp_prev[i] + cost[i, j]
                if val < best_val:
                    best_val = val
                    best_i = i
            dp_cur[j] = best_val
            back_cur[j] = best_i

        if dp_cur[n] == np.inf:
            break

        # 回溯断点
        breaks: List[int] = []
        pos = n
        for step in range(k, 0, -1):
            i = int(back_cur[pos]) if step == k else int(back_prev[pos])
            breaks.append(i)
            pos = i
        breaks = sorted(set(breaks))

        candidates.append(_criterion(k, float(dp_cur[n]), breaks, n))
        dp_prev, back_prev = dp_cur, back_cur

    best_bic = min(candidates, key=lambda c: c["bic"])
    best_lwz = min(candidates, key=lambda c: c["lwz"])

    return {
        "n_obs": n,
        "min_segment": min_segment,
        "max_breaks": max_breaks,
        "candidates": candidates,
        "best_bic": best_bic,
        "best_lwz": best_lwz,
        "error": None,
    }


def _criterion(n_breaks: int, rss: float, breaks: List[int], n: int) -> Dict[str, object]:
    """BIC 与 LWZ（修正 BIC）准则。

    参数个数 = (断点数+1) 个均值 + 断点数 + 1 个方差。
    LWZ 对断点施加额外惩罚，小样本下更保守。
    """
    k = (n_breaks + 1) + n_breaks + 1
    rss = max(rss, 1e-12)
    bic = n * np.log(rss / n) + k * np.log(n)
    # LWZ：惩罚项用 0.299 * ln(n)^2.1 替代 ln(n)
    lwz = np.log(rss / (n - k)) + (k / n) * 0.299 * (np.log(n) ** 2.1)
    return {
        "n_breaks": n_breaks,
        "rss": round(float(rss), 4),
        "bic": round(float(bic), 2),
        "lwz": round(float(lwz), 4),
        "break_indices": [int(b) for b in breaks],
    }


def rolling_mean(values: np.ndarray, window: int) -> np.ndarray:
    """滚动均值序列（窗口 window 个月）。"""
    n = len(values)
    if n < window:
        return np.asarray([])
    return np.array([values[i - window + 1 : i + 1].mean() for i in range(window - 1, n)])


def mean_drift(series: Sequence[float], window: int = 120) -> Dict[str, object]:
    """量化均值漂移速度（主结论指标）。

    对滚动均值序列拟合线性趋势：rm_t = α + β·t + e_t
    β 即「均值每年漂移多少倍」，比断点日期更稳健且可解释。
    """
    values = np.asarray([v for v in series if v is not None], dtype=float)
    values = values[np.isfinite(values)]
    rm = rolling_mean(values, window)
    if len(rm) < 60:
        return {"error": f"滚动均值样本不足：{len(rm)}"}

    t = np.arange(len(rm)) / 12.0  # 年
    A = np.column_stack([np.ones(len(t)), t])
    beta, *_ = np.linalg.lstsq(A, rm, rcond=None)
    resid = rm - A @ beta
    dof = len(t) - 2
    if dof <= 0:
        return {"error": "自由度不足"}
    s2 = float(resid @ resid) / dof
    cov = s2 * np.linalg.pinv(A.T @ A)
    slope = float(beta[1])
    se = float(np.sqrt(cov[1, 1]))
    t_stat = slope / se if se > 0 else np.nan

    return {
        "window_months": window,
        "n_obs": int(len(rm)),
        "slope_per_year": round(slope, 4),
        "slope_std_error": round(se, 4),
        "t_statistic": round(float(t_stat), 2),
        "drift_per_10y": round(slope * 10, 2),
        "significant": bool(abs(t_stat) > 1.96),
        "error": None,
    }


def zivot_andrews_test(
    series: Sequence[float],
    trim: float = 0.15,
    step: int = 6,
    max_lag: int = 1,
) -> Dict[str, object]:
    """Zivot-Andrews 思路：带单个水平突变哑变量的单位根检验。

    回归式：Δy_t = α + δt + γy_{t-1} + θ·DU_t + Σφ_iΔy_{t-i} + e_t
    其中 DU_t = 1 当 t ≥ 断点。在候选区间内逐点计算 γ 的 t 统计量，取最小值。

    若该统计量显著（低于临界值），说明「水平值不平稳」是由结构突变造成，
    序列在突变后其实平稳。若仍不显著，则无法支持结构突变解释。

    临界值（Zivot-Andrews 1992，单次水平突变，5%）：约 −5.08。
    注意：该临界值针对独立同分布误差，序列高持续时偏乐观。
    """
    values = np.asarray([v for v in series if v is not None], dtype=float)
    values = values[np.isfinite(values)]
    n = len(values)
    if n < 60:
        return {"error": f"样本过少：{n}"}

    dy = np.diff(values)
    m = len(dy)
    lo, hi = int(m * trim), int(m * (1 - trim))
    if hi - lo < 2:
        return {"error": "trim 过大，无候选断点"}

    best_stat = np.inf
    best_idx = -1
    for b in range(lo, hi, max(1, step)):
        idx = np.arange(max_lag, m)
        cols = [np.ones(len(idx)), idx.astype(float), values[max_lag:m]]
        cols.append((idx >= b).astype(float))
        for lag in range(1, max_lag + 1):
            cols.append(dy[max_lag - lag : m - lag])
        X = np.column_stack(cols)
        y = dy[max_lag:m]
        try:
            beta, *_ = np.linalg.lstsq(X, y, rcond=None)
        except np.linalg.LinAlgError:
            continue
        resid = y - X @ beta
        dof = len(y) - X.shape[1]
        if dof <= 0:
            continue
        s2 = float(resid @ resid) / dof
        cov = s2 * np.linalg.pinv(X.T @ X)
        se = float(np.sqrt(cov[2, 2]))
        if se <= 0 or not np.isfinite(se):
            continue
        stat = float(beta[2]) / se
        if stat < best_stat:
            best_stat = stat
            best_idx = b

    if best_idx < 0:
        return {"error": "未找到有效断点"}

    critical_5pct = -5.08
    return {
        "min_statistic": round(float(best_stat), 4),
        "break_index": int(best_idx),
        "critical_5pct": critical_5pct,
        "reject_unit_root": bool(best_stat < critical_5pct),
        "interpretation": (
            "结构突变可解释不平稳" if best_stat < critical_5pct
            else "无法证明不平稳由结构突变造成"
        ),
        "caveat": "临界值针对独立同分布误差，序列高持续时偏乐观",
        "error": None,
    }


def chow_test(series: Sequence[float], break_index: int) -> Dict[str, object]:
    """对已知断点做 Chow 检验（均值突变）。

    F = [(RSS_r - RSS_u) / 1] / [RSS_u / (n - 2)]
    断点前后各一段，每段估计一个均值。
    """
    values = np.asarray([v for v in series if v is not None], dtype=float)
    values = values[np.isfinite(values)]
    n = len(values)
    if break_index <= 1 or break_index >= n - 1:
        return {"error": f"断点位置无效：{break_index}（n={n}）"}

    rss_r = _segment_rss(values, 0, n)
    rss_u = _segment_rss(values, 0, break_index) + _segment_rss(values, break_index, n)
    dof = n - 2
    if dof <= 0 or rss_u <= 0:
        return {"error": "自由度或残差不足"}

    f_stat = ((rss_r - rss_u) / 1.0) / (rss_u / dof)
    return {
        "break_index": int(break_index),
        "f_statistic": round(float(f_stat), 4),
        "rss_restricted": round(rss_r, 4),
        "rss_unrestricted": round(rss_u, 4),
        "dof": int(dof),
        "mean_before": round(float(values[:break_index].mean()), 4),
        "mean_after": round(float(values[break_index:].mean()), 4),
        "mean_diff": round(float(values[break_index:].mean() - values[:break_index].mean()), 4),
        "error": None,
    }


def sup_f_test(
    series: Sequence[float],
    trim: float = 0.15,
    step: int = 1,
) -> Dict[str, object]:
    """Andrews (1993) sup-F 检验：在未知断点位置下检验是否存在结构突变。

    在 [trim, 1-trim] 区间内逐点计算 Chow F 统计量，取最大值。
    临界值为渐近近似（Andrews 1993, p=1, trim=0.15）：
      10% = 7.12, 5% = 8.85, 1% = 12.35

    注意：序列高度持续时该临界值偏乐观，结果仅作参考，须结合
    断点前后的均值差与持续月数判断是否为实质突变。
    """
    values = np.asarray([v for v in series if v is not None], dtype=float)
    values = values[np.isfinite(values)]
    n = len(values)
    if n < 40:
        return {"error": f"样本过少：{n}"}

    lo = int(n * trim)
    hi = int(n * (1 - trim))
    if hi - lo < 2:
        return {"error": "trim 过大，无候选断点"}

    best_f = -np.inf
    best_idx = -1
    for idx in range(lo, hi, max(1, step)):
        res = chow_test(values, idx)
        if res.get("error"):
            continue
        if res["f_statistic"] > best_f:
            best_f = res["f_statistic"]
            best_idx = idx

    if best_idx < 0:
        return {"error": "未找到有效断点"}

    critical = {"10%": 7.12, "5%": 8.85, "1%": 12.35}
    return {
        "sup_f": round(float(best_f), 4),
        "break_index": int(best_idx),
        "critical": critical,
        "reject": {level: bool(best_f > cv) for level, cv in critical.items()},
        "significant_5pct": bool(best_f > critical["5%"]),
        "caveat": "序列高度持续（ρ≈0.99）时临界值偏乐观，须结合均值差判断",
        "error": None,
    }
