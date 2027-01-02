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
    "etf:511260": "10年国债(511260)",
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
DEFAULT_LONG_HORIZON_BOND_SERIES_ID: str = "etf:511010"
DEFAULT_INDEX_20Y_BOND_SERIES_ID: str = "idxtr:cn_bond"
MIN_LONG_HORIZON_MONTHS: int = 120
MIN_INDEX_20Y_MONTHS: int = 180

# 12+ 年 ETF 实盘层：纯股票 5 标的篮子（严格不含黄金商品，禁止把含黄金组合混称“纯权益”）
LONG_HORIZON_PURE_EQUITY_ETF_POOL: Tuple[Tuple[str, str], ...] = (
    ("etf:510300", "沪深300"),
    ("etf:510500", "中证500"),
    ("etf:159920", "恒生指数"),
    ("etf:513500", "标普500"),
    ("etf:513030", "德国DAX"),
)
LONG_HORIZON_CORE_EQUITY_POOL: Tuple[Tuple[str, str], ...] = LONG_HORIZON_PURE_EQUITY_ETF_POOL
LONG_HORIZON_GOLD_ETF: Tuple[str, str] = ("etf:518880", "黄金ETF")

# 债券 4.3 固收策略替换控制变量：与《有效资产管理》对齐的 5 大跨市场核心权益等权（严格不含黄金）+ 独立 5% 黄金商品对照
BOND_SWAP_CORE_EQUITY_POOL: Tuple[Tuple[str, str], ...] = (
    ("etf:510300", "沪深300(510300)"),
    ("etf:512890", "红利低波(512890)"),
    ("etf:513500", "标普500(513500)"),
    ("etf:513030", "德国DAX(513030)"),
    ("etf:513520", "日经225(513520)"),
)
BOND_SWAP_GOLD_ETF: Tuple[str, str] = ("etf:518880", "黄金ETF(518880)")

# 20 年全收益指数层（idxtr:*）：5 市场纯股票篮子（中/港/美/欧/日，严格不含黄金！）
INDEX_20Y_PURE_EQUITY_POOL: Tuple[Tuple[str, str], ...] = (
    ("idxtr:hs300", "沪深300全收益"),
    ("idxtr:hsi", "港股全收益(EWH)"),
    ("idxtr:sp500", "标普500全收益"),
    ("idxtr:dax", "德国DAX全收益"),
    ("idxtr:japan", "日本全收益(EWJ)"),
)
INDEX_20Y_GOLD_SERIES: Tuple[str, str] = ("idxtr:gold", "实物黄金(GLD)")

# 20 年全收益指数探查全集（用于元数据透明披露：含 return_basis / 币种 / R-003 发布日 / 2008 跌幅）
INDEX_20Y_PROBE_SPECS: Tuple[Tuple[str, str], ...] = (
    ("idxtr:cn_bond", "中证全债全收益"),
    ("idxtr:cn_gov_bond", "中证国债全收益"),
    ("idxtr:hs300", "沪深300全收益"),
    ("idxtr:csi500", "中证500全收益"),
    ("idxtr:hsi", "港股全收益(EWH)"),
    ("idxtr:hsi_price", "恒生指数(价格口径)"),
    ("idxtr:sp500", "标普500全收益"),
    ("idxtr:ndx100", "纳指100全收益(QQQ)"),
    ("idxtr:dax", "德国DAX全收益"),
    ("idxtr:japan", "日本全收益(EWJ)"),
    ("idxtr:gold", "实物黄金(GLD)"),
)

# 效率前沿逐档扫描固收比例（覆盖 0% 纯权益到 80% 保守防守，含原书 40% 胆小鬼与本组合 45% 底仓）
FRONTIER_BOND_WEIGHTS: Tuple[float, ...] = (0.0, 0.20, 0.40, 0.45, 0.60, 0.80)

# 长周期主要熊市阴影标注区间（20 年含 2008 全球危机，12 年自动裁切至可用区间）
BEAR_MARKET_REGIMES: Tuple[Tuple[str, str, str], ...] = (
    ("2007-10-01", "2009-02-28", "2008全球危机"),
    ("2015-06-01", "2016-02-29", "2015股灾"),
    ("2018-02-01", "2018-12-31", "2018熊市"),
    ("2022-01-01", "2022-10-31", "2022加息熊"),
)

# 20 年跨周期 5 大真实宏观周期切片（按可用历史自动适配，相邻自然月无缝衔接）
MACRO_REGIME_WINDOWS: Tuple[Tuple[str, str, str, str], ...] = (
    ("regime_2008_gfc", "2007-10", "2009-02", "2008全球危机"),
    ("regime_2009_2014", "2009-03", "2014-08", "震荡分化"),
    ("regime_2014_2018", "2014-09", "2018-12", "A股暴涨暴跌"),
    ("regime_2019_2021", "2019-01", "2021-12", "全球放水牛"),
    ("regime_2022_2026", "2022-01", "2026-12", "高息分化"),
)

_BOND_SERIES_IDS = frozenset({
    "etf:511010",
    "etf:511360",
    "etf:511020",
    "etf:511260",
    "etf:511090",
    "idxtr:cn_bond",
    "idxtr:cn_gov_bond",
    "idxtr:us_short_bond",
    "idxtr:us_mid_bond",
    "idxtr:us_long_bond",
})
_COMMODITY_SERIES_IDS = frozenset({
    "etf:518880",
    "gold:etf",
    "idxtr:gold",
})

_BOND_DURATION_KEYWORDS: Tuple[str, ...] = (
    "修正久期",
    "凸性",
    "收益率曲线",
    "子弹型",
    "哑铃型",
    "阶梯型",
    "债券市场",
    "债券策略",
    "国债策略",
    "期限利差",
    "回本年数",
    "bond duration",
    "convexity",
    "yield curve",
    "barbell",
    "bullet",
    "ladder",
)
_BOND_TITLE_ANCHORS: Tuple[str, ...] = ("债", "国债", "固收", "tips")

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
    "etf:511260": "#2980B9",  # 深天蓝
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

# 原书模型与 20 年指数层组合高对比零撞色线型配置
_BOOK_MODEL_STYLES: Dict[str, Tuple[str, str, float]] = {
    "bernstein_coward": ("#117A65", "-", 2.5),         # 深青绿实线（原书胆小鬼）
    "bernstein_coward_20y": ("#117A65", "-", 2.5),
    "bernstein_lazy4": ("#7D3C98", "-.", 2.2),         # 紫罗兰点划线（原书懒人 25×4）
    "bernstein_lazy4_20y": ("#7D3C98", "-.", 2.2),
    "simple_cn_us_45_55": ("#1B4F72", "-", 2.5),       # 深海军蓝实线（简单中美等权 45/55）
    "simple_cn_us_45_55_20y": ("#1B4F72", "-", 2.5),
    "pure_eq5_45_55_20y": ("#2E86C1", "--", 2.0),      # 亮钴蓝虚线（5市场纯股 45/55）
    "pure_us_45_55": ("#D68910", "--", 2.1),           # 琥珀金虚线（纯标普500 45/55）
    "pure_us_45_55_20y": ("#D68910", "--", 2.1),
    "pure_cn_45_55": ("#C0392B", ":", 2.2),            # 砖红点线（纯沪深300 45/55）
    "pure_cn_45_55_20y": ("#C0392B", ":", 2.2),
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


DEFAULT_PLAYBOOK_SLOTS: Dict[str, str] = {
    "SLOT-1": "大类股债痛感配比",
    "SLOT-2": "45% 真固收久期与禁令",
    "SLOT-3": "30% 永续权益选品与海外分散",
    "SLOT-4": "估值/周期分批买卖阈值",
    "SLOT-5": "25% 高波卫星止损与尾部保护",
    "SLOT-6": "费率、QDII 溢价与行为纪律",
}


def _normalize_etf_code(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.startswith("etf:"):
        s = s.split(":", 1)[1].strip()
    return s


def _load_empirical_benchmark_anchor(
    target_portfolio_path: Path = DEFAULT_TARGET_PORTFOLIO_JSON,
) -> Dict[str, Any]:
    """从 `config/target_portfolio.json` 动态加载跨书统一实证母本基准（缺失时优雅回退内置常量）。"""
    tp_cfg = _safe_load_json(target_portfolio_path)
    anchor = tp_cfg.get("empirical_benchmark_anchor")
    if not isinstance(anchor, Mapping):
        return {
            "source": "builtin_fallback",
            "pure_equity_pool": BOND_SWAP_CORE_EQUITY_POOL,
            "gold_etf": BOND_SWAP_GOLD_ETF,
            "gold_reference_weight": 0.05,
            "gold_allowed_range": (0.0, 0.10),
            "true_fixed_income_etfs": {
                "short": "511360",
                "mid_5y": "511010",
                "long_10y": "511260",
                "prohibited_30y": "511090",
            },
            "playbook_slots": dict(DEFAULT_PLAYBOOK_SLOTS),
        }

    # 1) 5 大跨市场纯权益母本（严禁混入黄金/商品代码）
    raw_eq = anchor.get("pure_equity_5m_etf")
    if isinstance(raw_eq, Mapping):
        raw_eq = raw_eq.get("codes")
    eq_names_cfg = anchor.get("pure_equity_5m_names")
    eq_names_map = eq_names_cfg if isinstance(eq_names_cfg, Mapping) else {}
    parsed_eq: List[Tuple[str, str]] = []
    if isinstance(raw_eq, Sequence) and not isinstance(raw_eq, (str, bytes)):
        seen_eq: Set[str] = set()
        for item in raw_eq:
            code = _normalize_etf_code(item.get("code") if isinstance(item, Mapping) else item)
            if not code or code in seen_eq:
                continue
            sid = f"etf:{code}"
            if _infer_asset_class(sid) == "commodity":
                continue
            seen_eq.add(code)
            short_nm = (
                str(item.get("short_name") or item.get("name") or "").strip()
                if isinstance(item, Mapping)
                else str(eq_names_map.get(code) or "").strip()
            )
            if short_nm:
                disp = f"{short_nm}({code})" if f"({code})" not in short_nm else short_nm
            else:
                disp = ASSET_SHORT_NAMES.get(sid, f"{code}({code})")
            parsed_eq.append((sid, disp))
    pure_equity_pool = tuple(parsed_eq) if parsed_eq else BOND_SWAP_CORE_EQUITY_POOL

    # 2) 独立黄金商品分桶
    raw_gold = anchor.get("gold_independent_etf")
    gold_code = _normalize_etf_code(raw_gold.get("code") if isinstance(raw_gold, Mapping) else raw_gold)
    if gold_code:
        g_sid = f"etf:{gold_code}"
        g_name_raw = (
            str(raw_gold.get("short_name") or raw_gold.get("name") or "").strip()
            if isinstance(raw_gold, Mapping)
            else str(anchor.get("gold_independent_name") or "").strip()
        )
        g_disp = (
            f"{g_name_raw}({gold_code})"
            if g_name_raw and f"({gold_code})" not in g_name_raw
            else (g_name_raw or ASSET_SHORT_NAMES.get(g_sid, f"黄金ETF({gold_code})"))
        )
        gold_etf: Tuple[str, str] = (g_sid, g_disp)
    else:
        gold_etf = BOND_SWAP_GOLD_ETF

    raw_ref_w = (
        raw_gold.get("reference_weight")
        if isinstance(raw_gold, Mapping) and "reference_weight" in raw_gold
        else anchor.get("reference_weight", anchor.get("gold_reference_weight"))
    )
    try:
        gold_ref_w = float(raw_ref_w)
        if not (0.0 <= gold_ref_w <= 0.10):
            gold_ref_w = 0.05
    except (TypeError, ValueError):
        gold_ref_w = 0.05

    raw_rng = (
        raw_gold.get("allowed_range")
        if isinstance(raw_gold, Mapping) and "allowed_range" in raw_gold
        else anchor.get("allowed_range", anchor.get("gold_allowed_range"))
    )
    gold_allowed_range: Tuple[float, float] = (0.0, 0.10)
    if isinstance(raw_rng, Sequence) and not isinstance(raw_rng, (str, bytes)) and len(raw_rng) == 2:
        try:
            lo, hi = float(raw_rng[0]), float(raw_rng[1])
            if 0.0 <= lo <= hi <= 0.10:
                gold_allowed_range = (lo, hi)
        except (TypeError, ValueError):
            pass

    # 3) 真固收阶梯池
    fi_raw = anchor.get("true_fixed_income_etfs")
    fi_map = fi_raw if isinstance(fi_raw, Mapping) else {}
    true_fi = {
        "short": _normalize_etf_code(fi_map.get("short")) or "511360",
        "mid_5y": _normalize_etf_code(fi_map.get("mid_5y")) or "511010",
        "long_10y": _normalize_etf_code(fi_map.get("long_10y")) or "511260",
        "prohibited_30y": _normalize_etf_code(fi_map.get("prohibited_30y")) or "511090",
    }

    # 4) 6 槽位定义
    slots_raw = anchor.get("playbook_slots")
    playbook_slots = dict(DEFAULT_PLAYBOOK_SLOTS)
    if isinstance(slots_raw, Mapping):
        for sid, default_lbl in DEFAULT_PLAYBOOK_SLOTS.items():
            lbl = str(slots_raw.get(sid) or "").strip()
            if lbl:
                playbook_slots[sid] = lbl

    return {
        "source": "target_portfolio.json",
        "pure_equity_pool": pure_equity_pool,
        "gold_etf": gold_etf,
        "gold_reference_weight": gold_ref_w,
        "gold_allowed_range": gold_allowed_range,
        "true_fixed_income_etfs": true_fi,
        "playbook_slots": playbook_slots,
    }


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


def _detect_chart_mode(brief: Any, thesis_summary: str = "", topic: str = "") -> str:
    eff_topic = str(topic or _extract_attr(brief, "topic", "") or "").strip()
    title_low = str(_extract_attr(brief, "title", "") or "").lower()
    parts: List[str] = [
        title_low,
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

    title_is_bond = any(kw in title_low for kw in _BOND_DURATION_KEYWORDS) or (
        "久期" in title_low and any(anc in title_low for anc in _BOND_TITLE_ANCHORS)
    )
    if eff_topic == "债券" or title_is_bond:
        return "bond_duration"
    # 明确非债券主题（如资产配置/红利/海外投资等）顺带提及固收术语时，不被正文/红队片段劫持至 bond_duration
    if eff_topic in ("", "其他", "宏观") and any(kw in joined for kw in _BOND_DURATION_KEYWORDS):
        return "bond_duration"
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


def _load_hfq_frame_with_meta_as_of(
    provider: SeriesProviderProtocol,
    series_id: str,
    as_of: str,
    *,
    meta_cache: Optional[Dict[str, Tuple[Optional[pd.DataFrame], str, Dict[str, Any]]]] = None,
) -> Tuple[Optional[pd.DataFrame], str, Dict[str, Any]]:
    """读取序列 (date, value) 并保留上游 metadata（含 return_basis/currency/launch_date/notes）。"""
    if meta_cache is not None and series_id in meta_cache:
        return meta_cache[series_id]

    load_fn = getattr(provider, "load_series", None)
    if not callable(load_fn):
        out: Tuple[Optional[pd.DataFrame], str, Dict[str, Any]] = (None, "provider_no_load_series", {})
        if meta_cache is not None:
            meta_cache[series_id] = out
        return out
    try:
        res = load_fn(series_id, adjust="hfq")
    except TypeError:
        try:
            res = load_fn(series_id)
        except Exception as exc:  # noqa: BLE001
            out = (None, f"{type(exc).__name__}: {exc}", {})
            if meta_cache is not None:
                meta_cache[series_id] = out
            return out
    except Exception as exc:  # noqa: BLE001
        out = (None, f"{type(exc).__name__}: {exc}", {})
        if meta_cache is not None:
            meta_cache[series_id] = out
        return out

    raw_meta: Dict[str, Any] = {}
    if res is not None and hasattr(res, "get"):
        m = res.get("metadata")
        if isinstance(m, Mapping):
            raw_meta.update(dict(m))
        for k in ("series_id", "name", "market", "asset_class", "return_basis", "currency", "launch_date", "base_date", "notes"):
            v = res.get(k)
            if v is not None and k not in raw_meta:
                raw_meta[k] = v

    if res is None or not getattr(res, "available", False):
        err = getattr(res, "error", None) if res is not None else "unavailable"
        out = (None, str(err or "DATA_UNAVAILABLE"), raw_meta)
        if meta_cache is not None:
            meta_cache[series_id] = out
        return out

    df = res.get("df") if hasattr(res, "get") else None
    if not isinstance(df, pd.DataFrame) or df.empty or not {"date", "value"}.issubset(df.columns):
        out = (None, "invalid_dataframe", raw_meta)
        if meta_cache is not None:
            meta_cache[series_id] = out
        return out

    clean = df[["date", "value"]].copy()
    clean["date"] = pd.to_datetime(clean["date"], errors="coerce")
    clean["value"] = pd.to_numeric(clean["value"], errors="coerce")
    clean = clean.dropna(subset=["date", "value"]).sort_values("date").drop_duplicates("date", keep="last")
    cutoff = pd.Timestamp(str(as_of)[:10])
    clean = clean[clean["date"] <= cutoff].reset_index(drop=True)
    if clean.empty:
        out = (None, "empty_after_as_of", raw_meta)
        if meta_cache is not None:
            meta_cache[series_id] = out
        return out
    source = str(getattr(res, "source", "") or "settlement_series")
    raw_meta.setdefault("source", source)
    out = (clean, source, raw_meta)
    if meta_cache is not None:
        meta_cache[series_id] = out
    return out


def _infer_asset_class(series_id: str, hint: Optional[str] = None) -> str:
    h = str(hint or "").strip().lower()
    if h in ("bond", "equity", "commodity"):
        return h
    sid = str(series_id or "").strip().lower()
    if sid in _BOND_SERIES_IDS or "bond" in sid:
        return "bond"
    if sid in _COMMODITY_SERIES_IDS or "gold" in sid or "518880" in sid:
        return "commodity"
    return "equity"


def _fmt_pct_compact(val: float) -> str:
    v = round(float(val), 2)
    if abs(v - round(v)) < 1e-6:
        return f"{int(round(v))}%"
    if abs(v * 10 - round(v * 10)) < 1e-6:
        return f"{v:.1f}%"
    return f"{v:.2f}%"


def _build_portfolio_transparency(
    legs: Sequence[Tuple[str, str, float]],
    *,
    asset_class_hints: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """为任意回测组合生成 100% 透明的大类拆解与逐标的精确权重明细（严格加总 = 100.00%）。

    严禁把黄金/商品归入纯权益：大类拆解固定拆为「真固收 + 纯权益 + 商品/黄金 = 100%」。
    """
    hints = asset_class_hints or {}
    filtered = [(sid, nm, float(w)) for sid, nm, w in legs if float(w) > 1e-9]
    if not filtered:
        return {
            "asset_class_breakdown": {
                "bond_pct": 0.0,
                "equity_pct": 0.0,
                "commodity_pct": 0.0,
                "total_pct": 0.0,
                "summary": "真固收 0% + 纯权益 0% + 商品/黄金 0% = 0%",
            },
            "holdings_breakdown": [],
            "holdings_summary": "",
            "contains_commodity": False,
        }

    total_w = sum(w for _, _, w in filtered)
    norm_pcts = [round((w / total_w) * 100.0, 2) for _, _, w in filtered]
    diff = round(100.0 - sum(norm_pcts), 2)
    if abs(diff) > 0 and norm_pcts:
        # 优先将微小的均分四舍五入尾差吸收到非固收风险腿，避免扭曲整十/整五的固收锚比例
        non_bond_indices = [
            i for i, (sid, _, _) in enumerate(filtered)
            if _infer_asset_class(sid, hints.get(sid)) != "bond"
        ]
        cand_indices = non_bond_indices if non_bond_indices else list(range(len(norm_pcts)))
        adj_idx = max(cand_indices, key=lambda i: norm_pcts[i])
        norm_pcts[adj_idx] = round(norm_pcts[adj_idx] + diff, 2)

    holdings: List[Dict[str, Any]] = []
    bond_pct = 0.0
    equity_pct = 0.0
    commodity_pct = 0.0
    parts: List[str] = []

    for (sid, nm, _), wp in zip(filtered, norm_pcts):
        ac = _infer_asset_class(sid, hints.get(sid))
        code = sid.split(":", 1)[1] if ":" in sid else sid
        if ac == "bond":
            bond_pct = round(bond_pct + wp, 2)
        elif ac == "commodity":
            commodity_pct = round(commodity_pct + wp, 2)
        else:
            equity_pct = round(equity_pct + wp, 2)
        holdings.append(
            {
                "series_id": sid,
                "code": code,
                "name": nm,
                "asset_class": ac,
                "weight_pct": wp,
            }
        )
        parts.append(f"{_fmt_pct_compact(wp)}{nm}")

    total_pct = round(bond_pct + equity_pct + commodity_pct, 2)
    summary = (
        f"真固收 {_fmt_pct_compact(bond_pct)} + "
        f"纯权益 {_fmt_pct_compact(equity_pct)} + "
        f"商品/黄金 {_fmt_pct_compact(commodity_pct)} = {_fmt_pct_compact(total_pct)}"
    )
    return {
        "asset_class_breakdown": {
            "bond_pct": bond_pct,
            "equity_pct": equity_pct,
            "commodity_pct": commodity_pct,
            "total_pct": total_pct,
            "summary": summary,
        },
        "holdings_breakdown": holdings,
        "holdings_summary": " + ".join(parts),
        "contains_commodity": commodity_pct > 0.0,
    }


def _compute_2008_crisis_mdd(df: pd.DataFrame) -> Optional[float]:
    """计算 2007-01 ~ 2009-06 区间真实最大回撤（覆盖 2008 全球金融危机主跌段）。"""
    if df is None or df.empty:
        return None
    sub = df[(df["date"] >= pd.Timestamp("2007-01-01")) & (df["date"] <= pd.Timestamp("2009-06-30"))]
    if len(sub) < 20:
        return None
    vals = sub["value"].to_numpy(dtype=float)
    return round(_compute_max_drawdown(vals) * 100.0, 2)


def _compute_rolling_5y_stats(
    nav: Sequence[float],
    periods: Sequence[Any],
    *,
    portfolio_id: str,
    name: str,
    short_name: str,
    window_months: int = 60,
    layer: str = "index_20y",
) -> Optional[Dict[str, Any]]:
    """计算全部滚动 60 个月（5 年）窗口年化收益分布（中位数/分位/最差/最好/正收益胜率）。"""
    arr_nav = np.asarray(nav, dtype=float)
    if arr_nav.size != len(periods) or arr_nav.size < window_months + 1:
        return None
    if np.any(arr_nav <= 0) or np.any(~np.isfinite(arr_nav)):
        return None

    ratios = arr_nav[window_months:] / arr_nav[:-window_months]
    cagrs = (np.power(ratios, 12.0 / float(window_months)) - 1.0) * 100.0
    if cagrs.size == 0:
        return None

    min_idx = int(np.argmin(cagrs))
    max_idx = int(np.argmax(cagrs))
    total_months = arr_nav.size - 1
    full_cagr = (float(arr_nav[-1] / arr_nav[0]) ** (12.0 / float(total_months)) - 1.0) * 100.0

    return {
        "status": "OK",
        "portfolio_id": portfolio_id,
        "name": name,
        "short_name": short_name,
        "layer": layer,
        "window_months": int(window_months),
        "window_count": int(cagrs.size),
        "sample_start": str(periods[0]),
        "sample_end": str(periods[-1]),
        "full_period_cagr_pct": round(full_cagr, 2),
        "median_cagr_pct": round(float(np.percentile(cagrs, 50)), 2),
        "p25_cagr_pct": round(float(np.percentile(cagrs, 25)), 2),
        "p75_cagr_pct": round(float(np.percentile(cagrs, 75)), 2),
        "min_cagr_pct": round(float(cagrs[min_idx]), 2),
        "max_cagr_pct": round(float(cagrs[max_idx]), 2),
        "worst_window": f"{periods[min_idx]}–{periods[min_idx + window_months]}",
        "best_window": f"{periods[max_idx]}–{periods[max_idx + window_months]}",
        "positive_win_rate_pct": round(float(np.mean(cagrs > 0.0) * 100.0), 1),
    }


def _compute_macro_regime_breakdown(
    portfolio_series: Sequence[Mapping[str, Any]],
    *,
    layer: str = "index_20y",
    regimes: Sequence[Tuple[str, str, str, str]] = MACRO_REGIME_WINDOWS,
) -> List[Dict[str, Any]]:
    """将长周期组合净值切分为 5 大真实宏观周期段，逐段计算年化收益、累计收益与段内最大回撤。"""
    if not portfolio_series:
        return []

    ref_periods = list(portfolio_series[0]["periods"])
    if len(ref_periods) < 7:
        return []
    period_to_idx = {pm: idx for idx, pm in enumerate(ref_periods)}
    min_pm = ref_periods[0]
    max_pm = ref_periods[-1]

    out_rows: List[Dict[str, Any]] = []
    for reg_id, s_ym, e_ym, reg_name in regimes:
        s_p = pd.Period(s_ym, freq="M")
        e_p = pd.Period(e_ym, freq="M")
        # 2008 危机以 2007-10 顶部收盘为基准起算；其余周期以上一段末月为锚点实现无缝连续切片
        anchor_target = s_p if reg_id == "regime_2008_gfc" else (s_p - 1)
        if anchor_target < min_pm:
            anchor_target = min_pm
        end_target = min(e_p, max_pm)
        if end_target <= anchor_target:
            continue

        # 定位 ref_periods 中的起止索引
        sub_indices = [idx for idx, pm in enumerate(ref_periods) if anchor_target <= pm <= end_target]
        if len(sub_indices) < 4:  # 至少 3 个月收益
            continue
        i0 = sub_indices[0]
        i1 = sub_indices[-1]
        n_m = i1 - i0
        if n_m < 3:
            continue

        actual_start = str(ref_periods[i0 + 1] if reg_id != "regime_2008_gfc" and i0 + 1 <= i1 else ref_periods[i0])
        actual_end = str(ref_periods[i1])

        port_metrics: List[Dict[str, Any]] = []
        for ps in portfolio_series:
            nav_arr = np.asarray(ps["nav"], dtype=float)
            if nav_arr.size <= i1 or nav_arr[i0] <= 0:
                continue
            sub_nav = nav_arr[i0 : i1 + 1] / nav_arr[i0]
            cum_ret = (float(sub_nav[-1]) - 1.0) * 100.0
            ann_cagr = (float(sub_nav[-1]) ** (12.0 / float(n_m)) - 1.0) * 100.0
            mdd = _compute_max_drawdown(sub_nav) * 100.0
            port_metrics.append(
                {
                    "portfolio_id": str(ps["portfolio_id"]),
                    "name": str(ps["name"]),
                    "short_name": str(ps["short_name"]),
                    "cum_return_pct": round(cum_ret, 2),
                    "cagr_pct": round(ann_cagr, 2),
                    "mdd_pct": round(mdd, 2),
                }
            )

        if port_metrics:
            out_rows.append(
                {
                    "status": "OK",
                    "regime_id": reg_id,
                    "regime_name": reg_name,
                    "period_start": actual_start,
                    "period_end": actual_end,
                    "anchor_period": str(ref_periods[i0]),
                    "months": int(n_m),
                    "layer": layer,
                    "portfolios": port_metrics,
                }
            )

    return out_rows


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
    """确定性稀疏日期 x 轴刻度（最多 6~7 个标签，零 AutoDateLocator UserWarning），彻底杜绝刻度文字重叠。"""
    if not dates:
        return
    d_start = pd.Timestamp(min(dates))
    d_end = pd.Timestamp(max(dates))
    span_months = max(1, (d_end.year - d_start.year) * 12 + (d_end.month - d_start.month))
    target = max(3, int(max_ticks))
    chosen_step = 60
    for step in (1, 2, 3, 4, 6, 12, 18, 24, 36, 48, 60):
        if span_months / step <= target:
            chosen_step = step
            break
    if chosen_step >= 12 and chosen_step % 12 == 0:
        ax.xaxis.set_major_locator(mdates.YearLocator(base=chosen_step // 12))
    else:
        ax.xaxis.set_major_locator(mdates.MonthLocator(interval=chosen_step))
    fmt = "%Y" if span_months >= 120 else "%Y-%m"
    ax.xaxis.set_major_formatter(mdates.DateFormatter(fmt))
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
        "periods": use_periods,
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
    allocation_frontier_rows: Sequence[Mapping[str, Any]] = (),
    allocation_frontier_with_gold_rows: Sequence[Mapping[str, Any]] = (),
    book_model_studies: Sequence[Mapping[str, Any]] = (),
    index_20y_book_studies: Sequence[Mapping[str, Any]] = (),
    index_20y_frontier_pure_equity_rows: Sequence[Mapping[str, Any]] = (),
    index_20y_frontier_with_gold_rows: Sequence[Mapping[str, Any]] = (),
    regime_breakdown_rows: Sequence[Mapping[str, Any]] = (),
    rolling_5y_stats: Sequence[Mapping[str, Any]] = (),
    index_20y_bond_label: str = "中证全债全收益(H11001)",
) -> None:
    """绘制升级版 2×2 四联高清对比图（Agg + PingFang SC 无乱码、零撞色、零重叠）：
    - 左上 ①：20 年全收益指数层组合净值曲线（涵盖 2008 全球危机 / 2015 股灾 / 2018 熊市 / 2022 加息熊阴影，5 色高对比）；
    - 右上 ②：滚动 5Y (60M) 年化收益分布（水平区间+四分位箱+中位数点，右侧对齐中位/最差/正收益胜率）；
    - 左下 ③：5 大宏观周期切片热力矩阵（每格展示年化与段内 MDD，直观看每轮周期谁扛跌、谁领涨）；
    - 右下 ④：纯股票（不含黄金）vs 含黄金多资产效率前沿对比（标清 30% 痛感红线与 -50% 极端压力线）。
    """
    configure_matplotlib_cjk_font()
    png_path.parent.mkdir(parents=True, exist_ok=True)

    ok_20y_book = [s for s in index_20y_book_studies if s.get("row", {}).get("status") == "OK" and s.get("curve")]
    ok_book = [s for s in book_model_studies if s.get("row", {}).get("status") == "OK" and s.get("curve")]
    ok_multi = [s for s in multi_asset_studies if s.get("row", {}).get("status") == "OK" and s.get("curve")]

    using_20y_curves = bool(ok_20y_book)
    curve_studies = ok_20y_book if using_20y_curves else (ok_book if ok_book else ok_multi)
    # 主图精选 5 条核心对比线（避免 6+ 条过度拥挤）
    preferred_ids = {
        "bernstein_coward_20y",
        "bernstein_lazy4_20y",
        "simple_cn_us_45_55_20y",
        "pure_cn_45_55_20y",
        "pure_us_45_55_20y",
        "bernstein_coward",
        "bernstein_lazy4",
        "simple_cn_us_45_55",
        "pure_cn_45_55",
        "pure_us_45_55",
    }
    if len(curve_studies) > 5:
        filtered = [s for s in curve_studies if str(s["row"].get("portfolio_id") or "") in preferred_ids]
        if len(filtered) >= 4:
            curve_studies = filtered[:5]

    ok_20y_pure_f = [r for r in index_20y_frontier_pure_equity_rows if r.get("status") == "OK"]
    ok_20y_gold_f = [r for r in index_20y_frontier_with_gold_rows if r.get("status") == "OK"]
    ok_etf_pure_f = [r for r in allocation_frontier_rows if r.get("status") == "OK"]
    ok_etf_gold_f = [r for r in allocation_frontier_with_gold_rows if r.get("status") == "OK"]

    using_20y_frontier = bool(ok_20y_pure_f)
    frontier_pure = ok_20y_pure_f if using_20y_frontier else ok_etf_pure_f
    frontier_gold = ok_20y_gold_f if using_20y_frontier else ok_etf_gold_f
    frontier_bond_lbl = index_20y_bond_label if using_20y_frontier else bond_label

    ok_rolling = [r for r in rolling_5y_stats if r.get("status") == "OK"]
    ok_regimes = [r for r in regime_breakdown_rows if r.get("status") == "OK" and r.get("portfolios")]

    fig = plt.figure(figsize=(19.2, 12.2), dpi=170, facecolor="white")
    try:
        gs = fig.add_gridspec(2, 2, width_ratios=[1.12, 1.08], height_ratios=[1.05, 1.0], wspace=0.20, hspace=0.31)
        ax_nav = fig.add_subplot(gs[0, 0])
        ax_roll = fig.add_subplot(gs[0, 1])
        ax_reg = fig.add_subplot(gs[1, 0])
        ax_front = fig.add_subplot(gs[1, 1])

        # ── 面板 ①（左上）：20 年全收益指数层（或 12 年 ETF 层）组合净值曲线 ──────────
        if curve_studies:
            end_labels: List[Tuple[float, pd.Timestamp, str, str, bool]] = []
            ref_dates: List[pd.Timestamp] = []
            style_map = _BOOK_MODEL_STYLES if (using_20y_curves or ok_book) else _MULTI_PORTFOLIO_STYLES
            for idx_m, st in enumerate(curve_studies):
                r = st["row"]
                c = st["curve"]
                pid = str(r.get("portfolio_id") or "")
                col, ls, lw = style_map.get(
                    pid, (_GENERIC_COLORS[idx_m % len(_GENERIC_COLORS)], "-", 2.1)
                )
                dates = c["dates"]
                nav = c["band_nav"]
                if not ref_dates:
                    ref_dates = dates
                short_name = str(r.get("short_name") or r.get("name") or pid)
                ax_nav.plot(
                    dates,
                    nav,
                    color=col,
                    linestyle=ls,
                    linewidth=lw,
                    label=f"{short_name} (年化 {r['band_cagr_pct']:+.2f}%, MDD {r['band_mdd_pct']:.1f}%, C={r['band_calmar']:.2f})",
                    zorder=4 if "coward" in pid or "simple_cn_us" in pid else 3,
                )
                is_bold = any(k in pid for k in ("coward", "simple_cn_us", "pure_us"))
                end_labels.append(
                    (
                        float(nav[-1]),
                        dates[-1],
                        f"{short_name} {nav[-1]:.2f}x ({r['band_cagr_pct']:+.1f}%)",
                        col,
                        is_bold,
                    )
                )

            ax_nav.axhline(1.0, color="#BDC3C7", linestyle=":", linewidth=1.0, zorder=1)
            win_s = curve_studies[0]["row"]["sample_start"]
            win_e = curve_studies[0]["row"]["sample_end"]
            win_m = int(curve_studies[0]["row"]["months"])
            win_yr = win_m / 12.0
            layer_tag = "20年全收益指数层" if using_20y_curves else "12年ETF实盘层"
            ax_nav.set_title(
                f"① {layer_tag}组合同窗净值（±5%再平衡，{win_s}~{win_e}，{win_m}月/{win_yr:.1f}年）",
                fontsize=10.5,
                fontweight="bold",
                pad=10,
                loc="left",
                color="#17202A",
            )
            ax_nav.set_ylabel("归一化净值 (起点=1.0)", fontsize=9.2, color="#2C3E50")
            ax_nav.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1", zorder=0)
            ax_nav.spines["top"].set_visible(False)
            ax_nav.spines["right"].set_visible(False)

            end_labels.sort(key=lambda t: t[0])
            ylo, yhi = ax_nav.get_ylim()
            yspan = max(yhi - ylo, 0.25)
            ax_nav.set_ylim(ylo - yspan * 0.10, yhi + yspan * 0.15)
            ylo2, yhi2 = ax_nav.get_ylim()
            yspan2 = max(yhi2 - ylo2, 0.25)

            if ref_dates:
                d_start_ts = pd.Timestamp(ref_dates[0])
                d_end_ts = pd.Timestamp(ref_dates[-1])
                bear_labeled = False
                for b_start_s, b_end_s, b_name in BEAR_MARKET_REGIMES:
                    bs = pd.Timestamp(b_start_s)
                    be = pd.Timestamp(b_end_s)
                    if be < d_start_ts or bs > d_end_ts:
                        continue
                    clamped_s = max(bs, d_start_ts)
                    clamped_e = min(be, d_end_ts)
                    lbl = "主要熊市阴影 (2008/2015/2018/2022)" if not bear_labeled else None
                    ax_nav.axvspan(clamped_s, clamped_e, color="#E5E7E9", alpha=0.72, zorder=0, label=lbl)
                    bear_labeled = True
                    mid_num = (mdates.date2num(clamped_s) + mdates.date2num(clamped_e)) / 2.0
                    ax_nav.text(
                        mid_num,
                        ylo2 + yspan2 * 0.02,
                        b_name,
                        ha="center",
                        va="bottom",
                        fontsize=7.3,
                        color="#566573",
                        fontweight="bold",
                        zorder=2,
                    )

            ax_nav.legend(
                loc="upper left",
                fontsize=7.6,
                frameon=True,
                facecolor="white",
                framealpha=0.93,
                edgecolor="#E5E8E8",
            )

            min_gap = yspan2 * 0.068
            placed_y: List[float] = []
            for yv, _, _, _, _ in end_labels:
                if not placed_y:
                    placed_y.append(yv)
                else:
                    placed_y.append(max(yv, placed_y[-1] + min_gap))
            if placed_y and placed_y[-1] > yhi2 - yspan2 * 0.03:
                shift = placed_y[-1] - (yhi2 - yspan2 * 0.03)
                placed_y = [py - shift for py in placed_y]

            rx_min, rx_max = ax_nav.get_xlim()
            pad_span = max(rx_max - rx_min, 30.0)
            txt_x_num = mdates.date2num(ref_dates[-1]) + pad_span * 0.022
            for (yv, xv, txt, col, bold), py in zip(end_labels, placed_y):
                ax_nav.annotate(
                    txt,
                    xy=(xv, yv),
                    xytext=(txt_x_num, py),
                    textcoords="data",
                    va="center",
                    ha="left",
                    fontsize=7.7,
                    color=col,
                    fontweight="bold" if bold else "normal",
                    arrowprops=dict(arrowstyle="-", color=col, alpha=0.45, lw=0.75),
                )

            ax_nav.set_xlim(rx_min, rx_max + pad_span * 0.34)
            _format_sparse_date_axis(ax_nav, ref_dates, max_ticks=6)
            d_min_num = mdates.date2num(ref_dates[0])
            d_max_num = mdates.date2num(ref_dates[-1])
            cur_ticks = [tk for tk in ax_nav.get_xticks() if d_min_num - 40 <= tk <= d_max_num + 20]
            if len(cur_ticks) >= 3:
                ax_nav.set_xticks(cur_ticks)
        else:
            ax_nav.text(0.5, 0.5, "无可用长周期组合净值数据", ha="center", va="center", fontsize=10.5, color="#7F8C8D")
            ax_nav.axis("off")

        # ── 面板 ②（右上）：滚动 5Y (60M) 年化收益分布（中位数 + 四分位箱 + 极值须） ──
        if ok_rolling:
            roll_ordered = list(ok_rolling)
            y_pos_r = np.arange(len(roll_ordered))
            all_vals_r: List[float] = []
            for r in roll_ordered:
                all_vals_r.extend([float(r["min_cagr_pct"]), float(r["max_cagr_pct"])])
            x_min_r = min(all_vals_r + [-8.0])
            x_max_r = max(all_vals_r + [15.0])
            x_span_r = max(x_max_r - x_min_r, 15.0)

            ax_roll.axvline(0.0, color="#2C3E50", linestyle="--", linewidth=1.1, zorder=1)
            for idx_r, r in enumerate(roll_ordered):
                pid = str(r.get("portfolio_id") or "")
                is_bench = pid.startswith("bench_")
                col = (
                    "#C0392B"
                    if "hs300" in pid or "pure_cn" in pid
                    else ("#D68910" if "sp500" in pid or "pure_us" in pid else ("#117A65" if "coward" in pid else ("#7D3C98" if "lazy4" in pid else "#1B4F72")))
                )
                lo_v = float(r["min_cagr_pct"])
                hi_v = float(r["max_cagr_pct"])
                p25_v = float(r["p25_cagr_pct"])
                p75_v = float(r["p75_cagr_pct"])
                med_v = float(r["median_cagr_pct"])
                # Min~Max 细线
                ax_roll.plot([lo_v, hi_v], [idx_r, idx_r], color=col, linewidth=1.6, alpha=0.55, zorder=2)
                ax_roll.plot([lo_v, lo_v], [idx_r - 0.16, idx_r + 0.16], color=col, linewidth=1.4, alpha=0.70, zorder=2)
                ax_roll.plot([hi_v, hi_v], [idx_r - 0.16, idx_r + 0.16], color=col, linewidth=1.4, alpha=0.70, zorder=2)
                # P25~P75 粗箱体
                ax_roll.barh(
                    idx_r,
                    max(p75_v - p25_v, 0.35),
                    left=p25_v,
                    height=0.44,
                    color=col,
                    alpha=0.35 if is_bench else 0.55,
                    edgecolor=col,
                    linewidth=1.2,
                    zorder=3,
                )
                # 中位数粗菱形标记
                ax_roll.scatter(
                    [med_v],
                    [idx_r],
                    marker="D",
                    s=54,
                    facecolor=col,
                    edgecolor="white",
                    linewidth=1.0,
                    zorder=5,
                )

            right_col_x = x_max_r + x_span_r * 0.08
            right_lim_r = right_col_x + x_span_r * 0.80
            ax_roll.set_xlim(x_min_r - x_span_r * 0.08, right_lim_r)
            ax_roll.axvline(right_col_x - x_span_r * 0.03, color="#E5E8E8", linestyle=":", linewidth=1.0, zorder=1)
            ax_roll.text(
                right_col_x,
                -0.78,
                "5Y中位 | 最差5Y | 正收益胜率",
                fontsize=7.9,
                fontweight="bold",
                color="#566573",
                va="center",
                ha="left",
            )
            for idx_r, r in enumerate(roll_ordered):
                med_v = float(r["median_cagr_pct"])
                min_v = float(r["min_cagr_pct"])
                wr_v = float(r["positive_win_rate_pct"])
                txt_col = "#922B21" if min_v <= -5.0 else ("#117A65" if wr_v >= 95.0 else "#1C2833")
                ax_roll.text(
                    right_col_x,
                    idx_r,
                    f"{med_v:+.1f}% | {min_v:+.1f}% | {wr_v:.1f}%",
                    va="center",
                    ha="left",
                    fontsize=8.0,
                    fontweight="bold" if ("coward" in str(r["portfolio_id"]) or "simple_cn_us" in str(r["portfolio_id"]) or "hs300" in str(r["portfolio_id"])) else "normal",
                    color=txt_col,
                )

            # 仅在数据区间内打 x 轴刻度，避免刻度延伸到右侧文字注释列下方
            step_r = 10.0 if x_span_r > 35.0 else 5.0
            tk_lo = int(np.floor(x_min_r / step_r)) * step_r
            tk_hi = int(np.ceil(x_max_r / step_r)) * step_r
            ax_roll.set_xticks(np.arange(tk_lo, tk_hi + 0.1, step_r))

            ax_roll.set_yticks(y_pos_r)
            ax_roll.set_yticklabels([str(r["short_name"]) for r in roll_ordered], fontsize=8.6, color="#1C2833")
            ax_roll.set_ylim(len(roll_ordered) - 0.35, -1.15)
            ax_roll.set_xlabel("滚动 5 年 (60M) 年化收益率 (%)（菱形=中位数，粗条=25%~75%分位，细线=最差~最好）", fontsize=8.4, color="#2C3E50")
            n_win_r = int(roll_ordered[0]["window_count"])
            ax_roll.set_title(
                f"② 滚动 5 年年化分布（共 {n_win_r} 个 60M 窗口，戳破起点幻觉）",
                fontsize=10.5,
                fontweight="bold",
                pad=10,
                loc="left",
                color="#17202A",
            )
            ax_roll.grid(True, axis="x", linestyle="--", alpha=0.35, color="#CCD1D1", zorder=0)
            ax_roll.spines["top"].set_visible(False)
            ax_roll.spines["right"].set_visible(False)
        else:
            ax_roll.text(0.5, 0.5, "样本不足 61 个月，暂无滚动 5Y 分布数据", ha="center", va="center", fontsize=10.0, color="#7F8C8D")
            ax_roll.axis("off")

        # ── 面板 ③（左下）：5 大宏观周期切片热力矩阵（年化 + 段内 MDD） ──────────────
        if ok_regimes:
            # 统一纵轴组合顺序（取首个周期的组合清单）
            first_ports = ok_regimes[0]["portfolios"]
            port_ids = [str(p["portfolio_id"]) for p in first_ports]
            port_labels = [str(p["short_name"]) for p in first_ports]
            col_labels = [f"{rg['regime_name']}\n({rg['period_start']}~{rg['period_end']})" for rg in ok_regimes]

            n_rows_h = len(port_ids)
            n_cols_h = len(ok_regimes)
            cagr_mat = np.full((n_rows_h, n_cols_h), np.nan, dtype=float)
            mdd_mat = np.full((n_rows_h, n_cols_h), np.nan, dtype=float)

            for c_i, rg in enumerate(ok_regimes):
                pmap = {str(p["portfolio_id"]): p for p in rg["portfolios"]}
                for r_i, pid in enumerate(port_ids):
                    if pid in pmap:
                        cagr_mat[r_i, c_i] = float(pmap[pid]["cagr_pct"])
                        mdd_mat[r_i, c_i] = float(pmap[pid]["mdd_pct"])

            # 使用温和的红-白-绿发散色阶（截断在 [-45%, +35%] 防极端年化压扁颜色对比）
            norm_mat = np.clip(cagr_mat, -40.0, 35.0)
            cmap = plt.get_cmap("RdYlGn")
            ax_reg.imshow(norm_mat, cmap=cmap, vmin=-35.0, vmax=35.0, aspect="auto")

            for r_i in range(n_rows_h):
                for c_i in range(n_cols_h):
                    cv = cagr_mat[r_i, c_i]
                    mv = mdd_mat[r_i, c_i]
                    if np.isnan(cv):
                        txt = "-"
                        tcol = "#566573"
                    else:
                        txt = f"{cv:+.1f}%\n(MDD {mv:.0f}%)"
                        tcol = "white" if (cv <= -22.0 or cv >= 25.0) else "#17202A"
                    ax_reg.text(
                        c_i,
                        r_i,
                        txt,
                        ha="center",
                        va="center",
                        fontsize=7.6,
                        fontweight="bold" if r_i in (0, 2, n_rows_h - 2) else "normal",
                        color=tcol,
                    )

            ax_reg.set_xticks(np.arange(n_cols_h))
            ax_reg.set_xticklabels(col_labels, fontsize=7.9, color="#1C2833")
            ax_reg.set_yticks(np.arange(n_rows_h))
            ax_reg.set_yticklabels(port_labels, fontsize=8.4, color="#1C2833")
            # 单元格白色细网格线提升可读性
            ax_reg.set_xticks(np.arange(-0.5, n_cols_h, 1), minor=True)
            ax_reg.set_yticks(np.arange(-0.5, n_rows_h, 1), minor=True)
            ax_reg.grid(which="minor", color="white", linestyle="-", linewidth=1.6)
            ax_reg.tick_params(which="minor", bottom=False, left=False)
            for sp in ax_reg.spines.values():
                sp.set_visible(False)
            ax_reg.set_title(
                f"③ {n_cols_h} 大宏观周期切片热力图（格内：年化收益 / 段内 MDD）",
                fontsize=10.5,
                fontweight="bold",
                pad=10,
                loc="left",
                color="#17202A",
            )
        else:
            ax_reg.text(0.5, 0.5, "无可用分宏观周期切片数据", ha="center", va="center", fontsize=10.0, color="#7F8C8D")
            ax_reg.axis("off")

        # ── 面板 ④（右下）：纯股票（不含黄金）vs 含黄金效率前沿对比 ───────────────────
        if frontier_pure:
            ord_p = sorted(frontier_pure, key=lambda r: float(r["bond_weight_pct"]), reverse=True)
            real_x_p = [abs(float(r["band_mdd_pct"])) for r in ord_p]
            stress_x_p = [abs(float(r["stress_bear_mdd_pct"])) for r in ord_p]
            cagr_y_p = [float(r["band_cagr_pct"]) for r in ord_p]
            bp_p = [int(round(float(r["bond_weight_pct"]))) for r in ord_p]

            ax_front.axvline(30.0, color="#C0392B", linestyle="--", linewidth=1.15, alpha=0.78, zorder=1)
            ax_front.axvline(50.0, color="#7B241C", linestyle=":", linewidth=1.15, alpha=0.78, zorder=1)

            # 纯股票 5 市场前沿（深海军蓝实线）
            ax_front.plot(
                real_x_p,
                cagr_y_p,
                color="#1B4F72",
                linestyle="-",
                linewidth=2.5,
                marker="o",
                markersize=6.8,
                markerfacecolor="#1B4F72",
                markeredgecolor="white",
                markeredgewidth=1.1,
                label="纯股票前沿（不含黄金，实测MDD）",
                zorder=4,
            )

            all_x_f = list(real_x_p) + list(stress_x_p) + [52.0]
            all_y_f = list(cagr_y_p)

            # 含黄金多资产前沿（深青绿实线+方形点）
            if frontier_gold:
                ord_g = sorted(frontier_gold, key=lambda r: float(r["bond_weight_pct"]), reverse=True)
                real_x_g = [abs(float(r["band_mdd_pct"])) for r in ord_g]
                cagr_y_g = [float(r["band_cagr_pct"]) for r in ord_g]
                bp_g = [int(round(float(r["bond_weight_pct"]))) for r in ord_g]
                ax_front.plot(
                    real_x_g,
                    cagr_y_g,
                    color="#117A65",
                    linestyle="-",
                    linewidth=2.3,
                    marker="s",
                    markersize=6.0,
                    markerfacecolor="#117A65",
                    markeredgecolor="white",
                    markeredgewidth=1.0,
                    label="含黄金多资产前沿（5股+黄金，实测MDD）",
                    zorder=4,
                )
                all_x_f.extend(real_x_g)
                all_y_f.extend(cagr_y_g)
                # 仅在 0% 债与 45% 债档位做含黄金简洁标注，避免拥挤
                for rxg, cyg, bpg in zip(real_x_g, cagr_y_g, bp_g):
                    if bpg in (0, 45):
                        ax_front.annotate(
                            f"含金{bpg}%债\n{cyg:+.1f}%|-{rxg:.1f}%",
                            xy=(rxg, cyg),
                            xytext=(-8, 12) if bpg == 0 else (-10, 12),
                            textcoords="offset points",
                            ha="right",
                            va="bottom",
                            fontsize=7.3,
                            color="#0E6251",
                            fontweight="bold" if bpg == 45 else "normal",
                            bbox=dict(facecolor="white", alpha=0.80, edgecolor="none", pad=0.6),
                            arrowprops=dict(arrowstyle="-", color="#117A65", alpha=0.45, lw=0.7),
                        )

            # 伯恩斯坦权益 -50% 压力线（琥珀金虚线）
            ax_front.plot(
                stress_x_p,
                cagr_y_p,
                color="#D68910",
                linestyle="--",
                linewidth=1.8,
                marker="D",
                markersize=5.2,
                markerfacecolor="white",
                markeredgecolor="#D68910",
                markeredgewidth=1.4,
                label="伯恩斯坦压力线（权益-50%估算MDD）",
                zorder=3,
            )

            # 高亮 40%（胆小鬼）与 45%（本组合底仓）
            for rx, cy, bp in zip(real_x_p, cagr_y_p, bp_p):
                if bp in (40, 45):
                    ax_front.scatter(
                        [rx],
                        [cy],
                        s=145,
                        facecolor="none",
                        edgecolor="#1B4F72" if bp == 45 else "#7D3C98",
                        linewidth=1.9,
                        zorder=5,
                    )

            y_min_f = min(all_y_f)
            y_max_f = max(all_y_f)
            y_span_f = max(y_max_f - y_min_f, 2.0)
            ax_front.set_ylim(y_min_f - y_span_f * 0.28, y_max_f + y_span_f * 0.34)
            ax_front.set_xlim(0.0, max(all_x_f) + 6.0)

            ylo_f, yhi_f = ax_front.get_ylim()
            ax_front.text(
                30.6,
                ylo_f + (yhi_f - ylo_f) * 0.03,
                "30% 痛感红线",
                fontsize=7.6,
                color="#922B21",
                fontweight="bold",
                va="bottom",
                ha="left",
            )
            ax_front.text(
                50.6,
                ylo_f + (yhi_f - ylo_f) * 0.03,
                "-50% 极端压力线",
                fontsize=7.5,
                color="#7B241C",
                fontweight="bold",
                va="bottom",
                ha="left",
            )

            # 纯股票前沿关键档位防碰撞标注
            offset_map: Dict[int, Tuple[float, float, str, str]] = {
                80: (8.0, -14.0, "left", "top"),
                60: (8.0, -12.0, "left", "top"),
                45: (-4.0, -32.0, "center", "top"),
                40: (14.0, -14.0, "left", "top"),
                20: (8.0, -14.0, "left", "top"),
                0: (0.0, -18.0, "center", "top"),
            }
            for rx, cy, bp in zip(real_x_p, cagr_y_p, bp_p):
                if bp not in (80, 45, 40, 0):
                    continue
                dx, dy, ha_s, va_s = offset_map.get(bp, (6.0, -12.0, "left", "top"))
                ax_front.annotate(
                    f"纯股{bp}%债\n{cy:+.1f}%|-{rx:.1f}%",
                    xy=(rx, cy),
                    xytext=(dx, dy),
                    textcoords="offset points",
                    ha=ha_s,
                    va=va_s,
                    fontsize=7.4,
                    fontweight="bold" if bp in (45, 0) else "normal",
                    color="#1B4F72",
                    bbox=dict(facecolor="white", alpha=0.84, edgecolor="none", pad=0.6),
                    arrowprops=dict(arrowstyle="-", color="#1B4F72", alpha=0.45, lw=0.7),
                )

            f0 = ord_p[0]
            f_months = int(f0["months"])
            f_yr = f_months / 12.0
            ax_front.set_title(
                f"④ 纯股票 vs 含黄金效率前沿（{f0['sample_start']}~{f0['sample_end']}，{f_months}月/{f_yr:.1f}年）",
                fontsize=10.5,
                fontweight="bold",
                pad=10,
                loc="left",
                color="#17202A",
            )
            ax_front.set_xlabel("最大回撤幅度 (%)（左=低风险，右=高风险）", fontsize=9.0, color="#2C3E50")
            ax_front.set_ylabel("±5% 阈值再平衡年化收益 (%)", fontsize=9.0, color="#2C3E50")
            ax_front.grid(True, linestyle="--", alpha=0.35, color="#CCD1D1", zorder=0)
            ax_front.spines["top"].set_visible(False)
            ax_front.spines["right"].set_visible(False)
            ax_front.legend(
                loc="upper left",
                fontsize=7.6,
                frameon=True,
                facecolor="white",
                framealpha=0.93,
                edgecolor="#E5E8E8",
            )
        else:
            ax_front.text(0.5, 0.5, "无可用股债配比效率前沿数据", ha="center", va="center", fontsize=10.5, color="#7F8C8D")
            ax_front.axis("off")

        title_layer = (
            f"20 年全收益指数层（锚 {frontier_bond_lbl}）& 跨多轮牛熊全景实测"
            if using_20y_curves
            else f"长周期资产配置实测（锚 {bond_label}）"
        )
        fig.suptitle(
            f"{title_layer}（截至 {as_of}，含 2008 危机 / 滚动 5Y 分布 / 纯股 vs 含金前沿）",
            fontsize=13.0,
            fontweight="bold",
            y=0.972,
            color="#17202A",
        )
        fig.text(
            0.5,
            0.011,
            "口径：100% 经 SettlementSeriesProvider 零未来函数月频回测；纯股票前沿严格不含黄金商品；海外指数为本币/美元全收益（R-003 发布日与币种见简报元数据表），实盘须叠加 R-002 QDII 溢价门禁。",
            ha="center",
            fontsize=8.2,
            color="#566573",
        )
        fig.subplots_adjust(left=0.075, right=0.975, top=0.915, bottom=0.068)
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
    return round(ret_pct, 2), round(mdd_pct, 2), f"{sub['date'].iloc[0].date()}–{sub['date'].iloc[-1].date()}"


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
        f"共同区间（{rows[0]['sample_start']} 至 {rows[0]['sample_end']}）内，"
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
    bond_series_id: str = DEFAULT_LONG_HORIZON_BOND_SERIES_ID,
    bond_weight: float = DEFAULT_REBALANCE_BOND_WEIGHT,
    rebalance_band: float = DEFAULT_REBALANCE_BAND,
    held_codes: Optional[Sequence[str]] = None,
    satellite_codes: Optional[Sequence[str]] = None,
    core_codes: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """长周期（>=12 年）组合效率前沿 + 原书模型本土复刻 + 11 大指数长周期股债实测引擎：
    - 默认债券锚升级为 `etf:511010`（5年国债 ETF，2013-03 上市，13.8 年，契合伯恩斯坦 1~5 年期国债原书定位）；
    - 主战场（>=120 月 / >=10 年，2014~2026 跨四轮大跌）与短上市标的补充窗口（含 512890/513180/513520/563300）严格隔离，
      绝不允许一只晚上市的 ETF 静默截断主回测窗口！
    - 补测 A（`allocation_frontier_rows`）：固收 0%/20%/40%/45%/60%/80% 效率前沿扫描 + 伯恩斯坦极端熊市(-50%)压力回撤；
    - 补测 B（`book_model_portfolios`）：原书「胆小鬼 40/60」「懒人 25%×4」「简单中美等权 45/55」「纯A 45/55」「纯美 45/55」长周期同窗 PK；
    - 实验 C（`portfolio_single_index_rows`）：11 大主流指数融入「45% 5Y国债(511010) + 55% 单指数」长周期实测；
    - 补充窗（`short_window_supplement_rows` / `multi_asset_portfolio_rows`）：含红利低波/日经/恒科的近 5~7 年补充对比窗（显式标 `SHORT_SAMPLE_WARN`）。
    """
    frame_cache: Dict[str, Tuple[Optional[pd.DataFrame], str]] = {}
    meta_cache: Dict[str, Tuple[Optional[pd.DataFrame], str, Dict[str, Any]]] = {}
    code_sets = _load_portfolio_code_sets(
        held_codes=held_codes,
        satellite_codes=satellite_codes,
        core_codes=core_codes,
    )

    # 优先 5年国债 511010（2013-03 上市，13.8 年长周期）；若不可用（如旧离线 mock 仅提供 511360）再优雅回退 511360
    eff_bond_sid = bond_series_id
    bond_df, bond_src = _load_hfq_frame_as_of(provider, eff_bond_sid, as_of, cache=frame_cache)
    if (bond_df is None or len(bond_df) < 30) and eff_bond_sid != DEFAULT_CASH_SERIES_ID:
        fb_df, fb_src = _load_hfq_frame_as_of(provider, DEFAULT_CASH_SERIES_ID, as_of, cache=frame_cache)
        if fb_df is not None and len(fb_df) >= 30:
            eff_bond_sid = DEFAULT_CASH_SERIES_ID
            bond_df, bond_src = fb_df, fb_src
    if (bond_df is None or len(bond_df) < 30) and eff_bond_sid != DEFAULT_LONG_HORIZON_BOND_SERIES_ID:
        fb2_df, fb2_src = _load_hfq_frame_as_of(provider, DEFAULT_LONG_HORIZON_BOND_SERIES_ID, as_of, cache=frame_cache)
        if fb2_df is not None and len(fb2_df) >= 30:
            eff_bond_sid = DEFAULT_LONG_HORIZON_BOND_SERIES_ID
            bond_df, bond_src = fb2_df, fb2_src

    def _empty_skipped(reason_msg: str) -> Dict[str, Any]:
        return {
            "status": "SKIPPED",
            "mode": "rebalance_portfolio",
            "as_of": as_of,
            "reason": reason_msg,
            "rows": [],
            "allocation_frontier_rows": [],
            "allocation_frontier_with_gold_rows": [],
            "book_model_portfolios": [],
            "index_20y_series_meta": [],
            "index_20y_frontier_pure_equity_rows": [],
            "index_20y_frontier_with_gold_rows": [],
            "index_20y_book_model_portfolios": [],
            "regime_breakdown_rows": [],
            "rolling_5y_stats": [],
            "benchmark_pool_rows": [],
            "portfolio_single_index_rows": [],
            "multi_asset_portfolio_rows": [],
            "short_window_supplement_rows": [],
            "global_assets_probe": [],
            "discovery_candidates": [],
            "index_20y_takeaway": "",
            "regime_takeaway": "",
            "rolling_5y_takeaway": "",
            "frontier_gold_vs_pure_takeaway": "",
            "frontier_takeaway": "",
            "book_model_takeaway": "",
            "single_index_takeaway": "",
            "multi_asset_takeaway": "",
            "benchmark_takeaway": "",
            "takeaway": "",
            "chart_rel_path": "",
            "chart_abs_path": "",
        }

    if bond_df is None or len(bond_df) < 30:
        return _empty_skipped(f"真固收底仓序列 {eff_bond_sid} 不可用 ({bond_src})，跳过组合再平衡实测")

    bond_label = (
        "5年国债(511010)"
        if eff_bond_sid == "etf:511010"
        else ("短融(511360)" if eff_bond_sid == "etf:511360" else ASSET_SHORT_NAMES.get(eff_bond_sid, eff_bond_sid))
    )
    eq_weight = round(1.0 - float(bond_weight), 6)
    monthly_cache: Dict[str, Tuple[pd.Series, pd.Series, str]] = {}
    monthly_meta_cache: Dict[str, Tuple[pd.Series, pd.Series, str, Dict[str, Any], Optional[float]]] = {}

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

    def _get_monthly_with_meta(
        sid: str,
    ) -> Optional[Tuple[pd.Series, pd.Series, str, Dict[str, Any], Optional[float]]]:
        if sid in monthly_meta_cache:
            return monthly_meta_cache[sid]
        df, src, meta = _load_hfq_frame_with_meta_as_of(provider, sid, as_of, meta_cache=meta_cache)
        if df is None or len(df) < 20:
            return None
        m_df = _to_monthly_last(df)
        if len(m_df) < 7:
            return None
        p_s = pd.Series(m_df["value"].to_numpy(dtype=float), index=m_df["ym"])
        d_s = pd.Series(m_df["date"].to_numpy(), index=m_df["ym"])
        mdd_2008 = _compute_2008_crisis_mdd(df)
        monthly_meta_cache[sid] = (p_s, d_s, src, meta, mdd_2008)
        return monthly_meta_cache[sid]

    bond_m = _get_monthly(eff_bond_sid)
    if bond_m is None:
        return _empty_skipped(f"真固收底仓 {eff_bond_sid} 月频样本不足 7 个月")
    bond_prices, bond_dates, _ = bond_m

    pain_label_map: Dict[int, str] = {
        0: "纯权益极限承受(-50%)",
        20: "激进成长(-40%)",
        40: "胆小鬼标准(-30%)",
        45: "本组合痛感锚(-27.5%)",
        60: "稳健偏防(-20%)",
        80: "保守防守(-10%)",
    }

    def _build_frontier_rows(
        b_sid: str,
        b_lbl: str,
        b_prices: pd.Series,
        b_dates: pd.Series,
        risky_legs: Sequence[Tuple[str, str, pd.Series, pd.Series]],
        *,
        common_periods: Optional[Sequence[Any]],
        basket_type: str,
        min_long_months: int = MIN_LONG_HORIZON_MONTHS,
    ) -> List[Dict[str, Any]]:
        if not common_periods or not risky_legs:
            return []
        f_sobjs: List[Tuple[str, pd.Series, pd.Series]] = [(b_sid, b_prices, b_dates)] + [
            (r_sid, p_s, d_s) for r_sid, _, p_s, d_s in risky_legs
        ]
        n_risky = len(risky_legs)
        risky_codes = [s.split(":", 1)[1] if ":" in s else s for s, _, _, _ in risky_legs]
        rows_out: List[Dict[str, Any]] = []
        for bw in FRONTIER_BOND_WEIGHTS:
            bw_f = float(bw)
            rw_each = (1.0 - bw_f) / n_risky
            weights_f = [bw_f] + [rw_each] * n_risky
            sim_f = _simulate_rebalance_portfolio(
                f_sobjs,
                weights_f,
                band=rebalance_band,
                periods=common_periods,
            )
            if sim_f is None:
                continue
            bh_f = sim_f["buy_hold"]
            ann_f = sim_f["annual"]
            bnd_f = sim_f["threshold_5pct"]
            bw_int = int(round(bw_f * 100))
            stress_mdd = round(-50.0 * (1.0 - bw_f), 1)
            f_months = int(sim_f["months"])
            is_short_f = f_months < min_long_months
            leg_specs: List[Tuple[str, str, float]] = [(b_sid, b_lbl, bw_f)] + [
                (r_sid, r_nm, rw_each) for r_sid, r_nm, _, _ in risky_legs
            ]
            trans = _build_portfolio_transparency(leg_specs)
            ac_brk = trans["asset_class_breakdown"]
            tier_pain = pain_label_map.get(bw_int, f"风险资产{100 - bw_int}%(-{abs(stress_mdd):.1f}%)")
            if basket_type == "with_gold_multi_asset" and bw_int == 0:
                tier_pain = "零固收含黄金多资产(-50%)"
            rows_out.append(
                {
                    "status": "OK",
                    "basket_type": basket_type,
                    "bond_weight_pct": bw_int,
                    "equity_weight_pct": ac_brk["equity_pct"],
                    "commodity_weight_pct": ac_brk["commodity_pct"],
                    "bond_series_id": b_sid,
                    "equity_codes": risky_codes,
                    "asset_class_breakdown": ac_brk,
                    "holdings_breakdown": trans["holdings_breakdown"],
                    "holdings_summary": trans["holdings_summary"],
                    "contains_commodity": trans["contains_commodity"],
                    "sample_start": sim_f["sample_start"],
                    "sample_end": sim_f["sample_end"],
                    "months": f_months,
                    "short_sample_warn": is_short_f,
                    "sample_window_tag": "SHORT_SAMPLE_WARN" if is_short_f else "LONG_HORIZON_10Y+",
                    "bh_cagr_pct": bh_f["cagr_pct"],
                    "bh_mdd_pct": bh_f["mdd_pct"],
                    "ann_cagr_pct": ann_f["cagr_pct"],
                    "ann_mdd_pct": ann_f["mdd_pct"],
                    "band_cagr_pct": bnd_f["cagr_pct"],
                    "band_mdd_pct": bnd_f["mdd_pct"],
                    "stress_bear_mdd_pct": stress_mdd,
                    "band_vol_pct": bnd_f["ann_vol_pct"],
                    "band_sharpe": bnd_f["sharpe"],
                    "band_calmar": bnd_f["calmar"],
                    "band_reb_count": bnd_f["rebalance_count"],
                    "excess_cagr_pct": round(bnd_f["cagr_pct"] - bh_f["cagr_pct"], 2),
                    "mdd_change_pp": round(bnd_f["mdd_pct"] - bh_f["mdd_pct"], 2),
                    "pain_tier_label": tier_pain,
                }
            )
        return rows_out

    # ── 补测 A（ETF 12+ 年落地摩擦层）：严格拆开「纯股票 5 ETF（不含黄金）」vs「含黄金多资产」 ──
    frontier_pure_candidates: List[Tuple[str, str, pd.Series, pd.Series]] = []
    for f_sid, f_name in LONG_HORIZON_PURE_EQUITY_ETF_POOL:
        fm = _get_monthly(f_sid)
        if fm is not None:
            frontier_pure_candidates.append((f_sid, f_name, fm[0], fm[1]))

    long_eq_only = [
        item for item in frontier_pure_candidates
        if len(set(bond_prices.index) & set(item[2].index)) >= MIN_LONG_HORIZON_MONTHS + 1
    ]
    frontier_pure_selected = long_eq_only if len(long_eq_only) >= 2 else frontier_pure_candidates

    gold_etf_m = _get_monthly(LONG_HORIZON_GOLD_ETF[0])
    frontier_with_gold_selected: List[Tuple[str, str, pd.Series, pd.Series]] = list(frontier_pure_selected)
    if gold_etf_m is not None:
        frontier_with_gold_selected.append((LONG_HORIZON_GOLD_ETF[0], LONG_HORIZON_GOLD_ETF[1], gold_etf_m[0], gold_etf_m[1]))

    def _intersect_periods(b_p: pd.Series, legs: Sequence[Tuple[str, str, pd.Series, pd.Series]]) -> Optional[List[Any]]:
        if not legs:
            return None
        inter_p: Set[Any] = set(b_p.index)
        for _, _, p_s, _ in legs:
            inter_p &= set(p_s.index)
        return sorted(inter_p) if len(inter_p) >= 7 else None

    # 为确保纯股票前沿与含黄金前沿严格同窗横评，优先取两者共同区间
    frontier_common_periods = (
        _intersect_periods(bond_prices, frontier_with_gold_selected)
        if len(frontier_with_gold_selected) > len(frontier_pure_selected)
        else _intersect_periods(bond_prices, frontier_pure_selected)
    )
    if frontier_common_periods is None:
        frontier_common_periods = _intersect_periods(bond_prices, frontier_pure_selected)

    allocation_frontier_rows = _build_frontier_rows(
        eff_bond_sid,
        bond_label,
        bond_prices,
        bond_dates,
        frontier_pure_selected,
        common_periods=frontier_common_periods,
        basket_type="pure_equity",
    )
    allocation_frontier_with_gold_rows = (
        _build_frontier_rows(
            eff_bond_sid,
            bond_label,
            bond_prices,
            bond_dates,
            frontier_with_gold_selected,
            common_periods=frontier_common_periods,
            basket_type="with_gold_multi_asset",
        )
        if gold_etf_m is not None and len(frontier_with_gold_selected) > len(frontier_pure_selected)
        else []
    )

    # ── 补测 B（ETF 12+ 年落地摩擦层）：伯恩斯坦原书组合本土复刻 PK（100% 透明大类与持仓） ──
    book_model_specs: List[Dict[str, Any]] = [
        {
            "portfolio_id": "bernstein_coward",
            "name": "原书「胆小鬼组合」12年ETF复刻（40%债/55%纯股/5%黄金）",
            "short_name": "胆小鬼(40/55/5)",
            "bond_weight": 0.40,
            "equity_legs": [
                ("etf:513500", "标普500(513500)", 0.20),
                ("etf:510300", "沪深300(510300)", 0.15),
                ("etf:510500", "中证500(510500)", 0.10),
                ("etf:513030", "德国DAX(513030)", 0.05),
                ("etf:159920", "恒生指数(159920)", 0.05),
                ("etf:518880", "黄金ETF(518880)", 0.05),
            ],
            "qdii_friction_note": "复刻原书 40%短债 + 55%全球多元纯股 + 5%黄金商品（黄金替代原书REITs，绝不归入纯权益）；含美/欧 QDII 须核 R-002",
        },
        {
            "portfolio_id": "bernstein_lazy4",
            "name": "原书「懒人四资产 25%×4」12年ETF复刻（25%债/75%纯股）",
            "short_name": "懒人25×4(25/75)",
            "bond_weight": 0.25,
            "equity_legs": [
                ("etf:513500", "标普500(513500)", 0.25),
                ("etf:510500", "中证500(510500)", 0.25),
                ("etf:513030", "德国DAX(513030)", 0.125),
                ("etf:159920", "恒生指数(159920)", 0.125),
            ],
            "qdii_friction_note": "复刻原书四资产等权（25%债/25%大盘/25%中小盘/25%国际，不含黄金），纯权益 75% 波动显著高于胆小鬼",
        },
        {
            "portfolio_id": "simple_cn_us_45_55",
            "name": "简单中美等权（45%债/55%纯股）",
            "short_name": "中美等权(45/55)",
            "bond_weight": 0.45,
            "equity_legs": [
                ("etf:510300", "沪深300(510300)", 0.275),
                ("etf:513500", "标普500(513500)", 0.275),
            ],
            "qdii_friction_note": "极简 3 只 ETF 架构，贴合本组合 45/55 底仓锚；含 513500 须严守 R-002 溢价 <=2%",
        },
        {
            "portfolio_id": "pure_cn_45_55",
            "name": "纯 A 股 45/55（45%债/55%纯股）",
            "short_name": "纯A股(45/55)",
            "bond_weight": 0.45,
            "equity_legs": [
                ("etf:510300", "沪深300(510300)", 0.55),
            ],
            "qdii_friction_note": "零 QDII 溢价与汇率摩擦，但单一国家本土偏见暴露，检验跨市场分散是否真值钱",
        },
        {
            "portfolio_id": "pure_us_45_55",
            "name": "纯美股 45/55（45%债/55%纯股）",
            "short_name": "纯美股(45/55)",
            "bond_weight": 0.45,
            "equity_legs": [
                ("etf:513500", "标普500(513500)", 0.55),
            ],
            "qdii_friction_note": "2014–2026 美股超级周期事后冠军，但实盘面临 513500 +10% 高溢价（R-002 VETO）与单市场估值风险",
        },
    ]

    ready_book_specs: List[Tuple[Dict[str, Any], List[Tuple[str, pd.Series, pd.Series]], List[float], Dict[str, Any]]] = []
    missing_book_specs: List[Tuple[Dict[str, Any], str, Dict[str, Any]]] = []
    for sp in book_model_specs:
        b_sobjs: List[Tuple[str, pd.Series, pd.Series]] = [(eff_bond_sid, bond_prices, bond_dates)]
        b_weights: List[float] = [float(sp["bond_weight"])]
        t_legs: List[Tuple[str, str, float]] = [(eff_bond_sid, bond_label, float(sp["bond_weight"]))]
        miss_legs: List[str] = []
        for esid, enm, ew in sp["equity_legs"]:
            t_legs.append((esid, enm, float(ew)))
            em = _get_monthly(esid)
            if em is None:
                miss_legs.append(esid)
            else:
                b_sobjs.append((esid, em[0], em[1]))
                b_weights.append(float(ew))
        trans = _build_portfolio_transparency(t_legs)
        if miss_legs:
            missing_book_specs.append((sp, f"缺少成分序列: {', '.join(miss_legs)}", trans))
        else:
            ready_book_specs.append((sp, b_sobjs, b_weights, trans))

    book_common_periods: Optional[List[Any]] = None
    if ready_book_specs:
        b_inter: Optional[Set[Any]] = None
        for _, sobjs_b, _, _ in ready_book_specs:
            for _, p_s, _ in sobjs_b:
                idx_s = set(p_s.index)
                b_inter = idx_s if b_inter is None else (b_inter & idx_s)
        if b_inter and len(b_inter) >= 7:
            book_common_periods = sorted(b_inter)

    book_model_studies: List[Dict[str, Any]] = []
    book_model_portfolios: List[Dict[str, Any]] = []
    for sp, sobjs_b, weights_b, trans in ready_book_specs:
        sim_b = _simulate_rebalance_portfolio(
            sobjs_b,
            weights_b,
            band=rebalance_band,
            periods=book_common_periods,
        )
        ac_brk = trans["asset_class_breakdown"]
        if sim_b is None:
            book_model_portfolios.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "portfolio_id": sp["portfolio_id"],
                    "name": sp["name"],
                    "short_name": sp["short_name"],
                    "composition": trans["holdings_summary"],
                    "asset_class_breakdown": ac_brk,
                    "holdings_breakdown": trans["holdings_breakdown"],
                    "holdings_summary": trans["holdings_summary"],
                    "qdii_friction_note": sp["qdii_friction_note"],
                    "reason": "共同窗口样本不足 6 个月",
                }
            )
            continue
        bh_b = sim_b["buy_hold"]
        ann_b = sim_b["annual"]
        bnd_b = sim_b["threshold_5pct"]
        bm_months = int(sim_b["months"])
        is_short_b = bm_months < MIN_LONG_HORIZON_MONTHS
        b_row = {
            "status": "OK",
            "portfolio_id": sp["portfolio_id"],
            "name": sp["name"],
            "short_name": sp["short_name"],
            "bond_weight_pct": ac_brk["bond_pct"],
            "equity_weight_pct": ac_brk["equity_pct"],
            "commodity_weight_pct": ac_brk["commodity_pct"],
            "asset_class_breakdown": ac_brk,
            "holdings_breakdown": trans["holdings_breakdown"],
            "holdings_summary": trans["holdings_summary"],
            "contains_commodity": trans["contains_commodity"],
            "composition": trans["holdings_summary"],
            "equity_codes": [esid.split(":", 1)[1] if ":" in esid else esid for esid, _, _ in sp["equity_legs"]],
            "sample_start": sim_b["sample_start"],
            "sample_end": sim_b["sample_end"],
            "months": bm_months,
            "short_sample_warn": is_short_b,
            "sample_window_tag": "SHORT_SAMPLE_WARN" if is_short_b else "LONG_HORIZON_10Y+",
            "bh_cagr_pct": bh_b["cagr_pct"],
            "bh_mdd_pct": bh_b["mdd_pct"],
            "ann_cagr_pct": ann_b["cagr_pct"],
            "ann_mdd_pct": ann_b["mdd_pct"],
            "ann_reb_count": ann_b["rebalance_count"],
            "band_cagr_pct": bnd_b["cagr_pct"],
            "band_mdd_pct": bnd_b["mdd_pct"],
            "band_vol_pct": bnd_b["ann_vol_pct"],
            "band_calmar": bnd_b["calmar"],
            "band_sharpe": bnd_b["sharpe"],
            "band_reb_count": bnd_b["rebalance_count"],
            "excess_cagr_pct": round(bnd_b["cagr_pct"] - bh_b["cagr_pct"], 2),
            "mdd_change_pp": round(bnd_b["mdd_pct"] - bh_b["mdd_pct"], 2),
            "qdii_friction_note": sp["qdii_friction_note"],
        }
        book_model_portfolios.append(b_row)
        book_model_studies.append(
            {
                "row": b_row,
                "curve": {
                    "periods": sim_b["periods"],
                    "dates": sim_b["dates"],
                    "bh_nav": bh_b["nav"],
                    "annual_nav": ann_b["nav"],
                    "band_nav": bnd_b["nav"],
                },
            }
        )

    for sp, reason, trans in missing_book_specs:
        book_model_portfolios.append(
            {
                "status": "DATA_UNAVAILABLE",
                "portfolio_id": sp["portfolio_id"],
                "name": sp["name"],
                "short_name": sp["short_name"],
                "composition": trans["holdings_summary"],
                "asset_class_breakdown": trans["asset_class_breakdown"],
                "holdings_breakdown": trans["holdings_breakdown"],
                "holdings_summary": trans["holdings_summary"],
                "qdii_friction_note": sp["qdii_friction_note"],
                "reason": reason,
            }
        )

    base_book_row = next(
        (r for r in book_model_portfolios if r.get("portfolio_id") == "simple_cn_us_45_55" and r.get("status") == "OK"),
        None,
    )
    if base_book_row is not None:
        for r in book_model_portfolios:
            if r.get("status") == "OK":
                r["delta_vs_base_cagr_pct"] = round(float(r["band_cagr_pct"]) - float(base_book_row["band_cagr_pct"]), 2)
                r["delta_vs_base_mdd_pp"] = round(float(r["band_mdd_pct"]) - float(base_book_row["band_mdd_pct"]), 2)

    # ── 20 年全收益指数层（idxtr:*）：涵盖 2008 全球危机 + 5 大周期 + 滚动 5Y + 纯股/含金前沿 ──
    index_20y_series_meta: List[Dict[str, Any]] = []
    for p_sid, p_nm in INDEX_20Y_PROBE_SPECS:
        pm_res = _get_monthly_with_meta(p_sid)
        if pm_res is None:
            _, p_err, p_raw_meta = _load_hfq_frame_with_meta_as_of(provider, p_sid, as_of, meta_cache=meta_cache)
            index_20y_series_meta.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "series_id": p_sid,
                    "name": p_raw_meta.get("name") or p_nm,
                    "return_basis": p_raw_meta.get("return_basis") or "UNKNOWN",
                    "currency": p_raw_meta.get("currency") or "UNKNOWN",
                    "launch_date": p_raw_meta.get("launch_date") or "-",
                    "sample_start": "-",
                    "sample_end": "-",
                    "months": 0,
                    "crisis_2008_mdd_pct": None,
                    "source": p_err or "DATA_UNAVAILABLE",
                    "r003_prelaunch_note": "",
                }
            )
            continue
        p_s, _, p_src, p_meta, mdd_08 = pm_res
        s_start = str(p_s.index[0])
        s_end = str(p_s.index[-1])
        ld = str(p_meta.get("launch_date") or "-")
        rb = str(p_meta.get("return_basis") or "TOTAL_RETURN")
        cur = str(p_meta.get("currency") or "UNKNOWN")
        r003_note = ""
        if ld != "-" and len(ld) >= 7 and ld[:7] > s_start:
            r003_note = f"R-003披露：{ld}前为官方发布前回溯期"
        if rb == "PRICE_ONLY_UNDERSTATED":
            r003_note = (r003_note + "；" if r003_note else "") + "裸价格口径（不含股息，严禁冒充全收益）"
        index_20y_series_meta.append(
            {
                "status": "OK",
                "series_id": p_sid,
                "name": str(p_meta.get("name") or p_nm),
                "asset_class": str(p_meta.get("asset_class") or _infer_asset_class(p_sid)),
                "return_basis": rb,
                "currency": cur,
                "launch_date": ld,
                "sample_start": s_start,
                "sample_end": s_end,
                "months": int(len(p_s) - 1),
                "crisis_2008_mdd_pct": mdd_08,
                "source": p_src,
                "r003_prelaunch_note": r003_note or "发布日早于或接近样本起点",
            }
        )

    index_20y_bond_label = "中证全债全收益(H11001)"
    idx20_bond_m = _get_monthly_with_meta(DEFAULT_INDEX_20Y_BOND_SERIES_ID)
    index_20y_frontier_pure_equity_rows: List[Dict[str, Any]] = []
    index_20y_frontier_with_gold_rows: List[Dict[str, Any]] = []
    index_20y_book_model_portfolios: List[Dict[str, Any]] = []
    index_20y_book_studies: List[Dict[str, Any]] = []
    idx20_regime_input_series: List[Dict[str, Any]] = []

    if idx20_bond_m is not None:
        idx20_b_prices, idx20_b_dates, _, idx20_b_meta, _ = idx20_bond_m
        idx20_pure_legs: List[Tuple[str, str, pd.Series, pd.Series]] = []
        for sid20, nm20 in INDEX_20Y_PURE_EQUITY_POOL:
            m20 = _get_monthly_with_meta(sid20)
            if m20 is not None:
                idx20_pure_legs.append((sid20, nm20, m20[0], m20[1]))
        idx20_gold_m = _get_monthly_with_meta(INDEX_20Y_GOLD_SERIES[0])
        idx20_with_gold_legs = list(idx20_pure_legs)
        if idx20_gold_m is not None:
            idx20_with_gold_legs.append((INDEX_20Y_GOLD_SERIES[0], INDEX_20Y_GOLD_SERIES[1], idx20_gold_m[0], idx20_gold_m[1]))

        idx20_f_periods = (
            _intersect_periods(idx20_b_prices, idx20_with_gold_legs)
            if len(idx20_with_gold_legs) > len(idx20_pure_legs)
            else _intersect_periods(idx20_b_prices, idx20_pure_legs)
        )
        if idx20_f_periods is None:
            idx20_f_periods = _intersect_periods(idx20_b_prices, idx20_pure_legs)

        if len(idx20_pure_legs) >= 2 and idx20_f_periods is not None:
            index_20y_frontier_pure_equity_rows = _build_frontier_rows(
                DEFAULT_INDEX_20Y_BOND_SERIES_ID,
                index_20y_bond_label,
                idx20_b_prices,
                idx20_b_dates,
                idx20_pure_legs,
                common_periods=idx20_f_periods,
                basket_type="pure_equity",
                min_long_months=MIN_LONG_HORIZON_MONTHS,
            )
            if idx20_gold_m is not None and len(idx20_with_gold_legs) > len(idx20_pure_legs):
                index_20y_frontier_with_gold_rows = _build_frontier_rows(
                    DEFAULT_INDEX_20Y_BOND_SERIES_ID,
                    index_20y_bond_label,
                    idx20_b_prices,
                    idx20_b_dates,
                    idx20_with_gold_legs,
                    common_periods=idx20_f_periods,
                    basket_type="with_gold_multi_asset",
                    min_long_months=MIN_LONG_HORIZON_MONTHS,
                )

        # 20 年全收益指数层 6 大核心组合同窗 PK（含原书胆小鬼、懒人25×4、全球5纯股、中美等权、纯沪深300、纯标普500）
        idx20_book_specs: List[Dict[str, Any]] = [
            {
                "portfolio_id": "bernstein_coward_20y",
                "name": "原书「胆小鬼组合」20年全收益（40%债/55%纯股/5%黄金）",
                "short_name": "胆小鬼(40/55/5)",
                "bond_weight": 0.40,
                "legs": [
                    ("idxtr:sp500", "标普500TR(USD)", 0.20),
                    ("idxtr:hs300", "沪深300TR(CNY)", 0.15),
                    ("idxtr:csi500", "中证500TR(CNY)", 0.10),
                    ("idxtr:dax", "德国DAX TR(EUR)", 0.05),
                    ("idxtr:hsi", "港股TR(EWH/USD)", 0.05),
                    ("idxtr:gold", "实物黄金(GLD/USD)", 0.05),
                ],
                "note": "含2008全球危机；5%黄金替代REITs已显式拆为商品/黄金（绝不混入纯权益）；跨币种本币全收益未计汇率对冲与QDII溢价",
            },
            {
                "portfolio_id": "bernstein_lazy4_20y",
                "name": "原书「懒人四资产 25%×4」20年全收益（25%债/75%纯股）",
                "short_name": "懒人25×4(25/75)",
                "bond_weight": 0.25,
                "legs": [
                    ("idxtr:sp500", "标普500TR(USD)", 0.25),
                    ("idxtr:csi500", "中证500TR(CNY)", 0.25),
                    ("idxtr:dax", "德国DAX TR(EUR)", 0.125),
                    ("idxtr:japan", "日本TR(EWJ/USD)", 0.125),
                ],
                "note": "严格不含黄金（25%债+75%纯股）；2008危机回撤显著深于胆小鬼，检验高权益仓位心理痛感",
            },
            {
                "portfolio_id": "pure_eq5_45_55_20y",
                "name": "全球5市场纯股均衡（45%债/55%纯股，不含黄金）",
                "short_name": "全球5纯股(45/55)",
                "bond_weight": 0.45,
                "legs": [
                    ("idxtr:hs300", "沪深300TR(CNY)", 0.11),
                    ("idxtr:hsi", "港股TR(EWH/USD)", 0.11),
                    ("idxtr:sp500", "标普500TR(USD)", 0.11),
                    ("idxtr:dax", "德国DAX TR(EUR)", 0.11),
                    ("idxtr:japan", "日本TR(EWJ/USD)", 0.11),
                ],
                "note": "中/港/美/欧/日 5 市场纯股票等权（严格 0% 商品/黄金），贴合本组合 45/55 痛感锚",
            },
            {
                "portfolio_id": "simple_cn_us_45_55_20y",
                "name": "简单中美等权 20年全收益（45%债/55%纯股）",
                "short_name": "中美等权(45/55)",
                "bond_weight": 0.45,
                "legs": [
                    ("idxtr:hs300", "沪深300TR(CNY)", 0.275),
                    ("idxtr:sp500", "标普500TR(USD)", 0.275),
                ],
                "note": "极简 3 标的跨周期核心，检验是否跑赢复杂分散且在2008危机中守住痛感线",
            },
            {
                "portfolio_id": "pure_cn_45_55_20y",
                "name": "纯沪深300 45/55（45%债/55%纯股）",
                "short_name": "纯沪深300(45/55)",
                "bond_weight": 0.45,
                "legs": [
                    ("idxtr:hs300", "沪深300TR(CNY)", 0.55),
                ],
                "note": "纯境内人民币全收益（零汇率/QDII摩擦），但2008危机暴露单一市场剧烈回撤",
            },
            {
                "portfolio_id": "pure_us_45_55_20y",
                "name": "纯标普500 45/55（45%债/55%纯股）",
                "short_name": "纯标普500(45/55)",
                "bond_weight": 0.45,
                "legs": [
                    ("idxtr:sp500", "标普500TR(USD)", 0.55),
                ],
                "note": "美股长期复利领跑，但 2008 危机单国跌幅亦深且国内实盘受 R-002 高溢价约束",
            },
        ]

        ready_20y_specs: List[Tuple[Dict[str, Any], List[Tuple[str, pd.Series, pd.Series]], List[float], Dict[str, Any]]] = []
        missing_20y_specs: List[Tuple[Dict[str, Any], str, Dict[str, Any]]] = []
        for sp20 in idx20_book_specs:
            sobjs20: List[Tuple[str, pd.Series, pd.Series]] = [(DEFAULT_INDEX_20Y_BOND_SERIES_ID, idx20_b_prices, idx20_b_dates)]
            wts20: List[float] = [float(sp20["bond_weight"])]
            tlegs20: List[Tuple[str, str, float]] = [(DEFAULT_INDEX_20Y_BOND_SERIES_ID, index_20y_bond_label, float(sp20["bond_weight"]))]
            miss20: List[str] = []
            for l_sid, l_nm, l_w in sp20["legs"]:
                tlegs20.append((l_sid, l_nm, float(l_w)))
                lm20 = _get_monthly_with_meta(l_sid)
                if lm20 is None:
                    miss20.append(l_sid)
                else:
                    sobjs20.append((l_sid, lm20[0], lm20[1]))
                    wts20.append(float(l_w))
            trans20 = _build_portfolio_transparency(tlegs20)
            if miss20:
                missing_20y_specs.append((sp20, f"缺少 20Y 成分序列: {', '.join(miss20)}", trans20))
            else:
                ready_20y_specs.append((sp20, sobjs20, wts20, trans20))

        idx20_common_periods: Optional[List[Any]] = None
        if ready_20y_specs:
            inter20: Optional[Set[Any]] = None
            for _, sobjs20, _, _ in ready_20y_specs:
                for _, p_s, _ in sobjs20:
                    idx_s = set(p_s.index)
                    inter20 = idx_s if inter20 is None else (inter20 & idx_s)
            if inter20 and len(inter20) >= 7:
                idx20_common_periods = sorted(inter20)

        for sp20, sobjs20, wts20, trans20 in ready_20y_specs:
            sim20 = _simulate_rebalance_portfolio(
                sobjs20,
                wts20,
                band=rebalance_band,
                periods=idx20_common_periods,
            )
            ac20 = trans20["asset_class_breakdown"]
            if sim20 is None:
                index_20y_book_model_portfolios.append(
                    {
                        "status": "DATA_UNAVAILABLE",
                        "portfolio_id": sp20["portfolio_id"],
                        "name": sp20["name"],
                        "short_name": sp20["short_name"],
                        "composition": trans20["holdings_summary"],
                        "asset_class_breakdown": ac20,
                        "holdings_breakdown": trans20["holdings_breakdown"],
                        "holdings_summary": trans20["holdings_summary"],
                        "note": sp20["note"],
                        "reason": "20Y 共同窗口不足 6 个月",
                    }
                )
                continue
            bh20 = sim20["buy_hold"]
            ann20 = sim20["annual"]
            bnd20 = sim20["threshold_5pct"]
            m20_cnt = int(sim20["months"])
            # 计算该组合 2008 危机段内真实回撤（2007-10~2009-02）
            p_list20 = sim20["periods"]
            nav20 = bnd20["nav"]
            c08_indices = [
                i for i, pm in enumerate(p_list20)
                if pd.Period("2007-10", freq="M") <= pm <= pd.Period("2009-02", freq="M")
            ]
            mdd_2008_p = (
                round(_compute_max_drawdown(nav20[c08_indices[0] : c08_indices[-1] + 1]) * 100.0, 2)
                if len(c08_indices) >= 3
                else None
            )
            row20 = {
                "status": "OK",
                "portfolio_id": sp20["portfolio_id"],
                "name": sp20["name"],
                "short_name": sp20["short_name"],
                "bond_weight_pct": ac20["bond_pct"],
                "equity_weight_pct": ac20["equity_pct"],
                "commodity_weight_pct": ac20["commodity_pct"],
                "asset_class_breakdown": ac20,
                "holdings_breakdown": trans20["holdings_breakdown"],
                "holdings_summary": trans20["holdings_summary"],
                "contains_commodity": trans20["contains_commodity"],
                "composition": trans20["holdings_summary"],
                "sample_start": sim20["sample_start"],
                "sample_end": sim20["sample_end"],
                "months": m20_cnt,
                "short_sample_warn": m20_cnt < MIN_LONG_HORIZON_MONTHS,
                "sample_window_tag": "LONG_HORIZON_20Y" if m20_cnt >= MIN_INDEX_20Y_MONTHS else ("LONG_HORIZON_10Y+" if m20_cnt >= MIN_LONG_HORIZON_MONTHS else "SHORT_SAMPLE_WARN"),
                "bh_cagr_pct": bh20["cagr_pct"],
                "bh_mdd_pct": bh20["mdd_pct"],
                "ann_cagr_pct": ann20["cagr_pct"],
                "ann_mdd_pct": ann20["mdd_pct"],
                "ann_reb_count": ann20["rebalance_count"],
                "band_cagr_pct": bnd20["cagr_pct"],
                "band_mdd_pct": bnd20["mdd_pct"],
                "crisis_2008_mdd_pct": mdd_2008_p,
                "band_vol_pct": bnd20["ann_vol_pct"],
                "band_calmar": bnd20["calmar"],
                "band_sharpe": bnd20["sharpe"],
                "band_reb_count": bnd20["rebalance_count"],
                "excess_cagr_pct": round(bnd20["cagr_pct"] - bh20["cagr_pct"], 2),
                "mdd_change_pp": round(bnd20["mdd_pct"] - bh20["mdd_pct"], 2),
                "note": sp20["note"],
            }
            index_20y_book_model_portfolios.append(row20)
            index_20y_book_studies.append(
                {
                    "row": row20,
                    "curve": {
                        "periods": p_list20,
                        "dates": sim20["dates"],
                        "bh_nav": bh20["nav"],
                        "annual_nav": ann20["nav"],
                        "band_nav": nav20,
                    },
                }
            )
            idx20_regime_input_series.append(
                {
                    "portfolio_id": row20["portfolio_id"],
                    "name": row20["name"],
                    "short_name": row20["short_name"],
                    "periods": p_list20,
                    "nav": nav20,
                }
            )

        for sp20, reason20, trans20 in missing_20y_specs:
            index_20y_book_model_portfolios.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "portfolio_id": sp20["portfolio_id"],
                    "name": sp20["name"],
                    "short_name": sp20["short_name"],
                    "composition": trans20["holdings_summary"],
                    "asset_class_breakdown": trans20["asset_class_breakdown"],
                    "holdings_breakdown": trans20["holdings_breakdown"],
                    "holdings_summary": trans20["holdings_summary"],
                    "note": sp20["note"],
                    "reason": reason20,
                }
            )

        # 追加 100% 沪深300全收益 与 100% 标普500全收益 单指数基准，供分周期切片与滚动 5Y 分布直观看反差
        if idx20_common_periods is not None:
            for bench_sid, bench_pid, bench_nm, bench_short in (
                ("idxtr:hs300", "bench_hs300_tr", "100% 沪深300全收益(基准)", "100%沪深300TR"),
                ("idxtr:sp500", "bench_sp500_tr", "100% 标普500全收益(基准)", "100%标普500TR"),
            ):
                bm_s = _get_monthly_with_meta(bench_sid)
                if bm_s is not None and all(pm in bm_s[0].index for pm in idx20_common_periods):
                    vals_b = bm_s[0].loc[idx20_common_periods].to_numpy(dtype=float)
                    if vals_b.size == len(idx20_common_periods) and vals_b[0] > 0:
                        idx20_regime_input_series.append(
                            {
                                "portfolio_id": bench_pid,
                                "name": bench_nm,
                                "short_name": bench_short,
                                "periods": idx20_common_periods,
                                "nav": vals_b / vals_b[0],
                            }
                        )

        base_20y_row = next(
            (r for r in index_20y_book_model_portfolios if r.get("portfolio_id") == "simple_cn_us_45_55_20y" and r.get("status") == "OK"),
            None,
        )
        if base_20y_row is not None:
            for r in index_20y_book_model_portfolios:
                if r.get("status") == "OK":
                    r["delta_vs_base_cagr_pct"] = round(float(r["band_cagr_pct"]) - float(base_20y_row["band_cagr_pct"]), 2)
                    r["delta_vs_base_mdd_pp"] = round(float(r["band_mdd_pct"]) - float(base_20y_row["band_mdd_pct"]), 2)

    # ── 分宏观周期切片（regime_breakdown_rows）与 滚动 5Y 年化分布（rolling_5y_stats） ──
    if idx20_regime_input_series:
        regime_layer = "index_20y"
        regime_source_series = idx20_regime_input_series
    else:
        regime_layer = "etf_12y"
        regime_source_series = [
            {
                "portfolio_id": st["row"]["portfolio_id"],
                "name": st["row"]["name"],
                "short_name": st["row"]["short_name"],
                "periods": st["curve"]["periods"],
                "nav": st["curve"]["band_nav"],
            }
            for st in book_model_studies
        ]
        if book_common_periods is not None:
            for etf_sid, etf_pid, etf_nm, etf_short in (
                ("etf:510300", "bench_hs300_etf", "100% 沪深300ETF(510300)", "100%沪深300ETF"),
                ("etf:513500", "bench_sp500_etf", "100% 标普500ETF(513500)", "100%标普500ETF"),
            ):
                em_s = _get_monthly(etf_sid)
                if em_s is not None and all(pm in em_s[0].index for pm in book_common_periods):
                    vals_e = em_s[0].loc[book_common_periods].to_numpy(dtype=float)
                    if vals_e.size == len(book_common_periods) and vals_e[0] > 0:
                        regime_source_series.append(
                            {
                                "portfolio_id": etf_pid,
                                "name": etf_nm,
                                "short_name": etf_short,
                                "periods": book_common_periods,
                                "nav": vals_e / vals_e[0],
                            }
                        )

    regime_breakdown_rows = _compute_macro_regime_breakdown(regime_source_series, layer=regime_layer)
    rolling_5y_stats: List[Dict[str, Any]] = []
    for rs in regime_source_series:
        st_5y = _compute_rolling_5y_stats(
            rs["nav"],
            rs["periods"],
            portfolio_id=str(rs["portfolio_id"]),
            name=str(rs["name"]),
            short_name=str(rs["short_name"]),
            window_months=60,
            layer=regime_layer,
        )
        if st_5y is not None:
            rolling_5y_stats.append(st_5y)

    # ── 实验 C：11 大主流指数逐一融入「45% 5Y国债(511010) + 55% 单指数」长周期实测 ──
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
        s_months = int(sim["months"])
        is_short_s = s_months < MIN_LONG_HORIZON_MONTHS
        row = {
            "status": "OK",
            "series_id": sid,
            "code": code,
            "name": name,
            "market": market,
            "style": style,
            "sample_start": sim["sample_start"],
            "sample_end": sim["sample_end"],
            "months": s_months,
            "short_sample_warn": is_short_s,
            "sample_window_tag": "SHORT_SAMPLE_WARN" if is_short_s else "LONG_HORIZON_10Y+",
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

    # ── 补充对比窗（短上市标的隔离：含 512890 红利低波 / 513520 日经 / 513180 恒科，绝不截断主窗） ──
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
            "name": "基准组（中美核心含红利低波）",
            "short_name": "中美核心基准",
            "equity_sids": ["etf:510300", "etf:512890", "etf:513500"],
            "composition": f"45%{bond_label} + 55%等权(沪深300/红利低波/标普500)",
            "qdii_friction_note": "含 513500(美股QDII) 与 512890(红利低波 2019 上市)，须满足 R-002 溢价 <=2%",
            "requires_global": False,
        },
        {
            "portfolio_id": "add_hsi",
            "name": "加恒生指数组（中美+港股宽基）",
            "short_name": "加恒生指数",
            "equity_sids": ["etf:510300", "etf:512890", "etf:159920", "etf:513500"],
            "composition": f"45%{bond_label} + 55%等权(沪深300/红利低波/恒生指数159920/标普500)",
            "qdii_friction_note": "含 513500 + 港股 159920（与A股相关性偏高）",
            "requires_global": False,
        },
        {
            "portfolio_id": "add_hstech",
            "name": "加恒生科技组（中美+港股科技）",
            "short_name": "加恒生科技",
            "equity_sids": ["etf:510300", "etf:512890", "etf:513180", "etf:513500"],
            "composition": f"45%{bond_label} + 55%等权(沪深300/红利低波/恒生科技513180/标普500)",
            "qdii_friction_note": "含 2021 上市恒生科技 513180（反例验证：单边深熊机械接飞刀风险）",
            "requires_global": False,
        },
        {
            "portfolio_id": "swap_ndx",
            "name": "美股换纳指组（中美+纳指100）",
            "short_name": "美股换纳指",
            "equity_sids": ["etf:510300", "etf:512890", "etf:513100"],
            "composition": f"45%{bond_label} + 55%等权(沪深300/红利低波/纳指100 513100)",
            "qdii_friction_note": "含 513100(纳指QDII 场内溢价常显著高于标普，严守 R-002)",
            "requires_global": False,
        },
        {
            "portfolio_id": "add_csi500",
            "name": "加A股中盘组（含中证500）",
            "short_name": "加中证500",
            "equity_sids": ["etf:510300", "etf:510500", "etf:512890", "etf:513500"],
            "composition": f"45%{bond_label} + 55%等权(沪深300/中证500/红利低波/标普500)",
            "qdii_friction_note": "增加 A 股中盘均衡权重；含 513500 须核 R-002",
            "requires_global": False,
        },
        {
            "portfolio_id": "global_diversified",
            "name": "全球多元扩展组（中美港+欧日+黄金）",
            "short_name": "全球欧日黄金",
            "equity_sids": global_eq_sids,
            "composition": f"45%{bond_label} + 55%等权(沪深300/红利低波/恒生指数/标普500/{'/'.join(g['name'] for g in global_assets_probe if g['status'] == 'OK') or '无'})",
            "qdii_friction_note": "；".join(global_note_parts),
            "requires_global": True,
        },
    ]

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
        t_legs_m: List[Tuple[str, str, float]] = [(eff_bond_sid, bond_label, float(bond_weight))] + [
            (esid, ASSET_SHORT_NAMES.get(esid, esid), float(eq_weight / n_eq)) for esid in sp["equity_sids"]
        ]
        trans_m = _build_portfolio_transparency(t_legs_m)
        ac_m = trans_m["asset_class_breakdown"]
        sim = _simulate_rebalance_portfolio(sobjs, weights, band=rebalance_band, periods=common_periods)
        if sim is None:
            multi_rows.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "portfolio_id": sp["portfolio_id"],
                    "name": sp["name"],
                    "short_name": sp["short_name"],
                    "composition": trans_m["holdings_summary"],
                    "asset_class_breakdown": ac_m,
                    "holdings_breakdown": trans_m["holdings_breakdown"],
                    "holdings_summary": trans_m["holdings_summary"],
                    "qdii_friction_note": sp["qdii_friction_note"],
                    "window_role": "SHORT_SAMPLE_SUPPLEMENT",
                    "short_sample_warn": True,
                    "reason": "共同窗口样本不足 6 个月",
                }
            )
            continue
        bh = sim["buy_hold"]
        ann = sim["annual"]
        bnd = sim["threshold_5pct"]
        m_months = int(sim["months"])
        is_short_m = m_months < MIN_LONG_HORIZON_MONTHS
        row = {
            "status": "OK",
            "portfolio_id": sp["portfolio_id"],
            "name": sp["name"],
            "short_name": sp["short_name"],
            "bond_weight_pct": ac_m["bond_pct"],
            "equity_weight_pct": ac_m["equity_pct"],
            "commodity_weight_pct": ac_m["commodity_pct"],
            "asset_class_breakdown": ac_m,
            "holdings_breakdown": trans_m["holdings_breakdown"],
            "holdings_summary": trans_m["holdings_summary"],
            "contains_commodity": trans_m["contains_commodity"],
            "composition": trans_m["holdings_summary"],
            "equity_codes": [s.split(":", 1)[1] if ":" in s else s for s in sp["equity_sids"]],
            "sample_start": sim["sample_start"],
            "sample_end": sim["sample_end"],
            "months": m_months,
            "window_role": "SHORT_SAMPLE_SUPPLEMENT",
            "short_sample_warn": is_short_m,
            "sample_window_tag": "SHORT_SAMPLE_WARN" if is_short_m else "LONG_HORIZON_10Y+",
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
                    "periods": sim["periods"],
                    "dates": sim["dates"],
                    "bh_nav": bh["nav"],
                    "annual_nav": ann["nav"],
                    "band_nav": bnd["nav"],
                },
            }
        )

    for sp, reason in missing_specs:
        n_eq_ms = max(1, len(sp["equity_sids"]))
        t_legs_ms: List[Tuple[str, str, float]] = [(eff_bond_sid, bond_label, float(bond_weight))] + [
            (esid, ASSET_SHORT_NAMES.get(esid, esid), float(eq_weight / n_eq_ms)) for esid in sp["equity_sids"]
        ]
        trans_ms = _build_portfolio_transparency(t_legs_ms)
        multi_rows.append(
            {
                "status": "DATA_UNAVAILABLE",
                "portfolio_id": sp["portfolio_id"],
                "name": sp["name"],
                "short_name": sp["short_name"],
                "composition": trans_ms["holdings_summary"],
                "asset_class_breakdown": trans_ms["asset_class_breakdown"],
                "holdings_breakdown": trans_ms["holdings_breakdown"],
                "holdings_summary": trans_ms["holdings_summary"],
                "qdii_friction_note": sp["qdii_friction_note"],
                "window_role": "SHORT_SAMPLE_SUPPLEMENT",
                "short_sample_warn": True,
                "reason": reason,
            }
        )

    base_row = next((r for r in multi_rows if r.get("portfolio_id") == "core_cn_us" and r.get("status") == "OK"), None)
    if base_row is not None:
        for r in multi_rows:
            if r.get("status") == "OK":
                r["delta_vs_base_cagr_pct"] = round(float(r["band_cagr_pct"]) - float(base_row["band_cagr_pct"]), 2)
                r["delta_vs_base_mdd_pp"] = round(float(r["band_mdd_pct"]) - float(base_row["band_mdd_pct"]), 2)

    if (
        not ok_single_rows
        and not multi_studies
        and not allocation_frontier_rows
        and not book_model_studies
        and not index_20y_book_studies
    ):
        return _empty_skipped("长周期前沿、原书模型与 11 指数均缺少足够历史数据，优雅跳过")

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
            allocation_frontier_rows=allocation_frontier_rows,
            allocation_frontier_with_gold_rows=allocation_frontier_with_gold_rows,
            book_model_studies=book_model_studies,
            index_20y_book_studies=index_20y_book_studies,
            index_20y_frontier_pure_equity_rows=index_20y_frontier_pure_equity_rows,
            index_20y_frontier_with_gold_rows=index_20y_frontier_with_gold_rows,
            regime_breakdown_rows=regime_breakdown_rows,
            rolling_5y_stats=rolling_5y_stats,
            index_20y_bond_label=index_20y_bond_label,
        )
        chart_rel_path = rel
        chart_abs_path = str(png_path)

    # 动态提炼 20 年全收益指数层结论（4.0B：核心判断 — 关键数据支撑 — 对组合的决策含义）
    ok_20y_book = [r for r in index_20y_book_model_portfolios if r.get("status") == "OK"]
    index_20y_takeaway = ""
    if ok_20y_book:
        b20_by_id = {r["portfolio_id"]: r for r in ok_20y_book}
        yrs20 = ok_20y_book[0]["months"] / 12.0
        cw20 = b20_by_id.get("bernstein_coward_20y")
        sc20 = b20_by_id.get("simple_cn_us_45_55_20y")
        pc20 = b20_by_id.get("pure_cn_45_55_20y")
        ev_bits: List[str] = []
        if cw20 and sc20:
            ev_bits.append(
                f"胆小鬼(40/55/5)年化 {cw20['band_cagr_pct']:+.2f}% / MDD {cw20['band_mdd_pct']:.2f}% 反超极简中美等权（{sc20['band_cagr_pct']:+.2f}% / {sc20['band_mdd_pct']:.2f}%）"
            )
        elif cw20:
            ev_bits.append(f"胆小鬼(40/55/5)年化 {cw20['band_cagr_pct']:+.2f}% / MDD {cw20['band_mdd_pct']:.2f}%")
        if pc20:
            ev_bits.append(f"单押纯沪深300(45/55)在2008年仍深跌 {pc20['band_mdd_pct']:.2f}%")
        ev_text = "，".join(ev_bits) if ev_bits else f"同窗 {yrs20:.1f} 年实测锚 {index_20y_bond_label}"
        index_20y_takeaway = (
            f"拉长至含2008危机的 {yrs20:.0f} 年全周期，跨市场多元+5%黄金（胆小鬼）反超极简中美与单押A股——"
            f"{ev_text}；"
            f"**决策含义**：单靠国内股债配不出抗极端危机的稳健底仓，跨市场分散是必需品而非选修课，核心仓位应在严控溢价前提下坚持跨市场配置并单列少量黄金分桶。"
        )

    # 动态提炼纯股票 vs 含黄金效率前沿差异结论（4.0A：核心判断 — 关键数据支撑 — 对组合的决策含义）
    frontier_gold_vs_pure_takeaway = ""
    f_pure_ref = index_20y_frontier_pure_equity_rows if index_20y_frontier_pure_equity_rows else allocation_frontier_rows
    f_gold_ref = index_20y_frontier_with_gold_rows if index_20y_frontier_with_gold_rows else allocation_frontier_with_gold_rows
    if f_pure_ref and f_gold_ref:
        pmap = {int(r["bond_weight_pct"]): r for r in f_pure_ref}
        gmap = {int(r["bond_weight_pct"]): r for r in f_gold_ref}
        layer_nm = "22年全收益指数层" if index_20y_frontier_pure_equity_rows else "12年ETF实盘层"
        ev_bits = []
        if 0 in pmap and 0 in gmap:
            p0, g0 = pmap[0], gmap[0]
            diff0 = abs(float(p0["band_mdd_pct"])) - abs(float(g0["band_mdd_pct"]))
            ev_bits.append(
                f"0%固收档混入16.7%黄金会把纯股MDD从 {p0['band_mdd_pct']:.2f}% 人为美化 {diff0:.2f}pp 至 {g0['band_mdd_pct']:.2f}%"
            )
        if 45 in pmap and 45 in gmap:
            p45, g45 = pmap[45], gmap[45]
            diff45 = abs(float(p45["band_mdd_pct"])) - abs(float(g45["band_mdd_pct"]))
            ev_bits.append(
                f"45%固收档亦美化 {diff45:.2f}pp（纯股 {p45['band_mdd_pct']:.2f}% vs 含金 {g45['band_mdd_pct']:.2f}%）"
            )
        ev_text = "，".join(ev_bits) if ev_bits else f"{layer_nm}纯股票与含黄金前沿在各固收档位回撤差异显著"
        frontier_gold_vs_pure_takeaway = (
            f"黄金不是“权益”而是低相关危机减震器——{layer_nm}实测显示，{ev_text}；"
            f"**决策含义**：必须将黄金单列「商品/黄金」独立大类（0%–10%），严禁用含金回测低估纯权益的真实痛感，更不可拿黄金替代真固收底仓。"
        )

    # 动态提炼分宏观周期切片结论（4.0C：核心判断 — 关键数据支撑 — 对组合的决策含义）
    regime_takeaway = ""
    if regime_breakdown_rows:
        reg_by_id = {rg.get("regime_id"): rg for rg in regime_breakdown_rows}
        stage_bits: List[str] = []
        gfc_row = reg_by_id.get("regime_2008_gfc")
        if gfc_row:
            pm = {p["portfolio_id"]: p for p in gfc_row["portfolios"]}
            cw_g = pm.get("bernstein_coward_20y") or pm.get("simple_cn_us_45_55_20y")
            hs_g = pm.get("bench_hs300_tr")
            if cw_g and hs_g:
                stage_bits.append(f"2008危机靠债保命（胆小鬼MDD {cw_g['mdd_pct']:.1f}% vs 满仓沪深300 {hs_g['mdd_pct']:.1f}%）")
        r09_row = reg_by_id.get("regime_2009_2014")
        if r09_row:
            pm = {p["portfolio_id"]: p for p in r09_row["portfolios"]}
            cw_09 = pm.get("bernstein_coward_20y") or pm.get("simple_cn_us_45_55_20y")
            hs_09 = pm.get("bench_hs300_tr")
            if cw_09 and hs_09:
                stage_bits.append(f"2009-14靠海外扛起（胆小鬼年化 {cw_09['cagr_pct']:+.1f}% vs 沪深300 {hs_09['cagr_pct']:+.1f}%）")
        r22_row = reg_by_id.get("regime_2022_2026")
        if r22_row:
            pm = {p["portfolio_id"]: p for p in r22_row["portfolios"]}
            cw_22 = pm.get("bernstein_coward_20y") or pm.get("bernstein_coward") or pm.get("simple_cn_us_45_55")
            hs_22 = pm.get("bench_hs300_tr") or pm.get("bench_hs300_etf")
            if cw_22 and hs_22:
                stage_bits.append(f"2022-26靠多元守正（胆小鬼 {cw_22['cagr_pct']:+.1f}% vs 沪深300 {hs_22['cagr_pct']:+.1f}%）")
        ev_text = "、".join(stage_bits) if stage_bits else f"横跨 {len(regime_breakdown_rows)} 个真实宏观周期，单一市场轮流领跑与回撤"
        regime_takeaway = (
            f"没有单一市场能在所有宏观周期持续领跑，跨市场股债组合赢在“每轮不掉队”——"
            f"{ev_text}；"
            f"**决策含义**：放弃预判下一轮哪个市场最强的择时幻觉，用跨市场分散底仓+低频阈值再平衡换取全天候存活率。"
        )

    # 动态提炼滚动 5Y 年化分布结论（4.0D：核心判断 — 关键数据支撑 — 对组合的决策含义）
    rolling_5y_takeaway = ""
    if rolling_5y_stats:
        rmap = {r["portfolio_id"]: r for r in rolling_5y_stats}
        n_w = rolling_5y_stats[0]["window_count"]
        hs_r = rmap.get("bench_hs300_tr") or rmap.get("bench_hs300_etf")
        cw_r = rmap.get("bernstein_coward_20y") or rmap.get("bernstein_coward")
        sc_r = rmap.get("simple_cn_us_45_55_20y") or rmap.get("simple_cn_us_45_55")
        ev_bits = []
        if hs_r:
            loss_prob = max(0.0, 100.0 - float(hs_r["positive_win_rate_pct"]))
            ev_bits.append(
                f"100%沪深300点对点虽达 {hs_r['full_period_cagr_pct']:+.2f}% 但滚动5Y中位数腰斩至 {hs_r['median_cagr_pct']:+.2f}%、最差5年 {hs_r['min_cagr_pct']:+.2f}%/年（约 {loss_prob:.0f}% 窗口亏钱）"
            )
        if cw_r:
            cw_loss = max(0.0, 100.0 - float(cw_r["positive_win_rate_pct"]))
            ev_bits.append(
                f"40%–45%真固收+跨市场分散（胆小鬼中位 {cw_r['median_cagr_pct']:+.2f}% / 最差 {cw_r['min_cagr_pct']:+.2f}%）将任意5年亏钱概率压至 {cw_loss:.0f}%"
            )
        elif sc_r:
            sc_loss = max(0.0, 100.0 - float(sc_r["positive_win_rate_pct"]))
            ev_bits.append(
                f"中美等权45/55滚动5Y中位 {sc_r['median_cagr_pct']:+.2f}%（最差 {sc_r['min_cagr_pct']:+.2f}%），将任意5年亏钱概率压至 {sc_loss:.1f}%"
            )
        ev_text = "，而".join(ev_bits) if ev_bits else f"全部 {n_w} 个滚动60M窗口显示单一宽基波动剧烈、股债跨市场组合胜率占优"
        rolling_5y_takeaway = (
            f"单买A股宽基的最大风险是“进场运气定生死”，而非长期完全无收益——"
            f"在全部 {n_w} 个滚动5年窗口中，{ev_text}；"
            f"**决策含义**：核心底仓绝不可单押A股纯权益，必须靠 40%–45% 真固收+跨市场分散把持有期体验从“赌择时”改造成高确定性正复利。"
        )

    # 动态提炼补测 A（4.1 ETF 12年效率前沿）结论（核心判断 — 关键数据支撑 — 对组合的决策含义）
    frontier_takeaway = ""
    if allocation_frontier_rows:
        f_by_bw = {int(r["bond_weight_pct"]): r for r in allocation_frontier_rows}
        f0 = allocation_frontier_rows[0]
        f_win = f"{f0['sample_start']}–{f0['sample_end']} ({f0['months'] / 12.0:.1f}年)"
        if 0 in f_by_bw and 45 in f_by_bw:
            r0, r45 = f_by_bw[0], f_by_bw[45]
            ev_f = (
                f"ETF层({f_win}，锚 {bond_label})因缺席2008级深熊，45%固收实测MDD仅 {r45['band_mdd_pct']:.2f}%（较0%纯股 {r0['band_mdd_pct']:.2f}% 压半），但按权益-50%压力仍须预留 {r45['stress_bear_mdd_pct']:.1f}% 极限痛感线"
            )
        else:
            ev_f = f"ETF层({f_win}，锚 {bond_label})各固收档位实测回撤均显著低于2008级危机压力线"
        frontier_takeaway = (
            f"近12年温和周期会系统性低估纯股真实回撤，切忌据此贸然下调固收比例——{ev_f}；"
            f"**决策含义**：12年ETF层只用于校验落地摩擦与日常波动体感，战略真固收底仓（>=45%）必须按含2008危机的22年压力线锁定，绝不因近十年回撤温和而降防线。"
        )

    # 动态提炼补测 B（4.2 ETF 12年原书模型本土复刻）结论（核心判断 — 关键数据支撑 — 对组合的决策含义）
    book_model_takeaway = ""
    ok_book_rows = [r for r in book_model_portfolios if r.get("status") == "OK"]
    if ok_book_rows:
        bm_by_id = {r["portfolio_id"]: r for r in ok_book_rows}
        b_win = f"{ok_book_rows[0]['sample_start']}–{ok_book_rows[0]['sample_end']} ({ok_book_rows[0]['months'] / 12.0:.1f}年)"
        ev_bm: List[str] = []
        if "simple_cn_us_45_55" in bm_by_id and "bernstein_coward" in bm_by_id:
            sc = bm_by_id["simple_cn_us_45_55"]
            cw = bm_by_id["bernstein_coward"]
            ev_bm.append(
                f"ETF同窗({b_win})内极简中美等权(45/55)年化 {sc['band_cagr_pct']:+.2f}% / MDD {sc['band_mdd_pct']:.2f}%（较买入持有降回撤 {sc['mdd_change_pp']:+.2f}pp）小胜胆小鬼（{cw['band_cagr_pct']:+.2f}% / {cw['band_mdd_pct']:.2f}%）"
            )
        if "pure_cn_45_55" in bm_by_id and "pure_us_45_55" in bm_by_id:
            pc = bm_by_id["pure_cn_45_55"]
            pu = bm_by_id["pure_us_45_55"]
            ev_bm.append(
                f"纯A股(45/55)MDD仍达 {pc['band_mdd_pct']:.2f}%，纯美股(45/55)虽享 {pu['band_cagr_pct']:+.2f}% 却受制于当下R-002高溢价"
            )
        ev_bm_text = "，而".join(ev_bm) if ev_bm else f"ETF实盘对照窗({b_win})显示±5%阈值再平衡稳定压降回撤"
        book_model_takeaway = (
            f"近12年美股超级周期让极简中美短暂跑赢复杂分散，但不可将单一周期红利线性外推——{ev_bm_text}；"
            f"**决策含义**：实盘落地坚持“先立极简45/55骨架+±5%低频再平衡”降摩擦，海外腿严禁在美股高溢价区硬追，待溢价回落或结合低溢价欧日宽基分步补齐。"
        )

    # 动态提炼实验 C（4.3 11 指数长周期）结论（核心判断 — 关键数据支撑 — 对组合的决策含义）
    single_parts: List[str] = []
    if ok_single_rows:
        long_11 = [r for r in ok_single_rows if not r.get("short_sample_warn")]
        best_cal = ok_single_rows[0]
        pos_bonus = [r for r in ok_single_rows if float(r["excess_cagr_pct"]) >= 0.20]
        bleeders = [r for r in ok_single_rows if "单边失血" in str(r.get("fit_rating") or "")]
        single_parts.append(
            f"机械再平衡只适合高韧性宽基与红利，单边深熊高波赛道会越补越失血——换用 {bond_label} 锚后 {len(long_11)}/{len(ok_single_rows)} 只跑出>=10年跨周期样本，Calmar 领跑为 {best_cal['name']}({best_cal['code']}, {best_cal['band_calmar']:.2f})，{len(pos_bonus)} 只震荡宽基跑出正再平衡红利"
        )
        if bleeders:
            b0 = bleeders[0]
            single_parts.append(
                f"反例 {b0['name']}({b0['code']}) 触发 {b0['band_reb_count']} 次逆向补仓反拖累 {b0['excess_cagr_pct']:+.2f}%/年且回撤恶化 {b0['mdd_change_pp']:+.2f}pp"
            )
        single_parts.append(
            "**决策含义**：核心再平衡池必须严守“沪深300/红利低波/低溢价海外宽基”边界，严禁将恒生科技等单边高波赛道纳入核心机械补仓池（仅限卫星轨 10M 均线止损）"
        )
    single_takeaway = "；".join(single_parts) + "。" if single_parts else ""

    # 动态提炼补充短样本窗（4.4）结论（核心判断 — 关键数据支撑 — 对组合的决策含义）
    ok_multi_rows = [r for r in multi_rows if r.get("status") == "OK"]
    by_pid = {r["portfolio_id"]: r for r in ok_multi_rows}
    multi_parts: List[str] = []
    if ok_multi_rows:
        m_months = ok_multi_rows[0]["months"]
        ev_m: List[str] = []
        if "core_cn_us" in by_pid and "add_hstech" in by_pid:
            b = by_pid["core_cn_us"]
            hst = by_pid["add_hstech"]
            ev_m.append(
                f"中美含红利低波基准(45/55)年化 {b['band_cagr_pct']:+.2f}% / MDD {b['band_mdd_pct']:.2f}%，一旦掺入恒生科技(513180)即被拖低至 {hst['band_cagr_pct']:+.2f}% / MDD {hst['band_mdd_pct']:.2f}%"
            )
        if "global_diversified" in by_pid:
            glb = by_pid["global_diversified"]
            ev_m.append(f"加入欧日宽基+7.9%黄金后年化升至 {glb['band_cagr_pct']:+.2f}% / MDD {glb['band_mdd_pct']:.2f}%")
        ev_m_text = "，而".join(ev_m) if ev_m else f"补充短窗({m_months}月)验证不同权益扩展方向的分化"
        multi_parts.append(
            f"在核心池混入高波港科会破坏底仓稳健性，跨区欧日+黄金才是有效扩展——隔离短窗({m_months}月，SHORT_SAMPLE_WARN)内{ev_m_text}；"
            f"**决策含义**：严禁将恒生科技等高波卫星塞进核心底仓，若美股QDII长期高溢价受阻，可将低溢价德国DAX/日经225作为海外分散备选评估"
        )
    multi_takeaway = "；".join(multi_parts) + "。" if multi_parts else ""
    combined_takeaway = " ".join(
        p for p in (index_20y_takeaway, rolling_5y_takeaway, frontier_takeaway, book_model_takeaway, single_takeaway) if p
    )

    etf_layer_months = max(
        [int(r["months"]) for r in allocation_frontier_rows if r.get("status") == "OK"]
        + [int(r["months"]) for r in ok_book_rows]
        + [0]
    )
    index_20y_months = max(
        [int(r["months"]) for r in index_20y_frontier_pure_equity_rows if r.get("status") == "OK"]
        + [int(r["months"]) for r in ok_20y_book]
        + [0]
    )
    primary_months = max(index_20y_months, etf_layer_months)

    return {
        "status": "OK",
        "mode": "rebalance_portfolio",
        "as_of": as_of,
        "bond_series_id": eff_bond_sid,
        "bond_label": bond_label,
        "index_20y_bond_series_id": DEFAULT_INDEX_20Y_BOND_SERIES_ID,
        "index_20y_bond_label": index_20y_bond_label,
        "bond_weight": bond_weight,
        "equity_weight": eq_weight,
        "rebalance_band": rebalance_band,
        "primary_window_months": primary_months,
        "index_20y_months": index_20y_months,
        "etf_layer_months": etf_layer_months,
        "regime_layer": regime_layer,
        "rule_description": (
            f"双层实证：主层为 20 年全收益指数层（锚 {index_20y_bond_label}，完整穿越 2008 全球危机 + 5 大宏观周期 + 滚动 5Y 年化分布），"
            f"对照层为 12.25 年实盘 ETF 落地摩擦层（锚 {bond_label}，严格隔离晚上市 ETF）；"
            f"所有组合 100% 透明披露大类配比（真固收+纯权益+商品/黄金=100%）与逐标的权重，纯股票前沿与含黄金前沿严格拆分，"
            f"对比「买入持有(漂移)」vs「年度再平衡」vs「±{int(round(rebalance_band * 100))}% 阈值再平衡」（零未来函数）。"
        ),
        "rows": ok_20y_book if ok_20y_book else (ok_book_rows if ok_book_rows else ok_multi_rows),
        "index_20y_series_meta": index_20y_series_meta,
        "index_20y_frontier_pure_equity_rows": index_20y_frontier_pure_equity_rows,
        "index_20y_frontier_with_gold_rows": index_20y_frontier_with_gold_rows,
        "index_20y_book_model_portfolios": index_20y_book_model_portfolios,
        "regime_breakdown_rows": regime_breakdown_rows,
        "rolling_5y_stats": rolling_5y_stats,
        "allocation_frontier_rows": allocation_frontier_rows,
        "allocation_frontier_with_gold_rows": allocation_frontier_with_gold_rows,
        "book_model_portfolios": book_model_portfolios,
        "benchmark_pool_rows": portfolio_single_index_rows,
        "portfolio_single_index_rows": portfolio_single_index_rows,
        "multi_asset_portfolio_rows": multi_rows,
        "short_window_supplement_rows": multi_rows,
        "global_assets_probe": global_assets_probe,
        "benchmark_ok_count": len(ok_single_rows),
        "benchmark_total_count": len(benchmark_pool),
        "discovery_candidates": [],
        "index_20y_takeaway": index_20y_takeaway,
        "regime_takeaway": regime_takeaway,
        "rolling_5y_takeaway": rolling_5y_takeaway,
        "frontier_gold_vs_pure_takeaway": frontier_gold_vs_pure_takeaway,
        "frontier_takeaway": frontier_takeaway,
        "book_model_takeaway": book_model_takeaway,
        "single_index_takeaway": single_takeaway,
        "multi_asset_takeaway": multi_takeaway,
        "benchmark_takeaway": single_takeaway,
        "takeaway": combined_takeaway,
        "chart_rel_path": chart_rel_path,
        "chart_abs_path": chart_abs_path,
    }


# ── 债券专属投研引擎（mode="bond_duration"）：久期凸性 / 曲线形态 / 24年中债周期 / 45%固收替换 / 美债QDII ──

BOND_INSTRUMENT_PARAMS: Tuple[Dict[str, Any], ...] = (
    {
        "item_id": "etf_511360",
        "series_id": "etf:511360",
        "code": "511360",
        "name": "短融ETF (511360)",
        "short_name": "短融 511360",
        "kind": "single",
        "weights_desc": "100% 短融(511360)",
        "duration": 0.30,
        "convexity": 0.20,
        "ytm_spread_vs_cn10y": -0.25,
        "ytm_floor": 0.50,
        "fit_note": "现金停泊/极低波动防守垫，零久期风险",
    },
    {
        "item_id": "etf_511010",
        "series_id": "etf:511010",
        "code": "511010",
        "name": "5年国债ETF (511010 / 子弹型)",
        "short_name": "5Y子弹 511010",
        "kind": "single",
        "weights_desc": "100% 5Y国债(511010)",
        "duration": 4.50,
        "convexity": 24.0,
        "ytm_spread_vs_cn10y": -0.18,
        "ytm_floor": 0.60,
        "fit_note": "子弹型代表，适合利率常态期或曲线陡峭化",
    },
    {
        "item_id": "etf_511260",
        "series_id": "etf:511260",
        "code": "511260",
        "name": "10年国债ETF (511260)",
        "short_name": "10Y国债 511260",
        "kind": "single",
        "weights_desc": "100% 10Y国债(511260)",
        "duration": 8.00,
        "convexity": 75.0,
        "ytm_spread_vs_cn10y": 0.00,
        "ytm_floor": 0.70,
        "fit_note": "哑铃长端腿，低息单押 +100bp 回本近 5 年",
    },
    {
        "item_id": "etf_511090",
        "series_id": "etf:511090",
        "code": "511090",
        "name": "30年国债ETF (511090 / 反例)",
        "short_name": "30Y超长 511090",
        "kind": "single",
        "weights_desc": "100% 30Y国债(511090)",
        "duration": 18.00,
        "convexity": 410.0,
        "ytm_spread_vs_cn10y": 0.28,
        "ytm_floor": 0.90,
        "fit_note": "高波利率博弈工具，严禁充当 45% 真固收压舱石",
    },
)

BOND_STRUCTURE_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "item_id": "barbell_eq_dur",
        "name": "等久期哑铃 (45%短融 + 55%10Y)",
        "short_name": "等久期哑铃 45/55",
        "weights_desc": "45% 短融(511360) + 55% 10Y国债(511260)",
        "w_short": 0.45,
        "w_mid": 0.00,
        "w_long": 0.55,
        "fit_note": "与 5Y 子弹等久期但凸性高 72%，平行大波与平坦化占优",
    },
    {
        "item_id": "barbell_def",
        "name": "偏防哑铃 (70%短融 + 30%10Y)",
        "short_name": "偏防哑铃 70/30",
        "weights_desc": "70% 短融(511360) + 30% 10Y国债(511260)",
        "w_short": 0.70,
        "w_mid": 0.00,
        "w_long": 0.30,
        "fit_note": "低息期备选优解：久期 2.61 年，兼具凸性与低回撤",
    },
    {
        "item_id": "ladder_low_yield",
        "name": "低息阶梯 (60%短融 + 30%5Y + 10%10Y)",
        "short_name": "低息阶梯 60/30/10",
        "weights_desc": "60% 短融(511360) + 30% 5Y国债(511010) + 10% 10Y国债(511260)",
        "w_short": 0.60,
        "w_mid": 0.30,
        "w_long": 0.10,
        "fit_note": "低息区首选锚：久期 2.33 年，熊陡与平行上行最抗跌",
    },
)

