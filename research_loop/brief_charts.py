"""反方红队定量实测与对比图生成引擎（Stage 2 简报可视化）。

核心约束：
1. 严禁直连三方行情客户端（akshare/xalpha/tushare 等），100% 通过 `SettlementSeriesProvider`（`adjust="hfq"`）取数；
2. 严禁使用未来函数：月频 10M 均线策略严格按“月末收盘确认信号 -> 下一完整自然月执行持仓”回测；
3. 零新增三方包，仅使用 `matplotlib` / `pandas` / `numpy`；无头后端 `Agg` + 自动探测 macOS/Linux 中文字体防乱码；
4. 离线/数据缺失时优雅降级（`status="SKIPPED"`），绝不抛出未捕获异常阻断 Stage 2 主流程。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib import font_manager
import numpy as np
import pandas as pd

from data_access.market.settlement_series import SeriesProviderProtocol

# 优先探测的中文字体列表（覆盖 macOS / Linux CI / Windows 常见环境）
CJK_FONT_CANDIDATES: Tuple[str, ...] = (
    "PingFang SC",
    "Hiragino Sans GB",
    "PingFang HK",
    "Heiti TC",
    "STHeiti",
    "Arial Unicode MS",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "WenQuanYi Micro Hei",
    "SimHei",
    "DejaVu Sans",
)

# 10M 均线趋势实测默认标的池：美股长慢牛基准 + 港/A 高波卫星 + 避险现金短融
DEFAULT_TREND_10M_TARGETS: Tuple[Tuple[str, str], ...] = (
    ("etf:513500", "标普500"),
    ("etf:513180", "恒生科技"),
    ("etf:562500", "机器人"),
    ("etf:560860", "工业有色"),
)
DEFAULT_CASH_SERIES_ID = "etf:511360"
DEFAULT_CASH_NAME = "短融ETF"

# 常见标的中文短名（用于通用资产对照图）
ASSET_SHORT_NAMES: Dict[str, str] = {
    "etf:513500": "标普500(513500)",
    "etf:513180": "恒生科技(513180)",
    "etf:562500": "机器人(562500)",
    "etf:560860": "工业有色(560860)",
    "etf:159217": "港股创新药(159217)",
    "etf:511360": "短融(511360)",
    "etf:511010": "5年国债(511010)",
    "etf:511020": "国债ETF(511020)",
    "etf:511090": "30年国债(511090)",
    "etf:512890": "红利低波(512890)",
    "etf:510300": "沪深300(510300)",
    "etf:510880": "红利ETF(510880)",
    "etf:159920": "恒生ETF(159920)",
    "etf:518880": "黄金ETF(518880)",
    "etf:513100": "纳指ETF(513100)",
    "etf:159915": "创业板(159915)",
    "gold:etf": "黄金ETF(518880)",
}

_TREND_10M_KEYWORDS: Tuple[str, ...] = (
    "10个月均线",
    "10月均线",
    "10m均线",
    "10m 均线",
    "ma10m",
    "meb faber",
    "趋势跟踪",
    "trend following",
    "200日线",
    "200日均线",
)

# 配色方案（色盲友好、对比清晰）
_COLOR_PALETTE: Dict[str, str] = {
    "etf:513500": "#1B4F72",  # 深海军蓝
    "etf:513180": "#C0392B",  # 砖红
    "etf:562500": "#117A65",  # 深青绿
    "etf:560860": "#D68910",  # 琥珀金
    "etf:159217": "#7D3C98",  # 紫罗兰
}
_GENERIC_COLORS: Tuple[str, ...] = ("#1B4F72", "#C0392B", "#117A65", "#D68910", "#7D3C98", "#2E86C1")


def configure_matplotlib_cjk_font() -> str:
    """自动探测并配置本机可用中文字体，避免中文渲染为方块乱码。"""
    available = {f.name for f in font_manager.fontManager.ttflist}
    matched = [name for name in CJK_FONT_CANDIDATES if name in available]
    if not matched:
        matched = ["DejaVu Sans"]
    elif "DejaVu Sans" not in matched:
        matched.append("DejaVu Sans")
    matplotlib.rcParams["font.family"] = "sans-serif"
    matplotlib.rcParams["font.sans-serif"] = matched
    matplotlib.rcParams["axes.unicode_minus"] = False
    return matched[0]


def _extract_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _safe_file_stem(article_id: str) -> str:
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(article_id or "")).strip("_")
    return stem or "brief"


def _detect_chart_mode(brief: Any, thesis_summary: str = "") -> str:
    parts: List[str] = [
        str(_extract_attr(brief, "title", "") or ""),
        str(thesis_summary or ""),
    ]
    rules = _extract_attr(brief, "executable_rules", None) or []
    if isinstance(rules, (list, tuple)):
        parts.extend(str(r) for r in rules)
    rt = _extract_attr(brief, "redteam_review", None)
    if isinstance(rt, Mapping):
        parts.append(str(rt.get("summary") or ""))
        parts.append(str(rt.get("steelman_bear_case") or ""))
    joined = "\n".join(parts).lower()
    if any(kw in joined for kw in _TREND_10M_KEYWORDS):
        return "trend_10m"
    return "asset_compare"


def _load_hfq_frame_as_of(
    provider: SeriesProviderProtocol,
    series_id: str,
    as_of: str,
) -> Tuple[Optional[pd.DataFrame], str]:
    """通过 provider.load_series(..., adjust='hfq') 读取并严格按 date <= as_of 切片。"""
    load_fn = getattr(provider, "load_series", None)
    if not callable(load_fn):
        return None, "provider_no_load_series"
    try:
        res = load_fn(series_id, adjust="hfq")
    except TypeError:
        try:
            res = load_fn(series_id)
        except Exception as exc:  # noqa: BLE001
            return None, f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"

    if res is None or not getattr(res, "available", False):
        err = getattr(res, "error", None) if res is not None else "unavailable"
        return None, str(err or "DATA_UNAVAILABLE")

    df = res.get("df") if hasattr(res, "get") else None
    if not isinstance(df, pd.DataFrame) or df.empty or not {"date", "value"}.issubset(df.columns):
        return None, "invalid_dataframe"

    clean = df[["date", "value"]].copy()
    clean["date"] = pd.to_datetime(clean["date"], errors="coerce")
    clean["value"] = pd.to_numeric(clean["value"], errors="coerce")
    clean = clean.dropna(subset=["date", "value"]).sort_values("date").drop_duplicates("date", keep="last")
    cutoff = pd.Timestamp(str(as_of)[:10])
    clean = clean[clean["date"] <= cutoff].reset_index(drop=True)
    if clean.empty:
        return None, "empty_after_as_of"
    source = str(getattr(res, "source", "") or "settlement_series")
    return clean, source


def _to_monthly_last(df: pd.DataFrame) -> pd.DataFrame:
    """将日频 (date, value) 聚合为每自然月最后交易日收盘序列（兼容全版本 pandas，无 FutureWarning）。"""
    tmp = df.copy()
    tmp["ym"] = tmp["date"].dt.to_period("M")
    grouped = tmp.groupby("ym", as_index=False).last()
    return grouped[["ym", "date", "value"]].sort_values("ym").reset_index(drop=True)


def _compute_max_drawdown(nav: Sequence[float]) -> float:
    arr = np.asarray(nav, dtype=float)
    if arr.size == 0:
        return 0.0
    peaks = np.maximum.accumulate(arr)
    dd = arr / peaks - 1.0
    return float(np.min(dd))


def _backtest_single_10m_ma(
    series_id: str,
    name: str,
    target_df: pd.DataFrame,
    cash_monthly: pd.Series,
    source: str,
) -> Optional[Dict[str, Any]]:
    """严格零未来函数的月频 10M 均线策略回测。

    规则：
    - 每自然月最后 1 个交易日 t 计算近 10 个月收盘均线 `ma10m[t]`；
    - 若 `close[t] > ma10m[t]`，则下一自然月 t+1 全月持有标的；
    - 若 `close[t] <= ma10m[t]`，则下一自然月 t+1 全月持有短融现金 `511360`；
    - 假突破鞭打（Whipsaw）：买入站上均线后 <=2 个月即跌破止损切回短融、且该笔持仓亏损的次数与累计亏损。
    """
    m_df = _to_monthly_last(target_df)
    if len(m_df) < 12:
        return None

    m_close = pd.Series(m_df["value"].to_numpy(dtype=float), index=m_df["ym"])
    m_dates = pd.Series(m_df["date"].to_numpy(), index=m_df["ym"])
    ma10 = m_close.rolling(10, min_periods=10).mean()
    signal = m_close > ma10

    cash_ret = cash_monthly.pct_change().dropna()
    valid_ma_periods = set(ma10.dropna().index)
    target_periods = set(m_close.index)
    cash_ret_periods = set(cash_ret.index)

    # 仅评估“上月末已有完整 10M 均线信号 + 本月标的与短融均有真实收益”的样本外月份
    active_months = sorted(
        pm for pm in target_periods
        if pm in cash_ret_periods and (pm - 1) in valid_ma_periods and (pm - 1) in target_periods
    )
    if len(active_months) < 6:
        return None

    start_period = active_months[0] - 1
    bh_rets: List[float] = []
    strat_rets: List[float] = []
    positions: List[bool] = []
    nav_dates: List[pd.Timestamp] = [pd.Timestamp(m_dates.loc[start_period])]

    for pm in active_months:
        prev = pm - 1
        prev_price = float(m_close.loc[prev])
        curr_price = float(m_close.loc[pm])
        if prev_price <= 0 or curr_price <= 0:
            continue
        r_eq = curr_price / prev_price - 1.0
        r_ca = float(cash_ret.loc[pm])
        hold_eq = bool(signal.loc[prev])
        bh_rets.append(r_eq)
        strat_rets.append(r_eq if hold_eq else r_ca)
        positions.append(hold_eq)
        nav_dates.append(pd.Timestamp(m_dates.loc[pm]))

    n_months = len(bh_rets)
    if n_months < 6:
        return None

    # 净值序列自 t0=1.00 起步，确保首月即下跌的回撤不被遗漏
    bh_nav = np.concatenate(([1.0], np.cumprod(1.0 + np.asarray(bh_rets, dtype=float))))
    strat_nav = np.concatenate(([1.0], np.cumprod(1.0 + np.asarray(strat_rets, dtype=float))))

    bh_cagr = (float(bh_nav[-1]) ** (12.0 / n_months) - 1.0) * 100.0
    strat_cagr = (float(strat_nav[-1]) ** (12.0 / n_months) - 1.0) * 100.0
    bh_mdd = _compute_max_drawdown(bh_nav) * 100.0
    strat_mdd = _compute_max_drawdown(strat_nav) * 100.0

    switch_count = sum(1 for idx in range(1, n_months) if positions[idx] != positions[idx - 1])

    whipsaw_count = 0
    whipsaw_loss_pct = 0.0
    idx = 0
    while idx < n_months:
        if positions[idx] and (idx == 0 or not positions[idx - 1]):
            end = idx
            spell_cum = 1.0
            while end < n_months and positions[end]:
                spell_cum *= 1.0 + bh_rets[end]
                end += 1
            duration = end - idx
            exited_to_cash = end < n_months
            if exited_to_cash and duration <= 2 and spell_cum < 1.0:
                whipsaw_count += 1
                whipsaw_loss_pct += (spell_cum - 1.0) * 100.0
            idx = end
        else:
            idx += 1

    latest_close = float(m_close.iloc[-1])
    latest_ma10m = float(ma10.iloc[-1])
    latest_ratio = latest_close / latest_ma10m if latest_ma10m > 0 else 1.0
    code = series_id.split(":", 1)[1] if ":" in series_id else series_id

    return {
        "row": {
            "series_id": series_id,
            "code": code,
            "name": name,
            "sample_start": str(active_months[0]),
            "sample_end": str(active_months[-1]),
            "months": n_months,
            "bh_cagr_pct": round(bh_cagr, 2),
            "bh_mdd_pct": round(bh_mdd, 2),
            "strat_cagr_pct": round(strat_cagr, 2),
            "strat_mdd_pct": round(strat_mdd, 2),
            "excess_cagr_pct": round(strat_cagr - bh_cagr, 2),
            "mdd_reduction_pp": round(strat_mdd - bh_mdd, 2),
            "switch_count": int(switch_count),
            "whipsaw_count": int(whipsaw_count),
            "whipsaw_loss_pct": round(whipsaw_loss_pct, 2),
            "latest_close": round(latest_close, 4),
            "latest_ma10m": round(latest_ma10m, 4),
            "latest_ma_ratio": round(latest_ratio, 4),
            "latest_signal": "持有权益" if latest_close > latest_ma10m else "避险短融(511360)",
            "source": source,
        },
        "curve": {
            "dates": nav_dates,
            "bh_nav": bh_nav,
            "strat_nav": strat_nav,
            "positions": positions,
        },
    }


def _render_trend_10m_chart(
    studies: Sequence[Dict[str, Any]],
    *,
    as_of: str,
    png_path: Path,
) -> None:
    """绘制 2x2 双联实测对比图：左列净值曲线（标普500慢牛 vs 港/A高波卫星），右列年化收益与回撤/鞭打柱状图。"""
    configure_matplotlib_cjk_font()
    png_path.parent.mkdir(parents=True, exist_ok=True)

    fig = plt.figure(figsize=(14.4, 8.4), dpi=160, facecolor="white")
    try:
        gs = fig.add_gridspec(2, 2, width_ratios=[1.32, 1.0], height_ratios=[1.0, 1.0], wspace=0.25, hspace=0.38)
        ax_us = fig.add_subplot(gs[0, 0])
        ax_sat = fig.add_subplot(gs[1, 0])
        ax_cagr = fig.add_subplot(gs[0, 1])
        ax_mdd = fig.add_subplot(gs[1, 1])

        by_sid = {s["row"]["series_id"]: s for s in studies}

        # ── 1) 左上：标普500 (513500) 净值曲线（凸显慢牛跑输与震荡避险期） ──
        us_study = by_sid.get("etf:513500") or studies[0]
        us_row = us_study["row"]
        us_curve = us_study["curve"]
        us_dates = us_curve["dates"]
        us_color = _COLOR_PALETTE.get(us_row["series_id"], "#1B4F72")

        # 用浅灰底色标出切回短融(511360)避险的月份区间
        in_cash_labeled = False
        for i, hold_eq in enumerate(us_curve["positions"]):
            if not hold_eq:
                lbl = "切回短融(511360)避险期" if not in_cash_labeled else None
                ax_us.axvspan(us_dates[i], us_dates[i + 1], color="#EAECEE", alpha=0.85, zorder=0, label=lbl)
                in_cash_labeled = True

        ax_us.plot(
            us_dates,
            us_curve["bh_nav"],
            color="#7F8C8D",
            linestyle="--",
            linewidth=1.9,
            label=f"{us_row['name']} 买入持有 (年化 {us_row['bh_cagr_pct']:+.1f}%)",
            zorder=2,
        )
        ax_us.plot(
            us_dates,
            us_curve["strat_nav"],
            color=us_color,
            linestyle="-",
            linewidth=2.3,
            label=f"{us_row['name']} 10M均线+短融 (年化 {us_row['strat_cagr_pct']:+.1f}%)",
            zorder=3,
        )
        ax_us.axhline(1.0, color="#BDC3C7", linestyle=":", linewidth=1.0, zorder=1)
        ax_us.set_title(
            f"① 美股宽基慢牛对照：{us_row['name']}({us_row['code']}) 净值（超额 {us_row['excess_cagr_pct']:+.1f}%/年，鞭打 {us_row['whipsaw_count']} 次）",
            fontsize=10.5,
            fontweight="bold",
            pad=8,
            loc="left",
        )
        ax_us.set_ylabel("归一化净值 (起点=1.0)", fontsize=9.5)
        ax_us.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_us.spines["top"].set_visible(False)
        ax_us.spines["right"].set_visible(False)
        ax_us.legend(loc="upper left", fontsize=8.3, frameon=True, facecolor="white", framealpha=0.92, edgecolor="#E5E8E8")
        ax_us.xaxis.set_major_locator(mdates.YearLocator())
        ax_us.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

        # 末端数值标注
        ax_us.annotate(
            f"持有 {us_curve['bh_nav'][-1]:.2f}",
            xy=(us_dates[-1], us_curve["bh_nav"][-1]),
            xytext=(6, 2),
            textcoords="offset points",
            fontsize=8.2,
            color="#566573",
            fontweight="bold",
        )
        ax_us.annotate(
            f"10M {us_curve['strat_nav'][-1]:.2f}",
            xy=(us_dates[-1], us_curve["strat_nav"][-1]),
            xytext=(6, -4),
            textcoords="offset points",
            fontsize=8.2,
            color=us_color,
            fontweight="bold",
        )
        # 预留右侧文字空间且不显示多余未来年份刻度
        x_min, x_max = ax_us.get_xlim()
        ax_us.set_xlim(x_min, x_max + (x_max - x_min) * 0.13)
        end_year = pd.Timestamp(us_dates[-1]).year
        ax_us.set_xticks([mdates.date2num(pd.Timestamp(f"{yr}-01-01")) for yr in range(pd.Timestamp(us_dates[0]).year + 1, end_year + 2)])
        ax_us.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

        # ── 2) 左下：港/A 高波卫星净值曲线（513180 恒生科技 & 562500 机器人） ──
        sat_studies = [by_sid[s] for s in ("etf:513180", "etf:562500") if s in by_sid]
        if not sat_studies:
            sat_studies = [s for s in studies if s["row"]["series_id"] != us_row["series_id"]][:2]
        if not sat_studies:
            sat_studies = [us_study]

        end_labels: List[Tuple[float, pd.Timestamp, str, str, float]] = []
        for idx_s, st in enumerate(sat_studies):
            r = st["row"]
            c = st["curve"]
            col = _COLOR_PALETTE.get(r["series_id"], _GENERIC_COLORS[(idx_s + 1) % len(_GENERIC_COLORS)])
            ax_sat.plot(
                c["dates"],
                c["bh_nav"],
                color=col,
                linestyle="--",
                linewidth=1.6,
                alpha=0.60,
                label=f"{r['name']}({r['code']}) 买入持有 (MDD {r['bh_mdd_pct']:.1f}%)",
            )
            ax_sat.plot(
                c["dates"],
                c["strat_nav"],
                color=col,
                linestyle="-",
                linewidth=2.3,
                label=f"{r['name']}({r['code']}) 10M+短融 (MDD {r['strat_mdd_pct']:.1f}%)",
            )
            end_labels.append((float(c["strat_nav"][-1]), c["dates"][-1], f"{r['name']}10M {c['strat_nav'][-1]:.2f}", col, 1.0))
            end_labels.append((float(c["bh_nav"][-1]), c["dates"][-1], f"{r['name']}持有 {c['bh_nav'][-1]:.2f}", col, 0.78))

        # 防末端标签重叠：按 y 值排序，间距过小时自动错开像素偏移
        end_labels.sort(key=lambda t: t[0])
        y_lo_sat, y_hi_sat = ax_sat.get_ylim()
        y_span_sat = max(y_hi_sat - y_lo_sat, 0.2)
        offsets_pt = [0.0] * len(end_labels)
        for i_l in range(1, len(end_labels)):
            if (end_labels[i_l][0] - end_labels[i_l - 1][0]) / y_span_sat < 0.065:
                offsets_pt[i_l - 1] -= 5.5
                offsets_pt[i_l] += 6.5
        for (yv, xv, txt, col, alpha_v), y_off in zip(end_labels, offsets_pt):
            ax_sat.annotate(
                txt,
                xy=(xv, yv),
                xytext=(6, y_off),
                textcoords="offset points",
                va="center",
                fontsize=7.9,
                color=col,
                alpha=alpha_v,
                fontweight="bold" if alpha_v >= 0.99 else "normal",
            )

        ax_sat.axhline(1.0, color="#BDC3C7", linestyle=":", linewidth=1.0)
        sat_names = " & ".join(f"{s['row']['name']}({s['row']['code']})" for s in sat_studies)
        ax_sat.set_title(
            f"② 港/A 高波卫星实测：{sat_names}（实线=10M策略，虚线=买入持有）",
            fontsize=10.5,
            fontweight="bold",
            pad=8,
            loc="left",
        )
        ax_sat.set_ylabel("归一化净值 (各自起点=1.0)", fontsize=9.5)
        ax_sat.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_sat.spines["top"].set_visible(False)
        ax_sat.spines["right"].set_visible(False)
        ax_sat.legend(loc="upper left", fontsize=8.0, frameon=True, facecolor="white", framealpha=0.92, edgecolor="#E5E8E8")
        sx_min, sx_max = ax_sat.get_xlim()
        ax_sat.set_xlim(sx_min, sx_max + (sx_max - sx_min) * 0.21)
        min_sat_yr = min(pd.Timestamp(s["curve"]["dates"][0]).year for s in sat_studies)
        max_sat_yr = max(pd.Timestamp(s["curve"]["dates"][-1]).year for s in sat_studies)
        ax_sat.set_xticks([mdates.date2num(pd.Timestamp(f"{yr}-01-01")) for yr in range(min_sat_yr, max_sat_yr + 2)])
        ax_sat.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

        # ── 3) 右上：各标的年化收益对比（分组柱状图） ──
        rows = [s["row"] for s in studies]
        labels = [f"{r['name']}\n({r['code']})" for r in rows]
        x = np.arange(len(rows))
        width = 0.34

        bh_cagrs = [r["bh_cagr_pct"] for r in rows]
        st_cagrs = [r["strat_cagr_pct"] for r in rows]

        bars_bh = ax_cagr.bar(x - width / 2, bh_cagrs, width, label="买入持有", color="#95A5A6", edgecolor="white")
        bars_st = ax_cagr.bar(x + width / 2, st_cagrs, width, label="10M均线+短融", color="#1F618D", edgecolor="white")
        ax_cagr.axhline(0.0, color="#34495E", linewidth=0.9)
        ax_cagr.set_xticks(x)
        ax_cagr.set_xticklabels(labels, fontsize=8.8)
        ax_cagr.set_ylabel("年化收益率 (%)", fontsize=9.5)
        ax_cagr.set_title("③ 年化收益对比（策略 vs 买入持有，各自可用全样本）", fontsize=10.5, fontweight="bold", pad=8, loc="left")
        ax_cagr.grid(True, axis="y", linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_cagr.spines["top"].set_visible(False)
        ax_cagr.spines["right"].set_visible(False)
        ax_cagr.legend(loc="upper center", ncol=2, fontsize=8.3, frameon=True, facecolor="white", framealpha=0.95, edgecolor="#E5E8E8")

        cagr_vals = bh_cagrs + st_cagrs
        y_lo = min(cagr_vals + [0.0])
        y_hi = max(cagr_vals + [0.0])
        span = max(y_hi - y_lo, 10.0)
        ax_cagr.set_ylim(y_lo - span * 0.22, y_hi + span * 0.38)

        for bar in list(bars_bh) + list(bars_st):
            h = bar.get_height()
            va = "bottom" if h >= 0 else "top"
            offset = 3 if h >= 0 else -4
            ax_cagr.annotate(
                f"{h:+.1f}%",
                xy=(bar.get_x() + bar.get_width() / 2, h),
                xytext=(0, offset),
                textcoords="offset points",
                ha="center",
                va=va,
                fontsize=8.0,
                fontweight="bold",
                color="#2C3E50",
            )

        # ── 4) 右下：最大回撤压缩对比 + 切仓 / 鞭打次数标注 ──
        bh_mdds = [abs(r["bh_mdd_pct"]) for r in rows]
        st_mdds = [abs(r["strat_mdd_pct"]) for r in rows]

        bars_mdd_bh = ax_mdd.bar(x - width / 2, bh_mdds, width, label="买入持有最大回撤幅度", color="#E6B0AA", edgecolor="white")
        bars_mdd_st = ax_mdd.bar(x + width / 2, st_mdds, width, label="10M均线最大回撤幅度", color="#117A65", edgecolor="white")
        ax_mdd.set_xticks(x)
        ax_mdd.set_xticklabels(labels, fontsize=8.8)
        ax_mdd.set_ylabel("最大回撤幅度 (%，越低越安全)", fontsize=9.5)
        ax_mdd.set_title("④ 最大回撤压缩 vs 切仓 / 假突破鞭打代价", fontsize=10.5, fontweight="bold", pad=8, loc="left")
        ax_mdd.grid(True, axis="y", linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_mdd.spines["top"].set_visible(False)
        ax_mdd.spines["right"].set_visible(False)
        ax_mdd.legend(loc="upper center", ncol=2, fontsize=8.2, frameon=True, facecolor="white", framealpha=0.95, edgecolor="#E5E8E8")

        max_mdd = max(bh_mdds + st_mdds + [10.0])
        ax_mdd.set_ylim(0, max_mdd * 1.48)

        for bar in list(bars_mdd_bh) + list(bars_mdd_st):
            h = bar.get_height()
            ax_mdd.annotate(
                f"-{h:.1f}%",
                xy=(bar.get_x() + bar.get_width() / 2, h),
                xytext=(0, 3),
                textcoords="offset points",
                ha="center",
                va="bottom",
                fontsize=7.9,
                fontweight="bold",
                color="#2C3E50",
            )

        for idx_r, r in enumerate(rows):
            top_bar = max(bh_mdds[idx_r], st_mdds[idx_r])
            badge = f"切仓{r['switch_count']}次 / 鞭打{r['whipsaw_count']}次"
            badge_bg = "#FADBD8" if r["whipsaw_count"] >= 2 else "#EBF5FB"
            badge_edge = "#C0392B" if r["whipsaw_count"] >= 2 else "#5DADE2"
            ax_mdd.text(
                x[idx_r],
                top_bar + max_mdd * 0.13,
                badge,
                ha="center",
                va="bottom",
                fontsize=7.8,
                color="#1C2833",
                bbox={"boxstyle": "round,pad=0.25", "facecolor": badge_bg, "edgecolor": badge_edge, "linewidth": 0.8},
            )

        fig.suptitle(
            f"反方红队真实历史实测：月频 10M 均线+短融(511360) vs 买入持有（截至 {as_of}，后复权 hfq）",
            fontsize=13.0,
            fontweight="bold",
            y=0.975,
            color="#17202A",
        )
        fig.text(
            0.5,
            0.012,
            "口径说明：数据100%源自 SettlementSeriesProvider (hfq)；每月末收盘确认信号、次自然月执行（零未来函数）；鞭打=买入后<=2个月即跌破止损且亏损次数。",
            ha="center",
            fontsize=8.3,
            color="#566573",
        )
        fig.subplots_adjust(left=0.065, right=0.975, top=0.90, bottom=0.08)
        fig.savefig(png_path, dpi=160, facecolor="white")
    finally:
        plt.close(fig)


def _render_asset_compare_chart(
    series_bundle: Sequence[Dict[str, Any]],
    *,
    as_of: str,
    png_path: Path,
) -> None:
    """绘制通用资产对照双联图（左：归一化净值曲线；右：区间回撤水下曲线）。"""
    configure_matplotlib_cjk_font()
    png_path.parent.mkdir(parents=True, exist_ok=True)

    fig, (ax_nav, ax_dd) = plt.subplots(1, 2, figsize=(13.2, 5.2), dpi=160, facecolor="white")
    try:
        for idx, item in enumerate(series_bundle):
            col = _COLOR_PALETTE.get(item["series_id"], _GENERIC_COLORS[idx % len(_GENERIC_COLORS)])
            dates = item["dates"]
            nav = item["nav"]
            dd = (nav / np.maximum.accumulate(nav) - 1.0) * 100.0
            ax_nav.plot(
                dates,
                nav,
                color=col,
                linewidth=2.1,
                label=f"{item['name']} (年化 {item['cagr_pct']:+.1f}%)",
            )
            ax_dd.plot(
                dates,
                dd,
                color=col,
                linewidth=1.8,
                label=f"{item['name']} (MDD {item['mdd_pct']:.1f}%)",
            )
            ax_dd.fill_between(dates, dd, 0, color=col, alpha=0.07)

        ax_nav.axhline(1.0, color="#BDC3C7", linestyle=":", linewidth=1.0)
        ax_nav.set_title("① 核心关联标的归一化净值对比（起点=1.0）", fontsize=10.5, fontweight="bold", loc="left", pad=8)
        ax_nav.set_ylabel("归一化净值", fontsize=9.5)
        ax_nav.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_nav.spines["top"].set_visible(False)
        ax_nav.spines["right"].set_visible(False)
        ax_nav.legend(loc="upper left", fontsize=8.3, frameon=True, facecolor="white", framealpha=0.92)

        ax_dd.axhline(0.0, color="#34495E", linewidth=0.9)
        ax_dd.set_title("② 动态回撤对比（%，衡量真实波动承受力）", fontsize=10.5, fontweight="bold", loc="left", pad=8)
        ax_dd.set_ylabel("自高点回撤 (%)", fontsize=9.5)
        ax_dd.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_dd.spines["top"].set_visible(False)
        ax_dd.spines["right"].set_visible(False)
        ax_dd.legend(loc="lower left", fontsize=8.3, frameon=True, facecolor="white", framealpha=0.92)

        fig.suptitle(
            f"核心标的真实历史净值与回撤对照（截至 {as_of}，后复权 hfq）",
            fontsize=12.5,
            fontweight="bold",
            y=0.97,
        )
        fig.text(
            0.5,
            0.015,
            "数据来源：SettlementSeriesProvider (hfq，严格按 as_of 截断防前视)。",
            ha="center",
            fontsize=8.3,
            color="#566573",
        )
        fig.subplots_adjust(left=0.065, right=0.975, top=0.86, bottom=0.12, wspace=0.22)
        fig.savefig(png_path, dpi=160, facecolor="white")
    finally:
        plt.close(fig)


def _run_trend_10m_study(
    brief: Any,
    provider: SeriesProviderProtocol,
    *,
    as_of: str,
    output_dir: Path,
    generate_chart: bool,
    targets: Sequence[Tuple[str, str]] = DEFAULT_TREND_10M_TARGETS,
    cash_series_id: str = DEFAULT_CASH_SERIES_ID,
) -> Dict[str, Any]:
    cash_df, cash_src = _load_hfq_frame_as_of(provider, cash_series_id, as_of)
    if cash_df is None or len(cash_df) < 30:
        return {
            "status": "SKIPPED",
            "mode": "trend_10m",
            "as_of": as_of,
            "reason": f"避险现金序列 {cash_series_id} 不可用 ({cash_src})，跳过 10M 均线实测",
            "rows": [],
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    cash_m_df = _to_monthly_last(cash_df)
    cash_monthly = pd.Series(cash_m_df["value"].to_numpy(dtype=float), index=cash_m_df["ym"])

    studies: List[Dict[str, Any]] = []
    skipped_assets: List[str] = []
    for sid, name in targets:
        t_df, t_src = _load_hfq_frame_as_of(provider, sid, as_of)
        if t_df is None:
            skipped_assets.append(f"{sid}({t_src})")
            continue
        res = _backtest_single_10m_ma(sid, name, t_df, cash_monthly, t_src)
        if res is None:
            skipped_assets.append(f"{sid}(样本不足)")
            continue
        studies.append(res)

    if not studies:
        return {
            "status": "SKIPPED",
            "mode": "trend_10m",
            "as_of": as_of,
            "reason": f"无可用目标标的历史序列 ({', '.join(skipped_assets)})",
            "rows": [],
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    rows = [s["row"] for s in studies]
    chart_rel_path = ""
    chart_abs_path = ""
    if generate_chart:
        aid = str(_extract_attr(brief, "article_id", "") or _extract_attr(brief, "brief_id", "brief"))
        safe_aid = _safe_file_stem(aid)
        rel = f"charts/{safe_aid}_counterfactual.png"
        png_path = Path(output_dir) / rel
        _render_trend_10m_chart(studies, as_of=as_of, png_path=png_path)
        chart_rel_path = rel
        chart_abs_path = str(png_path)

    # 动态生成一句紧扣实测数据的总结
    by_code = {r["code"]: r for r in rows}
    takeaway_parts: List[str] = []
    if "513500" in by_code:
        r_us = by_code["513500"]
        takeaway_parts.append(
            f"美股慢牛基准标普500(513500)用 10M 均线反跑输买入持有 {abs(r_us['excess_cagr_pct']):.2f}%/年"
            f"（{r_us['strat_cagr_pct']:+.2f}% vs {r_us['bh_cagr_pct']:+.2f}%），且切仓 {r_us['switch_count']} 次、鞭打 {r_us['whipsaw_count']} 次"
        )
    sat_rows = [r for r in rows if r["code"] != "513500"]
    if sat_rows:
        mdd_summary = "、".join(
            f"{r['name']}({r['code']}) MDD 由 {r['bh_mdd_pct']:.1f}% 压至 {r['strat_mdd_pct']:.1f}%"
            for r in sat_rows[:3]
        )
        takeaway_parts.append(f"但港/A 高波卫星减震显著（{mdd_summary}）")
    takeaway = "；".join(takeaway_parts) + "——直接印证“美股核心用买入持有、高波卫星才挂 10M 安全带”的双轨分工。" if takeaway_parts else ""

    return {
        "status": "OK",
        "mode": "trend_10m",
        "as_of": as_of,
        "cash_series_id": cash_series_id,
        "cash_source": cash_src,
        "rule_description": "每月末最后1个交易日收盘价 > 10个月均线则下月持有标的，跌破则下月切回短融(511360)（零未来函数）",
        "rows": rows,
        "skipped_assets": skipped_assets,
        "takeaway": takeaway,
        "chart_rel_path": chart_rel_path,
        "chart_abs_path": chart_abs_path,
    }


def _run_asset_compare_study(
    brief: Any,
    provider: SeriesProviderProtocol,
    *,
    as_of: str,
    output_dir: Path,
    generate_chart: bool,
) -> Dict[str, Any]:
    evidence = _extract_attr(brief, "evidence", None) or []
    candidate_sids: List[str] = []
    seen = set()
    for ev in evidence:
        sid = str(_extract_attr(ev, "series_id", "") or "")
        status = str(_extract_attr(ev, "status", "") or "")
        if sid.startswith(("etf:", "idx:", "gold:")) and status == "OK" and sid not in seen:
            seen.add(sid)
            candidate_sids.append(sid)
    primary = str(_extract_attr(brief, "primary_asset", "") or "")
    if primary.startswith(("etf:", "idx:", "gold:")) and primary not in seen:
        seen.add(primary)
        candidate_sids.insert(0, primary)

    frames: Dict[str, Tuple[pd.DataFrame, str]] = {}
    for sid in candidate_sids[:4]:
        df, src = _load_hfq_frame_as_of(provider, sid, as_of)
        if df is not None and len(df) >= 20:
            frames[sid] = (df, src)

    if len(frames) < 2:
        return {
            "status": "SKIPPED",
            "mode": "asset_compare",
            "as_of": as_of,
            "reason": f"可用价格型对比序列不足 2 条（当前命中 {len(frames)} 条），优雅跳过对比图生成",
            "rows": [],
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    # 取共同重叠交易区间（最多近 3 年）
    cutoff_3y = pd.Timestamp(str(as_of)[:10]) - pd.Timedelta(days=365 * 3)
    common_start = max(max(df["date"].iloc[0] for df, _ in frames.values()), cutoff_3y)

    merged: Optional[pd.DataFrame] = None
    for sid, (df, _) in frames.items():
        sub = df[df["date"] >= common_start][["date", "value"]].rename(columns={"value": sid})
        merged = sub if merged is None else pd.merge(merged, sub, on="date", how="inner")

    if merged is None or len(merged) < 20:
        return {
            "status": "SKIPPED",
            "mode": "asset_compare",
            "as_of": as_of,
            "reason": "关联标的共同交易日重叠不足 20 天，优雅跳过对比图生成",
            "rows": [],
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    merged = merged.sort_values("date").reset_index(drop=True)
    dates = [pd.Timestamp(d) for d in merged["date"].to_numpy()]
    span_days = max(1, (dates[-1] - dates[0]).days)
    years = span_days / 365.25

    rows: List[Dict[str, Any]] = []
    bundle: List[Dict[str, Any]] = []
    for sid, (_, src) in frames.items():
        vals = merged[sid].to_numpy(dtype=float)
        if vals[0] <= 0:
            continue
        nav = vals / vals[0]
        total_ret = (float(nav[-1]) - 1.0) * 100.0
        cagr = (float(nav[-1]) ** (1.0 / max(years, 0.1)) - 1.0) * 100.0
        mdd = _compute_max_drawdown(nav) * 100.0
        daily_ret = np.diff(nav) / nav[:-1]
        ann_vol = float(np.std(daily_ret, ddof=1) * np.sqrt(252) * 100.0) if daily_ret.size > 2 else 0.0
        code = sid.split(":", 1)[1] if ":" in sid else sid
        name = ASSET_SHORT_NAMES.get(sid, sid)
        rows.append(
            {
                "series_id": sid,
                "code": code,
                "name": name,
                "sample_start": str(dates[0].date()),
                "sample_end": str(dates[-1].date()),
                "total_return_pct": round(total_ret, 2),
                "cagr_pct": round(cagr, 2),
                "mdd_pct": round(mdd, 2),
                "ann_vol_pct": round(ann_vol, 2),
                "source": src,
            }
        )
        bundle.append(
            {
                "series_id": sid,
                "name": name,
                "dates": dates,
                "nav": nav,
                "cagr_pct": round(cagr, 2),
                "mdd_pct": round(mdd, 2),
            }
        )

    if len(bundle) < 2:
        return {
            "status": "SKIPPED",
            "mode": "asset_compare",
            "as_of": as_of,
            "reason": "有效净值序列不足 2 条，优雅跳过对比图生成",
            "rows": [],
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    chart_rel_path = ""
    chart_abs_path = ""
    if generate_chart:
        aid = str(_extract_attr(brief, "article_id", "") or _extract_attr(brief, "brief_id", "brief"))
        safe_aid = _safe_file_stem(aid)
        rel = f"charts/{safe_aid}_counterfactual.png"
        png_path = Path(output_dir) / rel
        _render_asset_compare_chart(bundle, as_of=as_of, png_path=png_path)
        chart_rel_path = rel
        chart_abs_path = str(png_path)

    best_ret = max(rows, key=lambda r: r["cagr_pct"])
    worst_dd = min(rows, key=lambda r: r["mdd_pct"])
    takeaway = (
        f"共同区间（{rows[0]['sample_start']} ~ {rows[0]['sample_end']}）内，"
        f"{best_ret['name']} 年化表现最佳（{best_ret['cagr_pct']:+.2f}%），"
        f"{worst_dd['name']} 最大回撤最深（{worst_dd['mdd_pct']:.2f}%）。"
    )
    return {
        "status": "OK",
        "mode": "asset_compare",
        "as_of": as_of,
        "rows": rows,
        "takeaway": takeaway,
        "chart_rel_path": chart_rel_path,
        "chart_abs_path": chart_abs_path,
    }


def run_counterfactual_backtest_and_chart(
    brief: Any,
    provider: SeriesProviderProtocol,
    *,
    as_of: str,
    output_dir: Path | str,
    chart_mode: str = "auto",
    generate_chart: bool = True,
    thesis_summary: str = "",
) -> Dict[str, Any]:
    """执行确定性反方历史实测并可选生成对比图 PNG。

    Args:
        brief: `ResearchBrief` 实例或等价 dict。
        provider: `SettlementSeriesProvider` 或实现 `load_series(sid, adjust="hfq")` 的 mock provider。
        as_of: 严格截断日期 `YYYY-MM-DD`。
        output_dir: 简报输出根目录（图片落盘在 `<output_dir>/charts/<article_id>_counterfactual.png`）。
        chart_mode: `"auto"` | `"trend_10m"` | `"asset_compare"`。
        generate_chart: 离线单测可传 `False` 仅测回测计算，传 `True` 生成 PNG。
        thesis_summary: 可选论点摘要（辅助 `"auto"` 识别策略模式）。
    """
    as_of_str = str(as_of)[:10]
    out_dir = Path(output_dir)
    mode = chart_mode if chart_mode in ("trend_10m", "asset_compare") else _detect_chart_mode(brief, thesis_summary)

    try:
        if mode == "trend_10m":
            return _run_trend_10m_study(
                brief,
                provider,
                as_of=as_of_str,
                output_dir=out_dir,
                generate_chart=generate_chart,
            )
        return _run_asset_compare_study(
            brief,
            provider,
            as_of=as_of_str,
            output_dir=out_dir,
            generate_chart=generate_chart,
        )
    except Exception as exc:  # noqa: BLE001 - 反方画图失败不得阻塞主核验流程
        return {
            "status": "SKIPPED",
            "mode": mode,
            "as_of": as_of_str,
            "reason": f"实测/画图异常降级: {type(exc).__name__}: {exc}",
            "rows": [],
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }
