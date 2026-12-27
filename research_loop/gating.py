"""标的词典预标 + Gate 0 规则过滤 + 纯确定性质量评分（0.0 ~ 5.0）。

特性：
- 动态加载 `config/holdings.json`、`config/target_portfolio.json`、`config/decision_sync.json`；
- 内置中英文指数基金 + 债券/利率/宏观专业词典；
- Gate 0 硬规则过滤（重复稿 / 纯图 NEEDS_OCR / 篇幅不足 / 营销软文黑名单 / 标题党无证据）；
- 纯确定性质量打分（证据密度 + 结构严谨度 + 组合/指数/债券相关性 + 7日标题新颖度 - 软文惩罚）；
- 保留可选 `llm_gate1_hook` 扩展口，无 LLM API Key 时默认关闭；
- 精确映射到飞书表 1 `主题` 单选枚举值。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from data_access.content.models import CanonicalArticle, count_words, detect_language
from data_access.paths import PROJECT_ROOT

DEFAULT_HOLDINGS_PATH: Path = PROJECT_ROOT / "config" / "holdings.json"
DEFAULT_TARGET_PORTFOLIO_PATH: Path = PROJECT_ROOT / "config" / "target_portfolio.json"
DEFAULT_DECISION_SYNC_PATH: Path = PROJECT_ROOT / "config" / "decision_sync.json"

# 飞书表 1 `主题` 实表合法单选选项
FEISHU_TOPICS: Tuple[str, ...] = (
    "债券",
    "基金筛选",
    "宽基",
    "红利",
    "海外投资",
    "定投",
    "量化",
    "港股",
    "资产配置",
    "黄金",
    "市场信号",
    "科技",
    "其他",
)

# 飞书表 1 `AI门禁状态` 实表合法单选选项
FEISHU_AI_GATE_STATUS_OPTIONS: Tuple[str, ...] = (
    "PASS",
    "FAIL-缺源或口径冲突",
    "DATA_UNAVAILABLE",
)

# 内置中英文专业词典（按领域归类）
DOMAIN_LEXICON: Dict[str, Tuple[str, ...]] = {
    "bond": (
        "国债",
        "短融",
        "久期",
        "信用利差",
        "收益率曲线",
        "十年期",
        "10年期",
        "30年国债",
        "超长债",
        "利率债",
        "信用债",
        "纯债",
        "政金债",
        "期限利差",
        "债市",
        "债券",
        "固收",
        "cn10y",
        "us10y",
        "treasury",
        "treasuries",
        "duration",
        "fomc",
        "credit spread",
        "yield curve",
        "sovereign bond",
        "fixed income",
        "term premium",
        "real yield",
        "tips",
        "federal reserve",
        "monetary policy",
        "policy rate",
        "quantitative tightening",
        "fed funds",
        "bond",
        "bonds",
        "美债",
        "中债",
        "央行",
        "降息",
        "加息",
        "缩表",
        "货币政策",
        "美联储",
    ),
    "broad_index": (
        "沪深300",
        "中证500",
        "中证1000",
        "上证50",
        "创业板",
        "科创50",
        "宽基",
        "全收益",
        "指数基金",
        "etf",
        "估值分位",
        "市盈率",
        "市净率",
        "csi 300",
        "csi300",
        "index fund",
        "passive investing",
        "equity risk premium",
        "erp",
    ),
    "dividend": (
        "红利",
        "红利低波",
        "红利指数",
        "中证红利",
        "央企红利",
        "港股红利",
        "股息率",
        "高股息",
        "分红",
        "红利税",
        "dividend",
        "dividend yield",
        "low volatility",
        "low vol",
    ),
    "overseas": (
        "标普500",
        "纳指",
        "纳斯达克",
        "美股",
        "qdii",
        "折溢价",
        "溢价率",
        "iopv",
        "cape",
        "shiller",
        "s&p 500",
        "sp500",
        "nasdaq",
        "us equity",
        "msci world",
        "global equity",
        "海外",
    ),
    "hk": (
        "恒生科技",
        "恒生指数",
        "港股",
        "港股通",
        "香港证券",
        "港股创新药",
        "hstech",
        "hang seng",
    ),
    "gold": (
        "黄金",
        "金价",
        "现货黄金",
        "黄金etf",
        "comex",
        "gold",
        "bullion",
    ),
    "asset_allocation": (
        "资产配置",
        "股债平衡",
        "股债性价比",
        "erp",
        "再平衡",
        "永久组合",
        "全天候",
        "风险平价",
        "回撤控制",
        "asset allocation",
        "rebalancing",
        "60/40",
        "risk parity",
        "portfolio construction",
        "diversification",
    ),
    "quant": (
        "指增",
        "量化",
        "因子",
        "多因子",
        "动量",
        "趋势跟踪",
        "10月均线",
        "均线",
        "回测",
        "夏普",
        "西蒙斯",
        "factor investing",
        "trend following",
        "momentum",
        "backtest",
        "sharpe",
        "systematic",
        "quantitative",
    ),
    "fund_selection": (
        "基金筛选",
        "跟踪误差",
        "费率",
        "管理费",
        "托管费",
        "联接基金",
        "a类",
        "c类",
        "场内etf",
        "场外基金",
        "调和平均",
        "编制方案",
        "expense ratio",
        "tracking error",
        "ucits",
        "etf selection",
    ),
    "dca": (
        "定投",
        "定期定额",
        "微笑曲线",
        "分批建仓",
        "dollar cost averaging",
        "dca",
    ),
    "market_signal": (
        "市场信号",
        "成交量",
        "流动性",
        "社融",
        "融资余额",
        "换手率",
        "恐慌指数",
        "vix",
        "择时",
        "market timing",
        "liquidity",
        "sentiment",
    ),
    "tech": (
        "机器人",
        "人工智能",
        "半导体",
        "芯片",
        "算力",
        "科技",
        "创新药",
        "ai",
        "robotics",
        "semiconductor",
    ),
}

# 标准 SettlementSeriesProvider 命名空间映射（关键词 -> series_id）
KEYWORD_SERIES_MAP: Tuple[Tuple[str, str], ...] = (
    ("沪深300", "etf:510300"),
    ("csi 300", "etf:510300"),
    ("csi300", "etf:510300"),
    ("中证500", "etf:510500"),
    ("创业板", "etf:159915"),
    ("科创50", "etf:588000"),
    ("红利低波", "etf:512890"),
    ("中证红利", "etf:510880"),
    ("红利指数", "etf:510880"),
    ("红利etf", "etf:510880"),
    ("央企红利", "etf:560700"),
    ("港股红利", "etf:513630"),
    ("恒生科技", "etf:513180"),
    ("hstech", "etf:513180"),
    ("恒生指数", "etf:159920"),
    ("恒生etf", "etf:159920"),
    ("香港证券", "etf:513090"),
    ("港股通创新药", "etf:159217"),
    ("创新药", "etf:159217"),
    ("机器人", "etf:562500"),
    ("工业有色", "etf:560860"),
    ("标普500", "etf:513500"),
    ("s&p 500", "etf:513500"),
    ("sp500", "etf:513500"),
    ("纳指", "etf:513100"),
    ("纳斯达克", "etf:513100"),
    ("nasdaq", "etf:513100"),
    ("黄金", "etf:518880"),
    ("gold", "etf:518880"),
    ("短融", "etf:511360"),
    ("5年国债", "etf:511010"),
    ("国债etf", "etf:511010"),
    ("30年国债", "etf:511090"),
    ("超长债", "etf:511090"),
    ("cn10y", "macro:CN10Y"),
    ("中国十年期国债", "macro:CN10Y"),
    ("十年期国债", "macro:CN10Y"),
    ("10年期国债", "macro:CN10Y"),
    ("中债10年", "macro:CN10Y"),
    ("us10y", "macro:US10Y"),
    ("美债收益率", "macro:US10Y"),
    ("十年期美债", "macro:US10Y"),
    ("10年期美债", "macro:US10Y"),
    ("10-year treasury", "macro:US10Y"),
    ("treasury yield", "macro:US10Y"),
    ("fomc", "macro:US10Y"),
    ("federal reserve", "macro:US10Y"),
    ("中美利差", "macro:US_CN_10Y_SPREAD"),
    ("红利低波股息率", "dy:csindex:H30269"),
    ("h30269", "dy:csindex:H30269"),
    ("000922", "dy:csindex:000922"),
    ("沪深300估值", "val:csindex:000300:pe2"),
    ("000300", "val:csindex:000300:pe2"),
    ("shiller", "val:shiller:cape"),
    ("cape", "val:shiller:cape"),
)

# 法定格式/行政公告噪音黑名单（Gate 0 硬拦截，即使 Tier S / 人工 #精读 也不允许绕过）
STATUTORY_FILING_NOISE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"基金合同"),
    re.compile(r"托管协议"),
    re.compile(r"招募说明书"),
    re.compile(r"基金产品资料概要"),
    re.compile(r"發[行]章程|发行章程"),
    re.compile(r"基金[說说]明[書书]"),
    re.compile(r"发售公告"),
    re.compile(r"上市交易公告书"),
    re.compile(r"资产净值公告"),
    re.compile(r"节假日休市安排"),
    re.compile(r"休市安排的通知"),
    re.compile(r"储值账户运营"),
    re.compile(r"支付机构"),
)

# 强营销/垃圾软文黑名单（命中即 Gate 0 REJECT）
SPAM_BLACKLIST_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"加\s*[vV微]\s*[:：]?\s*[a-zA-Z0-9_-]{0,20}"),
    re.compile(r"加微信(?:领|进|咨询|领取|获取)"),
    re.compile(r"扫码(?:领|进群|添加|加微|获取)(?:牛股|资料|代码|福利|课程)"),
    re.compile(r"私域群"),
    re.compile(r"限时早鸟"),
    re.compile(r"开户返佣"),
    re.compile(r"(?:免费|限时)领(?:取)?(?:牛股|涨停|代码|秘籍)"),
    re.compile(r"(?:荐股群|牛股群|内部消息群|主力建仓群)"),
    re.compile(r"稳赚不赔|保本高收益|日赚\d+"),
)

# 软性营销惩罚词（用于评分扣分，不直接一票否决）
SOFT_PROMO_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"知识星球|付费专栏|训练营|早鸟价|限时特惠|优惠券"),
    re.compile(r"点击(?:下方)?链接购买|立即报名|扫码订阅|联系客服"),
    re.compile(r"赞助商|sponsored\s+post|affiliate\s+link", re.IGNORECASE),
)

# 标题党情绪词
CLICKBAIT_TITLE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"震惊|炸裂|史诗级|彻底疯了|赶紧上车|马上翻倍|暴涨预警|散户必看|最后的逃命机会|错过拍断大腿"),
    re.compile(r"紧急通知|重大利好来袭|主力曝光|明天满仓|闭眼抄底|全网疯传"),
    re.compile(r"\b(?:shocking|guaranteed\s+returns|get\s+rich\s+quick|you\s+won't\s+believe)\b", re.IGNORECASE),
)

# 数据/证据密度正则
_PCT_RE = re.compile(r"[+-]?\d+(?:\.\d+)?\s*%")
_BPS_RE = re.compile(r"[+-]?\d+(?:\.\d+)?\s*(?:bp|bps|个基点|基点)\b", re.IGNORECASE)
_METRIC_NUM_RE = re.compile(
    r"(?:PE|PB|ROE|CAPE|ERP|CAGR|MDD|YTM|收益率|股息率|溢价率|折价率|久期|回撤|分位|夏普|波动率|通胀|利率|yield|spread|duration|drawdown|ratio|percentile)\s*[:：约达为]?\s*[+-]?\d+(?:\.\d+)?",
    re.IGNORECASE,
)
_YEAR_DATE_RE = re.compile(r"\b(?:19\d{2}|20[0-3]\d)(?:[-/.年]\d{1,2})?")
_EMPIRICAL_TERM_RE = re.compile(
    r"(?:回测|实证|相关性|R²|R\^2|样本|分位数|历史数据|中位数|标准差|回归|显著|全收益|后复权|调和平均|滚动窗口|"
    r"empirical|backtest|regression|correlation|percentile|median|volatility|drawdown|sharpe|sample|evidence|total\s+return)",
    re.IGNORECASE,
)
_RISK_RIGOR_RE = re.compile(
    r"(?:风险|前提|假设|局限|边界|反例|缺点|警惕| caveats?|limitations?|assumptions?|risks?|downside|counterexample|methodology|drawback|however|on the other hand)",
    re.IGNORECASE,
)
_SIX_DIGIT_CODE_RE = re.compile(r"(?<!\d)((?:51|56|58|15|16)\d{4})(?!\d)")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")
_CJK_BI_RE = re.compile(r"[\u4e00-\u9fff]+")


@dataclass
class EntityDictionary:
    """动态加载的持仓、目标组合与核心 ETF 池词典。"""

    holdings_codes: Dict[str, str] = field(default_factory=dict)  # code -> name
    target_core_codes: Dict[str, str] = field(default_factory=dict)  # code -> name
    target_satellite_codes: Dict[str, str] = field(default_factory=dict)  # code -> name
    core_pool_codes: Dict[str, Dict[str, str]] = field(default_factory=dict)  # code -> {name, category}
    all_known_codes: Dict[str, str] = field(default_factory=dict)  # code -> name
    name_to_code: Dict[str, str] = field(default_factory=dict)  # normalized alias -> code


@dataclass
class EntityPreTag:
    """文章标的与专业词典预标结果。"""

    matched_codes: List[str] = field(default_factory=list)
    matched_series: List[str] = field(default_factory=list)
    matched_terms: List[str] = field(default_factory=list)
    holdings_hit: List[str] = field(default_factory=list)
    target_core_hit: List[str] = field(default_factory=list)
    domain_categories: List[str] = field(default_factory=list)
    has_numeric_evidence: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GateResult:
    """Gate 0 规则闸门与确定性质量评分输出。"""

    article_id: str
    verdict: str  # PASS_DEEP | PASS_DIGEST | REJECT
    score: float  # 0.0 ~ 5.0
    reason: str
    topic: str  # 飞书表 1 精确单选值
    ai_gate_status: str  # PASS | FAIL-缺源或口径冲突 | DATA_UNAVAILABLE
    flags: List[str] = field(default_factory=list)
    score_breakdown: Dict[str, float] = field(default_factory=dict)
    pretag: EntityPreTag = field(default_factory=EntityPreTag)
    llm_gate1_status: str = "LLM_DISABLED_BY_CONFIG"
    reject_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d


def _safe_load_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _clean_etf_alias(name: str) -> List[str]:
    """从 ETF 名称派生常见简称别名，用于正文实体匹配。"""
    base = (name or "").strip()
    if not base:
        return []
    aliases = [base]
    # 去除括号备注与常见基金公司后缀
    no_paren = re.sub(r"[（(][^）)]*[）)]", "", base).strip()
    if no_paren and no_paren not in aliases:
        aliases.append(no_paren)
    stripped_issuer = re.sub(r"(?:华夏|万家|工银|易方达|华泰柏瑞|南方|嘉实|博时|广发)$", "", no_paren).strip()
    if len(stripped_issuer) >= 3 and stripped_issuer not in aliases:
        aliases.append(stripped_issuer)
    no_etf = re.sub(r"(?:指数)?ETF$", "", stripped_issuer, flags=re.IGNORECASE).strip()
    if len(no_etf) >= 2 and no_etf not in aliases:
        aliases.append(no_etf)
    return aliases


def load_entity_dictionary(
    *,
    holdings_path: Path = DEFAULT_HOLDINGS_PATH,
    target_portfolio_path: Path = DEFAULT_TARGET_PORTFOLIO_PATH,
    decision_sync_path: Path = DEFAULT_DECISION_SYNC_PATH,
) -> EntityDictionary:
    """从三大配置文件动态加载实盘持仓、目标组合与核心 ETF 池词典。"""
    dic = EntityDictionary()

    holdings_cfg = _safe_load_json(holdings_path)
    for item in holdings_cfg.get("holdings") or []:
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip()
        if code:
            dic.holdings_codes[code] = name
            dic.all_known_codes[code] = name

    target_cfg = _safe_load_json(target_portfolio_path)
    tracks = (target_cfg.get("target_architecture") or {}).get("tracks") or {}
    for track_key, track in tracks.items():
        if not isinstance(track, dict):
            continue
        is_satellite = "satellite" in track_key
        for asset in track.get("assets") or []:
            code = str(asset.get("code") or "").strip()
            name = str(asset.get("name") or "").strip()
            if code:
                if is_satellite:
                    dic.target_satellite_codes[code] = name
                else:
                    dic.target_core_codes[code] = name
                dic.all_known_codes.setdefault(code, name)
        for cand in track.get("candidate_pool") or []:
            code = str(cand.get("code") or "").strip()
            name = str(cand.get("name") or "").strip()
            if code:
                dic.target_satellite_codes[code] = name
                dic.all_known_codes.setdefault(code, name)

    sync_cfg = _safe_load_json(decision_sync_path)
    for item in sync_cfg.get("core_etf_fnr_pool") or []:
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip()
        category = str(item.get("category") or "").strip()
        if code:
            dic.core_pool_codes[code] = {"name": name, "category": category}
            dic.all_known_codes.setdefault(code, name)

    # 补充默认核心桶（防配置缺失）
    for code, name in (
        ("511360", "短融ETF"),
        ("511010", "国债ETF"),
        ("510300", "沪深300ETF"),
        ("512890", "红利低波ETF"),
        ("513500", "标普500ETF"),
        ("518880", "黄金ETF"),
    ):
        dic.all_known_codes.setdefault(code, name)

    for code, name in dic.all_known_codes.items():
        for alias in _clean_etf_alias(name):
            key = alias.lower()
            if len(key) >= 2 and key not in dic.name_to_code:
                dic.name_to_code[key] = code

    return dic


def _term_in_text(term: str, lower_text: str) -> bool:
    t = term.lower()
    if all(ord(ch) < 128 for ch in t):
        # 英文词用单词边界匹配，避免 "ai" 匹配 "daily" / "gain"
        return re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", lower_text) is not None
    return t in lower_text


def pretag_article(
    article: CanonicalArticle,
    entity_dict: Optional[EntityDictionary] = None,
) -> EntityPreTag:
    """对文章执行标的与专业领域词典预标。"""
    dic = entity_dict or load_entity_dictionary()
    full_text = f"{article.title}\n{article.plain_text or article.clean_markdown}"
    lower_text = full_text.lower()

    matched_codes: List[str] = []
    seen_codes: Set[str] = set()

    def _add_code(c: str) -> None:
        if c and c not in seen_codes:
            seen_codes.add(c)
            matched_codes.append(c)

    # 1) 显式 6 位 ETF 代码
    for m in _SIX_DIGIT_CODE_RE.findall(full_text):
        if m in dic.all_known_codes or m.startswith(("51", "56", "58", "15", "16")):
            _add_code(m)

    # 2) 动态配置的持仓/目标/核心 ETF 名称别名
    for alias, code in dic.name_to_code.items():
        if _term_in_text(alias, lower_text):
            _add_code(code)

    # 3) 标准化 series_id 映射
    matched_series: List[str] = []
    seen_series: Set[str] = set()

    def _add_series(s: str) -> None:
        if s and s not in seen_series:
            seen_series.add(s)
            matched_series.append(s)

    for code in matched_codes:
        _add_series(f"etf:{code}")

    for kw, sid in KEYWORD_SERIES_MAP:
        if _term_in_text(kw, lower_text):
            _add_series(sid)
            if sid.startswith("etf:"):
                _add_code(sid.split(":", 1)[1])

    # 4) 专业领域词典匹配
    matched_terms: List[str] = []
    seen_terms: Set[str] = set()
    domain_categories: List[str] = []
    for cat, terms in DOMAIN_LEXICON.items():
        cat_hits = 0
        for term in terms:
            if _term_in_text(term, lower_text):
                cat_hits += 1
                if term not in seen_terms:
                    seen_terms.add(term)
                    matched_terms.append(term)
        if cat_hits > 0:
            domain_categories.append(cat)

    holdings_hit = [c for c in matched_codes if c in dic.holdings_codes]
    target_core_hit = [
        c for c in matched_codes if c in dic.target_core_codes or c in dic.target_satellite_codes
    ]

    has_numeric = bool(
        _PCT_RE.search(full_text)
        or _BPS_RE.search(full_text)
        or _METRIC_NUM_RE.search(full_text)
        or bool(matched_codes)
    )

    return EntityPreTag(
        matched_codes=matched_codes,
        matched_series=matched_series,
        matched_terms=matched_terms,
        holdings_hit=holdings_hit,
        target_core_hit=target_core_hit,
        domain_categories=domain_categories,
        has_numeric_evidence=has_numeric,
    )


def map_feishu_topic(
    article: CanonicalArticle,
    pretag: EntityPreTag,
    source_topics: Optional[Sequence[str]] = None,
) -> str:
    """将文章精确映射到飞书表 1 `主题` 单选合法值。"""
    title_low = (article.title or "").lower()
    body_low = (article.plain_text or article.clean_markdown or "").lower()
    combined = f"{title_low}\n{body_low}"

    scores: Dict[str, float] = {t: 0.0 for t in FEISHU_TOPICS if t != "其他"}

    category_to_topic = {
        "bond": "债券",
        "fund_selection": "基金筛选",
        "broad_index": "宽基",
        "dividend": "红利",
        "overseas": "海外投资",
        "dca": "定投",
        "quant": "量化",
        "hk": "港股",
        "asset_allocation": "资产配置",
        "gold": "黄金",
        "market_signal": "市场信号",
        "tech": "科技",
    }

    for cat, topic in category_to_topic.items():
        terms = DOMAIN_LEXICON.get(cat, ())
        for term in terms:
            if _term_in_text(term, title_low):
                scores[topic] += 4.5
            elif _term_in_text(term, combined):
                scores[topic] += 1.0

    # 根据命中 ETF 代码加权（标题内主提及权重更高，避免正文附带对比标的喧宾夺主）
    code_topic_map = {
        "511010": "债券",
        "511020": "债券",
        "511090": "债券",
        "511360": "债券",
        "512890": "红利",
        "510880": "红利",
        "560700": "红利",
        "513630": "红利",
        "510300": "宽基",
        "510500": "宽基",
        "159915": "宽基",
        "588000": "宽基",
        "513500": "海外投资",
        "513100": "海外投资",
        "513180": "港股",
        "159920": "港股",
        "513090": "港股",
        "159217": "港股",
        "518880": "黄金",
        "562500": "科技",
    }
    for code in pretag.matched_codes:
        t = code_topic_map.get(code)
        if t:
            scores[t] += 3.5 if code in title_low else 1.5

    # 来源配置主题先验
    src_topic_map = {
        "bond_fixed_income": "债券",
        "central_bank_rates": "债券",
        "duration": "债券",
        "credit_spread": "债券",
        "treasury_liquidity": "债券",
        "dividend_factor": "红利",
        "quant_fund": "量化",
        "trend_following": "量化",
        "asset_allocation": "资产配置",
        "etf_portfolio": "资产配置",
        "qdii_us_equity": "海外投资",
        "gold_macro": "黄金",
        "index_fund": "宽基",
    }
    for st in source_topics or ():
        t = src_topic_map.get(str(st).lower())
        if t:
            scores[t] += 1.2

    best_topic, best_score = max(scores.items(), key=lambda kv: kv[1])
    if best_score <= 0.5:
        return "其他"
    return best_topic


def _title_tokens(title: str) -> Set[str]:
    low = (title or "").lower()
    tokens: Set[str] = set(_ASCII_WORD_RE.findall(low))
    for run in _CJK_BI_RE.findall(low):
        if len(run) == 1:
            tokens.add(run)
        else:
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
    return tokens


def _compute_title_novelty(title: str, recent_titles: Sequence[str]) -> float:
    """与近 7 天标题集合做 Jaccard 相似度去重，返回 0.0 ~ 0.8 新颖度分。"""
    if not recent_titles:
        return 0.8
    cur = _title_tokens(title)
    if not cur:
        return 0.4
    max_sim = 0.0
    for old in recent_titles:
        if not old or old.strip() == (title or "").strip():
            continue
        other = _title_tokens(old)
        if not other:
            continue
        inter = len(cur & other)
        union = len(cur | other)
        if union > 0:
            sim = inter / union
            if sim > max_sim:
                max_sim = sim
    # max_sim >= 0.75 视为高度雷同标题，仅给 0.1；完全新鲜给 0.8
    if max_sim >= 0.75:
        return 0.1
    if max_sim >= 0.50:
        return 0.35
    if max_sim >= 0.30:
        return 0.6
    return 0.8


def _is_manual_deep(article: CanonicalArticle) -> bool:
    title = article.title or ""
    body_head = (article.plain_text or article.clean_markdown or "")[:300]
    raw_meta = article.raw_meta or {}
    if "#精读" in title or "#精读" in body_head:
        return True
    if raw_meta.get("force_deep") or raw_meta.get("manual_deep"):
        return True
    tags = raw_meta.get("tags") or []
    if isinstance(tags, (list, tuple)) and any("#精读" in str(t) or str(t) == "精读" for t in tags):
        return True
    return False


def _detect_statutory_filing_noise(article: CanonicalArticle) -> List[str]:
    """检测法定格式文件/行政事务公告噪音（命中即 Gate 0 硬拦截，不放行 Tier S）。

    - 对所有渠道：严格检查标题，避免策略干货文章正文顺带提及“招募说明书/基金合同”被误杀；
    - 对 `official_filing` 渠道：额外检查正文前 300 字抬头，拦截标题简略的法定格式文件。
    """
    title = article.title or ""
    body_head = (article.plain_text or article.clean_markdown or "")[:300]
    target = f"{title}\n{body_head}" if (article.channel_type or "").lower() == "official_filing" else title
    hits: List[str] = []
    for pat in STATUTORY_FILING_NOISE_PATTERNS:
        m = pat.search(target)
        if m:
            hits.append(m.group(0))
    return hits


def _detect_spam_matches(text: str) -> List[str]:
    hits: List[str] = []
    for pat in SPAM_BLACKLIST_PATTERNS:
        m = pat.search(text)
        if m:
            hits.append(m.group(0))
    return hits


def _is_clickbait_title(title: str) -> bool:
    return any(pat.search(title or "") for pat in CLICKBAIT_TITLE_PATTERNS)


def evaluate_article_gate(
    article: CanonicalArticle,
    *,
    entity_dict: Optional[EntityDictionary] = None,
    recent_titles: Sequence[str] = (),
    source_topics: Optional[Sequence[str]] = None,
    llm_gate1_hook: Optional[Callable[[CanonicalArticle, GateResult], Optional[Dict[str, Any]]]] = None,
) -> GateResult:
    """执行 Gate 0 硬规则过滤 + 纯确定性质量评分（0.0 ~ 5.0）。"""
    dic = entity_dict or load_entity_dictionary()
    pretag = pretag_article(article, dic)
    topic = map_feishu_topic(article, pretag, source_topics=source_topics)

    body = article.plain_text or article.clean_markdown or ""
    full_text = f"{article.title}\n{body}"
    word_count = article.word_count if article.word_count > 0 else count_words(body or article.title)
    lang = (article.language or detect_language(body or article.title) or "zh").lower()
    tier = (article.source_tier or "B").upper().strip()
    manual_deep = _is_manual_deep(article)
    is_l0_or_s = tier == "S" or article.channel_type == "feishu_inbox" or manual_deep

    flags: List[str] = []
    if manual_deep:
        flags.append("MANUAL_DEEP")
    if pretag.holdings_hit:
        flags.append("HOLDINGS_HIT")
    if pretag.target_core_hit:
        flags.append("TARGET_CORE_HIT")

    # ── Gate 0.0 法定格式/行政公告噪音硬拦截（Tier S 亦不可绕过）────────────────
    statutory_hits = _detect_statutory_filing_noise(article)
    if statutory_hits:
        flags.append("STATUTORY_FILING_NOISE")
        return GateResult(
            article_id=article.article_id,
            verdict="REJECT",
            score=0.0,
            reason=f"Gate0[STATUTORY_FILING_NOISE]: 命中法定格式/行政公告噪音黑名单 ({', '.join(statutory_hits[:3])})",
            topic=topic,
            ai_gate_status="FAIL-缺源或口径冲突",
            flags=flags,
            score_breakdown={"statutory_filing_reject": 0.0},
            pretag=pretag,
            reject_reason="STATUTORY_FILING_NOISE",
        )

    # ── Gate 0.1 重复稿 ────────────────────────────────────────────────────────
    if article.near_dup_of:
        flags.append("DUPLICATE")
        return GateResult(
            article_id=article.article_id,
            verdict="REJECT",
            score=0.0,
            reason=f"Gate0[DUPLICATE]: 近重复稿件 (near_dup_of={article.near_dup_of})",
            topic=topic,
            ai_gate_status="FAIL-缺源或口径冲突",
            flags=flags,
            score_breakdown={},
            pretag=pretag,
            reject_reason="DUPLICATE",
        )

    # ── Gate 0.2 纯图长文（不误杀，转 PASS_DIGEST + NEEDS_OCR）────────────────
    if word_count < 200 and int(article.image_count or 0) >= 3:
        flags.append("NEEDS_OCR")
        return GateResult(
            article_id=article.article_id,
            verdict="PASS_DIGEST",
            score=2.6,
            reason=f"Gate0[NEEDS_OCR]: 纯图长文(words={word_count}, images={article.image_count})转简报池防误杀",
            topic=topic,
            ai_gate_status="DATA_UNAVAILABLE",
            flags=flags,
            score_breakdown={"needs_ocr_floor": 2.6},
            pretag=pretag,
        )

    # ── Gate 0.3 营销软文黑名单 ────────────────────────────────────────────────
    spam_hits = _detect_spam_matches(full_text)
    if spam_hits:
        flags.append("SPAM_BLACKLIST")
        return GateResult(
            article_id=article.article_id,
            verdict="REJECT",
            score=0.0,
            reason=f"Gate0[SPAM]: 命中营销软文黑名单 ({', '.join(spam_hits[:3])})",
            topic=topic,
            ai_gate_status="FAIL-缺源或口径冲突",
            flags=flags,
            score_breakdown={"spam_reject": 0.0},
            pretag=pretag,
            reject_reason="SPAM_BLACKLIST",
        )

    # ── Gate 0.4 标题党且正文无数字/百分比/标的实体 ────────────────────────────
    if _is_clickbait_title(article.title) and not pretag.has_numeric_evidence:
        flags.append("CLICKBAIT_NO_EVIDENCE")
        return GateResult(
            article_id=article.article_id,
            verdict="REJECT",
            score=0.2,
            reason="Gate0[CLICKBAIT]: 标题情绪夸张且正文无数字/百分比/标的证据",
            topic=topic,
            ai_gate_status="FAIL-缺源或口径冲突",
            flags=flags,
            score_breakdown={"clickbait_reject": 0.2},
            pretag=pretag,
            reject_reason="CLICKBAIT_NO_EVIDENCE",
        )

    # ── Gate 0.5 非 L0 / Tier S / 人工 #精读 篇幅门槛 ─────────────────────────
    min_words = 180 if lang == "en" else 300
    if not is_l0_or_s and word_count < min_words:
        flags.append("TOO_SHORT")
        return GateResult(
            article_id=article.article_id,
            verdict="REJECT",
            score=0.8,
            reason=f"Gate0[SHORT]: 非TierS/非人工精读且字数不足(words={word_count} < {min_words}, lang={lang})",
            topic=topic,
            ai_gate_status="FAIL-缺源或口径冲突",
            flags=flags,
            score_breakdown={"short_reject": 0.8},
            pretag=pretag,
            reject_reason="TOO_SHORT",
        )

    # ── 纯确定性质量评分（0.0 ~ 5.0）──────────────────────────────────────────
    # 1) 数据/证据密度（0.0 ~ 1.5）
    pct_hits = len(_PCT_RE.findall(full_text))
    bps_hits = len(_BPS_RE.findall(full_text))
    metric_hits = len(_METRIC_NUM_RE.findall(full_text))
    date_hits = len(_YEAR_DATE_RE.findall(full_text))
    empirical_hits = len(_EMPIRICAL_TERM_RE.findall(full_text))

    evidence_score = (
        min(0.45, pct_hits * 0.09)
        + min(0.25, bps_hits * 0.12)
        + min(0.35, metric_hits * 0.12)
        + min(0.20, date_hits * 0.05)
        + min(0.25, empirical_hits * 0.08)
    )
    evidence_score = round(min(1.5, evidence_score), 3)

    # 2) 结构严谨度（0.0 ~ 1.2）
    md_text = article.clean_markdown or body
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", md_text) if len(p.strip()) >= 20]
    headings = len(re.findall(r"(?m)^#{1,4}\s+\S+", md_text))
    bullets = len(re.findall(r"(?m)^\s*(?:[-*•]|\d+[.、)])\s+\S+", md_text))
    risk_hits = len(_RISK_RIGOR_RE.findall(full_text))

    length_bonus = 0.35 if word_count >= 1200 else (0.25 if word_count >= 600 else (0.15 if word_count >= 250 else 0.05))
    para_bonus = min(0.30, len(paragraphs) * 0.06)
    outline_bonus = min(0.25, headings * 0.08 + bullets * 0.03)
    risk_bonus = min(0.30, risk_hits * 0.10)
    structure_score = round(min(1.2, length_bonus + para_bonus + outline_bonus + risk_bonus), 3)

    # 3) 指数、债券与持仓组合相关性（0.0 ~ 1.5）
    rel_score = 0.0
    if pretag.holdings_hit:
        rel_score += min(0.55, 0.35 + 0.10 * (len(pretag.holdings_hit) - 1))
    if pretag.target_core_hit:
        rel_score += min(0.55, 0.35 + 0.10 * (len(pretag.target_core_hit) - 1))
    if pretag.matched_series:
        rel_score += min(0.35, len(pretag.matched_series) * 0.12)
    rel_score += min(0.45, len(pretag.matched_terms) * 0.07)
    if "bond" in pretag.domain_categories or "broad_index" in pretag.domain_categories or "dividend" in pretag.domain_categories:
        rel_score += 0.15
    if tier == "S":
        rel_score += 0.25
    elif tier == "A":
        rel_score += 0.10
    relevance_score = round(min(1.5, rel_score), 3)

    # 4) 近 7 天标题去重新颖度（0.0 ~ 0.8）
    novelty_score = round(_compute_title_novelty(article.title, recent_titles), 3)

    # 5) 软文惩罚（0.0 ~ -1.5）
    soft_promo_hits = sum(len(pat.findall(full_text)) for pat in SOFT_PROMO_PATTERNS)
    exclam_excess = max(0, (article.title or "").count("!") + (article.title or "").count("！") - 2)
    promo_penalty = round(min(1.5, soft_promo_hits * 0.35 + exclam_excess * 0.15), 3)
    if soft_promo_hits > 0:
        flags.append(f"SOFT_PROMO({soft_promo_hits})")

    raw_total = evidence_score + structure_score + relevance_score + novelty_score - promo_penalty
    total_score = round(max(0.0, min(5.0, raw_total)), 2)

    breakdown = {
        "evidence_density": evidence_score,
        "structure_rigor": structure_score,
        "portfolio_relevance": relevance_score,
        "novelty": novelty_score,
        "promo_penalty": -promo_penalty,
    }

    # 路由判定
    if manual_deep:
        verdict = "PASS_DEEP"
        reason = f"人工#精读直通(score={total_score:.2f})"
    elif (tier == "S" and total_score >= 2.8) or total_score >= 3.4:
        verdict = "PASS_DEEP"
        reason = f"确定性评分达深研线(score={total_score:.2f}, tier={tier}, topic={topic})"
    elif total_score >= 2.4:
        verdict = "PASS_DIGEST"
        reason = f"确定性评分入简报池(score={total_score:.2f}, tier={tier}, topic={topic})"
    else:
        verdict = "REJECT"
        reason = f"确定性评分低于门槛(score={total_score:.2f} < 2.40)"

    ai_gate_status = "PASS" if verdict in ("PASS_DEEP", "PASS_DIGEST") else "FAIL-缺源或口径冲突"

    result = GateResult(
        article_id=article.article_id,
        verdict=verdict,
        score=total_score,
        reason=reason,
        topic=topic,
        ai_gate_status=ai_gate_status,
        flags=flags,
        score_breakdown=breakdown,
        pretag=pretag,
        llm_gate1_status="LLM_DISABLED_BY_CONFIG",
        reject_reason="LOW_SCORE" if verdict == "REJECT" else None,
    )

    # 预留可选 LLM Gate 1 钩子（默认关闭，仅在调用方显式注入且返回非空覆盖时生效）
    if llm_gate1_hook is not None:
        override = llm_gate1_hook(article, result)
        if isinstance(override, dict):
            result.llm_gate1_status = str(override.get("status") or "LLM_HOOK_APPLIED")
            if override.get("verdict") in ("PASS_DEEP", "PASS_DIGEST", "REJECT"):
                result.verdict = str(override["verdict"])
            if isinstance(override.get("score"), (int, float)):
                result.score = round(max(0.0, min(5.0, float(override["score"]))), 2)
            if override.get("reason"):
                result.reason = f"{result.reason} | LLM:{override['reason']}"

    return result