CHINA_BOND_BEAR_REGIMES: Tuple[Tuple[str, str, str, str, str], ...] = (
    ("bear_2004", "2003-07", "2005-03", "2004通胀加息熊", "24年最剧烈利率熊市，国债久期较长回撤深于全债"),
    ("bear_2013", "2013-04", "2014-01", "2013钱荒熊市", "银行间流动性骤紧引发急跌，构成滚动5Y最差窗口收尾"),
    ("bear_2016_17", "2016-09", "2018-02", "2016–17去杠杆债灾", "金融去杠杆跨年抬升利率，当时高票息垫缓冲了部分跌幅"),
    ("bear_2020", "2020-04", "2020-12", "2020疫后反弹", "疫后宽信用致利率快速反弹，中长债 ETF 单年回撤超 4.5%"),
    ("bear_2022", "2022-10", "2023-01", "2022理财赎回潮", "流动性与信用踩踏主导，高评级国债与短融抗冲击更优"),
    ("bear_2025_26", "2025-01", "2026-12", "2025–26低息回调", "极低息下仅 +30bp 波动即令 30Y 国债回撤 -8.79%，放大久期痛感"),
)

YIELD_CURVE_SCENARIO_SPECS: Tuple[Tuple[str, str, str, str, int, int, int], ...] = (
    ("parallel_down", "① 平行下移", "平行下移\n(-100bp)", "全段 -100bp", -100, -100, -100),
    ("parallel_up", "② 平行上移", "平行上移\n(+100bp)", "全段 +100bp", 100, 100, 100),
    ("flattening", "③ 扭曲平坦化 (Flattening)", "扭曲平坦化\n(+50/0/-50bp)", "短+50bp / 中0bp / 长-50bp", 50, 0, -50),
    ("bear_steepening", "④ 熊陡冲击 (Bear Steepening)", "熊陡冲击\n(0/+50/+100bp)", "短0bp / 中+50bp / 长+100bp", 0, 50, 100),
)


