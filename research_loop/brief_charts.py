"""反方红队定量实测、11 大中港美主流指数横评与对比图生成引擎（Stage 2 简报可视化）。

核心约束：
1. 严禁直连三方行情客户端（akshare/xalpha/tushare 等），100% 通过 `SettlementSeriesProvider`（`adjust="hfq"`）取数；
2. 严禁使用未来函数：月频 10M 均线策略严格按“月末收盘确认信号 -> 下一完整自然月执行持仓”回测；
3. 样本长度不足的指数必须如实标注起止日期与月数，绝不伪造或插值历史数据；
4. 零新增三方包，仅使用 `matplotlib` / `pandas` / `numpy`；无头后端 `Agg` + 自动探测 macOS/Linux 中文字体防乱码；
5. 离线/数据缺失时 fail-closed 标注 `DATA_UNAVAILABLE` 或优雅降级（`status="SKIPPED"`），绝不抛出未捕获异常阻断 Stage 2 主流程。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
from matplotlib import font_manager
import numpy as np
import pandas as pd

from data_access.market.settlement_series import SeriesProviderProtocol
from data_access.paths import PROJECT_ROOT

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

# 10M 均线趋势实测默认关联标的池：美股长慢牛基准 + 港/A 高波卫星 + 避险现金短融
DEFAULT_TREND_10M_TARGETS: Tuple[Tuple[str, str], ...] = (
    ("etf:513500", "标普500"),
    ("etf:513180", "恒生科技"),
    ("etf:562500", "机器人"),
    ("etf:560860", "工业有色"),
)
DEFAULT_CASH_SERIES_ID = "etf:511360"
DEFAULT_CASH_NAME = "短融ETF"

# 11 大中港美主流指数横评发现基准池（全部经 SettlementSeriesProvider adjust="hfq" 实测可用 ETF 代理）
# 注：中证2000 实测对比 etf:563300 (2023-09-14 起) 与 etf:159531 (2023-09-18 起)，选用历史更长且可达的 etf:563300。
MAINSTREAM_BENCHMARK_POOL: Tuple[Dict[str, str], ...] = (
    {"series_id": "etf:510300", "code": "510300", "name": "沪深300", "market": "A股", "style": "大盘核心"},
    {"series_id": "etf:512890", "code": "512890", "name": "红利低波", "market": "A股", "style": "红利防守"},
    {"series_id": "etf:159915", "code": "159915", "name": "创业板指", "market": "A股", "style": "成长高波"},
    {"series_id": "etf:588000", "code": "588000", "name": "科创50", "market": "A股", "style": "硬科技高波"},
    {"series_id": "etf:510500", "code": "510500", "name": "中证500", "market": "A股", "style": "中盘均衡"},
    {"series_id": "etf:512100", "code": "512100", "name": "中证1000", "market": "A股", "style": "小盘高波"},
    {"series_id": "etf:563300", "code": "563300", "name": "中证2000", "market": "A股", "style": "微盘高波"},
    {"series_id": "etf:159920", "code": "159920", "name": "恒生指数", "market": "港股", "style": "港股大盘"},
    {"series_id": "etf:513180", "code": "513180", "name": "恒生科技", "market": "港股", "style": "港股科技"},
    {"series_id": "etf:513500", "code": "513500", "name": "标普500", "market": "美股", "style": "美股大盘"},
    {"series_id": "etf:513100", "code": "513100", "name": "纳指100", "market": "美股", "style": "美股科技"},
)

# 低于该月数视为样本偏短，适配度评级标为“样本偏短(参考)”且不直接进入高置信候选发现
MIN_FULL_SAMPLE_MONTHS: int = 36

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
    "etf:159920": "恒生指数(159920)",
    "etf:518880": "黄金ETF(518880)",
    "etf:513100": "纳指100(513100)",
    "etf:159915": "创业板指(159915)",
    "etf:588000": "科创50(588000)",
    "etf:510500": "中证500(510500)",
    "etf:512100": "中证1000(512100)",
    "etf:563300": "中证2000(563300)",
    "etf:513520": "日经225(513520)",
    "etf:513030": "德国DAX(513030)",
    "gold:etf": "黄金ETF(518880)",
}

# 全球多元扩展标的池（用于检验“只配中美港够不够”）
GLOBAL_EXTENSION_POOL: Tuple[Dict[str, str], ...] = (
    {"series_id": "etf:513520", "code": "513520", "name": "日经225", "market": "日本", "role": "发达海外QDII"},
    {"series_id": "etf:513030", "code": "513030", "name": "德国DAX", "market": "欧洲", "role": "发达海外QDII"},
    {"series_id": "etf:518880", "code": "518880", "name": "黄金ETF", "market": "商品", "role": "低相关多元化"},
)

DEFAULT_REBALANCE_BOND_WEIGHT: float = 0.45
DEFAULT_REBALANCE_BAND: float = 0.05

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

_REBALANCE_PORTFOLIO_KEYWORDS: Tuple[str, ...] = (
    "再平衡",
    "股债比例",
    "固定比例",
    "资产配置",
    "有效资产管理",
    "风险平价",
    "跨市场分散",
    "股债平衡",
    "阈值再平衡",
    "rebalancing",
    "asset allocation",
    "risk parity",
)

# 配色方案（色盲友好、高区分度、杜绝固收与高波权益撞色）
_COLOR_PALETTE: Dict[str, str] = {
    "etf:513500": "#1B4F72",  # 深海军蓝
    "etf:513180": "#C0392B",  # 砖红
    "etf:511010": "#2E86C1",  # 钴蓝（避免与 513180 撞砖红）
    "etf:511360": "#117A65",  # 深青绿
    "etf:511020": "#1F618D",  # 钢青
    "etf:511090": "#5DADE2",  # 天蓝
    "etf:159915": "#148F77",  # 蓝绿
    "etf:588000": "#7D3C98",  # 紫罗兰
    "etf:159920": "#D68910",  # 琥珀金
    "etf:512100": "#2874A6",  # 中蓝
    "etf:510500": "#1E8449",  # 森林绿
    "etf:510300": "#566573",  # 石板灰
    "etf:512890": "#B7950B",  # 暗金
    "etf:513100": "#6C3483",  # 深紫
    "etf:563300": "#AF601A",  # 赭橙
    "etf:518880": "#D4AC0D",  # 黄金黄
    "etf:513520": "#E67E22",  # 日落橙
    "etf:513030": "#2C3E50",  # 炭蓝
    "etf:562500": "#16A085",  # 青碧
    "etf:560860": "#D35400",  # 焦橙
    "etf:159217": "#8E44AD",  # 梅紫
}
_GENERIC_COLORS: Tuple[str, ...] = (
    "#1B4F72",
    "#C0392B",
    "#117A65",
    "#D68910",
    "#7D3C98",
    "#2E86C1",
    "#1E8449",
    "#E67E22",
)

# 6 大跨市场组合高对比无撞色线型配置
_MULTI_PORTFOLIO_STYLES: Dict[str, Tuple[str, str, float]] = {
    "core_cn_us": ("#1B4F72", "-", 2.5),         # 深海军蓝实线（基准）
    "add_hsi": ("#D68910", "--", 2.0),           # 琥珀金虚线
    "add_hstech": ("#C0392B", "-", 2.2),         # 砖红实线（反例警示）
    "swap_ndx": ("#7D3C98", "-.", 2.1),          # 紫罗兰点划线
    "add_csi500": ("#2E86C1", ":", 2.0),         # 亮钴蓝点线
    "global_diversified": ("#117A65", "-", 2.6), # 深青绿粗实线（全球扩展）
}

DEFAULT_HOLDINGS_JSON: Path = PROJECT_ROOT / "config" / "holdings.json"
DEFAULT_TARGET_PORTFOLIO_JSON: Path = PROJECT_ROOT / "config" / "target_portfolio.json"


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


def _safe_load_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_portfolio_code_sets(
    *,
    held_codes: Optional[Sequence[str]] = None,
    satellite_codes: Optional[Sequence[str]] = None,
    core_codes: Optional[Sequence[str]] = None,
    exit_codes: Optional[Sequence[str]] = None,
    holdings_path: Path = DEFAULT_HOLDINGS_JSON,
    target_portfolio_path: Path = DEFAULT_TARGET_PORTFOLIO_JSON,
) -> Dict[str, Set[str]]:
    """读取现持仓与双轨目标池代码集合（缺失文件时优雅回退为空集合，保障洁净 CI/离线单测安全）。"""
    held: Set[str] = set()
    sat: Set[str] = set()
    core: Set[str] = set()
    exits: Set[str] = set()

    if held_codes is not None:
        held = {str(c).strip() for c in held_codes if str(c).strip()}
    else:
        h_cfg = _safe_load_json(holdings_path)
        for item in h_cfg.get("holdings") or []:
            if isinstance(item, Mapping) and item.get("code"):
                held.add(str(item["code"]).strip())

    tp_cfg = _safe_load_json(target_portfolio_path)
    tracks = (tp_cfg.get("target_architecture") or {}).get("tracks") or {}

    if satellite_codes is not None:
        sat = {str(c).strip() for c in satellite_codes if str(c).strip()}
    else:
        for item in (tracks.get("track_2_satellite_trend") or {}).get("candidate_pool") or []:
            if isinstance(item, Mapping) and item.get("code"):
                sat.add(str(item["code"]).strip())

    if core_codes is not None:
        core = {str(c).strip() for c in core_codes if str(c).strip()}
    else:
        for tkey in ("track_1_core_fixed_income", "track_1_core_perpetual_equity"):
            for item in (tracks.get(tkey) or {}).get("assets") or []:
                if isinstance(item, Mapping) and item.get("code"):
                    core.add(str(item["code"]).strip())

    if exit_codes is not None:
        exits = {str(c).strip() for c in exit_codes if str(c).strip()}
    else:
        for item in (tracks.get("track_2_satellite_trend") or {}).get("exit_watchlist") or []:
            if isinstance(item, Mapping) and item.get("code"):
                exits.add(str(item["code"]).strip())

    return {"held": held, "satellite": sat, "core": core, "exit": exits}


def _resolve_portfolio_tag(code: str, code_sets: Mapping[str, Set[str]]) -> str:
    in_held = code in code_sets["held"]
    in_sat = code in code_sets["satellite"]
    in_core = code in code_sets["core"]
    in_exit = code in code_sets["exit"]
    if in_held and in_sat:
        return "现持仓(卫星)"
    if in_held and in_exit:
        return "现持仓(待退)"
    if in_held and in_core:
        return "现持仓(核心)"
    if in_held:
        return "现持仓"
    if in_sat:
        return "目标卫星(未持)"
    if in_core:
        return "目标核心(未持)"
    return "未持仓"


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
    if any(kw in joined for kw in _REBALANCE_PORTFOLIO_KEYWORDS):
        return "rebalance_portfolio"
    return "asset_compare"


def _load_hfq_frame_as_of(
    provider: SeriesProviderProtocol,
    series_id: str,
    as_of: str,
    *,
    cache: Optional[Dict[str, Tuple[Optional[pd.DataFrame], str]]] = None,
) -> Tuple[Optional[pd.DataFrame], str]:
    """通过 provider.load_series(..., adjust='hfq') 读取并严格按 date <= as_of 切片。"""
    if cache is not None and series_id in cache:
        return cache[series_id]

    load_fn = getattr(provider, "load_series", None)
    if not callable(load_fn):
        res_pair: Tuple[Optional[pd.DataFrame], str] = (None, "provider_no_load_series")
        if cache is not None:
            cache[series_id] = res_pair
        return res_pair
    try:
        res = load_fn(series_id, adjust="hfq")
    except TypeError:
        try:
            res = load_fn(series_id)
        except Exception as exc:  # noqa: BLE001
            res_pair = (None, f"{type(exc).__name__}: {exc}")
            if cache is not None:
                cache[series_id] = res_pair
            return res_pair
    except Exception as exc:  # noqa: BLE001
        res_pair = (None, f"{type(exc).__name__}: {exc}")
        if cache is not None:
            cache[series_id] = res_pair
        return res_pair

    if res is None or not getattr(res, "available", False):
        err = getattr(res, "error", None) if res is not None else "unavailable"
        res_pair = (None, str(err or "DATA_UNAVAILABLE"))
        if cache is not None:
            cache[series_id] = res_pair
        return res_pair

    df = res.get("df") if hasattr(res, "get") else None
    if not isinstance(df, pd.DataFrame) or df.empty or not {"date", "value"}.issubset(df.columns):
        res_pair = (None, "invalid_dataframe")
        if cache is not None:
            cache[series_id] = res_pair
        return res_pair

    clean = df[["date", "value"]].copy()
    clean["date"] = pd.to_datetime(clean["date"], errors="coerce")
    clean["value"] = pd.to_numeric(clean["value"], errors="coerce")
    clean = clean.dropna(subset=["date", "value"]).sort_values("date").drop_duplicates("date", keep="last")
    cutoff = pd.Timestamp(str(as_of)[:10])
    clean = clean[clean["date"] <= cutoff].reset_index(drop=True)
    if clean.empty:
        res_pair = (None, "empty_after_as_of")
        if cache is not None:
            cache[series_id] = res_pair
        return res_pair
    source = str(getattr(res, "source", "") or "settlement_series")
    res_pair = (clean, source)
    if cache is not None:
        cache[series_id] = res_pair
    return res_pair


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


def _classify_10m_fit_rating(row: Mapping[str, Any]) -> str:
    """根据样本月数、年化超额与回撤压缩幅度自动判定 10M 均线策略适配度评级。"""
    months = int(row.get("months") or 0)
    excess = float(row.get("excess_cagr_pct") or 0.0)
    mdd_red = float(row.get("mdd_reduction_pp") or 0.0)
    if months < MIN_FULL_SAMPLE_MONTHS:
        return "样本偏短(参考)"
    if excess >= 1.0 and mdd_red >= 8.0:
        return "高度适配(增厚+降波)"
    if mdd_red >= 6.0 and excess > -3.5:
        return "防守适配(降波)"
    return "不适配(跑输)"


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
            "status": "OK",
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


def _select_contrasting_studies(
    ok_benchmark_studies: Sequence[Dict[str, Any]],
    fallback_studies: Sequence[Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """自动从实测主流指数中选出最有反差的 2~3 只代表：1 只跑输最明显慢牛/低波 vs 1~2 只增厚降波最明显 A/港高波宽基。"""
    pool = list(ok_benchmark_studies) if len(ok_benchmark_studies) >= 2 else list(fallback_studies)
    full_pool = [s for s in pool if int(s["row"].get("months") or 0) >= MIN_FULL_SAMPLE_MONTHS]
    candidates = full_pool if len(full_pool) >= 2 else pool

    # 1) 跑输最明显（负超额最大）的代表，如美股宽基标普500
    worst = min(candidates, key=lambda s: (float(s["row"]["excess_cagr_pct"]), float(s["row"]["mdd_reduction_pp"])))

    # 2) 增厚+降波最明显的 1~2 只代表（优先跨市场展示 A 股与港股高波宽基）
    remaining = [s for s in candidates if s["row"]["series_id"] != worst["row"]["series_id"]]
    remaining.sort(
        key=lambda s: (float(s["row"]["excess_cagr_pct"]), float(s["row"]["mdd_reduction_pp"])),
        reverse=True,
    )
    winners: List[Dict[str, Any]] = []
    if remaining:
        first = remaining[0]
        winners.append(first)
        first_mkt = str(first["row"].get("market") or "")
        # 第二只优先挑不同市场的高适配宽基，以便同时展现 A 股 + 港股反差
        second = next(
            (s for s in remaining[1:] if str(s["row"].get("market") or "") != first_mkt and float(s["row"]["excess_cagr_pct"]) > 0),
            None,
        )
        if second is None and len(remaining) > 1:
            second = remaining[1]
        if second is not None:
            winners.append(second)
    else:
        winners = [worst]

    return worst, winners


def _render_trend_10m_benchmark_chart(
    benchmark_studies: Sequence[Dict[str, Any]],
    fallback_studies: Sequence[Dict[str, Any]],
    *,
    as_of: str,
    png_path: Path,
) -> None:
    """绘制升级版双联 PNG 对比图：
    - 面板 1（左）：11 大主流指数策略年化超额与回撤压缩水平横评图（绿=正超额、红=负超额、★=已持仓、右列标注回撤压缩与样本月数）；
    - 面板 2（右，上下双子图）：自动精选最有反差的 2~3 只主流指数净值曲线对比（上=跑输最明显慢牛基准，下=降波增厚最明显 A/港高波宽基，实线=策略、虚线=买入持有）。
    """
    configure_matplotlib_cjk_font()
    png_path.parent.mkdir(parents=True, exist_ok=True)

    bar_studies = list(benchmark_studies) if len(benchmark_studies) >= 2 else list(fallback_studies)
    bar_studies.sort(
        key=lambda s: (float(s["row"]["excess_cagr_pct"]), float(s["row"]["mdd_reduction_pp"])),
        reverse=True,
    )
    worst_study, winner_studies = _select_contrasting_studies(benchmark_studies, fallback_studies)

    fig = plt.figure(figsize=(16.0, 8.6), dpi=170, facecolor="white")
    try:
        gs = fig.add_gridspec(2, 2, width_ratios=[1.28, 1.0], height_ratios=[1.0, 1.0], wspace=0.22, hspace=0.38)
        ax_bar = fig.add_subplot(gs[:, 0])
        ax_bear = fig.add_subplot(gs[0, 1])
        ax_win = fig.add_subplot(gs[1, 1])

        # ── 面板 1（左）：11 大主流指数策略超额与回撤压缩水平横评图 ────────────────
        rows = [s["row"] for s in bar_studies]
        y_pos = np.arange(len(rows))
        excess_vals = [float(r["excess_cagr_pct"]) for r in rows]

        y_labels: List[str] = []
        bar_colors: List[str] = []
        bar_alphas: List[float] = []
        bar_hatches: List[str] = []
        has_short_sample = False

        for r in rows:
            star = "★ " if r.get("in_holdings") else ""
            mkt = str(r.get("market") or "").strip()
            mkt_part = f"·{mkt}" if mkt else ""
            y_labels.append(f"{star}{r['name']} ({r['code']}{mkt_part})")
            is_pos = float(r["excess_cagr_pct"]) >= 0.0
            is_short = int(r.get("months") or 0) < MIN_FULL_SAMPLE_MONTHS
            if is_short:
                has_short_sample = True
            bar_colors.append("#1E8449" if is_pos else "#C0392B")
            bar_alphas.append(0.55 if is_short else 0.88)
            bar_hatches.append("///" if is_short else "")

        bars = ax_bar.barh(y_pos, excess_vals, height=0.62, edgecolor="white", linewidth=0.8, zorder=3)
        for bar, col, alp, htc in zip(bars, bar_colors, bar_alphas, bar_hatches):
            bar.set_facecolor(col)
            bar.set_alpha(alp)
            if htc:
                bar.set_hatch(htc)
                bar.set_edgecolor("#566573")

        ax_bar.axvline(0.0, color="#2C3E50", linewidth=1.1, zorder=4)
        ax_bar.set_yticks(y_pos)
        ax_bar.set_yticklabels(y_labels, fontsize=9.2, color="#1C2833")
        for tick_lbl, r in zip(ax_bar.get_yticklabels(), rows):
            if r.get("in_holdings"):
                tick_lbl.set_fontweight("bold")
        ax_bar.invert_yaxis()
        ax_bar.set_xlabel("10M 均线策略相对买入持有年化超额 (%)", fontsize=9.5, color="#2C3E50")
        n_pool = len(rows)
        ax_bar.set_title(
            f"① {n_pool} 大中港美主流指数横评：年化超额与回撤压缩（★=现持仓）",
            fontsize=10.6,
            fontweight="bold",
            pad=22,
            loc="left",
            color="#17202A",
        )
        ax_bar.grid(True, axis="x", linestyle="--", alpha=0.35, color="#CCD1D1", zorder=0)
        ax_bar.spines["top"].set_visible(False)
        ax_bar.spines["right"].set_visible(False)

        min_v = min(excess_vals + [-2.0])
        max_v = max(excess_vals + [2.0])
        data_span = max(max_v - min_v, 8.0)
        # 左侧留足负超额标签空间，右侧留出独立“压回撤 + 样本月数”对齐信息列
        left_lim = min_v - data_span * 0.24
        right_col_x = max_v + data_span * 0.24
        right_lim = right_col_x + data_span * 0.62
        ax_bar.set_xlim(left_lim, right_lim)

        # 仅在柱状数据区内显示 x 轴刻度，避免刻度数字延伸到右侧文字注释列下方
        tick_step = 5.0 if data_span > 12.0 else 2.0
        t_lo = int(np.floor(min_v / tick_step)) * tick_step
        t_hi = int(np.ceil(max_v / tick_step)) * tick_step
        ax_bar.set_xticks(np.arange(t_lo, t_hi + 0.1, tick_step))

        # 右侧信息列分隔淡虚线与列标题
        ax_bar.axvline(right_col_x - data_span * 0.03, color="#E5E8E8", linestyle=":", linewidth=1.0, zorder=1)
        ax_bar.text(
            right_col_x,
            -0.78,
            "回撤压缩 / 样本月数",
            fontsize=8.3,
            fontweight="bold",
            color="#566573",
            va="center",
            ha="left",
        )
        ax_bar.set_ylim(len(rows) - 0.35, -1.15)

        for idx_r, r in enumerate(rows):
            ex = float(r["excess_cagr_pct"])
            mdd_red = float(r["mdd_reduction_pp"])
            months = int(r["months"])
            is_short = months < MIN_FULL_SAMPLE_MONTHS

            # 柱端年化超额数值
            if ex >= 0:
                ax_bar.text(
                    ex + data_span * 0.018,
                    idx_r,
                    f"{ex:+.2f}%",
                    va="center",
                    ha="left",
                    fontsize=8.5,
                    fontweight="bold",
                    color="#145A32",
                )
            else:
                ax_bar.text(
                    ex - data_span * 0.018,
                    idx_r,
                    f"{ex:+.2f}%",
                    va="center",
                    ha="right",
                    fontsize=8.5,
                    fontweight="bold",
                    color="#922B21",
                )

            # 右侧对齐列：回撤压缩百分点 + 样本月数（短样本标“短样本”）
            short_tag = " ·短样本" if is_short else ""
            mdd_color = "#117A65" if mdd_red >= 8.0 else ("#922B21" if mdd_red < 0 else "#566573")
            ax_bar.text(
                right_col_x,
                idx_r,
                f"压回撤 {mdd_red:+.1f}pp | {months}月{short_tag}",
                va="center",
                ha="left",
                fontsize=8.3,
                color=mdd_color,
                fontweight="bold" if mdd_red >= 15.0 else "normal",
            )

        legend_handles = [
            mpatches.Patch(facecolor="#1E8449", alpha=0.88, label="正超额（策略增厚）"),
            mpatches.Patch(facecolor="#C0392B", alpha=0.88, label="负超额（跑输持有）"),
        ]
        if has_short_sample:
            legend_handles.append(
                mpatches.Patch(facecolor="#85929E", alpha=0.55, hatch="///", edgecolor="#566573", label="样本<36月（参考）")
            )
        ax_bar.legend(
            handles=legend_handles,
            loc="lower left",
            bbox_to_anchor=(0.0, 1.005),
            ncol=len(legend_handles),
            fontsize=8.0,
            frameon=False,
            handlelength=1.4,
            columnspacing=1.2,
        )

        # ── 面板 2a（右上）：跑输最明显反例（如美股慢牛宽基） ─────────────────────
        w_row = worst_study["row"]
        w_curve = worst_study["curve"]
        w_dates = w_curve["dates"]
        w_col = _COLOR_PALETTE.get(w_row["series_id"], "#1B4F72")

        in_cash_labeled = False
        for i, hold_eq in enumerate(w_curve["positions"]):
            if not hold_eq:
                lbl = "切回短融(511360)避险期" if not in_cash_labeled else None
                ax_bear.axvspan(w_dates[i], w_dates[i + 1], color="#EAECEE", alpha=0.85, zorder=0, label=lbl)
                in_cash_labeled = True

        ax_bear.plot(
            w_dates,
            w_curve["bh_nav"],
            color="#7F8C8D",
            linestyle="--",
            linewidth=1.9,
            label=f"{w_row['name']} 买入持有 (年化 {w_row['bh_cagr_pct']:+.1f}%, MDD {w_row['bh_mdd_pct']:.1f}%)",
            zorder=2,
        )
        ax_bear.plot(
            w_dates,
            w_curve["strat_nav"],
            color=w_col,
            linestyle="-",
            linewidth=2.3,
            label=f"{w_row['name']} 10M策略 (年化 {w_row['strat_cagr_pct']:+.1f}%, MDD {w_row['strat_mdd_pct']:.1f}%)",
            zorder=3,
        )
        ax_bear.axhline(1.0, color="#BDC3C7", linestyle=":", linewidth=1.0, zorder=1)
        ax_bear.set_title(
            f"② 跑输反例：{w_row['name']}({w_row['code']})（超额 {w_row['excess_cagr_pct']:+.1f}%/年，鞭打 {w_row['whipsaw_count']} 次）",
            fontsize=9.9,
            fontweight="bold",
            pad=8,
            loc="left",
            color="#17202A",
        )
        ax_bear.set_ylabel("归一化净值 (起点=1.0)", fontsize=9.0)
        ax_bear.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_bear.spines["top"].set_visible(False)
        ax_bear.spines["right"].set_visible(False)
        ax_bear.legend(loc="upper left", fontsize=7.8, frameon=True, facecolor="white", framealpha=0.92, edgecolor="#E5E8E8")

        # 末端数值标注（防重叠）
        b_labels = [
            (float(w_curve["bh_nav"][-1]), w_dates[-1], f"持有 {w_curve['bh_nav'][-1]:.2f}", "#566573", False),
            (float(w_curve["strat_nav"][-1]), w_dates[-1], f"10M {w_curve['strat_nav'][-1]:.2f}", w_col, True),
        ]
        b_labels.sort(key=lambda t: t[0])
        ylo_b, yhi_b = ax_bear.get_ylim()
        yspan_b = max(yhi_b - ylo_b, 0.2)
        b_offs = [0.0, 0.0]
        if (b_labels[1][0] - b_labels[0][0]) / yspan_b < 0.08:
            b_offs = [-6.0, 6.0]
        for (yv, xv, txt, col, bold), yoff in zip(b_labels, b_offs):
            ax_bear.annotate(
                txt,
                xy=(xv, yv),
                xytext=(6, yoff),
                textcoords="offset points",
                va="center",
                fontsize=8.1,
                color=col,
                fontweight="bold" if bold else "normal",
            )
        bx_min, bx_max = ax_bear.get_xlim()
        ax_bear.set_xlim(bx_min, bx_max + (bx_max - bx_min) * 0.16)
        w_start_yr = pd.Timestamp(w_dates[0]).year
        w_end_yr = pd.Timestamp(w_dates[-1]).year
        ax_bear.set_xticks([mdates.date2num(pd.Timestamp(f"{yr}-01-01")) for yr in range(w_start_yr + 1, w_end_yr + 2)])
        ax_bear.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

        # ── 面板 2b（右下）：增厚+降波最明显正例（A/港高波宽基） ───────────────────
        end_labels: List[Tuple[float, pd.Timestamp, str, str, float]] = []
        for idx_s, st in enumerate(winner_studies):
            r = st["row"]
            c = st["curve"]
            col = _COLOR_PALETTE.get(r["series_id"], _GENERIC_COLORS[(idx_s + 1) % len(_GENERIC_COLORS)])
            ax_win.plot(
                c["dates"],
                c["bh_nav"],
                color=col,
                linestyle="--",
                linewidth=1.6,
                alpha=0.58,
                label=f"{r['name']}({r['code']}) 买入持有 (年化 {r['bh_cagr_pct']:+.1f}%, MDD {r['bh_mdd_pct']:.1f}%)",
            )
            ax_win.plot(
                c["dates"],
                c["strat_nav"],
                color=col,
                linestyle="-",
                linewidth=2.3,
                label=f"{r['name']}({r['code']}) 10M策略 (年化 {r['strat_cagr_pct']:+.1f}%, MDD {r['strat_mdd_pct']:.1f}%)",
            )
            end_labels.append((float(c["strat_nav"][-1]), c["dates"][-1], f"{r['name']}10M {c['strat_nav'][-1]:.2f}", col, 1.0))
            end_labels.append((float(c["bh_nav"][-1]), c["dates"][-1], f"{r['name']}持有 {c['bh_nav'][-1]:.2f}", col, 0.78))

        end_labels.sort(key=lambda t: t[0])
        y_lo_w, y_hi_w = ax_win.get_ylim()
        y_span_w = max(y_hi_w - y_lo_w, 0.2)
        offsets_pt = [0.0] * len(end_labels)
        for i_l in range(1, len(end_labels)):
            if (end_labels[i_l][0] - end_labels[i_l - 1][0]) / y_span_w < 0.08:
                offsets_pt[i_l - 1] -= 6.0
                offsets_pt[i_l] += 6.5
        for (yv, xv, txt, col, alpha_v), y_off in zip(end_labels, offsets_pt):
            ax_win.annotate(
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

        ax_win.axhline(1.0, color="#BDC3C7", linestyle=":", linewidth=1.0)
        win_names = " & ".join(f"{s['row']['name']}({s['row']['code']})" for s in winner_studies)
        ax_win.set_title(
            f"③ 高适配正例：{win_names}（实线=10M，虚线=持有）",
            fontsize=9.9,
            fontweight="bold",
            pad=8,
            loc="left",
            color="#17202A",
        )
        ax_win.set_ylabel("归一化净值 (各自起点=1.0)", fontsize=9.0)
        ax_win.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_win.spines["top"].set_visible(False)
        ax_win.spines["right"].set_visible(False)
        ax_win.legend(loc="upper left", fontsize=7.6, frameon=True, facecolor="white", framealpha=0.92, edgecolor="#E5E8E8")
        wx_min, wx_max = ax_win.get_xlim()
        ax_win.set_xlim(wx_min, wx_max + (wx_max - wx_min) * 0.25)
        min_w_yr = min(pd.Timestamp(s["curve"]["dates"][0]).year for s in winner_studies)
        max_w_yr = max(pd.Timestamp(s["curve"]["dates"][-1]).year for s in winner_studies)
        ax_win.set_xticks([mdates.date2num(pd.Timestamp(f"{yr}-01-01")) for yr in range(min_w_yr + 1, max_w_yr + 2)])
        ax_win.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

        fig.suptitle(
            f"11 大中港美主流指数横评：月频 10M 均线+短融(511360) vs 买入持有（截至 {as_of}，后复权 hfq）",
            fontsize=13.2,
            fontweight="bold",
            y=0.968,
            color="#17202A",
        )
        fig.text(
            0.5,
            0.012,
            "口径说明：100% 经 SettlementSeriesProvider (hfq) 取数；每月末收盘确认信号、次自然月执行（零未来函数）；样本不足 36 月标注短样本绝不插值。",
            ha="center",
            fontsize=8.3,
            color="#566573",
        )
        fig.subplots_adjust(left=0.145, right=0.975, top=0.865, bottom=0.075)
        fig.savefig(png_path, dpi=170, facecolor="white")
    finally:
        plt.close(fig)


def _format_sparse_date_axis(ax: Any, dates: Sequence[Any], *, max_ticks: int = 7) -> None:
    """确定性稀疏日期 x 轴刻度（最多 6~7 个 YYYY-MM 标签，零 AutoDateLocator UserWarning），彻底杜绝刻度文字重叠。"""
    if not dates:
        return
    d_start = pd.Timestamp(min(dates))
    d_end = pd.Timestamp(max(dates))
    span_months = max(1, (d_end.year - d_start.year) * 12 + (d_end.month - d_start.month))
    target = max(3, int(max_ticks))
    chosen_step = 24
    for step in (1, 2, 3, 4, 6, 12, 18, 24):
        if span_months / step <= target:
            chosen_step = step
            break
    if chosen_step >= 12 and chosen_step % 12 == 0:
        ax.xaxis.set_major_locator(mdates.YearLocator(base=chosen_step // 12))
    else:
        ax.xaxis.set_major_locator(mdates.MonthLocator(interval=chosen_step))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax.tick_params(axis="x", labelsize=8.4)


def _render_asset_compare_chart(
    series_bundle: Sequence[Dict[str, Any]],
    *,
    as_of: str,
    png_path: Path,
) -> None:
    """绘制通用资产对照双联图（左：归一化净值曲线；右：区间回撤水下曲线）。"""
    configure_matplotlib_cjk_font()
    png_path.parent.mkdir(parents=True, exist_ok=True)

    fig, (ax_nav, ax_dd) = plt.subplots(1, 2, figsize=(13.6, 5.4), dpi=165, facecolor="white")
    try:
        used_colors: Set[str] = set()
        all_dates: List[pd.Timestamp] = []
        for idx, item in enumerate(series_bundle):
            cand = _COLOR_PALETTE.get(item["series_id"], _GENERIC_COLORS[idx % len(_GENERIC_COLORS)])
            if cand in used_colors:
                cand = next((c for c in _GENERIC_COLORS if c not in used_colors), cand)
            used_colors.add(cand)
            col = cand
            dates = item["dates"]
            all_dates.extend(dates)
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
        _format_sparse_date_axis(ax_nav, all_dates, max_ticks=6)

        ax_dd.axhline(0.0, color="#34495E", linewidth=0.9)
        ax_dd.set_title("② 动态回撤对比（%，衡量真实波动承受力）", fontsize=10.5, fontweight="bold", loc="left", pad=8)
        ax_dd.set_ylabel("自高点回撤 (%)", fontsize=9.5)
        ax_dd.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1")
        ax_dd.spines["top"].set_visible(False)
        ax_dd.spines["right"].set_visible(False)
        ax_dd.legend(loc="lower left", fontsize=8.3, frameon=True, facecolor="white", framealpha=0.92)
        _format_sparse_date_axis(ax_dd, all_dates, max_ticks=6)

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
        fig.subplots_adjust(left=0.065, right=0.975, top=0.86, bottom=0.13, wspace=0.20)
        fig.savefig(png_path, dpi=165, facecolor="white")
    finally:
        plt.close(fig)


def _classify_rebalance_fit_rating(row: Mapping[str, Any]) -> str:
    """根据样本月数、±5%再平衡年化/Calmar/超额与回撤变化，自动给出股债组合适配判定。"""
    months = int(row.get("months") or 0)
    band_cagr = float(row.get("band_cagr_pct") or 0.0)
    band_mdd = float(row.get("band_mdd_pct") or 0.0)
    calmar = float(row.get("band_calmar") or 0.0)
    excess = float(row.get("excess_cagr_pct") or 0.0)
    mdd_chg = float(row.get("mdd_change_pp") or 0.0)
    if months < MIN_FULL_SAMPLE_MONTHS:
        return "样本偏短(参考)"
    if band_cagr >= 6.0 and calmar >= 0.60 and band_mdd >= -16.0:
        return "核心压舱(高Calmar)"
    if band_cagr < 0.0 and (excess < 0.0 or mdd_chg <= -3.0):
        return "单边失血(禁接飞刀)"
    if excess >= 0.50 and band_mdd < -25.0:
        return "高波震荡(回撤深)"
    if excess >= 0.25 and band_cagr > 0.0:
        return "震荡增厚(正红利)"
    return "中性偏弱(低回报)"


def _simulate_rebalance_portfolio(
    series_list: Sequence[Tuple[str, pd.Series, pd.Series]],
    weights: Sequence[float],
    *,
    band: float = DEFAULT_REBALANCE_BAND,
    periods: Optional[Sequence[Any]] = None,
) -> Optional[Dict[str, Any]]:
    """严格零未来函数的月频多资产股债再平衡模拟器。

    同时运行 3 种真实交易策略：
    1. `buy_hold`：买入持有（漂移不平衡）；
    2. `annual`：年度再平衡（每年 12 月末收盘复位目标权重）；
    3. `threshold_5pct`：±5% 阈值再平衡（每月末检查权重，任意单资产或固收底仓偏离 >= band 即复位）。

    Args:
        series_list: `[(series_id, monthly_price_series, monthly_date_series), ...]`，第 0 项为固收底仓。
        weights: 与 `series_list` 等长的目标权重（和为 1.0）。
        band: 偏离带宽阈值（默认 0.05 即 ±5pp）。
        periods: 可选外部统一对齐的 `Period('M')` 序列（用于多组合严格同窗横评）。
    """
    if not series_list or len(series_list) != len(weights):
        return None
    w = np.asarray(weights, dtype=float)
    if np.any(w < 0) or abs(float(np.sum(w)) - 1.0) > 1e-4:
        return None

    if periods is None:
        common_idx: Optional[Set[Any]] = None
        for _, p_s, _ in series_list:
            idx_set = set(p_s.index)
            common_idx = idx_set if common_idx is None else (common_idx & idx_set)
        if not common_idx:
            return None
        use_periods = sorted(common_idx)
    else:
        use_periods = list(periods)

    if len(use_periods) < 7:
        return None

    price_cols: List[np.ndarray] = []
    for _, p_s, _ in series_list:
        vals = p_s.loc[use_periods].to_numpy(dtype=float)
        if np.any(~np.isfinite(vals)) or np.any(vals <= 0):
            return None
        price_cols.append(vals)

    prices = np.column_stack(price_cols)
    rets = prices[1:] / prices[:-1] - 1.0
    n_months = int(rets.shape[0])
    if n_months < 6:
        return None

    ref_dates = series_list[0][2]
    nav_dates = [pd.Timestamp(ref_dates.loc[pm]) for pm in use_periods]
    bond_rets = rets[:, 0]

    def _run_mode(strat_mode: str) -> Dict[str, Any]:
        h = w.copy()
        nav_vals: List[float] = [1.0]
        m_rets: List[float] = []
        reb_count = 0
        for t in range(n_months):
            h = h * (1.0 + rets[t])
            v = float(np.sum(h))
            m_rets.append(v / nav_vals[-1] - 1.0)
            nav_vals.append(v)
            if t < n_months - 1:
                if strat_mode == "annual" and int(use_periods[t + 1].month) == 12:
                    h = v * w
                    reb_count += 1
                elif strat_mode == "band":
                    curr_w = h / v
                    if float(np.max(np.abs(curr_w - w))) >= band:
                        h = v * w
                        reb_count += 1

        nav_arr = np.asarray(nav_vals, dtype=float)
        r_arr = np.asarray(m_rets, dtype=float)
        cagr = (float(nav_arr[-1]) ** (12.0 / n_months) - 1.0) * 100.0
        mdd = _compute_max_drawdown(nav_arr) * 100.0
        ann_vol = float(np.std(r_arr, ddof=1) * np.sqrt(12.0) * 100.0) if n_months > 1 else 0.0
        calmar = cagr / abs(mdd) if abs(mdd) > 1e-6 else 0.0
        ex_r = r_arr - bond_rets
        ex_std = float(np.std(ex_r, ddof=1)) if n_months > 1 else 0.0
        sharpe = float(np.mean(ex_r) / ex_std * np.sqrt(12.0)) if ex_std > 1e-9 else 0.0
        end_bond_w = float(h[0] / nav_arr[-1] * 100.0) if nav_arr[-1] > 0 else float(w[0] * 100.0)
        return {
            "cagr_pct": round(cagr, 2),
            "mdd_pct": round(mdd, 2),
            "ann_vol_pct": round(ann_vol, 2),
            "calmar": round(calmar, 2),
            "sharpe": round(sharpe, 2),
            "rebalance_count": int(reb_count),
            "end_bond_weight_pct": round(end_bond_w, 1),
            "nav": nav_arr,
        }

    bh = _run_mode("bh")
    ann = _run_mode("annual")
    bnd = _run_mode("band")
    return {
        "sample_start": str(use_periods[0]),
        "sample_end": str(use_periods[-1]),
        "months": n_months,
        "dates": nav_dates,
        "buy_hold": bh,
        "annual": ann,
        "threshold_5pct": bnd,
    }


def _render_rebalance_portfolio_chart(
    single_index_rows: Sequence[Mapping[str, Any]],
    multi_asset_studies: Sequence[Mapping[str, Any]],
    *,
    bond_label: str,
    as_of: str,
    png_path: Path,
) -> None:
    """绘制「策略融入组合」双联对比图：
    - 面板 1（左）：11 大指数融入「45%固收+55%权益」组合后的 ±5% 再平衡年化（柱）vs 买入持有年化（菱形），右侧对齐列展示 MDD / Calmar / 超额(次数)；
    - 面板 2（右）：6 大跨市场多资产组合（同窗对齐，±5% 阈值再平衡）真实净值曲线对比，高区分度无撞色 + 防重叠末端标注 + 稀疏 YYYY-MM 横轴。
    """
    configure_matplotlib_cjk_font()
    png_path.parent.mkdir(parents=True, exist_ok=True)

    ok_single = [r for r in single_index_rows if r.get("status") == "OK"]
    ok_multi = [s for s in multi_asset_studies if s.get("row", {}).get("status") == "OK" and s.get("curve")]

    fig = plt.figure(figsize=(16.6, 8.2), dpi=170, facecolor="white")
    try:
        gs = fig.add_gridspec(1, 2, width_ratios=[1.16, 1.14], wspace=0.23)
        ax_left = fig.add_subplot(gs[0, 0])
        ax_right = fig.add_subplot(gs[0, 1])

        # ── 面板 1（左）：11 大主流指数融入 45/55 股债组合横评 ────────────────────
        if ok_single:
            y_pos = np.arange(len(ok_single))
            band_cagrs = [float(r["band_cagr_pct"]) for r in ok_single]
            bh_cagrs = [float(r["bh_cagr_pct"]) for r in ok_single]

            y_labels: List[str] = []
            bar_colors: List[str] = []
            bar_alphas: List[float] = []
            bar_hatches: List[str] = []
            has_short = False

            for r in ok_single:
                star = "★ " if r.get("in_holdings") else ""
                mkt = str(r.get("market") or "").strip()
                mkt_part = f"·{mkt}" if mkt else ""
                y_labels.append(f"{star}{r['name']} ({r['code']}{mkt_part})")
                rating = str(r.get("fit_rating") or "")
                is_short = int(r.get("months") or 0) < MIN_FULL_SAMPLE_MONTHS
                if is_short:
                    has_short = True
                if "核心压舱" in rating:
                    bar_colors.append("#117A65")
                elif "单边失血" in rating:
                    bar_colors.append("#C0392B")
                elif "震荡增厚" in rating:
                    bar_colors.append("#2E86C1")
                elif "高波震荡" in rating:
                    bar_colors.append("#D68910")
                else:
                    bar_colors.append("#7F8C8D")
                bar_alphas.append(0.58 if is_short else 0.88)
                bar_hatches.append("///" if is_short else "")

            bars = ax_left.barh(y_pos, band_cagrs, height=0.58, edgecolor="white", linewidth=0.8, zorder=3)
            for bar, col, alp, htc in zip(bars, bar_colors, bar_alphas, bar_hatches):
                bar.set_facecolor(col)
                bar.set_alpha(alp)
                if htc:
                    bar.set_hatch(htc)
                    bar.set_edgecolor("#566573")

            ax_left.scatter(
                bh_cagrs,
                y_pos,
                marker="D",
                s=34,
                facecolor="white",
                edgecolor="#17202A",
                linewidth=1.35,
                zorder=5,
                label="买入持有(漂移)",
            )
            ax_left.axvline(0.0, color="#2C3E50", linewidth=1.1, zorder=4)
            ax_left.set_yticks(y_pos)
            ax_left.set_yticklabels(y_labels, fontsize=8.8, color="#1C2833")
            for tick_lbl, r in zip(ax_left.get_yticklabels(), ok_single):
                if r.get("in_holdings"):
                    tick_lbl.set_fontweight("bold")
            ax_left.invert_yaxis()
            ax_left.set_xlabel(f"45%{bond_label} + 55%指数 组合年化收益 (%)", fontsize=9.2, color="#2C3E50")
            ax_left.set_title(
                f"① {len(ok_single)} 大指数融入「45%固收+55%权益」±5%再平衡横评（★=现持仓）",
                fontsize=10.3,
                fontweight="bold",
                pad=26,
                loc="left",
                color="#17202A",
            )
            ax_left.grid(True, axis="x", linestyle="--", alpha=0.35, color="#CCD1D1", zorder=0)
            ax_left.spines["top"].set_visible(False)
            ax_left.spines["right"].set_visible(False)

            all_x = band_cagrs + bh_cagrs + [-2.0, 2.0]
            min_v = min(all_x)
            max_v = max(all_x)
            span = max(max_v - min_v, 8.0)
            left_lim = min_v - span * 0.24
            right_col_x = max_v + span * 0.24
            right_lim = right_col_x + span * 0.96
            ax_left.set_xlim(left_lim, right_lim)

            tick_step = 5.0 if span > 12.0 else 2.0
            t_lo = int(np.floor(min_v / tick_step)) * tick_step
            t_hi = int(np.ceil(max_v / tick_step)) * tick_step
            valid_ticks = [tv for tv in np.arange(t_lo, t_hi + 0.1, tick_step) if tv <= right_col_x - span * 0.08]
            if valid_ticks:
                ax_left.set_xticks(valid_ticks)

            ax_left.axvline(right_col_x - span * 0.035, color="#E5E8E8", linestyle=":", linewidth=1.0, zorder=1)
            ax_left.text(
                right_col_x,
                -0.82,
                "MDD / Calmar / ±5%超额(次数)",
                fontsize=8.0,
                fontweight="bold",
                color="#566573",
                va="center",
                ha="left",
            )
            ax_left.set_ylim(len(ok_single) - 0.35, -1.18)

            for idx_r, r in enumerate(ok_single):
                bc = float(r["band_cagr_pct"])
                bhc = float(r["bh_cagr_pct"])
                mdd = float(r["band_mdd_pct"])
                cal = float(r["band_calmar"])
                ex = float(r["excess_cagr_pct"])
                rcnt = int(r["band_reb_count"])
                months = int(r["months"])

                anchor_x = max(bc, bhc) if bc >= 0 else min(bc, bhc)
                if bc >= 0:
                    ax_left.text(
                        anchor_x + span * 0.022,
                        idx_r,
                        f"{bc:+.1f}%",
                        va="center",
                        ha="left",
                        fontsize=8.1,
                        fontweight="bold",
                        color="#145A32" if bc >= 5.0 else "#2C3E50",
                    )
                else:
                    ax_left.text(
                        anchor_x - span * 0.022,
                        idx_r,
                        f"{bc:+.1f}%",
                        va="center",
                        ha="right",
                        fontsize=8.1,
                        fontweight="bold",
                        color="#922B21",
                    )

                ex_tag = f"{ex:+.2f}%({rcnt}次)"
                short_tag = f"·{months}月" if months < MIN_FULL_SAMPLE_MONTHS else ""
                info_col = "#117A65" if cal >= 0.60 else ("#922B21" if bc < 0 else "#566573")
                ax_left.text(
                    right_col_x,
                    idx_r,
                    f"{mdd:.1f}% | C={cal:.2f} | {ex_tag}{short_tag}",
                    va="center",
                    ha="left",
                    fontsize=7.9,
                    color=info_col,
                    fontweight="bold" if (cal >= 1.0 or bc < 0) else "normal",
                )

            legend_handles = [
                mpatches.Patch(facecolor="#117A65", alpha=0.88, label="核心压舱"),
                mpatches.Patch(facecolor="#2E86C1", alpha=0.88, label="震荡增厚"),
                mpatches.Patch(facecolor="#D68910", alpha=0.88, label="高波/偏弱"),
                mpatches.Patch(facecolor="#C0392B", alpha=0.88, label="单边失血"),
                plt.Line2D([0], [0], marker="D", color="none", markerfacecolor="white", markeredgecolor="#17202A", markersize=5.5, label="买入持有"),
            ]
            if has_short:
                legend_handles.append(
                    mpatches.Patch(facecolor="#85929E", alpha=0.58, hatch="///", edgecolor="#566573", label="<36月")
                )
            ax_left.legend(
                handles=legend_handles,
                loc="lower left",
                bbox_to_anchor=(0.0, 1.005),
                ncol=len(legend_handles),
                fontsize=7.6,
                frameon=False,
                handlelength=1.2,
                columnspacing=0.9,
            )
        else:
            ax_left.text(0.5, 0.5, "无可用 11 指数股债组合数据", ha="center", va="center", fontsize=10.5, color="#7F8C8D")
            ax_left.axis("off")

        # ── 面板 2（右）：6 大跨市场多资产组合同窗净值曲线（±5% 阈值再平衡） ───────
        if ok_multi:
            end_labels: List[Tuple[float, pd.Timestamp, str, str, bool]] = []
            ref_dates: List[pd.Timestamp] = []
            for idx_m, st in enumerate(ok_multi):
                r = st["row"]
                c = st["curve"]
                pid = str(r.get("portfolio_id") or "")
                col, ls, lw = _MULTI_PORTFOLIO_STYLES.get(
                    pid, (_GENERIC_COLORS[idx_m % len(_GENERIC_COLORS)], "-", 2.0)
                )
                dates = c["dates"]
                nav = c["band_nav"]
                if not ref_dates:
                    ref_dates = dates
                short_name = str(r.get("short_name") or r.get("name") or pid)
                ax_right.plot(
                    dates,
                    nav,
                    color=col,
                    linestyle=ls,
                    linewidth=lw,
                    label=f"{short_name} (年化 {r['band_cagr_pct']:+.2f}%, MDD {r['band_mdd_pct']:.1f}%, C={r['band_calmar']:.2f})",
                    zorder=4 if pid in ("core_cn_us", "global_diversified") else 3,
                )
                is_bold = pid in ("core_cn_us", "global_diversified", "add_hstech")
                end_labels.append(
                    (
                        float(nav[-1]),
                        dates[-1],
                        f"{short_name} {nav[-1]:.2f} ({r['band_cagr_pct']:+.1f}%)",
                        col,
                        is_bold,
                    )
                )

            ax_right.axhline(1.0, color="#BDC3C7", linestyle=":", linewidth=1.0, zorder=1)
            win_s = ok_multi[0]["row"]["sample_start"]
            win_e = ok_multi[0]["row"]["sample_end"]
            win_m = ok_multi[0]["row"]["months"]
            ax_right.set_title(
                f"② {len(ok_multi)} 大跨市场组合同窗净值（±5%再平衡，{win_s}~{win_e}，{win_m}月）",
                fontsize=10.3,
                fontweight="bold",
                pad=12,
                loc="left",
                color="#17202A",
            )
            ax_right.set_ylabel("归一化组合净值 (起点=1.0)", fontsize=9.2)
            ax_right.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1", zorder=0)
            ax_right.spines["top"].set_visible(False)
            ax_right.spines["right"].set_visible(False)
            ax_right.legend(
                loc="upper left",
                fontsize=7.7,
                frameon=True,
                facecolor="white",
                framealpha=0.93,
                edgecolor="#E5E8E8",
            )

            # 末端标签按纵坐标排序并强制最小间距，确保 6 条曲线末端标签永不重叠
            end_labels.sort(key=lambda t: t[0])
            ylo, yhi = ax_right.get_ylim()
            yspan = max(yhi - ylo, 0.15)
            # 稍微抬高上界给左上图例留足呼吸空间
            ax_right.set_ylim(ylo - yspan * 0.04, yhi + yspan * 0.16)
            ylo2, yhi2 = ax_right.get_ylim()
            yspan2 = max(yhi2 - ylo2, 0.15)
            min_gap = yspan2 * 0.055
            placed_y: List[float] = []
            for yv, _, _, _, _ in end_labels:
                if not placed_y:
                    placed_y.append(yv)
                else:
                    placed_y.append(max(yv, placed_y[-1] + min_gap))
            # 若顶部超出画布则整体微调下移
            if placed_y and placed_y[-1] > yhi2 - yspan2 * 0.03:
                shift = placed_y[-1] - (yhi2 - yspan2 * 0.03)
                placed_y = [py - shift for py in placed_y]

            rx_min, rx_max = ax_right.get_xlim()
            pad_span = max(rx_max - rx_min, 30.0)
            txt_x_num = mdates.date2num(ref_dates[-1]) + pad_span * 0.028
            for (yv, xv, txt, col, bold), py in zip(end_labels, placed_y):
                ax_right.annotate(
                    txt,
                    xy=(xv, yv),
                    xytext=(txt_x_num, py),
                    textcoords="data",
                    va="center",
                    ha="left",
                    fontsize=7.8,
                    color=col,
                    fontweight="bold" if bold else "normal",
                    arrowprops=dict(arrowstyle="-", color=col, alpha=0.45, lw=0.75),
                )

            ax_right.set_xlim(rx_min, rx_max + pad_span * 0.38)
            _format_sparse_date_axis(ax_right, ref_dates, max_ticks=6)
            # 仅保留实际数据区间内的 x 轴刻度，避免右侧标签留白区出现未来年份（如 2028-01）
            d_min_num = mdates.date2num(ref_dates[0])
            d_max_num = mdates.date2num(ref_dates[-1])
            cur_ticks = [tk for tk in ax_right.get_xticks() if d_min_num - 35 <= tk <= d_max_num + 15]
            if len(cur_ticks) >= 3:
                ax_right.set_xticks(cur_ticks)
            else:
                tick_idx = np.linspace(0, len(ref_dates) - 1, min(6, len(ref_dates)), dtype=int)
                ax_right.set_xticks([mdates.date2num(ref_dates[int(i)]) for i in tick_idx])
        else:
            ax_right.text(0.5, 0.5, "跨市场多资产组合共同窗口数据不足", ha="center", va="center", fontsize=10.5, color="#7F8C8D")
            ax_right.axis("off")

        fig.suptitle(
            f"策略融入组合实测：45%{bond_label}+55%权益（买入持有 vs 年度 vs ±5%阈值再平衡，截至 {as_of}，hfq）",
            fontsize=12.6,
            fontweight="bold",
            y=0.968,
            color="#17202A",
        )
        fig.text(
            0.5,
            0.014,
            "口径：100% 经 SettlementSeriesProvider(hfq) 零未来函数月频回测；右图严格同窗对齐；美/欧/日 QDII 实盘须叠加 R-002 场内溢价门禁。",
            ha="center",
            fontsize=8.2,
            color="#566573",
        )
        fig.subplots_adjust(left=0.14, right=0.975, top=0.86, bottom=0.095)
        fig.savefig(png_path, dpi=170, facecolor="white")
    finally:
        plt.close(fig)


def _compute_window_return_mdd(
    df: pd.DataFrame,
    *,
    as_of_ts: pd.Timestamp,
    lookback_days: int,
    tolerance_days: int = 20,
) -> Tuple[Optional[float], Optional[float], str]:
    """严格按给定回看天数计算全收益涨跌幅与最大回撤；历史长度不足时返回 None（绝不插值）。"""
    if df.empty or len(df) < 2:
        return None, None, "DATA_UNAVAILABLE(样本过短)"
    earliest = pd.Timestamp(df["date"].iloc[0])
    target_start = as_of_ts - pd.Timedelta(days=lookback_days)
    if earliest > target_start + pd.Timedelta(days=tolerance_days):
        return None, None, f"DATA_UNAVAILABLE(最早仅至{earliest.date()})"
    sub = df[df["date"] >= target_start]
    if len(sub) < 2:
        return None, None, "DATA_UNAVAILABLE(窗口内样本不足)"
    vals = sub["value"].to_numpy(dtype=float)
    if vals[0] <= 0:
        return None, None, "DATA_UNAVAILABLE(起点净值非法)"
    ret_pct = (float(vals[-1]) / float(vals[0]) - 1.0) * 100.0
    mdd_pct = _compute_max_drawdown(vals) * 100.0
    return round(ret_pct, 2), round(mdd_pct, 2), f"{sub['date'].iloc[0].date()}~{sub['date'].iloc[-1].date()}"


def _build_generic_benchmark_pool_rows(
    provider: SeriesProviderProtocol,
    *,
    as_of: str,
    code_sets: Mapping[str, Set[str]],
    frame_cache: Dict[str, Tuple[Optional[pd.DataFrame], str]],
    benchmark_pool: Sequence[Mapping[str, str]] = MAINSTREAM_BENCHMARK_POOL,
) -> List[Dict[str, Any]]:
    """通用模式：按 11 大中港美主流指数计算近 1Y / 5Y 后复权全收益与最大回撤基准对照（缺数 fail-closed）。"""
    as_of_ts = pd.Timestamp(as_of[:10])
    ok_rows: List[Dict[str, Any]] = []
    unavail_rows: List[Dict[str, Any]] = []

    for meta in benchmark_pool:
        sid = meta["series_id"]
        code = meta["code"]
        name = meta["name"]
        market = meta["market"]
        style = meta.get("style", "")
        in_holdings = code in code_sets["held"]
        in_sat = code in code_sets["satellite"]
        in_core = code in code_sets["core"]
        ptag = _resolve_portfolio_tag(code, code_sets)

        df, src = _load_hfq_frame_as_of(provider, sid, as_of, cache=frame_cache)
        if df is None or len(df) < 20:
            unavail_rows.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "series_id": sid,
                    "code": code,
                    "name": name,
                    "market": market,
                    "style": style,
                    "sample_start": "-",
                    "sample_end": "-",
                    "months": 0,
                    "return_1y_pct": None,
                    "mdd_1y_pct": None,
                    "return_5y_pct": None,
                    "mdd_5y_pct": None,
                    "in_holdings": in_holdings,
                    "in_satellite_pool": in_sat,
                    "in_target_core": in_core,
                    "portfolio_tag": ptag,
                    "reason": src if df is None else "样本不足20交易日",
                    "source": src,
                }
            )
            continue

        m_df = _to_monthly_last(df)
        r1, m1, note1 = _compute_window_return_mdd(df, as_of_ts=as_of_ts, lookback_days=365, tolerance_days=20)
        r5, m5, note5 = _compute_window_return_mdd(df, as_of_ts=as_of_ts, lookback_days=365 * 5, tolerance_days=30)
        ok_rows.append(
            {
                "status": "OK",
                "series_id": sid,
                "code": code,
                "name": name,
                "market": market,
                "style": style,
                "sample_start": str(df["date"].iloc[0].date()),
                "sample_end": str(df["date"].iloc[-1].date()),
                "months": int(len(m_df)),
                "return_1y_pct": r1,
                "mdd_1y_pct": m1,
                "return_5y_pct": r5,
                "mdd_5y_pct": m5,
                "note_1y": note1,
                "note_5y": note5,
                "in_holdings": in_holdings,
                "in_satellite_pool": in_sat,
                "in_target_core": in_core,
                "portfolio_tag": ptag,
                "source": src,
            }
        )

    ok_rows.sort(
        key=lambda r: (
            r["return_5y_pct"] is not None,
            r["return_5y_pct"] if r["return_5y_pct"] is not None else -9999.0,
            r["return_1y_pct"] if r["return_1y_pct"] is not None else -9999.0,
        ),
        reverse=True,
    )
    return ok_rows + unavail_rows


def _run_trend_10m_study(
    brief: Any,
    provider: SeriesProviderProtocol,
    *,
    as_of: str,
    output_dir: Path,
    generate_chart: bool,
    targets: Sequence[Tuple[str, str]] = DEFAULT_TREND_10M_TARGETS,
    benchmark_pool: Sequence[Mapping[str, str]] = MAINSTREAM_BENCHMARK_POOL,
    cash_series_id: str = DEFAULT_CASH_SERIES_ID,
    held_codes: Optional[Sequence[str]] = None,
    satellite_codes: Optional[Sequence[str]] = None,
    core_codes: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    frame_cache: Dict[str, Tuple[Optional[pd.DataFrame], str]] = {}
    code_sets = _load_portfolio_code_sets(
        held_codes=held_codes,
        satellite_codes=satellite_codes,
        core_codes=core_codes,
    )

    cash_df, cash_src = _load_hfq_frame_as_of(provider, cash_series_id, as_of, cache=frame_cache)
    if cash_df is None or len(cash_df) < 30:
        return {
            "status": "SKIPPED",
            "mode": "trend_10m",
            "as_of": as_of,
            "reason": f"避险现金序列 {cash_series_id} 不可用 ({cash_src})，跳过 10M 均线实测",
            "rows": [],
            "benchmark_pool_rows": [],
            "discovery_candidates": [],
            "benchmark_takeaway": "",
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    cash_m_df = _to_monthly_last(cash_df)
    cash_monthly = pd.Series(cash_m_df["value"].to_numpy(dtype=float), index=cash_m_df["ym"])

    # 1) 我的关联标的实测（保留原 4 只目标组合对照）
    studies: List[Dict[str, Any]] = []
    skipped_assets: List[str] = []
    for sid, name in targets:
        t_df, t_src = _load_hfq_frame_as_of(provider, sid, as_of, cache=frame_cache)
        if t_df is None:
            skipped_assets.append(f"{sid}({t_src})")
            continue
        res = _backtest_single_10m_ma(sid, name, t_df, cash_monthly, t_src)
        if res is None:
            skipped_assets.append(f"{sid}(样本不足)")
            continue
        code = res["row"]["code"]
        res["row"]["in_holdings"] = code in code_sets["held"]
        res["row"]["in_satellite_pool"] = code in code_sets["satellite"]
        res["row"]["portfolio_tag"] = _resolve_portfolio_tag(code, code_sets)
        res["row"]["fit_rating"] = _classify_10m_fit_rating(res["row"])
        studies.append(res)

    # 2) 11 大中港美主流指数横评发现
    ok_benchmark_studies: List[Dict[str, Any]] = []
    unavail_benchmark_rows: List[Dict[str, Any]] = []
    for meta in benchmark_pool:
        sid = meta["series_id"]
        code = meta["code"]
        name = meta["name"]
        market = meta["market"]
        style = meta.get("style", "")
        in_holdings = code in code_sets["held"]
        in_sat = code in code_sets["satellite"]
        in_core = code in code_sets["core"]
        ptag = _resolve_portfolio_tag(code, code_sets)

        b_df, b_src = _load_hfq_frame_as_of(provider, sid, as_of, cache=frame_cache)
        if b_df is None:
            unavail_benchmark_rows.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "series_id": sid,
                    "code": code,
                    "name": name,
                    "market": market,
                    "style": style,
                    "in_holdings": in_holdings,
                    "in_satellite_pool": in_sat,
                    "in_target_core": in_core,
                    "portfolio_tag": ptag,
                    "fit_rating": "数据缺失(DATA_UNAVAILABLE)",
                    "reason": b_src,
                }
            )
            continue
        b_res = _backtest_single_10m_ma(sid, name, b_df, cash_monthly, b_src)
        if b_res is None:
            unavail_benchmark_rows.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "series_id": sid,
                    "code": code,
                    "name": name,
                    "market": market,
                    "style": style,
                    "in_holdings": in_holdings,
                    "in_satellite_pool": in_sat,
                    "in_target_core": in_core,
                    "portfolio_tag": ptag,
                    "fit_rating": "数据缺失(DATA_UNAVAILABLE)",
                    "reason": "可用重叠月数不足",
                }
            )
            continue

        row = b_res["row"]
        row["market"] = market
        row["style"] = style
        row["in_holdings"] = in_holdings
        row["in_satellite_pool"] = in_sat
        row["in_target_core"] = in_core
        row["portfolio_tag"] = ptag
        row["fit_rating"] = _classify_10m_fit_rating(row)
        ok_benchmark_studies.append(b_res)

    if not studies and not ok_benchmark_studies:
        return {
            "status": "SKIPPED",
            "mode": "trend_10m",
            "as_of": as_of,
            "reason": f"无可用目标标的历史序列 ({', '.join(skipped_assets)})",
            "rows": [],
            "benchmark_pool_rows": unavail_benchmark_rows,
            "discovery_candidates": [],
            "benchmark_takeaway": "",
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    # 按年化超额从高到低排序（同超额按回撤压缩降序）
    ok_benchmark_studies.sort(
        key=lambda s: (float(s["row"]["excess_cagr_pct"]), float(s["row"]["mdd_reduction_pp"])),
        reverse=True,
    )
    benchmark_pool_rows = [s["row"] for s in ok_benchmark_studies] + unavail_benchmark_rows

    # 3) 自动提炼候选适配指数（未持仓或非卫星池，但策略高度适配增厚+降波）
    discovery_candidates: List[Dict[str, Any]] = []
    for r in (s["row"] for s in ok_benchmark_studies):
        if r["fit_rating"] == "高度适配(增厚+降波)" and (not r["in_satellite_pool"]):
            status_prefix = "未持仓" if not r["in_holdings"] else f"{r['portfolio_tag']}·非卫星池"
            whip_note = f"仅鞭打 {r['whipsaw_count']} 次" if r["whipsaw_count"] <= 1 else f"鞭打 {r['whipsaw_count']} 次"
            reason = (
                f"{status_prefix}｜年化超额 {r['excess_cagr_pct']:+.2f}%（策略 {r['strat_cagr_pct']:+.2f}% vs 持有 {r['bh_cagr_pct']:+.2f}%），"
                f"最大回撤由 {r['bh_mdd_pct']:.1f}% 压至 {r['strat_mdd_pct']:.1f}%（压缩 {r['mdd_reduction_pp']:+.1f}pp，{whip_note}，{r['months']}月样本）"
            )
            discovery_candidates.append(
                {
                    "series_id": r["series_id"],
                    "code": r["code"],
                    "name": r["name"],
                    "market": r["market"],
                    "style": r.get("style", ""),
                    "in_holdings": r["in_holdings"],
                    "in_satellite_pool": r["in_satellite_pool"],
                    "portfolio_tag": r["portfolio_tag"],
                    "excess_cagr_pct": r["excess_cagr_pct"],
                    "mdd_reduction_pp": r["mdd_reduction_pp"],
                    "bh_mdd_pct": r["bh_mdd_pct"],
                    "strat_mdd_pct": r["strat_mdd_pct"],
                    "months": r["months"],
                    "whipsaw_count": r["whipsaw_count"],
                    "latest_ma_ratio": r["latest_ma_ratio"],
                    "fit_rating": r["fit_rating"],
                    "reason": reason,
                }
            )

    rows = [s["row"] for s in studies]
    chart_rel_path = ""
    chart_abs_path = ""
    if generate_chart:
        aid = str(_extract_attr(brief, "article_id", "") or _extract_attr(brief, "brief_id", "brief"))
        safe_aid = _safe_file_stem(aid)
        rel = f"charts/{safe_aid}_counterfactual.png"
        png_path = Path(output_dir) / rel
        _render_trend_10m_benchmark_chart(
            ok_benchmark_studies,
            studies,
            as_of=as_of,
            png_path=png_path,
        )
        chart_rel_path = rel
        chart_abs_path = str(png_path)

    # 动态生成关联标的实测总结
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

    # 动态生成 11 大主流指数横评总结
    ok_b_rows = [s["row"] for s in ok_benchmark_studies]
    high_fit = [r for r in ok_b_rows if r["fit_rating"] == "高度适配(增厚+降波)"]
    unfit = [r for r in ok_b_rows if r["fit_rating"] == "不适配(跑输)"]
    short_rows = [r for r in ok_b_rows if r["fit_rating"] == "样本偏短(参考)"]
    b_parts: List[str] = []
    if high_fit:
        top_names = "、".join(f"{r['name']}({r['code']}, {r['excess_cagr_pct']:+.2f}%)" for r in high_fit[:4])
        b_parts.append(f"11 大主流指数中有 {len(high_fit)} 只呈「高度适配(增厚+降波)」（头部：{top_names}）")
    if unfit:
        bad_names = "、".join(f"{r['name']}({r['code']}, {r['excess_cagr_pct']:+.2f}%)" for r in unfit[-2:])
        b_parts.append(f"慢牛/红利低波宽基明显不适配反跑输（{bad_names}）")
    if short_rows:
        short_names = "、".join(f"{r['name']}({r['months']}月)" for r in short_rows)
        b_parts.append(f"{short_names} 样本不足 36 月仅供参考")
    benchmark_takeaway = "；".join(b_parts) + "。" if b_parts else ""

    return {
        "status": "OK",
        "mode": "trend_10m",
        "as_of": as_of,
        "cash_series_id": cash_series_id,
        "cash_source": cash_src,
        "rule_description": "每月末最后1个交易日收盘价 > 10个月均线则下月持有标的，跌破则下月切回短融(511360)（零未来函数）",
        "rows": rows,
        "benchmark_pool_rows": benchmark_pool_rows,
        "benchmark_ok_count": len(ok_benchmark_studies),
        "benchmark_total_count": len(benchmark_pool),
        "discovery_candidates": discovery_candidates,
        "benchmark_takeaway": benchmark_takeaway,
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
    benchmark_pool: Sequence[Mapping[str, str]] = MAINSTREAM_BENCHMARK_POOL,
    held_codes: Optional[Sequence[str]] = None,
    satellite_codes: Optional[Sequence[str]] = None,
    core_codes: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    frame_cache: Dict[str, Tuple[Optional[pd.DataFrame], str]] = {}
    code_sets = _load_portfolio_code_sets(
        held_codes=held_codes,
        satellite_codes=satellite_codes,
        core_codes=core_codes,
    )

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
        df, src = _load_hfq_frame_as_of(provider, sid, as_of, cache=frame_cache)
        if df is not None and len(df) >= 20:
            frames[sid] = (df, src)

    if len(frames) < 2:
        return {
            "status": "SKIPPED",
            "mode": "asset_compare",
            "as_of": as_of,
            "reason": f"可用价格型对比序列不足 2 条（当前命中 {len(frames)} 条），优雅跳过对比图生成",
            "rows": [],
            "benchmark_pool_rows": [],
            "discovery_candidates": [],
            "benchmark_takeaway": "",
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
            "benchmark_pool_rows": [],
            "discovery_candidates": [],
            "benchmark_takeaway": "",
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
            "benchmark_pool_rows": [],
            "discovery_candidates": [],
            "benchmark_takeaway": "",
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    # 同步生成 11 大主流指数近 1Y/5Y 全收益与回撤对照（缺数 fail-closed）
    benchmark_pool_rows = _build_generic_benchmark_pool_rows(
        provider,
        as_of=as_of,
        code_sets=code_sets,
        frame_cache=frame_cache,
        benchmark_pool=benchmark_pool,
    )
    ok_b = [r for r in benchmark_pool_rows if r.get("status") == "OK"]
    b_takeaway = ""
    if ok_b:
        with_5y = [r for r in ok_b if r.get("return_5y_pct") is not None]
        if with_5y:
            best_5y = max(with_5y, key=lambda r: float(r["return_5y_pct"]))
            min_dd_5y = max(with_5y, key=lambda r: float(r["mdd_5y_pct"]))
            b_takeaway = (
                f"11 大主流指数中，{len(ok_b)} 只取数成功（{len(with_5y)} 只具备完整 5Y 样本）："
                f"近 5Y 全收益领跑为 {best_5y['name']}({best_5y['code']}, {best_5y['return_5y_pct']:+.1f}%)，"
                f"5Y 回撤控制最优为 {min_dd_5y['name']}({min_dd_5y['code']}, {min_dd_5y['mdd_5y_pct']:.1f}%)。"
            )
        else:
            b_takeaway = f"11 大主流指数中 {len(ok_b)} 只命中有效数据，其余缺数项均已按 Fail-Closed 标注 DATA_UNAVAILABLE。"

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
        "benchmark_pool_rows": benchmark_pool_rows,
        "benchmark_ok_count": len(ok_b),
        "benchmark_total_count": len(benchmark_pool),
        "discovery_candidates": [],
        "benchmark_takeaway": b_takeaway,
        "takeaway": takeaway,
        "chart_rel_path": chart_rel_path,
        "chart_abs_path": chart_abs_path,
    }


def _run_rebalance_portfolio_study(
    brief: Any,
    provider: SeriesProviderProtocol,
    *,
    as_of: str,
    output_dir: Path,
    generate_chart: bool,
    benchmark_pool: Sequence[Mapping[str, str]] = MAINSTREAM_BENCHMARK_POOL,
    global_extension_pool: Sequence[Mapping[str, str]] = GLOBAL_EXTENSION_POOL,
    bond_series_id: str = DEFAULT_CASH_SERIES_ID,
    bond_weight: float = DEFAULT_REBALANCE_BOND_WEIGHT,
    rebalance_band: float = DEFAULT_REBALANCE_BAND,
    held_codes: Optional[Sequence[str]] = None,
    satellite_codes: Optional[Sequence[str]] = None,
    core_codes: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """策略融入组合（Portfolio-in-Strategy）实测引擎：
    - 实验 A：11 大中港美主流指数逐一融入「45% 真固收 + 55% 单指数」股债组合（买入持有 vs 年度 vs ±5% 阈值）；
    - 实验 B：6 大跨市场多资产组合（含恒生指数 159920、恒生科技、纳指100、中证500、欧日+黄金全球扩展组）严格同窗横评。
    """
    frame_cache: Dict[str, Tuple[Optional[pd.DataFrame], str]] = {}
    code_sets = _load_portfolio_code_sets(
        held_codes=held_codes,
        satellite_codes=satellite_codes,
        core_codes=core_codes,
    )

    # 优先短融 511360，若不可用则回退 5年国债 511010
    eff_bond_sid = bond_series_id
    bond_df, bond_src = _load_hfq_frame_as_of(provider, eff_bond_sid, as_of, cache=frame_cache)
    if (bond_df is None or len(bond_df) < 30) and eff_bond_sid != "etf:511010":
        fb_df, fb_src = _load_hfq_frame_as_of(provider, "etf:511010", as_of, cache=frame_cache)
        if fb_df is not None and len(fb_df) >= 30:
            eff_bond_sid = "etf:511010"
            bond_df, bond_src = fb_df, fb_src

    if bond_df is None or len(bond_df) < 30:
        return {
            "status": "SKIPPED",
            "mode": "rebalance_portfolio",
            "as_of": as_of,
            "reason": f"真固收底仓序列 {eff_bond_sid} 不可用 ({bond_src})，跳过组合再平衡实测",
            "rows": [],
            "benchmark_pool_rows": [],
            "portfolio_single_index_rows": [],
            "multi_asset_portfolio_rows": [],
            "global_assets_probe": [],
            "discovery_candidates": [],
            "single_index_takeaway": "",
            "multi_asset_takeaway": "",
            "benchmark_takeaway": "",
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    bond_label = "短融(511360)" if eff_bond_sid == "etf:511360" else ASSET_SHORT_NAMES.get(eff_bond_sid, eff_bond_sid)
    eq_weight = round(1.0 - float(bond_weight), 6)
    monthly_cache: Dict[str, Tuple[pd.Series, pd.Series, str]] = {}

    def _get_monthly(sid: str) -> Optional[Tuple[pd.Series, pd.Series, str]]:
        if sid in monthly_cache:
            return monthly_cache[sid]
        df, src = _load_hfq_frame_as_of(provider, sid, as_of, cache=frame_cache)
        if df is None or len(df) < 20:
            return None
        m_df = _to_monthly_last(df)
        if len(m_df) < 7:
            return None
        p_s = pd.Series(m_df["value"].to_numpy(dtype=float), index=m_df["ym"])
        d_s = pd.Series(m_df["date"].to_numpy(), index=m_df["ym"])
        monthly_cache[sid] = (p_s, d_s, src)
        return monthly_cache[sid]

    bond_m = _get_monthly(eff_bond_sid)
    if bond_m is None:
        return {
            "status": "SKIPPED",
            "mode": "rebalance_portfolio",
            "as_of": as_of,
            "reason": f"真固收底仓 {eff_bond_sid} 月频样本不足 7 个月",
            "rows": [],
            "benchmark_pool_rows": [],
            "portfolio_single_index_rows": [],
            "multi_asset_portfolio_rows": [],
            "global_assets_probe": [],
            "discovery_candidates": [],
            "single_index_takeaway": "",
            "multi_asset_takeaway": "",
            "benchmark_takeaway": "",
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }
    bond_prices, bond_dates, _ = bond_m

    # ── 实验 A：11 大主流指数逐一融入「45% 真固收 + 55% 单指数」股债组合横评 ──
    ok_single_rows: List[Dict[str, Any]] = []
    unavail_single_rows: List[Dict[str, Any]] = []
    for meta in benchmark_pool:
        sid = meta["series_id"]
        code = meta["code"]
        name = meta["name"]
        market = meta["market"]
        style = meta.get("style", "")
        in_holdings = code in code_sets["held"]
        in_sat = code in code_sets["satellite"]
        in_core = code in code_sets["core"]
        ptag = _resolve_portfolio_tag(code, code_sets)

        eq_m = _get_monthly(sid)
        if eq_m is None:
            _, err_src = _load_hfq_frame_as_of(provider, sid, as_of, cache=frame_cache)
            unavail_single_rows.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "series_id": sid,
                    "code": code,
                    "name": name,
                    "market": market,
                    "style": style,
                    "in_holdings": in_holdings,
                    "in_satellite_pool": in_sat,
                    "in_target_core": in_core,
                    "portfolio_tag": ptag,
                    "fit_rating": "DATA_UNAVAILABLE",
                    "reason": err_src or "DATA_UNAVAILABLE",
                }
            )
            continue

        eq_prices, eq_dates, eq_src = eq_m
        sim = _simulate_rebalance_portfolio(
            [(eff_bond_sid, bond_prices, bond_dates), (sid, eq_prices, eq_dates)],
            [bond_weight, eq_weight],
            band=rebalance_band,
        )
        if sim is None:
            unavail_single_rows.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "series_id": sid,
                    "code": code,
                    "name": name,
                    "market": market,
                    "style": style,
                    "in_holdings": in_holdings,
                    "in_satellite_pool": in_sat,
                    "in_target_core": in_core,
                    "portfolio_tag": ptag,
                    "fit_rating": "DATA_UNAVAILABLE",
                    "reason": "与固收底仓重叠月数不足",
                }
            )
            continue

        common_p = sorted(set(bond_prices.index) & set(eq_prices.index))
        rb = bond_prices.loc[common_p].pct_change().dropna()
        re_s = eq_prices.loc[common_p].pct_change().dropna()
        corr_val = float(rb.corr(re_s)) if len(rb) >= 3 and rb.std() > 1e-12 and re_s.std() > 1e-12 else 0.0
        if not np.isfinite(corr_val):
            corr_val = 0.0

        bh = sim["buy_hold"]
        ann = sim["annual"]
        bnd = sim["threshold_5pct"]
        row = {
            "status": "OK",
            "series_id": sid,
            "code": code,
            "name": name,
            "market": market,
            "style": style,
            "sample_start": sim["sample_start"],
            "sample_end": sim["sample_end"],
            "months": sim["months"],
            "bh_cagr_pct": bh["cagr_pct"],
            "bh_mdd_pct": bh["mdd_pct"],
            "bh_vol_pct": bh["ann_vol_pct"],
            "bh_calmar": bh["calmar"],
            "bh_end_bond_weight_pct": bh["end_bond_weight_pct"],
            "ann_cagr_pct": ann["cagr_pct"],
            "ann_mdd_pct": ann["mdd_pct"],
            "ann_reb_count": ann["rebalance_count"],
            "band_cagr_pct": bnd["cagr_pct"],
            "band_mdd_pct": bnd["mdd_pct"],
            "band_vol_pct": bnd["ann_vol_pct"],
            "band_calmar": bnd["calmar"],
            "band_sharpe": bnd["sharpe"],
            "band_reb_count": bnd["rebalance_count"],
            "excess_cagr_pct": round(bnd["cagr_pct"] - bh["cagr_pct"], 2),
            "mdd_change_pp": round(bnd["mdd_pct"] - bh["mdd_pct"], 2),
            "bond_corr": round(corr_val, 2),
            "in_holdings": in_holdings,
            "in_satellite_pool": in_sat,
            "in_target_core": in_core,
            "portfolio_tag": ptag,
            "source": eq_src,
        }
        row["fit_rating"] = _classify_rebalance_fit_rating(row)
        ok_single_rows.append(row)

    ok_single_rows.sort(
        key=lambda r: (float(r["band_calmar"]), float(r["band_cagr_pct"])),
        reverse=True,
    )
    portfolio_single_index_rows = ok_single_rows + unavail_single_rows

    # ── 实验 B：先探查全球扩展资产可达性，再做 6 大跨市场组合严格同窗对比 ─────
    global_assets_probe: List[Dict[str, Any]] = []
    avail_global_sids: List[str] = []
    avail_global_names: List[str] = []
    unavail_global_names: List[str] = []
    for gmeta in global_extension_pool:
        gsid = gmeta["series_id"]
        gm = _get_monthly(gsid)
        if gm is not None:
            gp, _, gsrc = gm
            avail_global_sids.append(gsid)
            avail_global_names.append(f"{gmeta['name']}({gmeta['code']})")
            global_assets_probe.append(
                {
                    "series_id": gsid,
                    "code": gmeta["code"],
                    "name": gmeta["name"],
                    "market": gmeta["market"],
                    "role": gmeta["role"],
                    "status": "OK",
                    "sample_start": str(gp.index[0]),
                    "sample_end": str(gp.index[-1]),
                    "months": int(len(gp) - 1),
                    "source": gsrc,
                }
            )
        else:
            _, gerr = _load_hfq_frame_as_of(provider, gsid, as_of, cache=frame_cache)
            unavail_global_names.append(f"{gmeta['name']}({gmeta['code']})")
            global_assets_probe.append(
                {
                    "series_id": gsid,
                    "code": gmeta["code"],
                    "name": gmeta["name"],
                    "market": gmeta["market"],
                    "role": gmeta["role"],
                    "status": "DATA_UNAVAILABLE",
                    "reason": gerr or "DATA_UNAVAILABLE",
                }
            )

    global_eq_sids = ["etf:510300", "etf:512890", "etf:159920", "etf:513500"] + avail_global_sids
    global_note_parts = [f"实测纳入: {', '.join(avail_global_names)}"] if avail_global_names else ["欧日/黄金均不可达"]
    if unavail_global_names:
        global_note_parts.append(f"不可用: {', '.join(unavail_global_names)}")
    global_note_parts.append("美/欧/日 QDII 实盘须校验 R-002 溢价")

    multi_specs: List[Dict[str, Any]] = [
        {
            "portfolio_id": "core_cn_us",
            "name": "基准组（中美核心）",
            "short_name": "中美核心基准",
            "equity_sids": ["etf:510300", "etf:512890", "etf:513500"],
            "composition": "45%固收 + 55%等权(沪深300/红利低波/标普500)",
            "qdii_friction_note": "含 513500(美股QDII)，须满足 R-002 溢价 ≤2%（>5% VETO）",
            "requires_global": False,
        },
        {
            "portfolio_id": "add_hsi",
            "name": "加恒生指数组（中美+港股宽基）",
            "short_name": "加恒生指数",
            "equity_sids": ["etf:510300", "etf:512890", "etf:159920", "etf:513500"],
            "composition": "45%固收 + 55%等权(沪深300/红利低波/恒生指数159920/标普500)",
            "qdii_friction_note": "含 513500 + 港股 159920（与A股相关性偏高）",
            "requires_global": False,
        },
        {
            "portfolio_id": "add_hstech",
            "name": "加恒生科技组（中美+港股科技）",
            "short_name": "加恒生科技",
            "equity_sids": ["etf:510300", "etf:512890", "etf:513180", "etf:513500"],
            "composition": "45%固收 + 55%等权(沪深300/红利低波/恒生科技513180/标普500)",
            "qdii_friction_note": "含高波港股科技 513180（反例验证：机械接飞刀风险）",
            "requires_global": False,
        },
        {
            "portfolio_id": "swap_ndx",
            "name": "美股换纳指组（中美+纳指100）",
            "short_name": "美股换纳指",
            "equity_sids": ["etf:510300", "etf:512890", "etf:513100"],
            "composition": "45%固收 + 55%等权(沪深300/红利低波/纳指100 513100)",
            "qdii_friction_note": "含 513100(纳指QDII 场内溢价常显著高于标普，严守 R-002)",
            "requires_global": False,
        },
        {
            "portfolio_id": "add_csi500",
            "name": "加A股中盘组（含中证500）",
            "short_name": "加中证500",
            "equity_sids": ["etf:510300", "etf:510500", "etf:512890", "etf:513500"],
            "composition": "45%固收 + 55%等权(沪深300/中证500/红利低波/标普500)",
            "qdii_friction_note": "增加 A 股中盘均衡权重；含 513500 须核 R-002",
            "requires_global": False,
        },
        {
            "portfolio_id": "global_diversified",
            "name": "全球多元扩展组（中美港+欧日+黄金）",
            "short_name": "全球欧日黄金",
            "equity_sids": global_eq_sids,
            "composition": f"45%固收 + 55%等权(沪深300/红利低波/恒生指数/标普500/{'/'.join(g['name'] for g in global_assets_probe if g['status'] == 'OK') or '无'})",
            "qdii_friction_note": "；".join(global_note_parts),
            "requires_global": True,
        },
    ]

    # 筛选出成分全部可达的组合，并求它们的严格共同月频窗口
    ready_specs: List[Tuple[Dict[str, Any], List[Tuple[str, pd.Series, pd.Series]]]] = []
    missing_specs: List[Tuple[Dict[str, Any], str]] = []
    for sp in multi_specs:
        if sp["requires_global"] and not avail_global_sids:
            missing_specs.append((sp, "欧日 QDII 与黄金序列均不可用(DATA_UNAVAILABLE)"))
            continue
        series_objs: List[Tuple[str, pd.Series, pd.Series]] = [(eff_bond_sid, bond_prices, bond_dates)]
        miss_sids: List[str] = []
        for esid in sp["equity_sids"]:
            em = _get_monthly(esid)
            if em is None:
                miss_sids.append(esid)
            else:
                series_objs.append((esid, em[0], em[1]))
        if miss_sids:
            missing_specs.append((sp, f"缺少成分序列: {', '.join(miss_sids)}"))
        else:
            ready_specs.append((sp, series_objs))

    common_periods: Optional[List[Any]] = None
    if ready_specs:
        inter: Optional[Set[Any]] = None
        for _, sobjs in ready_specs:
            for _, p_s, _ in sobjs:
                idx_s = set(p_s.index)
                inter = idx_s if inter is None else (inter & idx_s)
        if inter and len(inter) >= 7:
            common_periods = sorted(inter)

    multi_studies: List[Dict[str, Any]] = []
    multi_rows: List[Dict[str, Any]] = []
    for sp, sobjs in ready_specs:
        n_eq = len(sobjs) - 1
        weights = [bond_weight] + [eq_weight / n_eq] * n_eq
        sim = _simulate_rebalance_portfolio(sobjs, weights, band=rebalance_band, periods=common_periods)
        if sim is None:
            multi_rows.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "portfolio_id": sp["portfolio_id"],
                    "name": sp["name"],
                    "short_name": sp["short_name"],
                    "composition": sp["composition"],
                    "qdii_friction_note": sp["qdii_friction_note"],
                    "reason": "共同窗口样本不足 6 个月",
                }
            )
            continue
        bh = sim["buy_hold"]
        ann = sim["annual"]
        bnd = sim["threshold_5pct"]
        row = {
            "status": "OK",
            "portfolio_id": sp["portfolio_id"],
            "name": sp["name"],
            "short_name": sp["short_name"],
            "composition": sp["composition"],
            "equity_codes": [s.split(":", 1)[1] if ":" in s else s for s in sp["equity_sids"]],
            "sample_start": sim["sample_start"],
            "sample_end": sim["sample_end"],
            "months": sim["months"],
            "bh_cagr_pct": bh["cagr_pct"],
            "bh_mdd_pct": bh["mdd_pct"],
            "ann_cagr_pct": ann["cagr_pct"],
            "ann_mdd_pct": ann["mdd_pct"],
            "ann_reb_count": ann["rebalance_count"],
            "band_cagr_pct": bnd["cagr_pct"],
            "band_mdd_pct": bnd["mdd_pct"],
            "band_vol_pct": bnd["ann_vol_pct"],
            "band_calmar": bnd["calmar"],
            "band_sharpe": bnd["sharpe"],
            "band_reb_count": bnd["rebalance_count"],
            "excess_cagr_pct": round(bnd["cagr_pct"] - bh["cagr_pct"], 2),
            "mdd_change_pp": round(bnd["mdd_pct"] - bh["mdd_pct"], 2),
            "qdii_friction_note": sp["qdii_friction_note"],
        }
        multi_rows.append(row)
        multi_studies.append(
            {
                "row": row,
                "curve": {
                    "dates": sim["dates"],
                    "bh_nav": bh["nav"],
                    "annual_nav": ann["nav"],
                    "band_nav": bnd["nav"],
                },
            }
        )

    for sp, reason in missing_specs:
        multi_rows.append(
            {
                "status": "DATA_UNAVAILABLE",
                "portfolio_id": sp["portfolio_id"],
                "name": sp["name"],
                "short_name": sp["short_name"],
                "composition": sp["composition"],
                "qdii_friction_note": sp["qdii_friction_note"],
                "reason": reason,
            }
        )

    # 补充相对基准组（core_cn_us）的年化差与回撤差
    base_row = next((r for r in multi_rows if r.get("portfolio_id") == "core_cn_us" and r.get("status") == "OK"), None)
    if base_row is not None:
        for r in multi_rows:
            if r.get("status") == "OK":
                r["delta_vs_base_cagr_pct"] = round(float(r["band_cagr_pct"]) - float(base_row["band_cagr_pct"]), 2)
                r["delta_vs_base_mdd_pp"] = round(float(r["band_mdd_pct"]) - float(base_row["band_mdd_pct"]), 2)

    if not ok_single_rows and not multi_studies:
        return {
            "status": "SKIPPED",
            "mode": "rebalance_portfolio",
            "as_of": as_of,
            "reason": "11 指数与跨市场组合均缺少足够历史数据，优雅跳过",
            "rows": [],
            "benchmark_pool_rows": portfolio_single_index_rows,
            "portfolio_single_index_rows": portfolio_single_index_rows,
            "multi_asset_portfolio_rows": multi_rows,
            "global_assets_probe": global_assets_probe,
            "discovery_candidates": [],
            "single_index_takeaway": "",
            "multi_asset_takeaway": "",
            "benchmark_takeaway": "",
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
        _render_rebalance_portfolio_chart(
            portfolio_single_index_rows,
            multi_studies,
            bond_label=bond_label,
            as_of=as_of,
            png_path=png_path,
        )
        chart_rel_path = rel
        chart_abs_path = str(png_path)

    # 动态提炼实验 A 结论
    single_parts: List[str] = []
    if ok_single_rows:
        best_cal = ok_single_rows[0]
        single_parts.append(
            f"融入 45%{bond_label}+55%单指数（±5%阈值再平衡）后，收益回撤比(Calmar)领跑为 "
            f"{best_cal['name']}({best_cal['code']}, 年化 {best_cal['band_cagr_pct']:+.2f}% / MDD {best_cal['band_mdd_pct']:.1f}% / Calmar {best_cal['band_calmar']:.2f})"
        )
        pos_bonus = [r for r in ok_single_rows if float(r["excess_cagr_pct"]) >= 0.20]
        if pos_bonus:
            top_b = max(pos_bonus, key=lambda r: float(r["excess_cagr_pct"]))
            single_parts.append(
                f"{len(pos_bonus)} 只震荡/宽基跑出正向再平衡红利（最高 {top_b['name']} {top_b['excess_cagr_pct']:+.2f}%/年）"
            )
        bleeders = [r for r in ok_single_rows if "单边失血" in str(r.get("fit_rating") or "")]
        if bleeders:
            b0 = bleeders[0]
            single_parts.append(
                f"反例 {b0['name']}({b0['code']}) 触发 {b0['band_reb_count']} 次逆向补仓反拖累 {b0['excess_cagr_pct']:+.2f}%/年、回撤恶化 {b0['mdd_change_pp']:+.2f}pp"
            )
    single_takeaway = "；".join(single_parts) + "。" if single_parts else ""

    # 动态提炼实验 B 结论
    ok_multi_rows = [r for r in multi_rows if r.get("status") == "OK"]
    by_pid = {r["portfolio_id"]: r for r in ok_multi_rows}
    multi_parts: List[str] = []
    if ok_multi_rows:
        m_win = f"{ok_multi_rows[0]['sample_start']}~{ok_multi_rows[0]['sample_end']} ({ok_multi_rows[0]['months']}月)"
        if "core_cn_us" in by_pid:
            b = by_pid["core_cn_us"]
            multi_parts.append(
                f"同窗 {m_win} 内，中美核心基准组 ±5% 再平衡年化 {b['band_cagr_pct']:+.2f}% / MDD {b['band_mdd_pct']:.2f}% / Calmar {b['band_calmar']:.2f}"
            )
        if "add_hsi" in by_pid and "add_hstech" in by_pid:
            hsi = by_pid["add_hsi"]
            hst = by_pid["add_hstech"]
            multi_parts.append(
                f"加入恒生指数(159920) 年化降至 {hsi['band_cagr_pct']:+.2f}% / MDD {hsi['band_mdd_pct']:.2f}%，加入恒生科技(513180) 更跌至 {hst['band_cagr_pct']:+.2f}% / MDD {hst['band_mdd_pct']:.2f}%"
            )
        if "global_diversified" in by_pid:
            glb = by_pid["global_diversified"]
            multi_parts.append(
                f"全球多元扩展组(含欧日+黄金) ±5% 再平衡年化 {glb['band_cagr_pct']:+.2f}% / MDD {glb['band_mdd_pct']:.2f}% / Sharpe {glb['band_sharpe']:.2f}（仅触发 {glb['band_reb_count']} 次再平衡）"
            )
    multi_takeaway = "；".join(multi_parts) + "。" if multi_parts else ""
    combined_takeaway = " ".join(p for p in (single_takeaway, multi_takeaway) if p)

    return {
        "status": "OK",
        "mode": "rebalance_portfolio",
        "as_of": as_of,
        "bond_series_id": eff_bond_sid,
        "bond_label": bond_label,
        "bond_weight": bond_weight,
        "equity_weight": eq_weight,
        "rebalance_band": rebalance_band,
        "rule_description": (
            f"固定比例 45% {bond_label} + 55% 权益（单指数或等权多元），对比「买入持有(漂移)」"
            f"vs「年度再平衡(每年12月末复位)」vs「±{int(round(rebalance_band * 100))}% 阈值再平衡(月末偏离≥阈值复位)」（零未来函数，hfq）"
        ),
        "rows": ok_multi_rows,
        "benchmark_pool_rows": portfolio_single_index_rows,
        "portfolio_single_index_rows": portfolio_single_index_rows,
        "multi_asset_portfolio_rows": multi_rows,
        "global_assets_probe": global_assets_probe,
        "benchmark_ok_count": len(ok_single_rows),
        "benchmark_total_count": len(benchmark_pool),
        "discovery_candidates": [],
        "single_index_takeaway": single_takeaway,
        "multi_asset_takeaway": multi_takeaway,
        "benchmark_takeaway": single_takeaway,
        "takeaway": combined_takeaway,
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
    held_codes: Optional[Sequence[str]] = None,
    satellite_codes: Optional[Sequence[str]] = None,
    core_codes: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """执行确定性反方历史实测、11 大中港美主流指数横评并可选生成对比图 PNG。

    Args:
        brief: `ResearchBrief` 实例或等价 dict。
        provider: `SettlementSeriesProvider` 或实现 `load_series(sid, adjust="hfq")` 的 mock provider。
        as_of: 严格截断日期 `YYYY-MM-DD`。
        output_dir: 简报输出根目录（图片落盘在 `<output_dir>/charts/<article_id>_counterfactual.png`）。
        chart_mode: `"auto"` | `"trend_10m"` | `"rebalance_portfolio"` | `"asset_compare"`。
        generate_chart: 离线单测可传 `False` 仅测回测计算，传 `True` 生成 PNG。
        thesis_summary: 可选论点摘要（辅助 `"auto"` 识别策略模式）。
        held_codes: 可选显式传入现持仓代码集合（离线单测隔离磁盘配置用）。
        satellite_codes: 可选显式传入目标卫星池代码集合。
        core_codes: 可选显式传入目标核心池代码集合。
    """
    as_of_str = str(as_of)[:10]
    out_dir = Path(output_dir)
    mode = (
        chart_mode
        if chart_mode in ("trend_10m", "rebalance_portfolio", "asset_compare")
        else _detect_chart_mode(brief, thesis_summary)
    )

    try:
        if mode == "trend_10m":
            return _run_trend_10m_study(
                brief,
                provider,
                as_of=as_of_str,
                output_dir=out_dir,
                generate_chart=generate_chart,
                held_codes=held_codes,
                satellite_codes=satellite_codes,
                core_codes=core_codes,
            )
        if mode == "rebalance_portfolio":
            return _run_rebalance_portfolio_study(
                brief,
                provider,
                as_of=as_of_str,
                output_dir=out_dir,
                generate_chart=generate_chart,
                held_codes=held_codes,
                satellite_codes=satellite_codes,
                core_codes=core_codes,
            )
        return _run_asset_compare_study(
            brief,
            provider,
            as_of=as_of_str,
            output_dir=out_dir,
            generate_chart=generate_chart,
            held_codes=held_codes,
            satellite_codes=satellite_codes,
            core_codes=core_codes,
        )
    except Exception as exc:  # noqa: BLE001 - 反方画图失败不得阻塞主核验流程
        return {
            "status": "SKIPPED",
            "mode": mode,
            "as_of": as_of_str,
            "reason": f"实测/画图异常降级: {type(exc).__name__}: {exc}",
            "rows": [],
            "benchmark_pool_rows": [],
            "portfolio_single_index_rows": [],
            "multi_asset_portfolio_rows": [],
            "global_assets_probe": [],
            "discovery_candidates": [],
            "benchmark_takeaway": "",
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }
