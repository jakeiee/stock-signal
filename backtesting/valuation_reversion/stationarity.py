"""时间序列平稳性检验（阶段 1：估值回归验证）。

本模块只做「序列性质」检验，回答「估值偏离后会不会回到均值」，
与 Choice「盈利与估值分析」里的「点位与估值相关性」无关——后者是
同期归因指标，不含预测方向。

实现说明：
  - 环境无 statsmodels，ADF 与 MacKinnon 临界值在此自实现。
  - 滞后阶数用 AIC 在候选阶中自动选择（上限由 Schwert 规则给出）。
  - 临界值采用 MacKinnon (2010) 响应面系数的大样本近似，
    标注为近似值；精确 p 值需 statsmodels。

参考：
  - Dickey & Fuller (1979), Distribution of the estimators for
    autoregressive time series with a unit root.
  - MacKinnon (2010), Critical values for cointegration tests.
  - Schwert (1989), Tests for unit roots: a Monte Carlo investigation.
"""

from typing import Dict, List, Optional, Sequence

import numpy as np

# MacKinnon (2010) 大样本临界值近似（n=inf）。
# 键为回归式形式：none=无常数项, const=仅常数项, trend=常数项+趋势项。
MACKINNON_CRITICAL_VALUES: Dict[str, Dict[str, float]] = {
    "none": {"1%": -2.5658, "5%": -1.9393, "10%": -1.6156},
    "const": {"1%": -3.4335, "5%": -2.8621, "10%": -2.5671},
    "trend": {"1%": -3.9638, "5%": -3.4126, "10%": -3.1279},
}


def schwert_max_lag(n_obs: int) -> int:
    """Schwert (1989) 滞后上限：floor(12 * (T/100)^0.25)。"""
    if n_obs <= 0:
        return 0
    return int(np.floor(12.0 * (n_obs / 100.0) ** 0.25))


def _build_adf_design(
    values: np.ndarray, max_lag: int, regression: str
) -> Dict[str, np.ndarray]:
    """构造 ADF 回归的设计矩阵与因变量。

    回归式：Δy_t = α + δt + γy_{t-1} + Σ φ_i Δy_{t-i} + e_t
    返回 y（Δy_t）、X（各列）与 y_lag（用于提取 γ 的 t 统计量）。
    """
    dy = np.diff(values)
    n = len(dy)
    # 有效样本起点：需要 max_lag 个差分滞后项
    start = max_lag
    n_eff = n - start
    if n_eff <= len(MACKINNON_CRITICAL_VALUES[regression]) + 2:
        raise ValueError(f"样本不足：n_eff={n_eff}, max_lag={max_lag}")

    y = dy[start:]
    cols: List[np.ndarray] = []

    if regression in ("const", "trend"):
        cols.append(np.ones(n_eff))
    if regression == "trend":
        cols.append(np.arange(start + 1, start + 1 + n_eff, dtype=float))

    # y_{t-1} 水平项（单位根检验的核心系数 γ）
    y_lag = values[start : start + n_eff]
    cols.append(y_lag)

    # 差分滞后项
    for lag in range(1, max_lag + 1):
        cols.append(dy[start - lag : start - lag + n_eff])

    X = np.column_stack(cols)
    return {"y": y, "X": X, "y_lag": y_lag}


def _ols(X: np.ndarray, y: np.ndarray) -> Dict[str, np.ndarray]:
    """最小二乘，返回系数、残差、协方差矩阵。"""
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    n_eff, n_params = X.shape
    dof = n_eff - n_params
    if dof <= 0:
        raise ValueError("自由度不足，无法估计")
    sigma2 = float(resid @ resid) / dof
    xtx_inv = np.linalg.pinv(X.T @ X)
    cov = sigma2 * xtx_inv
    return {"beta": beta, "resid": resid, "cov": cov, "dof": dof, "n_eff": n_eff}