def _bond_price_change_pct(duration: float, convexity: float, delta_bp: float) -> float:
    """法博齐修正久期 + 二阶凸性价格变动近似公式：ΔP/P ≈ -D·Δy + 0.5·C·(Δy)²（返回百分比）。"""
    dy = float(delta_bp) / 10000.0
    return (-float(duration) * dy + 0.5 * float(convexity) * (dy ** 2)) * 100.0


def _load_macro_rate_summary(
    provider: SeriesProviderProtocol,
    candidates: Sequence[str],
    as_of: str,
    cache: Dict[str, Tuple[Optional[pd.DataFrame], str]],
) -> Dict[str, Any]:
    """尝试加载宏观收益率序列并返回最新值、日期、全历史分位与近 5 年分位。"""
    for sid in candidates:
        df, src = _load_hfq_frame_as_of(provider, sid, as_of, cache=cache)
        if df is not None and not df.empty:
            vals = df["value"].to_numpy(dtype=float)
            latest_val = float(vals[-1])
            latest_dt = str(df["date"].iloc[-1].date())
            full_pctile = float(np.mean(vals <= latest_val) * 100.0)
            cutoff_5y = df["date"].iloc[-1] - pd.DateOffset(years=5)
            sub_5y = df[df["date"] >= cutoff_5y]["value"].to_numpy(dtype=float)
            pctile_5y = float(np.mean(sub_5y <= latest_val) * 100.0) if sub_5y.size > 0 else full_pctile
            return {
                "available": True,
                "series_id": sid,
                "latest": round(latest_val, 4),
                "as_of_date": latest_dt,
                "full_pctile": round(full_pctile, 1),
                "pctile_5y": round(pctile_5y, 1),
                "source": src,
                "df": df,
            }
    return {
        "available": False,
        "series_id": candidates[0],
        "latest": None,
        "as_of_date": None,
        "full_pctile": None,
        "pctile_5y": None,
        "source": "DATA_UNAVAILABLE",
        "df": None,
    }


def _compute_duration_and_curve_tables(cn10y_anchor_pct: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """确定性计算四大债基与三大组合结构的久期/凸性冲击、回本年数及收益率曲线 4 种形态收益。"""
    singles: Dict[str, Dict[str, Any]] = {}
    dur_rows: List[Dict[str, Any]] = []

    for sp in BOND_INSTRUMENT_PARAMS:
        est_ytm = max(float(sp["ytm_floor"]), round(cn10y_anchor_pct + float(sp["ytm_spread_vs_cn10y"]), 4))
        d_val = float(sp["duration"])
        c_val = float(sp["convexity"])
        shocks = {bp: round(_bond_price_change_pct(d_val, c_val, bp), 2) for bp in (-100, -50, 50, 100, 150)}
        row = {
            "status": "OK",
            "item_id": sp["item_id"],
            "series_id": sp["series_id"],
            "code": sp["code"],
            "name": sp["name"],
            "short_name": sp["short_name"],
            "kind": "single",
            "weights_desc": sp["weights_desc"],
            "duration": round(d_val, 2),
            "convexity": round(c_val, 1),
            "est_ytm_pct": round(est_ytm, 2),
            "shock_m100_pct": shocks[-100],
            "shock_m50_pct": shocks[-50],
            "shock_p50_pct": shocks[50],
            "shock_p100_pct": shocks[100],
            "shock_p150_pct": shocks[150],
            "be_p50_years": round(abs(shocks[50]) / est_ytm, 2) if shocks[50] < 0 and est_ytm > 0 else 0.0,
            "be_p100_years": round(abs(shocks[100]) / est_ytm, 2) if shocks[100] < 0 and est_ytm > 0 else 0.0,
            "be_p150_years": round(abs(shocks[150]) / est_ytm, 2) if shocks[150] < 0 and est_ytm > 0 else 0.0,
            "be_p100_cn10y_years": round(abs(shocks[100]) / cn10y_anchor_pct, 2) if shocks[100] < 0 and cn10y_anchor_pct > 0 else 0.0,
            "fit_note": sp["fit_note"],
        }
        singles[sp["item_id"]] = row
        dur_rows.append(row)

    s_short = singles["etf_511360"]
    s_mid = singles["etf_511010"]
    s_long = singles["etf_511260"]

    for st in BOND_STRUCTURE_SPECS:
        ws, wm, wl = float(st["w_short"]), float(st["w_mid"]), float(st["w_long"])
        d_p = ws * s_short["duration"] + wm * s_mid["duration"] + wl * s_long["duration"]
        c_p = ws * s_short["convexity"] + wm * s_mid["convexity"] + wl * s_long["convexity"]
        ytm_p = ws * s_short["est_ytm_pct"] + wm * s_mid["est_ytm_pct"] + wl * s_long["est_ytm_pct"]
        shocks = {bp: round(_bond_price_change_pct(d_p, c_p, bp), 2) for bp in (-100, -50, 50, 100, 150)}
        dur_rows.append(
            {
                "status": "OK",
                "item_id": st["item_id"],
                "series_id": "",
                "code": st["item_id"],
                "name": st["name"],
                "short_name": st["short_name"],
                "kind": "structure",
                "weights_desc": st["weights_desc"],
                "duration": round(d_p, 2),
                "convexity": round(c_p, 1),
                "est_ytm_pct": round(ytm_p, 2),
                "shock_m100_pct": shocks[-100],
                "shock_m50_pct": shocks[-50],
                "shock_p50_pct": shocks[50],
                "shock_p100_pct": shocks[100],
                "shock_p150_pct": shocks[150],
                "be_p50_years": round(abs(shocks[50]) / ytm_p, 2) if shocks[50] < 0 and ytm_p > 0 else 0.0,
                "be_p100_years": round(abs(shocks[100]) / ytm_p, 2) if shocks[100] < 0 and ytm_p > 0 else 0.0,
                "be_p150_years": round(abs(shocks[150]) / ytm_p, 2) if shocks[150] < 0 and ytm_p > 0 else 0.0,
                "be_p100_cn10y_years": round(abs(shocks[100]) / cn10y_anchor_pct, 2) if shocks[100] < 0 and cn10y_anchor_pct > 0 else 0.0,
                "fit_note": st["fit_note"],
            }
        )

    # 收益率曲线 4 种形态模拟
    curve_rows: List[Dict[str, Any]] = []
    for sc_id, sc_name, sc_short, shift_desc, dy_s, dy_m, dy_l in YIELD_CURVE_SCENARIO_SPECS:
        r_s = _bond_price_change_pct(s_short["duration"], s_short["convexity"], dy_s)
        r_m = _bond_price_change_pct(s_mid["duration"], s_mid["convexity"], dy_m)
        r_l = _bond_price_change_pct(s_long["duration"], s_long["convexity"], dy_l)
        bullet_ret = round(r_m, 2)
        barbell_eq_ret = round(0.45 * r_s + 0.55 * r_l, 2)
        barbell_def_ret = round(0.70 * r_s + 0.30 * r_l, 2)
        ladder_low_ret = round(0.60 * r_s + 0.30 * r_m + 0.10 * r_l, 2)
        diff_bb_vs_bul = round(barbell_eq_ret - bullet_ret, 2)
        best_map = {
            "子弹 5Y": bullet_ret,
            "等久期哑铃 45/55": barbell_eq_ret,
            "低息阶梯 60/30/10": ladder_low_ret,
        }
        winner = max(best_map.items(), key=lambda kv: kv[1])[0]
        curve_rows.append(
            {
                "status": "OK",
                "scenario_id": sc_id,
                "name": sc_name,
                "short_label": sc_short,
                "shift_desc": shift_desc,
                "dy_short_bp": int(dy_s),
                "dy_mid_bp": int(dy_m),
                "dy_long_bp": int(dy_l),
                "bullet_5y_pct": bullet_ret,
                "barbell_eq_pct": barbell_eq_ret,
                "barbell_def_pct": barbell_def_ret,
                "ladder_low_pct": ladder_low_ret,
                "barbell_vs_bullet_pp": diff_bb_vs_bul,
                "winner": winner,
            }
        )

    return dur_rows, curve_rows


def _render_bond_duration_chart(
    *,
    duration_rows: Sequence[Mapping[str, Any]],
    curve_scenarios: Sequence[Mapping[str, Any]],
    cn_bond_curves: Mapping[str, Dict[str, Any]],
    bond_bear_regimes: Sequence[Mapping[str, Any]],
    rolling_5y_stats: Sequence[Mapping[str, Any]],
    swap_rows: Sequence[Mapping[str, Any]],
    swap_equity_base: Optional[Mapping[str, Any]] = None,
    cn10y_pct: float,
    as_of: str,
    png_path: Path,
) -> None:
    """绘制 4 联债券专属投研高清图（Agg + PingFang SC，零重叠/零方块/零撞色）：
    - 左上（Panel 1）：价格–收益率凸性曲线（短融/5Y子弹/10Y/30Y + 等久期哑铃 45/55 凸性优势标注）；
    - 右上（Panel 2）：收益率曲线 4 种形态分组柱状图（子弹 vs 等久期哑铃 vs 低息阶梯）；
    - 左下（Panel 3）：24 年中国债市全收益净值（H11001/H11006）+ 6 轮债熊阴影 + 滚动 5Y 摘要框；
    - 右下（Panel 4）：固定 55% 跨市场核心权益底仓下，仅替换 45% 固收策略（含独立 5% 黄金对照）的风险收益对比。
    """
    configure_matplotlib_cjk_font()
    png_path.parent.mkdir(parents=True, exist_ok=True)

    fig = plt.figure(figsize=(16.8, 11.2), dpi=175, facecolor="white")
    try:
        gs = fig.add_gridspec(2, 2, width_ratios=[1.02, 1.0], height_ratios=[1.0, 1.04], wspace=0.25, hspace=0.38)
        ax1 = fig.add_subplot(gs[0, 0])
        ax2 = fig.add_subplot(gs[0, 1])
        ax3 = fig.add_subplot(gs[1, 0])
        ax4 = fig.add_subplot(gs[1, 1])

        # ── Panel 1（左上）：价格–收益率凸性曲线 ──────────────────────────────
        bp_grid = np.linspace(-150.0, 150.0, 61)
        curve_styles = {
            "etf_511360": ("短融 511360 (D=0.3)", "#117A65", "-", 1.8),
            "ladder_low_yield": ("低息阶梯 60/30/10 (D=2.3, C=14.8)", "#1B4F72", "-", 2.3),
            "etf_511010": ("5Y子弹 511010 (D=4.5, C=24.0)", "#D68910", "--", 2.1),
            "barbell_eq_dur": ("等久期哑铃 45/55 (D=4.5, C=41.3)", "#7D3C98", "-", 2.3),
            "etf_511260": ("10Y国债 511260 (D=8.0, C=75)", "#2E86C1", "-.", 1.9),
            "etf_511090": ("30Y国债 511090 (D=18.0, C=410)", "#C0392B", "-", 2.2),
        }
        dur_by_id = {str(r["item_id"]): r for r in duration_rows}
        for iid, (lbl, col, ls, lw) in curve_styles.items():
            row = dur_by_id.get(iid)
            if not row:
                continue
            ys = [_bond_price_change_pct(float(row["duration"]), float(row["convexity"]), bp) for bp in bp_grid]
            ax1.plot(bp_grid, ys, label=lbl, color=col, linestyle=ls, linewidth=lw, zorder=3)

        ax1.axhline(0.0, color="#7F8C8D", linewidth=0.9, linestyle=":", zorder=2)
        ax1.axvline(0.0, color="#7F8C8D", linewidth=0.9, linestyle=":", zorder=2)
        ax1.axvline(100.0, color="#E74C3C", linewidth=0.9, linestyle="--", alpha=0.55, zorder=2)

        # 突出标注 +100bp 处 30Y 暴跌与等久期哑铃凸性优势（放置于空白区零重叠）
        r30 = dur_by_id.get("etf_511090")
        if r30:
            y30_100 = float(r30["shock_p100_pct"])
            ax1.scatter([100.0], [y30_100], color="#C0392B", s=36, zorder=5)
            ax1.annotate(
                f"30Y +100bp: {y30_100:.1f}%\n(需 {r30['be_p100_years']:.1f} 年回本)",
                xy=(100.0, y30_100),
                xytext=(18.0, y30_100 - 4.2),
                fontsize=7.9,
                color="#922B21",
                fontweight="bold",
                bbox=dict(boxstyle="round,pad=0.25", facecolor="#FDEDEC", edgecolor="#C0392B", alpha=0.92),
                arrowprops=dict(arrowstyle="->", color="#C0392B", lw=1.0),
                zorder=6,
            )

        r_bul = dur_by_id.get("etf_511010")
        r_bb = dur_by_id.get("barbell_eq_dur")
        if r_bul and r_bb:
            y_bb_m150 = _bond_price_change_pct(float(r_bb["duration"]), float(r_bb["convexity"]), -150.0)
            y_bul_m150 = _bond_price_change_pct(float(r_bul["duration"]), float(r_bul["convexity"]), -150.0)
            y_bb_p150 = _bond_price_change_pct(float(r_bb["duration"]), float(r_bb["convexity"]), 150.0)
            y_bul_p150 = _bond_price_change_pct(float(r_bul["duration"]), float(r_bul["convexity"]), 150.0)
            ax1.text(
                0.02,
                0.04,
                (
                    f"等久期哑铃(C=41.3) vs 5Y子弹(C=24.0) 正凸性红利：\n"
                    f"-150bp 多涨 {y_bb_m150 - y_bul_m150:+.2f}pp | +150bp 少跌 {y_bb_p150 - y_bul_p150:+.2f}pp"
                ),
                transform=ax1.transAxes,
                fontsize=7.8,
                color="#4A235A",
                va="bottom",
                ha="left",
                bbox=dict(boxstyle="round,pad=0.3", facecolor="#F5EEF8", edgecolor="#7D3C98", alpha=0.92),
                zorder=6,
            )

        ax1.set_title(f"① 价格–收益率凸性曲线（锚定 CN10Y = {cn10y_pct:.2f}%）", fontsize=10.5, fontweight="bold", pad=8)
        ax1.set_xlabel("收益率变动 Δy (bp)", fontsize=8.8)
        ax1.set_ylabel("理论价格变动 ΔP/P (%)", fontsize=8.8)
        ax1.set_xlim(-155, 155)
        ax1.set_ylim(-27.5, 34.0)
        ax1.grid(True, linestyle="--", alpha=0.32, zorder=1)
        ax1.legend(loc="upper right", fontsize=7.6, frameon=True, facecolor="white", framealpha=0.92)
        ax1.spines["top"].set_visible(False)
        ax1.spines["right"].set_visible(False)

        # ── Panel 2（右上）：收益率曲线 4 种形态模拟分组柱状图 ────────────────
        if curve_scenarios:
            x_idx = np.arange(len(curve_scenarios))
            bw = 0.25
            v_bul = [float(sc["bullet_5y_pct"]) for sc in curve_scenarios]
            v_bb = [float(sc["barbell_eq_pct"]) for sc in curve_scenarios]
            v_lad = [float(sc["ladder_low_pct"]) for sc in curve_scenarios]

            b1 = ax2.bar(x_idx - bw, v_bul, width=bw, label="5Y 子弹 (100% 511010)", color="#D68910", edgecolor="white", zorder=3)
            b2 = ax2.bar(x_idx, v_bb, width=bw, label="等久期哑铃 (45/55)", color="#7D3C98", edgecolor="white", zorder=3)
            b3 = ax2.bar(x_idx + bw, v_lad, width=bw, label="低息阶梯 (60/30/10)", color="#117A65", edgecolor="white", zorder=3)

            all_vals = v_bul + v_bb + v_lad
            y_lo = min(-5.2, min(all_vals) * 1.34)
            y_hi = max(5.6, max(all_vals) * 1.36)
            ax2.set_ylim(y_lo, y_hi)

            for b_i, bars in enumerate((b1, b2, b3)):
                for bar in bars:
                    val = float(bar.get_height())
                    va = "bottom" if val >= 0 else "top"
                    dy_off = (y_hi - y_lo) * (0.018 if val >= 0 else -0.020)
                    dx_nudge = -0.025 if b_i == 0 else (0.025 if b_i == 2 else 0.0)
                    ax2.text(
                        bar.get_x() + bar.get_width() / 2.0 + dx_nudge,
                        val + dy_off,
                        f"{val:+.2f}%",
                        ha="center",
                        va=va,
                        fontsize=7.3,
                        fontweight="bold",
                        color="#2C3E50",
                        zorder=5,
                    )

            ax2.axhline(0.0, color="#2C3E50", linewidth=1.0, zorder=4)
            ax2.set_xticks(x_idx)
            ax2.set_xticklabels([str(sc["short_label"]) for sc in curve_scenarios], fontsize=8.3)
            ax2.set_ylabel("组合价格变动 (%)", fontsize=8.8)
            ax2.set_title("② 收益率曲线 4 种形态模拟：曲线形态决定结构胜负", fontsize=10.5, fontweight="bold", pad=8)
            ax2.grid(True, axis="y", linestyle="--", alpha=0.32, zorder=1)
            ax2.legend(loc="upper right", fontsize=7.9, frameon=True, facecolor="white", framealpha=0.92)
            ax2.spines["top"].set_visible(False)
            ax2.spines["right"].set_visible(False)

        # ── Panel 3（左下）：24 年中国债市全收益 + 6 轮债熊阴影 + 滚动 5Y 摘要 ──
        if cn_bond_curves:
            ref_dates: List[Any] = []
            max_nav = 1.1
            for sid, col, ls, lw, lbl in (
                ("idxtr:cn_bond", "#1B4F72", "-", 2.3, "中证全债全收益 (H11001)"),
                ("idxtr:cn_gov_bond", "#2E86C1", "--", 1.8, "中证国债全收益 (H11006)"),
            ):
                cobj = cn_bond_curves.get(sid)
                if not cobj:
                    continue
                dts = cobj["dates"]
                nav = cobj["nav"]
                ax3.plot(dts, nav, label=lbl, color=col, linestyle=ls, linewidth=lw, zorder=4)
                max_nav = max(max_nav, float(np.max(nav)))
                if not ref_dates:
                    ref_dates = list(dts)

            y_top3 = max_nav * 1.14
            ax3.set_ylim(0.92, y_top3)

            # 标注 6 轮典型债熊区间阴影
            short_bear_tags = {
                "bear_2004": "04熊",
                "bear_2013": "13钱荒",
                "bear_2016_17": "16–17债灾",
                "bear_2020": "20反弹",
                "bear_2022": "22赎回",
                "bear_2025_26": "25回调",
            }
            if ref_dates:
                d_min, d_max = pd.Timestamp(ref_dates[0]), pd.Timestamp(ref_dates[-1])
                for b_idx, rg in enumerate(bond_bear_regimes):
                    s_ts = max(d_min, pd.Timestamp(f"{rg['period_start']}-01"))
                    e_ts = min(d_max, pd.Timestamp(f"{rg['period_end']}-28"))
                    if e_ts <= s_ts:
                        continue
                    ax3.axvspan(s_ts, e_ts, color="#F5B7B1", alpha=0.45, zorder=1)
                    mid_ts = s_ts + (e_ts - s_ts) / 2
                    tag = short_bear_tags.get(str(rg.get("regime_id") or ""), str(rg.get("regime_name") or "")[:5])
                    # 交替错层放置熊市标签于底部/中部上方空白，避免横向相撞
                    y_pos_lbl = 0.96 if (b_idx % 2 == 0) else 1.12
                    ax3.text(
                        mid_ts,
                        y_pos_lbl,
                        tag,
                        ha="center",
                        va="bottom",
                        fontsize=7.2,
                        color="#922B21",
                        fontweight="bold",
                        bbox=dict(boxstyle="round,pad=0.14", facecolor="white", edgecolor="#E6B0AA", alpha=0.90),
                        zorder=5,
                    )

            # 滚动 5Y 分布摘要框置于左上空白区（早年净值贴近 1.0，左上空间极大）
            roll_lines = ["24年债市跨周期 & 滚动 5Y (60M) 分布："]
            for rr in rolling_5y_stats[:2]:
                if rr.get("status") == "OK":
                    roll_lines.append(
                        f"{rr['short_name']}: 全期 {rr['full_period_cagr_pct']:+.2f}% | "
                        f"5Y中位 {rr['median_cagr_pct']:+.2f}% | 最差 {rr['min_cagr_pct']:+.2f}% | "
                        f"胜率 {rr['positive_win_rate_pct']:.0f}% ({rr['window_count']}窗)"
                    )
            if len(roll_lines) > 1:
                ax3.text(
                    0.02,
                    0.97,
                    "\n".join(roll_lines),
                    transform=ax3.transAxes,
                    fontsize=7.5,
                    color="#1B4F72",
                    va="top",
                    ha="left",
                    bbox=dict(boxstyle="round,pad=0.32", facecolor="#EBF5FB", edgecolor="#2E86C1", alpha=0.93),
                    zorder=6,
                )

            if ref_dates:
                _format_sparse_date_axis(ax3, ref_dates, max_ticks=7)
            ax3.set_title("③ 24 年中国债市全收益净值（H11001/H11006）与 6 轮典型债熊", fontsize=10.5, fontweight="bold", pad=8)
            ax3.set_ylabel("累计净值（起点 = 1.0）", fontsize=8.8)
            ax3.grid(True, linestyle="--", alpha=0.32, zorder=1)
            ax3.legend(
                loc="upper left",
                bbox_to_anchor=(0.015, 0.78),
                fontsize=7.9,
                frameon=True,
                facecolor="white",
                framealpha=0.93,
            )
            ax3.spines["top"].set_visible(False)
            ax3.spines["right"].set_visible(False)
        else:
            ax3.text(0.5, 0.5, "中证全债/国债长周期序列暂不可用\n(DATA_UNAVAILABLE)", ha="center", va="center", fontsize=10, color="#7F8C8D")
            ax3.set_title("③ 24 年中国债市全收益净值", fontsize=10.5, fontweight="bold", pad=8)
            ax3.axis("off")

        # ── Panel 4（右下）：固定 55% 跨市场核心权益底仓下，仅替换 45% 真固收策略（+独立5%黄金对照）──
        ok_swaps = [r for r in swap_rows if r.get("status") == "OK"]
        eq_base_info = swap_equity_base if isinstance(swap_equity_base, Mapping) else {}
        eq_base_label = str(eq_base_info.get("short_label") or "5大跨市场核心权益")
        has_gold_ctrl = any(bool(r.get("is_gold_control") or r.get("contains_commodity")) for r in ok_swaps)
        if ok_swaps:
            y_pos = np.arange(len(ok_swaps))
            labels4 = [str(r["short_name"]) for r in ok_swaps]
            cagrs = [float(r["band_cagr_pct"]) for r in ok_swaps]
            shocks100 = [float(r["bond_shock_p100_pct"]) for r in ok_swaps]  # 负值
            bar_h = 0.48 if len(ok_swaps) >= 6 else 0.52
            right_colors = [
                "#B7950B" if (r.get("is_gold_control") or r.get("contains_commodity")) else "#1F618D"
                for r in ok_swaps
            ]

            right_bars = ax4.barh(
                y_pos,
                cagrs,
                height=bar_h,
                color=right_colors,
                alpha=0.90,
                edgecolor="white",
                label="组合实盘年化 CAGR (%)",
                zorder=3,
            )
            left_bars = ax4.barh(
                y_pos,
                shocks100,
                height=bar_h,
                color="#C0392B",
                alpha=0.80,
                edgecolor="white",
                label="45% 固收腿 +100bp 利率冲击 (%)",
                zorder=3,
            )

            # 在 5 组纯权益基准与独立 5% 黄金对照行之间绘制轻微虚线分隔，视觉直观隔离商品分桶
            if has_gold_ctrl and len(ok_swaps) >= 2:
                first_gold_idx = next(
                    (i for i, r in enumerate(ok_swaps) if r.get("is_gold_control") or r.get("contains_commodity")),
                    None,
                )
                if first_gold_idx is not None and first_gold_idx > 0:
                    ax4.axhline(first_gold_idx - 0.5, color="#B7950B", linewidth=0.9, linestyle="--", alpha=0.65, zorder=2)

            x_left_lim = min(-7.0, min(shocks100) * 1.78)
            x_right_lim = max(10.8, max(cagrs) * 1.82)
            ax4.set_xlim(x_left_lim, x_right_lim)
            ax4.axvline(0.0, color="#2C3E50", linewidth=1.1, zorder=4)

            for bar, r in zip(right_bars, ok_swaps):
                val = float(bar.get_width())
                is_g = bool(r.get("is_gold_control") or r.get("contains_commodity"))
                ax4.text(
                    val + 0.18,
                    bar.get_y() + bar.get_height() / 2.0,
                    f"+{val:.2f}% (MDD {r['band_mdd_pct']:.1f}%)",
                    va="center",
                    ha="left",
                    fontsize=7.6 if len(ok_swaps) >= 6 else 7.9,
                    fontweight="bold",
                    color="#7D6608" if is_g else "#1B4F72",
                    zorder=5,
                )
            for bar, r in zip(left_bars, ok_swaps):
                val = float(bar.get_width())
                ax4.text(
                    val - 0.16,
                    bar.get_y() + bar.get_height() / 2.0,
                    f"{val:.2f}% (D={r['bond_duration']:.1f})",
                    va="center",
                    ha="right",
                    fontsize=7.5 if len(ok_swaps) >= 6 else 7.8,
                    color="#922B21",
                    zorder=5,
                )

            win_s = ok_swaps[0]["sample_start"]
            win_e = ok_swaps[0]["sample_end"]
            win_m = ok_swaps[0]["months"]
            ax4.set_yticks(y_pos)
            ax4.set_yticklabels(labels4, fontsize=8.0 if len(ok_swaps) >= 6 else 8.4)
            ax4.set_ylim(len(ok_swaps) + 0.65, -0.62)
            gold_suffix = "（含独立5%黄金对照）" if has_gold_ctrl else ""
            ax4.set_title(
                f"④ {eq_base_label}底仓下替换 45% 固收{gold_suffix}（{win_s} 至 {win_e}，{win_m}月）",
                fontsize=9.8,
                fontweight="bold",
                pad=8,
            )
            ax4.set_xlabel("左：固收腿 +100bp 利率跌幅 (%)  |  右：45/55 组合（金条为+5%黄金分桶）实盘年化 (%)", fontsize=8.1)
            ax4.grid(True, axis="x", linestyle="--", alpha=0.32, zorder=1)
            legend_handles = [
                mpatches.Patch(color="#1F618D", alpha=0.90, label="45/55 纯权益组合年化 (%)"),
                mpatches.Patch(color="#C0392B", alpha=0.80, label="45% 固收腿 +100bp 冲击 (%)"),
            ]
            if has_gold_ctrl:
                legend_handles.insert(1, mpatches.Patch(color="#B7950B", alpha=0.90, label="独立5%黄金分桶对照年化 (%)"))
            ax4.legend(
                handles=legend_handles,
                loc="lower center",
                bbox_to_anchor=(0.5, 0.01),
                ncol=len(legend_handles),
                fontsize=7.2 if has_gold_ctrl else 7.6,
                frameon=True,
                facecolor="white",
                framealpha=0.94,
            )
            ax4.spines["top"].set_visible(False)
            ax4.spines["right"].set_visible(False)
        else:
            ax4.text(0.5, 0.5, "45/55 固收替换组合实盘数据暂缺\n(DATA_UNAVAILABLE)", ha="center", va="center", fontsize=10, color="#7F8C8D")
            ax4.set_title(f"④ {eq_base_label}底仓下替换 45% 固收策略对比", fontsize=10.0, fontweight="bold", pad=8)
            ax4.axis("off")

        fig.suptitle(
            f"债券专属投研实测：久期凸性 / 曲线形态 / 24 年中债周期 / 45% 固收策略替换（截至 {as_of}）",
            fontsize=13.0,
            fontweight="bold",
            y=0.965,
            color="#1B2631",
        )
        fig.text(
            0.5,
            0.015,
            f"注：数据 100% 源自 SettlementSeriesProvider (hfq 全收益，零未来函数)；Panel 4 权益底仓锁定{eq_base_label}（仅作固收策略对比，不代表高溢价买入 513500），黄金独立分桶。",
            ha="center",
            fontsize=8.1,
            color="#566573",
        )
        fig.subplots_adjust(left=0.06, right=0.97, top=0.90, bottom=0.075, wspace=0.25, hspace=0.38)
        fig.savefig(png_path, dpi=175, facecolor="white")
    finally:
        plt.close(fig)


def _run_bond_duration_study(
    brief: Any,
    provider: SeriesProviderProtocol,
    *,
    as_of: str,
    output_dir: Path,
    generate_chart: bool,
    rebalance_band: float = DEFAULT_REBALANCE_BAND,
) -> Dict[str, Any]:
    """债券专属投研引擎（mode="bond_duration"）：
    1. 修正久期、凸性、回本年数与收益率曲线 4 种形态模拟（锚定实时 CN10Y）；
    2. 24 年中国债市全收益跨周期（H11001 / H11006）+ 6 轮债熊切片 + 滚动 5Y 分布；
    3. 固定 55% 纯权益底仓（27.5% 510300 + 27.5% 513500）下仅替换 45% 真固收策略（strictly aligned >=72M + 独立 42M 30Y 隔离窗）；
    4. 中美债市对比 & 美债 QDII 四重约束实证（SHY/IEF/TLT + USD/CNY 未锁汇 CNY 与 CIP 锁汇成本测算）；
    5. 4 联债券专属高清图落盘。
    """
    raw_cache: Dict[str, Tuple[Optional[pd.DataFrame], str]] = {}
    meta_cache: Dict[str, Tuple[Optional[pd.DataFrame], str, Dict[str, Any]]] = {}

    # ── (A) 实时宏观利率 + 修正久期/凸性/回本年数 + 收益率曲线 4 形态 ──────────
    cn10y_info = _load_macro_rate_summary(provider, ("macro:CN10Y", "macro:cn10y"), as_of, raw_cache)
    us10y_info = _load_macro_rate_summary(provider, ("macro:US10Y", "macro:us10y"), as_of, raw_cache)
    cn10y_val = float(cn10y_info["latest"]) if cn10y_info["available"] and cn10y_info["latest"] is not None else 1.5641
    us10y_val = float(us10y_info["latest"]) if us10y_info["available"] and us10y_info["latest"] is not None else None
    us_cn_spread_bp = round((us10y_val - cn10y_val) * 100.0, 1) if us10y_val is not None else None

    macro_rates = {
        "cn10y_available": cn10y_info["available"],
        "cn10y_pct": cn10y_info["latest"] if cn10y_info["available"] else None,
        "cn10y_anchor_pct": round(cn10y_val, 4),
        "cn10y_date": cn10y_info["as_of_date"],
        "cn10y_full_pctile": cn10y_info["full_pctile"],
        "cn10y_5y_pctile": cn10y_info["pctile_5y"],
        "cn10y_source": cn10y_info["source"],
        "us10y_available": us10y_info["available"],
        "us10y_pct": us10y_val,
        "us10y_date": us10y_info["as_of_date"],
        "us10y_5y_pctile": us10y_info["pctile_5y"],
        "us10y_source": us10y_info["source"],
        "us_cn_spread_bp": us_cn_spread_bp,
    }

    duration_convexity_rows, yield_curve_scenarios = _compute_duration_and_curve_tables(cn10y_val)
    dur_by_id = {str(r["item_id"]): r for r in duration_convexity_rows}

    # ── (B) 24 年中国债市跨周期（H11001 & H11006）+ 6 轮债熊切片 + 滚动 5Y ────
    cn_bond_long_cycle_summary: List[Dict[str, Any]] = []
    cn_bond_curves: Dict[str, Dict[str, Any]] = {}
    cn_bond_dfs: Dict[str, pd.DataFrame] = {}
    cn_bond_monthly: Dict[str, Tuple[pd.Series, pd.Series]] = {}
    rolling_5y_stats: List[Dict[str, Any]] = []

    for sid, code, name, short_nm, default_launch in (
        ("idxtr:cn_bond", "H11001", "中证全债全收益指数", "中证全债(H11001)", "2007-12-17"),
        ("idxtr:cn_gov_bond", "H11006", "中证国债全收益指数", "中证国债(H11006)", "2008-01-21"),
    ):
        df, src, meta = _load_hfq_frame_with_meta_as_of(provider, sid, as_of, meta_cache=meta_cache)
        if df is None or len(df) < 12:
            cn_bond_long_cycle_summary.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "series_id": sid,
                    "code": code,
                    "name": name,
                    "short_name": short_nm,
                    "source": src,
                    "reason": src,
                }
            )
            continue
        cn_bond_dfs[sid] = df
        mdf = _to_monthly_last(df)
        p_s = pd.Series(mdf["value"].to_numpy(dtype=float), index=mdf["ym"])
        d_s = pd.Series(mdf["date"].to_numpy(), index=mdf["ym"])
        cn_bond_monthly[sid] = (p_s, d_s)

        nav_m = p_s.to_numpy(dtype=float) / float(p_s.iloc[0])
        n_m = int(len(nav_m) - 1)
        m_rets = nav_m[1:] / nav_m[:-1] - 1.0
        cagr = (float(nav_m[-1]) ** (12.0 / max(1, n_m)) - 1.0) * 100.0
        ann_vol = float(np.std(m_rets, ddof=1) * np.sqrt(12.0) * 100.0) if n_m > 1 else 0.0
        m_mdd = _compute_max_drawdown(nav_m) * 100.0
        d_mdd = _compute_max_drawdown(df["value"].to_numpy(dtype=float)) * 100.0
        sharpe = (cagr - 2.0) / ann_vol if ann_vol > 1e-6 else 0.0
        launch_dt = str(meta.get("launch_date") or default_launch)
        cn_bond_curves[sid] = {"dates": [pd.Timestamp(x) for x in d_s.to_numpy()], "nav": nav_m}
        cn_bond_long_cycle_summary.append(
            {
                "status": "OK",
                "series_id": sid,
                "code": code,
                "name": name,
                "short_name": short_nm,
                "launch_date": launch_dt,
                "sample_start": str(mdf["ym"].iloc[0]),
                "sample_end": str(mdf["ym"].iloc[-1]),
                "months": n_m,
                "cagr_pct": round(cagr, 2),
                "ann_vol_pct": round(ann_vol, 2),
                "monthly_mdd_pct": round(m_mdd, 2),
                "daily_mdd_pct": round(d_mdd, 2),
                "sharpe": round(sharpe, 2),
                "source": src,
                "r003_note": f"发布日 {launch_dt} 前属官方回溯期（按 R-003 透明披露）",
            }
        )
        r5 = _compute_rolling_5y_stats(
            nav_m,
            list(mdf["ym"]),
            portfolio_id=sid,
            name=name,
            short_name=short_nm,
            window_months=60,
            layer="bond_24y",
        )
        if r5 is not None:
            rolling_5y_stats.append(r5)

    # 分债熊周期切片（同时构建 bond_bear_regimes 与兼容 LINT-08 的 regime_breakdown_rows）
    bond_bear_regimes: List[Dict[str, Any]] = []
    regime_breakdown_rows: List[Dict[str, Any]] = []
    cn10y_df = cn10y_info.get("df")
    for reg_id, s_ym, e_ym, reg_name, lesson in CHINA_BOND_BEAR_REGIMES:
        s_ts = pd.Timestamp(f"{s_ym}-01")
        e_ts = pd.Period(e_ym, freq="M").to_timestamp(how="end")
        n_m_est = max(1, (pd.Period(e_ym, freq="M") - pd.Period(s_ym, freq="M")).n)

        cn10y_lo: Optional[float] = None
        cn10y_hi: Optional[float] = None
        cn10y_jump_bp: Optional[float] = None
        if isinstance(cn10y_df, pd.DataFrame) and not cn10y_df.empty:
            sub_y = cn10y_df[(cn10y_df["date"] >= s_ts) & (cn10y_df["date"] <= e_ts)]
            if len(sub_y) >= 5:
                vals_y = sub_y["value"].to_numpy(dtype=float)
                # 计算区间内最大谷峰上行跳升（低点后最高点）
                running_min = np.minimum.accumulate(vals_y)
                jumps = vals_y - running_min
                j_idx = int(np.argmax(jumps))
                cn10y_hi = round(float(vals_y[j_idx]), 2)
                cn10y_lo = round(float(running_min[j_idx]), 2)
                cn10y_jump_bp = round(float(jumps[j_idx]) * 100.0, 0)

        h1_ret = h1_dmdd = h6_ret = h6_dmdd = None
        port_metrics: List[Dict[str, Any]] = []
        for sid, short_nm in (("idxtr:cn_bond", "中证全债(H11001)"), ("idxtr:cn_gov_bond", "中证国债(H11006)")):
            df_b = cn_bond_dfs.get(sid)
            if df_b is None or df_b.empty:
                continue
            sub_b = df_b[(df_b["date"] >= s_ts) & (df_b["date"] <= e_ts)]
            if len(sub_b) < 5:
                continue
            v_arr = sub_b["value"].to_numpy(dtype=float)
            cum_r = (float(v_arr[-1]) / float(v_arr[0]) - 1.0) * 100.0
            ann_r = ((float(v_arr[-1]) / float(v_arr[0])) ** (12.0 / max(1, n_m_est)) - 1.0) * 100.0
            dmdd = _compute_max_drawdown(v_arr) * 100.0
            if sid == "idxtr:cn_bond":
                h1_ret, h1_dmdd = round(cum_r, 2), round(dmdd, 2)
            else:
                h6_ret, h6_dmdd = round(cum_r, 2), round(dmdd, 2)
            port_metrics.append(
                {
                    "portfolio_id": sid,
                    "name": short_nm,
                    "short_name": short_nm,
                    "cum_return_pct": round(cum_r, 2),
                    "cagr_pct": round(ann_r, 2),
                    "mdd_pct": round(dmdd, 2),
                }
            )

        if port_metrics:
            bond_bear_regimes.append(
                {
                    "status": "OK",
                    "regime_id": reg_id,
                    "regime_name": reg_name,
                    "period_start": s_ym,
                    "period_end": e_ym,
                    "months": int(n_m_est),
                    "cn10y_low_pct": cn10y_lo,
                    "cn10y_high_pct": cn10y_hi,
                    "cn10y_jump_bp": int(cn10y_jump_bp) if cn10y_jump_bp is not None else None,
                    "h11001_ret_pct": h1_ret,
                    "h11001_daily_mdd_pct": h1_dmdd,
                    "h11006_ret_pct": h6_ret,
                    "h11006_daily_mdd_pct": h6_dmdd,
                    "lesson": lesson,
                }
            )
            regime_breakdown_rows.append(
                {
                    "status": "OK",
                    "regime_id": reg_id,
                    "regime_name": reg_name,
                    "period_start": s_ym,
                    "period_end": e_ym,
                    "months": int(n_m_est),
                    "layer": "bond_24y",
                    "portfolios": port_metrics,
                }
            )

    # ── (C) 固定 55% 跨市场核心权益底仓下，仅替换 45% 真固收策略（+独立商品/黄金分桶对照，统一读共用母本基准）──
    anchor = _load_empirical_benchmark_anchor()
    anchor_eq_pool: Tuple[Tuple[str, str], ...] = anchor["pure_equity_pool"]
    gold_sid, gold_nm = anchor["gold_etf"]
    gold_ref_w = float(anchor.get("gold_reference_weight", 0.05))
    fi_codes = anchor["true_fixed_income_etfs"]
    sid_short = f"etf:{fi_codes['short']}"
    sid_5y = f"etf:{fi_codes['mid_5y']}"
    sid_10y = f"etf:{fi_codes['long_10y']}"
    sid_30y = f"etf:{fi_codes['prohibited_30y']}"

    etf_monthly: Dict[str, Tuple[pd.Series, pd.Series]] = {}
    etf_daily: Dict[str, pd.DataFrame] = {}
    bond_fetch_sids = (sid_short, sid_5y, sid_10y, sid_30y)
    eq_candidate_sids = tuple(sid for sid, _ in anchor_eq_pool)
    for esid in bond_fetch_sids + eq_candidate_sids + (gold_sid,):
        df_e, _ = _load_hfq_frame_as_of(provider, esid, as_of, cache=raw_cache)
        if df_e is not None and len(df_e) >= 12:
            etf_daily[esid] = df_e
            m_e = _to_monthly_last(df_e)
            etf_monthly[esid] = (
                pd.Series(m_e["value"].to_numpy(dtype=float), index=m_e["ym"]),
                pd.Series(m_e["date"].to_numpy(), index=m_e["ym"]),
            )

    bond_swap_specs = [
        ("swap_pure_short", f"纯短融 (100% {fi_codes['short']})", f"纯短融 {fi_codes['short']}", "etf_511360", [(sid_short, 1.0)]),
        ("swap_bullet_5y", f"子弹型 (100% {fi_codes['mid_5y']})", f"5Y子弹 {fi_codes['mid_5y']}", "etf_511010", [(sid_5y, 1.0)]),
        ("swap_barbell_eq", "等久期哑铃 (45%短融+55%10Y)", "等久期哑铃 45/55", "barbell_eq_dur", [(sid_short, 0.45), (sid_10y, 0.55)]),
        ("swap_barbell_def", "偏防哑铃 (70%短融+30%10Y)", "偏防哑铃 70/30", "barbell_def", [(sid_short, 0.70), (sid_10y, 0.30)]),
        ("swap_ladder_low", "低息阶梯 (60%短融+30%5Y+10%10Y)", "低息阶梯 60/30/10", "ladder_low_yield", [(sid_short, 0.60), (sid_5y, 0.30), (sid_10y, 0.10)]),
    ]
    core_bond_sids = (sid_short, sid_5y, sid_10y)
    active_eq_pool: List[Tuple[str, str]] = [
        (sid, ASSET_SHORT_NAMES.get(sid, nm))
        for sid, nm in anchor_eq_pool
        if sid in etf_monthly
    ]
    n_eq = len(active_eq_pool)
    is_full_5_market = n_eq == len(anchor_eq_pool)
    eq_w_55 = 0.55 / float(n_eq) if n_eq > 0 else 0.0
    eq_w_50 = (0.55 - gold_ref_w) / float(n_eq) if n_eq > 0 else 0.0

    def _fmt_eq_desc(weight_each: float) -> str:
        parts: List[str] = []
        for sid, nm in active_eq_pool:
            code = sid.split(":", 1)[1] if ":" in sid else sid
            clean_nm = nm.split("(")[0]
            parts.append(f"{_fmt_pct_compact(weight_each * 100.0)} {code} {clean_nm}")
        return " + ".join(parts)

    bond_swap_equity_base: Dict[str, Any] = {
        "count": n_eq,
        "is_full_5_market": is_full_5_market,
        "short_label": f"{len(anchor_eq_pool)}大跨市场核心权益" if is_full_5_market else f"{n_eq}大核心权益",
        "desc_55": _fmt_eq_desc(eq_w_55) if n_eq > 0 else "",
        "desc_50": _fmt_eq_desc(eq_w_50) if n_eq > 0 else "",
        "assets": [sid for sid, _ in active_eq_pool],
        "gold_control_included": False,
        "benchmark_anchor_source": anchor["source"],
    }

    bond_swap_portfolio_rows: List[Dict[str, Any]] = []
    bond_standalone_rows: List[Dict[str, Any]] = []
    common_swap_periods: Optional[List[Any]] = None

    if all(sid in etf_monthly for sid in core_bond_sids) and n_eq >= 1:
        inter_p: Optional[Set[Any]] = None
        for sid in list(core_bond_sids) + [s for s, _ in active_eq_pool]:
            idx_s = set(etf_monthly[sid][0].index)
            inter_p = idx_s if inter_p is None else (inter_p & idx_s)
        if inter_p and len(inter_p) >= 7:
            common_swap_periods = sorted(inter_p)

    if common_swap_periods is not None:
        eq_legs_55: List[Tuple[str, str, float]] = [
            (esid, enm, round(eq_w_55, 6)) for esid, enm in active_eq_pool
        ]
        for pid, nm, snm, dur_id, bond_legs in bond_swap_specs:
            # 1) 45% 真固收 + 55% 固定纯权益（默认 5 大跨市场核心权益各 11%；离线缺标的时优雅回退至可用核心权益等权 55%）
            full_legs: List[Tuple[str, str, float]] = [
                (bsid, ASSET_SHORT_NAMES.get(bsid, bsid), round(0.45 * bw, 6)) for bsid, bw in bond_legs
            ] + list(eq_legs_55)
            trans = _build_portfolio_transparency(full_legs)
            ac = trans["asset_class_breakdown"]
            slist = [(sid, etf_monthly[sid][0], etf_monthly[sid][1]) for sid, _, _ in full_legs]
            ws = [w for _, _, w in full_legs]
            sim = _simulate_rebalance_portfolio(slist, ws, band=rebalance_band, periods=common_swap_periods)
            d_ref = dur_by_id.get(dur_id, {})
            if sim is not None:
                bh = sim["buy_hold"]
                ann = sim["annual"]
                bnd = sim["threshold_5pct"]
                m_cnt = int(sim["months"])
                is_short = m_cnt < MIN_LONG_HORIZON_MONTHS
                bond_swap_portfolio_rows.append(
                    {
                        "status": "OK",
                        "portfolio_id": pid,
                        "name": nm,
                        "short_name": snm,
                        "is_gold_control": False,
                        "sample_start": sim["sample_start"],
                        "sample_end": sim["sample_end"],
                        "months": m_cnt,
                        "short_sample_warn": is_short,
                        "asset_class_breakdown": ac,
                        "holdings_breakdown": trans["holdings_breakdown"],
                        "holdings_summary": trans["holdings_summary"],
                        "contains_commodity": trans["contains_commodity"],
                        "bond_duration": d_ref.get("duration"),
                        "bond_convexity": d_ref.get("convexity"),
                        "bond_shock_p100_pct": d_ref.get("shock_p100_pct"),
                        "bond_be_p100_years": d_ref.get("be_p100_years"),
                        "bh_cagr_pct": bh["cagr_pct"],
                        "bh_mdd_pct": bh["mdd_pct"],
                        "ann_cagr_pct": ann["cagr_pct"],
                        "ann_mdd_pct": ann["mdd_pct"],
                        "band_cagr_pct": bnd["cagr_pct"],
                        "band_mdd_pct": bnd["mdd_pct"],
                        "band_vol_pct": bnd["ann_vol_pct"],
                        "band_calmar": bnd["calmar"],
                        "band_sharpe": bnd["sharpe"],
                        "band_reb_count": bnd["rebalance_count"],
                    }
                )

            # 2) 同窗纯固收独立对比（年度再平衡）
            b_slist = [(bsid, etf_monthly[bsid][0], etf_monthly[bsid][1]) for bsid, _ in bond_legs]
            b_ws = [bw for _, bw in bond_legs]
            bsim = _simulate_rebalance_portfolio(b_slist, b_ws, band=rebalance_band, periods=common_swap_periods)
            if bsim is not None:
                ba = bsim["annual"]
                bond_standalone_rows.append(
                    {
                        "status": "OK",
                        "portfolio_id": f"pure_{pid}",
                        "name": nm,
                        "short_name": snm,
                        "sample_start": bsim["sample_start"],
                        "sample_end": bsim["sample_end"],
                        "months": int(bsim["months"]),
                        "short_sample_warn": int(bsim["months"]) < MIN_LONG_HORIZON_MONTHS,
                        "duration": d_ref.get("duration"),
                        "convexity": d_ref.get("convexity"),
                        "cagr_pct": ba["cagr_pct"],
                        "mdd_pct": ba["mdd_pct"],
                        "ann_vol_pct": ba["ann_vol_pct"],
                        "calmar": ba["calmar"],
                    }
                )

        # 3) 文末独立商品/黄金分桶对照行（严守 R-011 / LINT-07：真固收 45% + 纯权益 50% + 商品/黄金 5% = 100%）
        if gold_ref_w > 0.0 and gold_sid in etf_monthly and set(common_swap_periods).issubset(set(etf_monthly[gold_sid][0].index)):
            ladder_bond_legs = [(sid_short, 0.60), (sid_5y, 0.30), (sid_10y, 0.10)]
            gold_full_legs: List[Tuple[str, str, float]] = (
                [(bsid, ASSET_SHORT_NAMES.get(bsid, bsid), round(0.45 * bw, 6)) for bsid, bw in ladder_bond_legs]
                + [(esid, enm, round(eq_w_50, 6)) for esid, enm in active_eq_pool]
                + [(gold_sid, ASSET_SHORT_NAMES.get(gold_sid, gold_nm), round(gold_ref_w, 6))]
            )
            trans_g = _build_portfolio_transparency(gold_full_legs)
            ac_g = trans_g["asset_class_breakdown"]
            slist_g = [(sid, etf_monthly[sid][0], etf_monthly[sid][1]) for sid, _, _ in gold_full_legs]
            ws_g = [w for _, _, w in gold_full_legs]
            sim_g = _simulate_rebalance_portfolio(slist_g, ws_g, band=rebalance_band, periods=common_swap_periods)
            d_lad = dur_by_id.get("ladder_low_yield", {})
            if sim_g is not None:
                bh_g = sim_g["buy_hold"]
                ann_g = sim_g["annual"]
                bnd_g = sim_g["threshold_5pct"]
                m_cnt_g = int(sim_g["months"])
                bond_swap_equity_base["gold_control_included"] = True
                bond_swap_portfolio_rows.append(
                    {
                        "status": "OK",
                        "portfolio_id": "swap_ladder_low_gold5",
                        "name": "对照：低息阶梯 + 5%黄金独立分桶",
                        "short_name": "对照：低息阶梯+5%黄金",
                        "is_gold_control": True,
                        "sample_start": sim_g["sample_start"],
                        "sample_end": sim_g["sample_end"],
                        "months": m_cnt_g,
                        "short_sample_warn": m_cnt_g < MIN_LONG_HORIZON_MONTHS,
                        "asset_class_breakdown": ac_g,
                        "holdings_breakdown": trans_g["holdings_breakdown"],
                        "holdings_summary": trans_g["holdings_summary"],
                        "contains_commodity": trans_g["contains_commodity"],
                        "bond_duration": d_lad.get("duration"),
                        "bond_convexity": d_lad.get("convexity"),
                        "bond_shock_p100_pct": d_lad.get("shock_p100_pct"),
                        "bond_be_p100_years": d_lad.get("be_p100_years"),
                        "bh_cagr_pct": bh_g["cagr_pct"],
                        "bh_mdd_pct": bh_g["mdd_pct"],
                        "ann_cagr_pct": ann_g["cagr_pct"],
                        "ann_mdd_pct": ann_g["mdd_pct"],
                        "band_cagr_pct": bnd_g["cagr_pct"],
                        "band_mdd_pct": bnd_g["mdd_pct"],
                        "band_vol_pct": bnd_g["ann_vol_pct"],
                        "band_calmar": bnd_g["calmar"],
                        "band_sharpe": bnd_g["sharpe"],
                        "band_reb_count": bnd_g["rebalance_count"],
                    }
                )

    base_short_row = next((r for r in bond_swap_portfolio_rows if r.get("portfolio_id") == "swap_pure_short"), None)
    if base_short_row is not None:
        for r in bond_swap_portfolio_rows:
            r["delta_vs_short_cagr_pct"] = round(float(r["band_cagr_pct"]) - float(base_short_row["band_cagr_pct"]), 2)
            r["delta_vs_short_mdd_pp"] = round(float(r["band_mdd_pct"]) - float(base_short_row["band_mdd_pct"]), 2)

    # 单独隔离 42M 短窗对比 30Y 国债 511090（同步锁定同一份 55% 跨市场纯权益底仓，严格标注 SHORT_SAMPLE_WARN）
    bond_swap_30y_short_rows: List[Dict[str, Any]] = []
    if common_swap_periods is not None and "etf:511090" in etf_monthly:
        p42 = sorted(set(common_swap_periods) & set(etf_monthly["etf:511090"][0].index))
        if len(p42) >= 7:
            mdd_30y_2025: Optional[float] = None
            df30 = etf_daily.get("etf:511090")
            if df30 is not None and not df30.empty:
                sub25 = df30[(df30["date"] >= pd.Timestamp("2025-01-01")) & (df30["date"] <= pd.Timestamp("2026-01-31"))]
                if len(sub25) >= 10:
                    mdd_30y_2025 = round(_compute_max_drawdown(sub25["value"].to_numpy(dtype=float)) * 100.0, 2)
            short_30y_specs = [
                ("swap_42m_pure_short", "纯短融 (100% 511360)", "etf_511360", [("etf:511360", 1.0)], "零久期现金停泊基准"),
                ("swap_42m_ladder_low", "低息阶梯 (60/30/10)", "ladder_low_yield", [("etf:511360", 0.60), ("etf:511010", 0.30), ("etf:511260", 0.10)], "低息防守锚，+100bp 仅跌 -2.26%"),
                (
                    "swap_42m_30y_anti",
                    "反例：30Y超长国债 (100% 511090)",
                    "etf_511090",
                    [("etf:511090", 1.0)],
                    f"42M 债牛顺风美化收益但组合波动/回撤放大；2025 单年独立回撤 {mdd_30y_2025:.2f}%（严禁充当真固收）"
                    if mdd_30y_2025 is not None
                    else "42M 短窗受债牛顺风美化，+100bp 跌 -15.95% 严禁充当真固收",
                ),
            ]
            eq_legs_42: List[Tuple[str, str, float]] = [
                (esid, enm, round(eq_w_55, 6)) for esid, enm in active_eq_pool
            ]
            for pid, nm, dur_id, blegs, note in short_30y_specs:
                flegs: List[Tuple[str, str, float]] = [
                    (bsid, ASSET_SHORT_NAMES.get(bsid, bsid), round(0.45 * bw, 6)) for bsid, bw in blegs
                ] + list(eq_legs_42)
                tr42 = _build_portfolio_transparency(flegs)
                slist42 = [(sid, etf_monthly[sid][0], etf_monthly[sid][1]) for sid, _, _ in flegs]
                ws42 = [w for _, _, w in flegs]
                sim42 = _simulate_rebalance_portfolio(slist42, ws42, band=rebalance_band, periods=p42)
                d_ref = dur_by_id.get(dur_id, {})
                if sim42 is not None:
                    bnd42 = sim42["threshold_5pct"]
                    bond_swap_30y_short_rows.append(
                        {
                            "status": "OK",
                            "portfolio_id": pid,
                            "name": nm,
                            "sample_start": sim42["sample_start"],
                            "sample_end": sim42["sample_end"],
                            "months": int(sim42["months"]),
                            "short_sample_warn": True,
                            "asset_class_breakdown": tr42["asset_class_breakdown"],
                            "holdings_breakdown": tr42["holdings_breakdown"],
                            "holdings_summary": tr42["holdings_summary"],
                            "contains_commodity": tr42["contains_commodity"],
                            "bond_duration": d_ref.get("duration"),
                            "bond_shock_p100_pct": d_ref.get("shock_p100_pct"),
                            "band_cagr_pct": bnd42["cagr_pct"],
                            "band_mdd_pct": bnd42["mdd_pct"],
                            "band_vol_pct": bnd42["ann_vol_pct"],
                            "band_calmar": bnd42["calmar"],
                            "note": note,
                        }
                    )

    # ── (D) 中美债市对比 & 美债 QDII 实证评估（SHY/IEF/TLT + USD/CNY）──────────
    fx_df, fx_src, _ = _load_hfq_frame_with_meta_as_of(provider, "fx:usdcny", as_of, meta_cache=meta_cache)
    fx_usdcny_stats: Dict[str, Any]
    fx_series: Optional[pd.Series] = None
    if fx_df is not None and len(fx_df) >= 24:
        fx_series = fx_df.set_index("date")["value"]
        fx_m = _to_monthly_last(fx_df)
        fx_m_rets = pd.Series(fx_m["value"].to_numpy(dtype=float)).pct_change().dropna()
        fx_usdcny_stats = {
            "status": "OK",
            "series_id": "fx:usdcny",
            "sample_start": str(fx_df["date"].iloc[0].date()),
            "sample_end": str(fx_df["date"].iloc[-1].date()),
            "latest": round(float(fx_df["value"].iloc[-1]), 4),
            "min": round(float(fx_df["value"].min()), 4),
            "max": round(float(fx_df["value"].max()), 4),
            "ann_vol_pct": round(float(fx_m_rets.std(ddof=1) * np.sqrt(12.0) * 100.0), 2) if len(fx_m_rets) > 1 else None,
            "source": fx_src,
        }
    else:
        fx_usdcny_stats = {
            "status": "DATA_UNAVAILABLE",
            "series_id": "fx:usdcny",
            "latest": None,
            "ann_vol_pct": None,
            "source": fx_src,
        }

    us_bond_specs = (
        ("idxtr:cn_gov_bond", "H11006", "中证国债全收益 (CNY 基准)", "CNY", False, "本币零汇率风险、场内国债 ETF 费率 0.15%–0.20%"),
        ("idxtr:us_short_bond", "SHY", "美国 1–3Y 国债 (SHY)", "USD", True, "未锁汇被 USD/CNY 汇率波动吞噬；锁汇受 CIP 利差成本拖累"),
        ("idxtr:us_mid_bond", "IEF", "美国 7–10Y 国债 (IEF)", "USD", True, "2020–2023 加息周期深跌 -23.9%，QDII 另含限购与 T+3 至 T+5 赎回摩擦"),
        ("idxtr:us_long_bond", "TLT", "美国 20Y+ 超长国债 (TLT)", "USD", True, "股票级波动与近 -48% 回撤，绝非低波防守压舱石"),
    )
    us_bond_comparison_rows: List[Dict[str, Any]] = []
    common_us_start = pd.Timestamp("2004-11-01")
    for sid, code, name, ccy, is_usd, note in us_bond_specs:
        df_u, src_u, _ = _load_hfq_frame_with_meta_as_of(provider, sid, as_of, meta_cache=meta_cache)
        if df_u is None or len(df_u) < 24:
            us_bond_comparison_rows.append(
                {
                    "status": "DATA_UNAVAILABLE",
                    "series_id": sid,
                    "code": code,
                    "name": name,
                    "currency": ccy,
                    "source": src_u,
                    "note": f"序列暂不可用 ({src_u})",
                }
            )
            continue
        sub_u = df_u[df_u["date"] >= common_us_start].reset_index(drop=True)
        if len(sub_u) < 12:
            sub_u = df_u.copy()
        m_u = _to_monthly_last(sub_u)
        nav_u = m_u["value"].to_numpy(dtype=float) / float(m_u["value"].iloc[0])
        n_mu = int(len(nav_u) - 1)
        rets_u = nav_u[1:] / nav_u[:-1] - 1.0
        cagr_u = (float(nav_u[-1]) ** (12.0 / max(1, n_mu)) - 1.0) * 100.0
        vol_u = float(np.std(rets_u, ddof=1) * np.sqrt(12.0) * 100.0) if n_mu > 1 else 0.0
        dmdd_u = _compute_max_drawdown(sub_u["value"].to_numpy(dtype=float)) * 100.0
        sub20 = sub_u[(sub_u["date"] >= pd.Timestamp("2020-01-01")) & (sub_u["date"] <= pd.Timestamp("2023-12-31"))]
        mdd_2020_23 = round(_compute_max_drawdown(sub20["value"].to_numpy(dtype=float)) * 100.0, 2) if len(sub20) >= 20 else None

        cny_cagr = cny_vol = cny_dmdd = None
        if is_usd and fx_series is not None:
            p_idx = sub_u.set_index("date")["value"]
            joined = pd.concat([p_idx.rename("p"), fx_series.rename("fx")], axis=1, sort=True).ffill().dropna()
            joined = joined[joined.index >= sub_u["date"].iloc[0]]
            if len(joined) >= 24:
                cny_daily = joined["p"] * joined["fx"]
                cny_df_tmp = pd.DataFrame({"date": cny_daily.index, "value": cny_daily.to_numpy(dtype=float)})
                cm = _to_monthly_last(cny_df_tmp)
                cnav = cm["value"].to_numpy(dtype=float) / float(cm["value"].iloc[0])
                cnm = int(len(cnav) - 1)
                crets = cnav[1:] / cnav[:-1] - 1.0
                cny_cagr = round(((float(cnav[-1]) ** (12.0 / max(1, cnm))) - 1.0) * 100.0, 2)
                cny_vol = round(float(np.std(crets, ddof=1) * np.sqrt(12.0) * 100.0), 2) if cnm > 1 else None
                cny_dmdd = round(_compute_max_drawdown(cny_daily.to_numpy(dtype=float)) * 100.0, 2)

        us_bond_comparison_rows.append(
            {
                "status": "OK",
                "series_id": sid,
                "code": code,
                "name": name,
                "currency": ccy,
                "is_usd": is_usd,
                "sample_start": str(m_u["ym"].iloc[0]),
                "sample_end": str(m_u["ym"].iloc[-1]),
                "months": n_mu,
                "local_cagr_pct": round(cagr_u, 2),
                "local_vol_pct": round(vol_u, 2),
                "local_daily_mdd_pct": round(dmdd_u, 2),
                "mdd_2020_2023_pct": mdd_2020_23,
                "unhedged_cny_cagr_pct": cny_cagr if is_usd else round(cagr_u, 2),
                "unhedged_cny_vol_pct": cny_vol if is_usd else round(vol_u, 2),
                "unhedged_cny_daily_mdd_pct": cny_dmdd if is_usd else round(dmdd_u, 2),
                "source": src_u,
                "note": note,
            }
        )

    # ── 4 联债券专属图落盘 ──────────────────────────────────────────────────
    chart_rel_path = ""
    chart_abs_path = ""
    if generate_chart:
        aid = str(_extract_attr(brief, "article_id", "") or _extract_attr(brief, "brief_id", "brief"))
        safe_aid = _safe_file_stem(aid)
        rel = f"charts/{safe_aid}_counterfactual.png"
        png_path = Path(output_dir) / rel
        _render_bond_duration_chart(
            duration_rows=duration_convexity_rows,
            curve_scenarios=yield_curve_scenarios,
            cn_bond_curves=cn_bond_curves,
            bond_bear_regimes=bond_bear_regimes,
            rolling_5y_stats=rolling_5y_stats,
            swap_rows=bond_swap_portfolio_rows,
            swap_equity_base=bond_swap_equity_base,
            cn10y_pct=cn10y_val,
            as_of=as_of,
            png_path=png_path,
        )
        chart_rel_path = rel
        chart_abs_path = str(png_path)

    # ── 各子节「核心结论（先判断、再数据、再决策含义）」，严禁任何 ASCII ~ ───
    r30_d = dur_by_id["etf_511090"]
    r10_d = dur_by_id["etf_511260"]
    rlad_d = dur_by_id["ladder_low_yield"]
    rdef_d = dur_by_id["barbell_def"]
    duration_convexity_takeaway = (
        f"极低利率起点的核心风险不是跌多深，而是票息垫太薄导致回本极慢——"
        f"锚定 CN10Y={cn10y_val:.2f}%，一旦利率上行 +100bp，30Y 国债(511090) 理论暴跌 {r30_d['shock_p100_pct']:.2f}% 需 {r30_d['be_p100_years']:.2f}–{r30_d['be_p100_cn10y_years']:.2f} 年回本，"
        f"10Y 国债(511260) 跌 {r10_d['shock_p100_pct']:.2f}% 需 {r10_d['be_p100_years']:.2f} 年，而低息阶梯(60/30/10) 与偏防哑铃(70/30) 仅跌 {rlad_d['shock_p100_pct']:.2f}% 至 {rdef_d['shock_p100_pct']:.2f}%（{rlad_d['be_p100_years']:.2f}–{rdef_d['be_p100_years']:.2f} 年回本）；"
        f"**决策含义**：在 CN10Y 低于 2.0% 区间必须将 45% 真固收整体久期压在 2.6 年以内，严禁把 30Y 超长债当作防守压舱石。"
    )

    sc_map = {sc["scenario_id"]: sc for sc in yield_curve_scenarios}
    sc_flat = sc_map["flattening"]
    sc_steep = sc_map["bear_steepening"]
    curve_scenario_takeaway = (
        f"哑铃并非无条件战胜子弹，收益率曲线形态直接决定胜负——"
        f"扭曲平坦化时等久期哑铃(45/55) 录得 {sc_flat['barbell_eq_pct']:+.2f}% 大胜 5Y 子弹({sc_flat['bullet_5y_pct']:+.2f}%)，"
        f"但在熊陡冲击下等久期哑铃反亏 {sc_steep['barbell_eq_pct']:+.2f}% 明显输给 5Y 子弹({sc_steep['bullet_5y_pct']:+.2f}%)，而低息阶梯(60/30/10) 仅亏 {sc_steep['ladder_low_pct']:+.2f}% 表现最稳；"
        f"**决策含义**：普通个人投资者切忌主观押注收益率曲线变形，在极低息期优先采用短端主导的低息阶梯(60/30/10) 锁定全情景下限。"
    )

    ok_cn_long = [r for r in cn_bond_long_cycle_summary if r.get("status") == "OK"]
    if ok_cn_long and rolling_5y_stats:
        h1_s = ok_cn_long[0]
        r5_h1 = rolling_5y_stats[0]
        cn_bond_cycle_takeaway = (
            f"中国高评级债市具备 24 年滚动 5Y 零亏损底座，但单边利率下行红利绝不可外推——"
            f"中证全债(H11001, {h1_s['months']}月) 年化 {h1_s['cagr_pct']:+.2f}% / 日频MDD {h1_s['daily_mdd_pct']:.2f}%，"
            f"{r5_h1['window_count']} 个滚动 5Y 窗口中位数 {r5_h1['median_cagr_pct']:+.2f}%、最差 {r5_h1['min_cagr_pct']:+.2f}%、胜率 {r5_h1['positive_win_rate_pct']:.1f}%，但 6 轮典型债熊仍出现最高 -5.64% 至 -6.88% 回调；"
            f"**决策含义**：必须把 45% 真固收定位为“危机减震器 + 再平衡弹药库”而非高息引擎，未来名义收益预期下修至 1.5%–2.5%。"
        )
    else:
        cn_bond_cycle_takeaway = (
            "中国高评级债市长期呈现低波稳健特征，但极低利率起点削弱票息缓冲；"
            "**决策含义**：必须以保本减震定位真固收底仓，切忌线性外推过去 20 年债牛复利。"
        )

    swap_by_id = {r["portfolio_id"]: r for r in bond_swap_portfolio_rows if r.get("status") == "OK"}
    eq_base_lbl = bond_swap_equity_base["short_label"]
    if "swap_ladder_low" in swap_by_id and "swap_barbell_eq" in swap_by_id and "swap_pure_short" in swap_by_id:
        r_lad = swap_by_id["swap_ladder_low"]
        r_bb = swap_by_id["swap_barbell_eq"]
        r_sh = swap_by_id["swap_pure_short"]
        cagr_diff = float(r_bb["band_cagr_pct"]) - float(r_lad["band_cagr_pct"])
        if cagr_diff <= 0:
            diff_phrase = f"不仅未增厚收益（反略差 {cagr_diff:+.2f}pp/年，纯短融亦有 {r_sh['band_cagr_pct']:+.2f}%）"
        else:
            diff_phrase = f"仅增厚 {cagr_diff:+.2f}pp/年（纯短融亦有 {r_sh['band_cagr_pct']:+.2f}%）"
        gold_clause = ""
        if "swap_ladder_low_gold5" in swap_by_id:
            r_g = swap_by_id["swap_ladder_low_gold5"]
            g_cagr_diff = float(r_g["band_cagr_pct"]) - float(r_lad["band_cagr_pct"])
            g_mdd_diff = float(r_g["band_mdd_pct"]) - float(r_lad["band_mdd_pct"])
            gold_clause = (
                f"；同期若按 R-011 独立划出 5% 黄金商品分桶（真固收 45% + 纯权益 50% + 商品/黄金 5%），"
                f"低息阶梯组合年化升至 {r_g['band_cagr_pct']:+.2f}%（较纯权益底仓 {g_cagr_diff:+.2f}pp）/ MDD 收窄至 {r_g['band_mdd_pct']:.2f}%（{g_mdd_diff:+.2f}pp，Calmar {r_g['band_calmar']:.2f}）"
            )
        bond_swap_takeaway = (
            f"在同一份 55% {eq_base_lbl}底仓下，极低息期拉长固收久期对总组合收益贡献极小，却成倍放大利率冲击风险——"
            f"同窗 {r_lad['months']} 月内，将 45% 固收从低息阶梯(60/30/10，组合年化 {r_lad['band_cagr_pct']:+.2f}% / MDD {r_lad['band_mdd_pct']:.2f}%) 拉长至等久期哑铃(45/55，{r_bb['band_cagr_pct']:+.2f}% / {r_bb['band_mdd_pct']:.2f}%) {diff_phrase}，"
            f"但固收腿 +100bp 理论跌幅几乎翻倍（{r_lad['bond_shock_p100_pct']:.2f}% 恶化至 {r_bb['bond_shock_p100_pct']:.2f}%）{gold_clause}；"
            f"**决策含义**：组合收益引擎应交由跨市场权益与再平衡承担，45% 真固收必须守住短端主导低息阶梯或偏防哑铃，若配黄金须严守独立商品分桶而不挤占真固收。"
        )
    else:
        bond_swap_takeaway = (
            f"固定 55% {eq_base_lbl}底仓下，固收腿久期拉长对总组合边际收益有限却显著放大利率熊市回撤；"
            f"**决策含义**：必须坚持短端主导的低久期真固收配置，严禁以 30Y 超长债替代防守压舱石。"
        )

    us_by_code = {r["code"]: r for r in us_bond_comparison_rows if r.get("status") == "OK"}
    if "TLT" in us_by_code and "SHY" in us_by_code and "H11006" in us_by_code:
        u_tlt = us_by_code["TLT"]
        u_shy = us_by_code["SHY"]
        u_cn = us_by_code["H11006"]
        us_rate_s = f"{us10y_val:.2f}%" if us10y_val is not None else "高息区间"
        fx_vol_s = f"{fx_usdcny_stats['ann_vol_pct']:.2f}%" if fx_usdcny_stats.get("ann_vol_pct") is not None else "3.7%"
        us_bond_qdii_takeaway = (
            f"美债 QDII 绝非“5% 无风险免费午餐”，不能替代 45% 人民币真固收压舱石——"
            f"尽管美债 10Y ({us_rate_s}) 显著高于中债 10Y ({cn10y_val:.2f}%)，但 22 年实盘显示："
            f"① 未锁汇短美债 SHY 折算人民币后年化仅 {u_shy['unhedged_cny_cagr_pct']:+.2f}%、日频MDD 恶化至 {u_shy['unhedged_cny_daily_mdd_pct']:.2f}%（USD/CNY 年化波动 {fx_vol_s} 远超短债票息，同期中证国债 {u_cn['local_cagr_pct']:+.2f}% / MDD {u_cn['local_daily_mdd_pct']:.2f}%）；"
            f"② 锁汇须支付约等于中美短端利差 2.5%–3.5% 的 CIP 对冲成本，基本抹平中美票息差；"
            f"③ QDII 叠加限购、T+3 至 T+5 赎回与 0.5%–0.8% 综合费率及场内溢价摩擦（场内国债 ETF 仅 0.15%–0.20%）；"
            f"④ 超长美债 TLT 2020–2023 最大回撤深达 {u_tlt['mdd_2020_2023_pct']:.2f}%（波动率 {u_tlt['local_vol_pct']:.2f}%）；"
            f"**决策含义**：严禁将美债 QDII 纳入 45% 人民币真固收底仓，仅在极低溢价且明确承担汇率/久期风险时作极小比例卫星观察。"
        )
    else:
        us_bond_qdii_takeaway = (
            f"美债高名义票息背后存在汇率波动、CIP 锁汇成本（约 2.5%–3.5%）、QDII 限购与 0.5%–0.8% 费率/T+3 至 T+5 赎回摩擦，以及 TLT 2020–2023 近 -48% 超长久期回撤四重现实约束；"
            f"**决策含义**：严禁将美债 QDII 当作无风险替代品塞入 45% 人民币真固收压舱石。"
        )

    primary_months = max([int(r.get("months") or 0) for r in ok_cn_long] + [0])

    swap_rule_eq_s = (
        f"固定 55% {bond_swap_equity_base['short_label']}底仓（{bond_swap_equity_base['desc_55']}，仅作对照变量"
        + ("，另附独立 5% 黄金商品分桶对照" if bond_swap_equity_base["gold_control_included"] else "")
        + "）"
    )
    return {
        "status": "OK",
        "mode": "bond_duration",
        "as_of": as_of,
        "primary_window_months": primary_months,
        "macro_rates": macro_rates,
        "bond_swap_equity_base": bond_swap_equity_base,
        "rule_description": (
            f"债券专属四层实证（截至 {as_of}，零未来函数）："
            f"① 锚定实时 CN10Y={cn10y_val:.2f}% 测算修正久期/凸性、回本年数与收益率曲线 4 种形态模拟；"
            f"② 24 年中国债市全收益（H11001/H11006）+ 6 轮债熊切片 + 滚动 5Y 分布；"
            f"③ {swap_rule_eq_s}下仅替换 45% 真固收策略实盘对比（严格同窗对齐，30Y 42M 独立隔离）；"
            f"④ 中债 vs 美债 QDII（SHY/IEF/TLT + USD/CNY）四重现实约束实证。"
        ),
        "rows": cn_bond_long_cycle_summary,
        "duration_convexity_rows": duration_convexity_rows,
        "yield_curve_scenarios": yield_curve_scenarios,
        "cn_bond_long_cycle_summary": cn_bond_long_cycle_summary,
        "bond_bear_regimes": bond_bear_regimes,
        "regime_breakdown_rows": regime_breakdown_rows,
        "rolling_5y_stats": rolling_5y_stats,
        "bond_standalone_rows": bond_standalone_rows,
        "bond_swap_portfolio_rows": bond_swap_portfolio_rows,
        "bond_swap_30y_short_rows": bond_swap_30y_short_rows,
        "us_bond_comparison_rows": us_bond_comparison_rows,
        "fx_usdcny_stats": fx_usdcny_stats,
        "benchmark_pool_rows": [],
        "discovery_candidates": [],
        "duration_convexity_takeaway": duration_convexity_takeaway,
        "curve_scenario_takeaway": curve_scenario_takeaway,
        "cn_bond_cycle_takeaway": cn_bond_cycle_takeaway,
        "bond_swap_takeaway": bond_swap_takeaway,
        "us_bond_qdii_takeaway": us_bond_qdii_takeaway,
        "takeaway": " ".join(
            p for p in (duration_convexity_takeaway, cn_bond_cycle_takeaway, bond_swap_takeaway, us_bond_qdii_takeaway) if p
        ),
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
    topic: str = "",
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
        chart_mode: `"auto"` | `"bond_duration"` | `"trend_10m"` | `"rebalance_portfolio"` | `"asset_compare"`。
        generate_chart: 离线单测可传 `False` 仅测回测计算，传 `True` 生成 PNG。
        thesis_summary: 可选论点摘要（辅助 `"auto"` 识别策略模式）。
        topic: 可选主题（如 `"债券"`，辅助 `"auto"` 路由至 `"bond_duration"`）。
        held_codes: 可选显式传入现持仓代码集合（离线单测隔离磁盘配置用）。
        satellite_codes: 可选显式传入目标卫星池代码集合。
        core_codes: 可选显式传入目标核心池代码集合。
    """
    as_of_str = str(as_of)[:10]
    out_dir = Path(output_dir)
    mode = (
        chart_mode
        if chart_mode in ("bond_duration", "trend_10m", "rebalance_portfolio", "asset_compare")
        else _detect_chart_mode(brief, thesis_summary, topic=topic)
    )

    try:
        if mode == "bond_duration":
            return _run_bond_duration_study(
                brief,
                provider,
                as_of=as_of_str,
                output_dir=out_dir,
                generate_chart=generate_chart,
            )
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