def _aic(resid: np.ndarray, n_params: int) -> float:
    """AIC = n*ln(RSS/n) + 2k。"""
    n = len(resid)
    rss = float(resid @ resid)
    if rss <= 0:
        return -np.inf
    return n * np.log(rss / n) + 2.0 * n_params


def adf_test(
    series: Sequence[float],
    regression: str = "const",
    max_lag: Optional[int] = None,
    lag_method: str = "aic",
) -> Dict[str, object]:
    """增广 Dickey-Fuller 单位根检验。

    Args:
        series: 时间序列（按时间升序）。
        regression: 'none' / 'const' / 'trend'，回归式形式。
        max_lag: 差分滞后上限，None 时用 Schwert 规则。
        lag_method: 'aic' / 'bic' / 'fixed'（fixed 时用 max_lag）。

    Returns:
        {
            "statistic": float,       # γ 的 t 统计量
            "used_lag": int,          # 实际采用的滞后阶数
            "n_obs": int,             # 有效样本数
            "critical": {...},        # 1%/5%/10% 临界值
            "reject": {"1%": bool, "5%": bool, "10%": bool},
            "stationary": bool,       # 5% 水平下是否平稳
            "regression": str,
            "critical_note": str,
            "error": str|None,
        }
    """
    if regression not in MACKINNON_CRITICAL_VALUES:
        return {"error": f"regression 必须为 none/const/trend，收到 {regression}"}

    values = np.asarray([v for v in series if v is not None], dtype=float)
    values = values[np.isfinite(values)]
    if len(values) < 20:
        return {"error": f"样本过少：{len(values)}"}

    if max_lag is None:
        max_lag = schwert_max_lag(len(values))
    max_lag = int(max(0, min(max_lag, len(values) // 4)))

    try:
        if lag_method == "fixed":
            design = _build_adf_design(values, max_lag, regression)
            fit = _ols(design["X"], design["y"])
            used_lag = max_lag
        else:
            best: Optional[Dict[str, object]] = None
            for lag in range(0, max_lag + 1):
                try:
                    design = _build_adf_design(values, lag, regression)
                    fit = _ols(design["X"], design["y"])
                except ValueError:
                    break
                rss = float(fit["resid"] @ fit["resid"])
                n_eff = fit["n_eff"]
                k = design["X"].shape[1]
                if lag_method == "bic":
                    criterion = n_eff * np.log(rss / n_eff) + k * np.log(n_eff)
                else:
                    criterion = _aic(fit["resid"], k)
                if best is None or criterion < best["criterion"]:
                    best = {
                        "criterion": criterion,
                        "fit": fit,
                        "y_lag": design["y_lag"],
                        "lag": lag,
                    }
            if best is None:
                return {"error": "所有滞后阶均无法估计"}
            fit = best["fit"]
            used_lag = best["lag"]
    except (ValueError, np.linalg.LinAlgError) as e:
        return {"error": f"估计失败：{type(e).__name__}: {e}"}

    # γ 系数位置：trend 形式下为第 3 列，否则 const 形式为第 2 列
    gamma_idx = {"none": 0, "const": 1, "trend": 2}[regression]
    gamma = float(fit["beta"][gamma_idx])
    se = float(np.sqrt(fit["cov"][gamma_idx, gamma_idx]))
    if se <= 0 or not np.isfinite(se):
        return {"error": "标准误无效"}
    stat = gamma / se

    critical = MACKINNON_CRITICAL_VALUES[regression]
    reject = {level: bool(stat < cv) for level, cv in critical.items()}

    return {
        "statistic": round(float(stat), 4),
        "gamma": round(gamma, 6),
        "std_error": round(se, 6),
        "used_lag": int(used_lag),
        "n_obs": int(fit["n_eff"]),
        "critical": critical,
        "reject": reject,
        "stationary": reject["5%"],
        "regression": regression,
        "critical_note": "MacKinnon(2010) 大样本近似临界值，非精确 p 值",
        "error": None,
    }


def ar1_half_life(series: Sequence[float]) -> Dict[str, object]:
    """估计 AR(1) 系数与均值回复半衰期。

    对偏离均值的序列 d_t = y_t - μ 做 OLS：d_t = ρ d_{t-1} + e_t
    半衰期 = -ln(2)/ln(ρ)，仅在 0 < ρ < 1 时有意义。
    ρ ≥ 1 表示无回复或发散；ρ ≤ 0 表示过度调整（半衰期无意义）。
    """
    values = np.asarray([v for v in series if v is not None], dtype=float)
    values = values[np.isfinite(values)]
    if len(values) < 20:
        return {"error": f"样本过少：{len(values)}"}

    centered = values - values.mean()
    x = centered[:-1]
    y = centered[1:]
    denom = float(x @ x)
    if denom <= 0:
        return {"error": "序列无方差"}
    rho = float(x @ y) / denom
    resid = y - rho * x
    dof = len(y) - 1
    se = float(np.sqrt(float(resid @ resid) / dof / denom)) if dof > 0 else np.nan

    half_life = None
    interpretation = ""
    if 0 < rho < 1:
        half_life = float(-np.log(2) / np.log(rho))
        interpretation = "均值回复"
    elif rho >= 1:
        interpretation = "无回复或发散（ρ≥1）"
    else:
        interpretation = "过度调整（ρ≤0），半衰期无意义"

    return {
        "rho": round(rho, 4),
        "rho_std_error": round(float(se), 4) if np.isfinite(se) else None,
        "half_life_months": round(half_life, 1) if half_life is not None else None,
        "half_life_years": round(half_life / 12.0, 2) if half_life is not None else None,
        "n_obs": len(y),
        "interpretation": interpretation,
        "error": None,
    }


def variance_ratio(series: Sequence[float], lags: Sequence[int] = (2, 6, 12, 24)) -> Dict[str, object]:
    """方差比检验（Lo-MacKinlay 思路的简化版）。

    VR(q) = Var(q 期收益) / (q * Var(1 期收益))
    VR ≈ 1 → 随机游走；VR < 1 → 均值回复；VR > 1 → 动量。

    适用性限制（重要）：
      本检验只适用于**价格/收益率**序列。用于估值比率（CAPE、PE）的水平值时
      会给出误导性结论：估值比率本身高度持续（ρ≈0.99），对其取对数差分后
      VR 衡量的是「估值变化率的持续性」，而非「估值水平的回复性」。
      实测 CAPE 水平值的 VR 全部 >1（判为动量），而 ADF 与 AR(1) 半衰期
      均显示均值回复——这是口径误用，不是真实矛盾。
      估值比率的均值回复性请用 adf_test 与 ar1_half_life。
    """
    values = np.asarray([v for v in series if v is not None], dtype=float)
    values = values[np.isfinite(values)]
    if len(values) < 60:
        return {"error": f"样本过少：{len(values)}"}

    # 用对数差分近似收益率
    if np.any(values <= 0):
        returns = np.diff(values)
    else:
        returns = np.diff(np.log(values))

    var1 = float(np.var(returns, ddof=1))
    if var1 <= 0:
        return {"error": "一期方差为 0"}

    out: Dict[str, object] = {"var_1": round(var1, 8), "ratios": {}, "error": None}
    for q in lags:
        if len(returns) < q * 3:
            continue
        agg = np.array(
            [returns[i : i + q].sum() for i in range(0, len(returns) - q + 1)]
        )
        var_q = float(np.var(agg, ddof=1))
        vr = var_q / (q * var1)
        out["ratios"][str(q)] = {
            "vr": round(vr, 4),
            "reading": "均值回复" if vr < 0.95 else ("动量" if vr > 1.05 else "接近随机游走"),
        }
    return out
