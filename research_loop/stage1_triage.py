"""Stage 1：纯规则/正则 ThesisCard 抽取 + 7 日滑窗聚类与 4 类冲突检测 + 飞书表 1 幂等入库。

严格遵守架构与安全边界：
- 零外部 LLM API Key 依赖；
- 飞书表 1 写入全部经 `DecisionSyncService.upsert_article_record(...)` 写权限防火墙，
  绝不触碰任何人类不可写列（`r0_triage_action`/`triage_done`/`eval_progress`/
  `eval_date`/`my_initial_view`/`my_conclusion`/`ai_reference`）；
- `ai_gate_status` 严格限定为飞书实表合法单选值：`PASS` / `FAIL-缺源或口径冲突` / `DATA_UNAVAILABLE`。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from data_access.content.dedup import canonicalize_url
from data_access.content.models import (
    DEFAULT_SOURCES_CONFIG_PATH,
    CanonicalArticle,
    load_content_sources,
    utc_now_iso,
)
from data_access.content.store import ResearchLoopStore
from data_access.paths import PROJECT_ROOT
from decision_ops.sync_service import DecisionSyncService, _extract_cell_text
from research_loop.gating import (
    DEFAULT_DECISION_SYNC_PATH,
    DEFAULT_HOLDINGS_PATH,
    DEFAULT_TARGET_PORTFOLIO_PATH,
    EntityDictionary,
    FEISHU_AI_GATE_STATUS_OPTIONS,
    FEISHU_TOPICS,
    GateResult,
    load_entity_dictionary,
    pretag_article,
)

DEFAULT_POSITION_CONFIG_PATH: Path = PROJECT_ROOT / "config" / "position_config.json"

DIRECTIONS = ("BULLISH", "BEARISH", "NEUTRAL", "HEDGE", "FRAMEWORK")
HORIZONS = ("SHORT", "MEDIUM", "LONG", "EVERGREEN")

# 方向信号词典
_BULLISH_TERMS = (
    "看多",
    "做多",
    "增配",
    "超配",
    "低估",
    "便宜",
    "建仓",
    "加仓",
    "配置价值",
    "胜率高",
    "具备性价比",
    "吸引",
    "上行空间",
    "牛市",
    "反弹",
    "利好",
    "bullish",
    "overweight",
    "attractive",
    "undervalued",
    "buy",
    "upside",
    "opportunity",
    "rally",
    "easing",
    "rate cut",
)
_BEARISH_TERMS = (
    "看空",
    "做空",
    "减仓",
    "低配",
    "清仓",
    "高估",
    "泡沫",
    "昂贵",
    "警惕",
    "回调风险",
    "下行风险",
    "破位",
    "回避",
    "熊市",
    "利空",
    "bearish",
    "underweight",
    "overvalued",
    "expensive",
    "bubble",
    "sell",
    "downside",
    "recession risk",
    "headwind",
    "tightening",
)
_HEDGE_TERMS = (
    "对冲",
    "防守",
    "压舱石",
    "避险",
    "股债平衡",
    "现金停泊",
    "降低波动",
    "安全垫",
    "hedge",
    "defensive",
    "safe haven",
    "diversifier",
    "ballast",
    "downside protection",
)
_FRAMEWORK_TERMS = (
    "科普",
    "框架",
    "方法论",
    "教程",
    "复盘体系",
    "原理",
    "编制方案",
    "实证研究",
    "guide",
    "framework",
    "methodology",
    "primer",
    "explained",
    "how to",
    "working paper",
)

# 周期信号正则
_HORIZON_SHORT_RE = re.compile(
    r"(?:短期|短线|本周|本月|近1个月|1-3个月|季度内|交易日|波段|near[- ]term|short[- ]term|next\s+quarter|tactical)",
    re.IGNORECASE,
)
_HORIZON_MEDIUM_RE = re.compile(
    r"(?:中期|半年|6个月|1年|12个月|明年|年度|medium[- ]term|12[- ]month|next\s+year|cyclical)",
    re.IGNORECASE,
)
_HORIZON_LONG_RE = re.compile(
    r"(?:长期|长线|3-5年|5年|10年|跨越周期|全周期|long[- ]term|multi[- ]year|5[- ]to[- ]10|secular|decade)",
    re.IGNORECASE,
)
_HORIZON_EVERGREEN_RE = re.compile(
    r"(?:方法论|框架|永续|铁律|原则|科普|教程|evergreen|principles|handbook|primer|framework)",
    re.IGNORECASE,
)

# 硬数字主张抽取正则
_NUMERIC_CLAIM_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "dividend_yield",
        re.compile(r"(?:股息率|dividend\s+yield)\s*[:：约达为接近超过低于]?\s*([+-]?\d+(?:\.\d+)?)\s*%", re.IGNORECASE),
    ),
    (
        "premium_pct",
        re.compile(r"(?:溢价率?|折溢价|premium)\s*[:：约达为超过高达]?\s*([+-]?\d+(?:\.\d+)?)\s*%", re.IGNORECASE),
    ),
    (
        "pe",
        re.compile(r"(?:市盈率2?|PE2?|P/E)\s*[:：约达为接近]?\s*(\d+(?:\.\d+)?)\s*(?:倍|x)?", re.IGNORECASE),
    ),
    (
        "pb",
        re.compile(r"(?:市净率|PB|P/B)\s*[:：约达为接近]?\s*(\d+(?:\.\d+)?)\s*(?:倍|x)?", re.IGNORECASE),
    ),
    (
        "cape",
        re.compile(r"(?:CAPE|席勒市盈率)\s*[:：约达为]?\s*(\d+(?:\.\d+)?)", re.IGNORECASE),
    ),
    (
        "erp",
        re.compile(r"(?:ERP|股权风险溢价|equity\s+risk\s+premium)\s*[:：约达为]?\s*([+-]?\d+(?:\.\d+)?)\s*%", re.IGNORECASE),
    ),
    (
        "drawdown",
        re.compile(r"(?:最大回撤|回撤|max\s+drawdown|drawdown)\s*[:：约达为]?\s*([+-]?\d+(?:\.\d+)?)\s*%", re.IGNORECASE),
    ),
    (
        "bps_change",
        re.compile(r"([+-]?\d+(?:\.\d+)?)\s*(?:bp|bps|个基点|基点)\b", re.IGNORECASE),
    ),
    (
        "rate_pct",
        re.compile(
            r"(?:收益率|利率|年化|CAGR|通胀|yield|rate|return|cagr)\s*[:：约达为]?\s*([+-]?\d+(?:\.\d+)?)\s*%",
            re.IGNORECASE,
        ),
    ),
)

_HIGH_BETA_TECH_SERIES = frozenset({"etf:513180", "etf:513100", "etf:562500", "etf:588000"})
_QDII_SERIES = frozenset({"etf:513500", "etf:513100"})
_REVISED_INDEX_SERIES = frozenset({"etf:512890", "dy:csindex:H30269", "etf:513180"})


@dataclass
class ThesisCard:
    """Stage 1 抽取的结构化投研论点卡。"""

    thesis_id: str
    article_id: str
    source_key: str
    source_tier: str
    author_name: str
    title: str
    published_at: str
    canonical_url: str
    topic: str
    assets: List[str] = field(default_factory=list)
    primary_asset: str = ""
    related_etf_sectors: str = ""
    direction: str = "NEUTRAL"
    horizon: str = "MEDIUM"
    core_summary: str = ""
    numeric_claims: List[Dict[str, Any]] = field(default_factory=list)
    confidence: float = 0.5
    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    conflict_flag: bool = False
    priority_tier: str = "NORMAL"  # HIGH | MEDIUM | NORMAL
    ai_gate_status: str = "PASS"
    gate_score: float = 0.0
    gate_verdict: str = ""
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_store_record(self) -> Dict[str, Any]:
        """转换为 `ResearchLoopStore.upsert_thesis` 所需字段结构。"""
        return {
            "thesis_id": self.thesis_id,
            "article_id": self.article_id,
            "claim_text": self.core_summary,
            "asset_scope": ",".join(self.assets),
            "direction": self.direction,
            "horizon": self.horizon,
            "confidence": self.confidence,
            "evidence": {
                "title": self.title,
                "source_key": self.source_key,
                "source_tier": self.source_tier,
                "topic": self.topic,
                "primary_asset": self.primary_asset,
                "assets": self.assets,
                "related_etf_sectors": self.related_etf_sectors,
                "numeric_claims": self.numeric_claims,
                "priority_tier": self.priority_tier,
                "ai_gate_status": self.ai_gate_status,
                "gate_score": self.gate_score,
                "gate_verdict": self.gate_verdict,
            },
            "conflict_flag": self.conflict_flag,
            "conflict_with": self.conflicts,
            "status": "OPEN",
            "created_at": self.created_at,
        }


def _safe_load_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _infer_direction(title: str, body: str) -> str:
    title_low = (title or "").lower()
    body_low = (body or "").lower()
    combined = f"{title_low}\n{body_low}"

    def _score_terms(terms: Sequence[str]) -> float:
        score = 0.0
        for t in terms:
            tl = t.lower()
            if all(ord(c) < 128 for c in tl):
                pat = re.compile(rf"(?<![a-z0-9]){re.escape(tl)}(?![a-z0-9])")
                if pat.search(title_low):
                    score += 3.0
                score += min(3, len(pat.findall(body_low))) * 1.0
            else:
                if tl in title_low:
                    score += 3.0
                cnt = body_low.count(tl)
                score += min(3, cnt) * 1.0
        return score

    bull = _score_terms(_BULLISH_TERMS)
    bear = _score_terms(_BEARISH_TERMS)
    hedge = _score_terms(_HEDGE_TERMS)
    framework = _score_terms(_FRAMEWORK_TERMS)

    # 明确科普/框架/工作论文类文章，且无强烈单边买卖倾向时标 FRAMEWORK
    if framework >= 3.0 and abs(bull - bear) < 3.0:
        return "FRAMEWORK"
    if hedge >= 3.0 and hedge >= max(bull, bear):
        return "HEDGE"
    if bull >= 2.0 and bull >= bear + 1.5:
        return "BULLISH"
    if bear >= 2.0 and bear >= bull + 1.5:
        return "BEARISH"
    if framework >= 2.0 and max(bull, bear) < 2.0:
        return "FRAMEWORK"
    if hedge >= 2.0 and max(bull, bear) < 2.0:
        return "HEDGE"
    return "NEUTRAL"


def _infer_horizon(title: str, body: str, direction: str) -> str:
    text = f"{title}\n{body[:3000]}"
    if direction == "FRAMEWORK" or _HORIZON_EVERGREEN_RE.search(title or ""):
        return "EVERGREEN"
    if _HORIZON_LONG_RE.search(text):
        return "LONG"
    if _HORIZON_MEDIUM_RE.search(text):
        return "MEDIUM"
    if _HORIZON_SHORT_RE.search(text):
        return "SHORT"
    if _HORIZON_EVERGREEN_RE.search(text):
        return "EVERGREEN"
    return "MEDIUM"


def _extract_numeric_claims(text: str, max_items: int = 10) -> List[Dict[str, Any]]:
    claims: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    clean = re.sub(r"\s+", " ", text or "")
    for metric, pat in _NUMERIC_CLAIM_PATTERNS:
        for m in pat.finditer(clean):
            raw_num = m.group(1)
            try:
                val = float(raw_num)
            except ValueError:
                continue
            # 过滤中证表格列名「市盈率 1 / 市盈率 2」（无倍/x后缀且值<=2.0时非真实 PE 数值）
            if metric == "pe" and val <= 2.5 and not re.search(r"(?:倍|x)$", m.group(0).strip(), re.IGNORECASE):
                continue
            key = (metric, f"{val:.4f}")
            if key in seen:
                continue
            seen.add(key)
            start = max(0, m.start() - 28)
            end = min(len(clean), m.end() + 28)
            snippet = clean[start:end].strip()
            claims.append(
                {
                    "metric": metric,
                    "value": val,
                    "raw": m.group(0).strip(),
                    "snippet": snippet,
                }
            )
            if len(claims) >= max_items:
                return claims
    return claims


_BOILERPLATE_INTRO_RE = re.compile(
    r"(?:本文[是为].{0,12}(?:同名)?视频.{0,12}(?:文稿|文字稿|逐字稿|脚本|文案)"
    r"|同名视频的?(?:文稿|文字稿|逐字稿)"
    r"|视频文稿|文字实录|本期视频|欢迎收看|大家好[，,]\s*欢迎"
    r"|免责声明|风险提示\s*[:：]?\s*本文仅供参考|不构成任何投资建议|投资有风险[，,]\s*入市需谨慎"
    r"|点击上方|点击关注|欢迎关注公众号|扫码关注|点赞在看|原创不易)",
    re.IGNORECASE,
)


def _is_boilerplate_sentence(sent: str) -> bool:
    """识别视频文稿导语、免责声明与引流客套句，避免污染核心论点摘要。"""
    s = (sent or "").strip()
    if not s:
        return True
    if _BOILERPLATE_INTRO_RE.search(s):
        # 若该句很短或不含实质金融数据/指标，则直接跳过
        has_metric = bool(
            re.search(r"\d+(?:\.\d+)?\s*%|bp|PE2?|PB|CAPE|ERP|股息率|收益率|回撤|久期|均线", s, re.IGNORECASE)
        )
        if len(s) <= 90 or not has_metric:
            return True
    return False


def _build_core_summary(
    article: CanonicalArticle,
    *,
    direction: str,
    primary_asset: str,
    numeric_claims: Sequence[Dict[str, Any]],
) -> str:
    """提取 <= 180 字的核心论点摘要（剥离 Markdown 图片、裸 URL 与视频文稿导语句）。"""
    body = article.plain_text or article.clean_markdown or ""
    # 剔除 markdown 图片、保留 markdown 链接文字、剥离裸 URL 与标题符号
    clean_body = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", body)
    clean_body = re.sub(r"\[([^\]]+)\]\((?:https?://[^)]+)\)", r"\1", clean_body)
    clean_body = re.sub(r"https?://\S+", " ", clean_body)
    clean_body = re.sub(r"(?m)^#{1,6}\s+", "", clean_body)
    clean_body = re.sub(r"\s+", " ", clean_body).strip()

    # 拆分中英文句子，跳过视频导语/免责句，挑选含核心结论/数字的句子
    raw_sentences = [
        s.strip()
        for s in re.split(r"[。！？!?;\n]|(?<=[.!?])\s+(?=[A-Z0-9])", clean_body)
        if len(s.strip()) >= 16 and not re.fullmatch(r"[\W_]+", s.strip())
    ]
    sentences = [s for s in raw_sentences if not _is_boilerplate_sentence(s)]
    if not sentences:
        sentences = raw_sentences

    best_sent = ""
    best_score = -1
    for idx, sent in enumerate(sentences[:30]):
        sc = 0
        if idx < 4:
            sc += 2
        if re.search(r"\d+(?:\.\d+)?\s*%|bp|PE|PB|股息率|收益率|回撤|久期|分位|yield|rate", sent, re.IGNORECASE):
            sc += 4
        if re.search(r"结论|核心|认为|建议|表明|说明|意味着|因此|conclude|suggest|indicate|therefore", sent, re.IGNORECASE):
            sc += 3
        if 20 <= len(sent) <= 130:
            sc += 2
        if sc > best_score:
            best_score = sc
            best_sent = sent

    parts: List[str] = []
    if article.title:
        parts.append(article.title.strip()[:60])
    if best_sent and best_sent not in (article.title or ""):
        parts.append(best_sent[:95])
    if numeric_claims:
        nums = ", ".join(c["raw"] for c in numeric_claims[:2])
        parts.append(f"关键数:{nums}")

    summary = "｜".join(p for p in parts if p)
    if not summary:
        summary = f"[{direction}] {primary_asset or '宏观/资产配置'}"
    if len(summary) > 180:
        summary = summary[:177].rstrip() + "..."
    return summary


def _format_related_etf_sectors(assets: Sequence[str], entity_dict: EntityDictionary, topic: str) -> str:
    labels: List[str] = []
    for sid in assets[:6]:
        if sid.startswith("etf:"):
            code = sid.split(":", 1)[1]
            name = entity_dict.all_known_codes.get(code, "")
            labels.append(f"{code}({name})" if name else code)
        else:
            labels.append(sid)
    if not labels:
        return topic
    return ", ".join(labels)


def _generate_thesis_id(article_id: str, primary_asset: str, direction: str) -> str:
    seed = f"{article_id}|{primary_asset}|{direction}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    return f"th_{digest}"


def extract_thesis_card(
    article: CanonicalArticle,
    *,
    gate_result: Optional[GateResult] = None,
    entity_dict: Optional[EntityDictionary] = None,
) -> ThesisCard:
    """用纯规则与正则从单篇文章抽取结构化 `ThesisCard`。"""
    dic = entity_dict or load_entity_dictionary()
    pretag = gate_result.pretag if gate_result is not None else pretag_article(article, dic)
    topic = gate_result.topic if gate_result is not None else "其他"
    if topic not in FEISHU_TOPICS:
        topic = "其他"

    body = article.plain_text or article.clean_markdown or ""
    direction = _infer_direction(article.title, body)
    horizon = _infer_horizon(article.title, body, direction)
    numeric_claims = _extract_numeric_claims(f"{article.title}\n{body}")

    # 资产排序：标题/主题强相关 > 持仓 > 目标核心 > 其余 ETF > macro/dy/val
    title_low = (article.title or "").lower()
    body_low = body.lower()
    topic_preferred_codes: Dict[str, Set[str]] = {
        "红利": {"512890", "510880", "560700", "513630"},
        "债券": {"511010", "511360", "511020", "511090"},
        "宽基": {"510300", "510500", "159915", "588000"},
        "海外投资": {"513500", "513100"},
        "港股": {"513180", "159920", "513090", "159217"},
        "黄金": {"518880"},
        "科技": {"562500", "513180", "588000", "513100"},
    }
    pref_codes = topic_preferred_codes.get(topic, set())

    def _asset_priority(sid: str) -> Tuple[int, int, int, int, str]:
        code = sid.split(":", 1)[1] if sid.startswith("etf:") else ""
        in_title = 0 if (code and code in title_low) or (sid.split(":")[-1].lower() in title_low) else 1
        topic_match = 0 if (code in pref_codes or (topic == "债券" and sid.startswith("macro:")) or (topic == "红利" and sid.startswith("dy:"))) else 1
        if sid.startswith("etf:"):
            if code in dic.holdings_codes:
                bucket = 0
            elif code in dic.target_core_codes:
                bucket = 1
            elif code in dic.target_satellite_codes:
                bucket = 2
            else:
                bucket = 3
        elif sid.startswith("macro:"):
            bucket = 4
        else:
            bucket = 5
        mentions = body_low.count(code.lower()) if code else body_low.count(sid.split(":")[-1].lower())
        return (in_title, topic_match, bucket, -mentions, sid)

    assets = sorted(dict.fromkeys(pretag.matched_series), key=_asset_priority)
    primary_asset = assets[0] if assets else ""
    related_label = _format_related_etf_sectors(assets, dic, topic)
    summary = _build_core_summary(
        article,
        direction=direction,
        primary_asset=primary_asset,
        numeric_claims=numeric_claims,
    )

    gate_score = gate_result.score if gate_result is not None else 3.0
    conf = min(0.95, round(0.35 + (gate_score / 5.0) * 0.40 + min(0.20, len(numeric_claims) * 0.04), 2))
    ai_gate_status = gate_result.ai_gate_status if gate_result is not None else "PASS"
    if ai_gate_status not in FEISHU_AI_GATE_STATUS_OPTIONS:
        ai_gate_status = "PASS"

    return ThesisCard(
        thesis_id=_generate_thesis_id(article.article_id, primary_asset, direction),
        article_id=article.article_id,
        source_key=article.source_key,
        source_tier=article.source_tier,
        author_name=article.author_name,
        title=article.title,
        published_at=article.published_at,
        canonical_url=article.canonical_url,
        topic=topic,
        assets=assets,
        primary_asset=primary_asset,
        related_etf_sectors=related_label,
        direction=direction,
        horizon=horizon,
        core_summary=summary,
        numeric_claims=numeric_claims,
        confidence=conf,
        ai_gate_status=ai_gate_status,
        gate_score=gate_score,
        gate_verdict=gate_result.verdict if gate_result is not None else "",
    )


_NEGATION_BEFORE_CHASE_RE = re.compile(r"(?:严禁|禁止|禁|切忌|不要|避免|拒绝|不得|勿|不可|绝不|不)$")


def _has_affirmative_chase_phrase(text: str, phrases: Sequence[str]) -> bool:
    """检查追高/闭眼买类关键词是否在肯定语境出现（紧跟否定词如“禁追高/严禁追高/切忌追高”不误报）。"""
    for phrase in phrases:
        start = 0
        while True:
            idx = text.find(phrase, start)
            if idx < 0:
                break
            prefix = text[max(0, idx - 6) : idx].strip()
            if not _NEGATION_BEFORE_CHASE_RE.search(prefix):
                return True
            start = idx + len(phrase)
    return False


def _check_guardrail_conflicts_text(
    thesis: ThesisCard,
    full_text: str,
    position_config: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    """检测论点是否触碰 `config/position_config.json` R-001 ~ R-009 实证铁律。"""
    rules_by_id = {
        str(r.get("id")): str(r.get("name") or "")
        for r in ((position_config.get("fund_selection_guardrails") or {}).get("rules") or [])
        if r.get("id")
    }
    text = full_text or ""
    low = text.lower()
    asset_set = set(thesis.assets)
    hits: List[Dict[str, Any]] = []

    def _add(rule_id: str, severity: str, detail: str) -> None:
        hits.append(
            {
                "type": "GUARDRAIL_CONFLICT",
                "rule_id": rule_id,
                "rule_name": rules_by_id.get(rule_id, rule_id),
                "severity": severity,
                "detail": detail,
            }
        )

    # R-001: 价格指数口径混淆
    if ("价格指数" in text or "不含分红" in text) and not any(k in text for k in ("全收益", "含息", "后复权", "total return")):
        _add("R-001", "WARN", "正文引用价格指数且未见全收益/含息基准校正")

    # R-002: 高溢价 QDII 或长持 C 类
    premium_claims = [c["value"] for c in thesis.numeric_claims if c["metric"] == "premium_pct"]
    if any(v > 5.0 for v in premium_claims) and thesis.direction == "BULLISH":
        _add("R-002", "HIGH", f"论点看多但文中出现 >5% 溢价 ({max(premium_claims):.2f}%)，触碰 R-002 一票否决线")
    elif (asset_set & _QDII_SERIES) and ("高溢价" in text or "溢价" in text) and _has_affirmative_chase_phrase(
        text, ("追高", "闭眼买", "照买不误")
    ):
        _add("R-002", "HIGH", "美股 QDII 存在忽视溢价追买倾向，触碰 R-002")
    if re.search(r"(?:长期|长持|持有超过[6六]个月|持有[1-9]年).{0,15}C类", text):
        _add("R-002", "WARN", "建议长期持有 C 类份额，违背 R-002 持有>6个月选 A 类铁律")

    # R-003: 编制修订指数旧历史分位依赖
    if (asset_set & _REVISED_INDEX_SERIES) and any(k in text for k in ("历史分位", "历史最低", "十年分位")) and not any(
        k in text for k in ("修订", "改规", "扩容", "折价参考")
    ):
        _add("R-003", "WARN", "引用红利低波/恒生科技历史分位但未说明编制修订影响")

    # R-004: 算术平均 PE 口径
    if any(k in text for k in ("算术平均PE", "算术平均市盈率", "等权PE")) and "调和平均" not in text:
        _add("R-004", "HIGH", "使用易扭曲的算术平均 PE 口径，违背 R-004 调和平均 PE2 铁律")

    # R-006: 纯 PE/PB 抄底科技成长赛道
    if (asset_set & _HIGH_BETA_TECH_SERIES) and thesis.direction == "BULLISH" and any(
        k in text for k in ("PE分位", "低估值抄底", "估值极低", "市盈率处于低位", "静态PE")
    ):
        _add("R-006", "HIGH", "凭静态 PE/低估值分位看多科技成长赛道，触碰 R-006（R²<10% 边界）")

    # R-007: 全历史扩张分位或跨市场 ERP 口径错配
    if any(k in text for k in ("全历史分位", "成立以来分位")) and not any(k in text for k in ("5年滚动", "60M", "五年滚动")):
        _add("R-007", "WARN", "采用全历史扩张分位而未用 5 年滚动窗口，防中枢下漂（R-007）")
    if ("cn10y" in low or "中国十年期" in text) and any(k in text for k in ("纳指", "标普500")) and ("erp" in low or "股债性价比" in text):
        _add("R-007", "HIGH", "疑似跨市场用 CN10Y 计算美股 ERP，触碰 R-007 同币种口径铁律")

    # R-008: 假防守识别（把黄金/有色/股票当零回撤现金防守）
    if any(k in text for k in ("黄金替代现金", "黄金当现金", "有色防守", "红利替代短融", "红利低波零回撤")):
        _add("R-008", "HIGH", "将高波商品或红利股票混作零回撤现金防守垫，触碰 R-008")

    # R-009: 宏观利率单一叙事
    if any(k in text for k in ("降息长债必涨", "首次降息必涨", "美联储降息美债必涨")):
        _add("R-009", "HIGH", "宣称美联储降息长端美债必涨，触碰 R-009 宏观利率实证红线")
    if ("美债利率" in text or "us10y" in low) and ("恒生科技" in text or "etf:513180" in asset_set) and any(
        k in text for k in ("决定", "必涨", "重仓抄底")
    ):
        _add("R-009", "WARN", "以美债利率单一叙事推导恒生科技重仓操作，触碰 R-009（R²=3.7%）")

    return hits


def detect_thesis_conflicts(
    thesis: ThesisCard,
    *,
    article_text: str = "",
    recent_theses: Sequence[Mapping[str, Any]] = (),
    entity_dict: Optional[EntityDictionary] = None,
    position_config: Optional[Mapping[str, Any]] = None,
    window_days: int = 7,
) -> List[Dict[str, Any]]:
    """执行 7 天滑窗聚类与 4 类冲突/优先级检测：
    1) CROSS_SOURCE_OPPOSITION：跨信源同标的方向对立；
    2) HOLDINGS_CHALLENGE：挑战 `holdings.json` 现有持仓；
    3) GUARDRAIL_CONFLICT：触碰 `config/position_config.json` R-001~R-009 实证铁律；
    4) PORTFOLIO_CORE_HIT：命中实盘持仓或核心目标组合高优标记。
    """
    dic = entity_dict or load_entity_dictionary()
    pos_cfg = position_config if position_config is not None else _safe_load_json(DEFAULT_POSITION_CONFIG_PATH)

    conflicts: List[Dict[str, Any]] = []
    asset_set = set(thesis.assets)
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max(1, window_days))

    # 1) 7 天滑窗跨信源同标的方向对立
    opposite_dir = {"BULLISH": "BEARISH", "BEARISH": "BULLISH"}.get(thesis.direction)
    if opposite_dir and asset_set:
        for other in recent_theses:
            other_aid = str(other.get("article_id") or "")
            if other_aid == thesis.article_id:
                continue
            other_created = str(other.get("created_at") or "")
            if other_created:
                try:
                    dt = datetime.fromisoformat(other_created.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt < cutoff_dt:
                        continue
                except ValueError:
                    pass
            other_dir = str(other.get("direction") or "")
            if other_dir != opposite_dir:
                continue
            other_ev = other.get("evidence") if isinstance(other.get("evidence"), Mapping) else {}
            other_source = str(other_ev.get("source_key") or "")
            if other_source and other_source == thesis.source_key:
                continue
            other_assets = {
                a.strip()
                for a in str(other.get("asset_scope") or "").split(",")
                if a.strip()
            }
            overlap = sorted(asset_set & other_assets)
            if overlap:
                conflicts.append(
                    {
                        "type": "CROSS_SOURCE_OPPOSITION",
                        "severity": "HIGH",
                        "with_thesis_id": str(other.get("thesis_id") or ""),
                        "with_article_id": other_aid,
                        "with_source": other_source or "unknown",
                        "overlap_assets": overlap,
                        "detail": (
                            f"近{window_days}日跨信源对立: 本篇({thesis.source_key}:{thesis.direction}) "
                            f"vs {other_source or other_aid}({other_dir}) on {','.join(overlap)}"
                        ),
                    }
                )

    # 2) 挑战 holdings.json 现有持仓
    held_etf_hits = [
        sid.split(":", 1)[1]
        for sid in thesis.assets
        if sid.startswith("etf:") and sid.split(":", 1)[1] in dic.holdings_codes
    ]
    if held_etf_hits and thesis.direction == "BEARISH":
        labels = [f"{c}({dic.holdings_codes.get(c, '')})" for c in held_etf_hits]
        conflicts.append(
            {
                "type": "HOLDINGS_CHALLENGE",
                "severity": "HIGH",
                "holdings_codes": held_etf_hits,
                "detail": f"挑战现有实盘持仓({', '.join(labels)})，文章呈看空/减仓倾向",
            }
        )

    # 3) 触碰 R-001 ~ R-009 实证铁律
    guardrail_hits = _check_guardrail_conflicts_text(thesis, f"{thesis.title}\n{article_text}", pos_cfg)
    conflicts.extend(guardrail_hits)

    # 4) 持仓 / 核心目标桶高优命中标记
    target_hits = [
        sid.split(":", 1)[1]
        for sid in thesis.assets
        if sid.startswith("etf:")
        and (sid.split(":", 1)[1] in dic.target_core_codes or sid.split(":", 1)[1] in dic.target_satellite_codes)
    ]
    core_union = sorted(set(held_etf_hits) | set(target_hits))
    if core_union:
        conflicts.append(
            {
                "type": "PORTFOLIO_CORE_HIT",
                "severity": "INFO",
                "codes": core_union,
                "detail": f"命中持仓/核心目标池标的: {', '.join(core_union)}",
            }
        )

    return conflicts


def _build_feishu_conflict_summary(thesis: ThesisCard) -> str:
    """生成写入飞书表 1 `AI论点与冲突摘要` 的紧凑文本。"""
    head = f"[{thesis.direction}/{thesis.horizon}] {thesis.core_summary}"
    real_conflicts = [c for c in thesis.conflicts if c.get("type") != "PORTFOLIO_CORE_HIT"]
    if not real_conflicts:
        if any(c.get("type") == "PORTFOLIO_CORE_HIT" for c in thesis.conflicts):
            return f"{head} | 优先级:{thesis.priority_tier}(命中核心持仓池)"
        return head
    tags = "; ".join(f"{c.get('type')}:{c.get('detail', '')}" for c in real_conflicts[:3])
    text = f"{head} | 冲突预警: {tags}"
    return text[:500]


def _build_core_thesis_text(thesis: ThesisCard) -> str:
    """生成写入表 1 `核心主张` 的精炼结构化要点（干净无裸 URL 无导语）。"""
    clean_summary = re.sub(r"https?://\S+", "", thesis.core_summary or "").strip()
    clean_summary = re.sub(r"\s+", " ", clean_summary)
    if not clean_summary:
        clean_summary = (thesis.title or thesis.primary_asset or "宏观/资产配置框架").strip()
    text = f"[{thesis.direction}/{thesis.horizon}] {clean_summary}"
    return text[:260]


_METRIC_LABELS_ZH: Dict[str, str] = {
    "dividend_yield": "股息率",
    "premium_pct": "溢价率",
    "pe": "PE",
    "pb": "PB",
    "cape": "CAPE",
    "erp": "ERP",
    "drawdown": "回撤",
    "bps_change": "基点变化",
    "rate_pct": "收益率/利率",
}


def _build_retained_evidence_text(article: CanonicalArticle, thesis: ThesisCard) -> str:
    """生成写入表 1 `可保留的证据` 的硬数据清单 + 信源与原文链接。"""
    lines: List[str] = []
    if thesis.numeric_claims:
        items: List[str] = []
        for claim in thesis.numeric_claims[:5]:
            metric = _METRIC_LABELS_ZH.get(str(claim.get("metric") or ""), str(claim.get("metric") or "指标"))
            raw = str(claim.get("raw") or "").strip()
            items.append(f"{metric}({raw})" if raw else f"{metric}={claim.get('value')}")
        lines.append("硬数字主张: " + "；".join(items))
    else:
        lines.append("硬数字主张: 正文未抽取到显式定量指标（偏策略框架/理念阐述，核验需补一手数据）")

    if thesis.related_etf_sectors:
        lines.append(f"关联标的: {thesis.related_etf_sectors}")

    author = (article.author_name or article.source_key or "").strip()
    source_line = f"来源信源: {article.source_key} (Tier {article.source_tier})"
    if author and author != article.source_key:
        source_line += f" | 作者: {author}"
    lines.append(source_line)

    clean_url = (article.canonical_url or "").strip()
    if clean_url.lower().startswith(("http://", "https://")):
        lines.append(f"原文链接: {clean_url}")
    elif clean_url:
        lines.append(f"原文定位: {clean_url}")

    return "\n".join(lines)[:600]


def _build_counterexamples_limits_text(thesis: ThesisCard) -> str:
    """生成写入表 1 `反例与局限` 的护栏冲突提醒 + 确定性局限提示。"""
    lines: List[str] = []
    guardrails = [c for c in thesis.conflicts if c.get("type") == "GUARDRAIL_CONFLICT"]
    oppositions = [c for c in thesis.conflicts if c.get("type") == "CROSS_SOURCE_OPPOSITION"]
    challenges = [c for c in thesis.conflicts if c.get("type") == "HOLDINGS_CHALLENGE"]

    for g in guardrails[:3]:
        lines.append(f"[护栏提醒 {g.get('rule_id', '')}/{g.get('severity', 'WARN')}] {g.get('detail', '')}")
    for op in oppositions[:2]:
        lines.append(f"[跨信源冲突] {op.get('detail', '')}")
    for ch in challenges[:2]:
        lines.append(f"[挑战现有持仓] {ch.get('detail', '')}")

    if not thesis.numeric_claims:
        lines.append("定量局限: 缺少可复核硬数据支撑，存在叙事归纳或幸存者偏差风险。")
    lines.append("口径与采纳边界: 单源观点未经 Stage 2 一手数据定量复核与口径对齐前，勿直接作为实盘调仓依据。")
    return "\n".join(lines)[:500]


_BOND_SERIES = frozenset({"etf:511010", "etf:511020", "etf:511090", "etf:511360", "macro:CN10Y", "macro:US10Y", "macro:US_CN_10Y_SPREAD"})
_DIVIDEND_SERIES = frozenset({"etf:512890", "etf:510880", "etf:560700", "etf:513630", "dy:csindex:H30269", "dy:csindex:000922"})
_BROAD_A_SERIES = frozenset({"etf:510300", "etf:510500", "etf:159915", "val:csindex:000300:pe2"})
_GOLD_SERIES = frozenset({"etf:518880"})


def _build_falsification_condition_text(thesis: ThesisCard) -> str:
    """基于关联标的与主题生成结构化改判/证伪条件。"""
    asset_set = set(thesis.assets)
    topic = thesis.topic or ""
    conditions: List[str] = []

    if (asset_set & _QDII_SERIES) or topic == "海外投资":
        conditions.append("QDII 场内溢价率 ≥ 5%（触碰 R-002 一票否决线），或标普500/纳指有效跌破 10M 均线且 CAPE/盈利假设逆转")
    if (asset_set & _DIVIDEND_SERIES) or topic == "红利":
        conditions.append("全收益口径股息率跌破历史合理下沿（如 <4.5%）或指数编制修订导致旧分位失效（R-003）")
    if (asset_set & _BOND_SERIES) or topic == "债券":
        conditions.append("CN10Y/US10Y 关键国债收益率反向突破 ≥30bp，或央行政策/通胀路径证伪原久期判断（R-009）")
    if (asset_set & _HIGH_BETA_TECH_SERIES) or topic in ("港股", "科技"):
        conditions.append("标的收盘有效跌破 10M 月线趋势防线，或基本面/流动性证伪（严禁凭静态 PE 低位抄底，R-006）")
    if (asset_set & _GOLD_SERIES) or topic == "黄金":
        conditions.append("美国实际利率（DFII10）持续上行破位或金价跌破 10M 均线（不作零回撤现金替代，R-008）")
    if (asset_set & _BROAD_A_SERIES) or topic == "宽基":
        conditions.append("沪深300调和平均 PE2 与 5 年滚动 ERP 分位逆转至高估区，或跌破 10M 均线趋势保护")

    if not conditions:
        conditions.append("核心资产 5 年滚动估值分位/ERP 逆转、关联标的跌破 10M 均线，或一手数据复核显示核心假设不成立")

    deduped = list(dict.fromkeys(conditions))[:2]
    return "；\n".join(f"{idx + 1}. {c}" for idx, c in enumerate(deduped))[:400]


def _build_next_check_text(article: CanonicalArticle, thesis: ThesisCard) -> str:
    """生成 1~2 条具体可执行的核查动作（含 Stage 2 核验报告路径提示）。"""
    scope = thesis.related_etf_sectors or thesis.topic or "相关标的"
    steps: List[str] = [
        f"1. 查阅 Stage 2 定量核验简报 outputs/research_briefs/{article.article_id}.md，核对 {scope} 的一手估值/利率/溢价口径；"
    ]
    real_conflicts = [c for c in thesis.conflicts if c.get("type") != "PORTFOLIO_CORE_HIT"]
    if real_conflicts:
        tags = ", ".join(
            dict.fromkeys(str(c.get("rule_id") or c.get("type") or "") for c in real_conflicts if c.get("rule_id") or c.get("type"))
        )
        steps.append(f"2. 重点复核冲突/护栏告警（{tags}），确认口径是否成立后再决定 R0 分诊动作。")
    elif thesis.assets:
        steps.append("2. 对照 config/target_portfolio.json 目标桶权重与实盘偏离度，完成 R0 分诊（收藏 / 转 R1 / 升 R2 / 略过）。")
    else:
        steps.append("2. 评估该投资策略/配置框架是否可沉淀为组合纪律或规则补丁，完成 R0 分诊动作。")
    return "\n".join(steps)[:400]


def _normalize_date_for_feishu(published_at: str) -> Optional[str]:
    text = (published_at or "").strip()
    if len(text) >= 10:
        cand = text[:10].replace("/", "-")
        try:
            datetime.strptime(cand, "%Y-%m-%d")
            return cand
        except ValueError:
            return None
    return None


_MD_URL_RE = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)", re.IGNORECASE)
_BARE_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'，。；！？]+", re.IGNORECASE)


def extract_url_from_feishu_cell(raw: Any) -> str:
    """从飞书单元格值（纯文本 / Markdown `[label](https://...)` / 超链接对象 / 富文本数组）提取真实 URL。"""
    if raw is None:
        return ""
    candidate = ""
    if isinstance(raw, Mapping):
        for k in ("link", "url", "text"):
            v = raw.get(k)
            if isinstance(v, str) and v.strip():
                candidate = v.strip()
                break
    elif isinstance(raw, str):
        candidate = raw.strip()
    else:
        candidate = _extract_cell_text(raw)

    if not candidate:
        return ""
    md_match = _MD_URL_RE.search(candidate)
    if md_match:
        return md_match.group(1).strip().rstrip(".,;:")
    bare_match = _BARE_URL_RE.search(candidate)
    if bare_match:
        return bare_match.group(0).strip().rstrip(".,;:")
    return candidate


def _match_existing_feishu_article(
    records: Sequence[Mapping[str, Any]],
    *,
    article_id: str,
    canonical_url: str,
    title: str,
    field_map: Mapping[str, Mapping[str, Any]],
) -> Tuple[Optional[str], Dict[str, Any]]:
    """按 `article_id` -> `external_url` -> `title` 顺序匹配表 1 存量记录，避免重复建行。"""
    col_aid = str((field_map.get("article_id") or {}).get("name") or "article_id")
    col_url = str((field_map.get("external_url") or {}).get("name") or "外部原文")
    col_title = str((field_map.get("title") or {}).get("name") or "文章标题")

    norm_url = canonicalize_url(canonical_url) if canonical_url else ""
    norm_title = (title or "").strip().lower()

    # Pass 1: article_id 精确匹配
    for rec in records:
        fields = rec.get("fields") or {}
        if _extract_cell_text(fields.get(col_aid)) == article_id:
            return str(rec.get("record_id") or ""), dict(fields)

    # Pass 2: external_url 规范匹配（兼容 Markdown `[公众号](https://...)` 与超链接对象）
    if norm_url:
        for rec in records:
            fields = rec.get("fields") or {}
            url_str = extract_url_from_feishu_cell(fields.get(col_url))
            if url_str and canonicalize_url(url_str) == norm_url:
                return str(rec.get("record_id") or ""), dict(fields)

    # Pass 3: title 精确匹配
    if norm_title:
        for rec in records:
            fields = rec.get("fields") or {}
            if _extract_cell_text(fields.get(col_title)).lower() == norm_title:
                return str(rec.get("record_id") or ""), dict(fields)

    return None, {}


def sync_article_to_feishu(
    article: CanonicalArticle,
    thesis: ThesisCard,
    sync_service: DecisionSyncService,
    *,
    existing_records: Optional[Sequence[Mapping[str, Any]]] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """将 `PASS_DEEP` 文章幂等同步到飞书表 1 `articles`（全程经写权限防火墙）。"""
    records = (
        list(existing_records)
        if existing_records is not None
        else sync_service.bitable.list_records(sync_service.base_token, sync_service.articles_table_id)
    )
    field_map = (sync_service.config.get("field_map") or {}).get("articles") or {}
    matched_rid, matched_fields = _match_existing_feishu_article(
        records,
        article_id=article.article_id,
        canonical_url=article.canonical_url,
        title=article.title,
        field_map=field_map,
    )

    # 若正文存在高严重度口径/红线冲突，ai_gate_status 严格标记为实表合法值
    has_high_guardrail = any(
        c.get("type") == "GUARDRAIL_CONFLICT" and c.get("severity") == "HIGH"
        for c in thesis.conflicts
    )
    ai_gate_status = thesis.ai_gate_status
    if has_high_guardrail:
        ai_gate_status = "FAIL-缺源或口径冲突"
    if ai_gate_status not in FEISHU_AI_GATE_STATUS_OPTIONS:
        ai_gate_status = "DATA_UNAVAILABLE"

    proposed: Dict[str, Any] = {
        # script_fill_if_empty_fields（仅空单元格补填，绝不覆盖人工已改字段）
        "title": article.title or thesis.title,
        "author": article.author_name or article.source_key,
        "topic": thesis.topic if thesis.topic in FEISHU_TOPICS else "其他",
        "core_thesis": _build_core_thesis_text(thesis),
        "retained_evidence": _build_retained_evidence_text(article, thesis),
        "counterexamples_limits": _build_counterexamples_limits_text(thesis),
        "falsification_condition": _build_falsification_condition_text(thesis),
        "next_check": _build_next_check_text(article, thesis),
        # script_exclusive_fields（AI 独占列）
        "article_id": article.article_id,
        "source_tier_label": f"Tier {article.source_tier} | {article.source_key}",
        "related_etf_sectors": thesis.related_etf_sectors,
        "ai_gate_status": ai_gate_status,
        "ai_gate_score": round(float(thesis.gate_score), 2),
        "ai_thesis_conflict_summary": _build_feishu_conflict_summary(thesis),
    }
    pub_date = _normalize_date_for_feishu(article.published_at)
    if pub_date:
        proposed["published_at"] = pub_date
    clean_url = (article.canonical_url or "").strip()
    if clean_url.lower().startswith(("http://", "https://")):
        proposed["external_url"] = clean_url

    try:
        result = sync_service.upsert_article_record(
            proposed,
            record_id=matched_rid,
            existing_fields=matched_fields if matched_rid else None,
            dry_run=dry_run,
            strict=True,
        )
    except Exception as exc:  # noqa: BLE001
        if exc.__class__.__name__ == "WriteFirewallViolation":
            raise
        adapter_name = getattr(getattr(sync_service, "bitable", None), "adapter_name", "unknown")
        raise type(exc)(
            f"飞书表1文章同步失败 [adapter={adapter_name}, article_id={article.article_id}, "
            f"record_id={matched_rid or 'NEW'}, title={(article.title or '')[:40]!r}, "
            f"external_url={proposed.get('external_url', '')!r}]: {exc}"
        ) from exc
    result["matched_existing"] = bool(matched_rid)
    result["article_id"] = article.article_id
    return result


def _load_default_source_route_map() -> Dict[str, bool]:
    """从默认 `config/content_sources.json` 加载各信源 `route_to_table1` 映射（缺省 True）。"""
    try:
        return {
            str(s.get("source_key")): bool(s.get("route_to_table1", True))
            for s in load_content_sources(DEFAULT_SOURCES_CONFIG_PATH, enabled_only=False)
            if s.get("source_key")
        }
    except Exception:
        return {}


def triage_articles(
    store: ResearchLoopStore,
    articles_with_gates: Sequence[Tuple[CanonicalArticle, GateResult]],
    *,
    entity_dict: Optional[EntityDictionary] = None,
    position_config: Optional[Mapping[str, Any]] = None,
    sync_service: Optional[DecisionSyncService] = None,
    source_route_to_table1: Optional[Mapping[str, bool]] = None,
    dry_run: bool = False,
    window_days: int = 7,
) -> Dict[str, Any]:
    """批量执行 Stage 1：ThesisCard 抽取 + 7 日冲突检测 + SQLite 落库 + 表 1 幂等写入。

    `route_to_table1=False` 的信源（如 L0 官方公告、央行/学术工作论文）照常落库 SQLite
    并供 Stage 2 核验与 Stage 4 Drift 监测使用，但跳过写入飞书表 1 待分诊收件箱。
    """
    dic = entity_dict or load_entity_dictionary()
    pos_cfg = position_config if position_config is not None else _safe_load_json(DEFAULT_POSITION_CONFIG_PATH)
    route_map: Mapping[str, bool] = (
        source_route_to_table1 if source_route_to_table1 is not None else _load_default_source_route_map()
    )

    recent_theses = store.list_theses(limit=300)
    feishu_records_cache: Optional[List[Dict[str, Any]]] = None
    if sync_service is not None:
        try:
            feishu_records_cache = sync_service.bitable.list_records(
                sync_service.base_token, sync_service.articles_table_id
            )
        except Exception:
            feishu_records_cache = None

    cards: List[ThesisCard] = []
    feishu_results: List[Dict[str, Any]] = []
    skipped_non_inbox_articles: List[Dict[str, Any]] = []
    conflict_count = 0

    for article, gate in articles_with_gates:
        if gate.verdict not in ("PASS_DEEP", "PASS_DIGEST"):
            continue

        thesis = extract_thesis_card(article, gate_result=gate, entity_dict=dic)
        body = article.plain_text or article.clean_markdown or ""
        conflicts = detect_thesis_conflicts(
            thesis,
            article_text=body,
            recent_theses=recent_theses,
            entity_dict=dic,
            position_config=pos_cfg,
            window_days=window_days,
        )
        thesis.conflicts = conflicts
        real_conflicts = [c for c in conflicts if c.get("type") != "PORTFOLIO_CORE_HIT"]
        thesis.conflict_flag = len(real_conflicts) > 0
        has_core_hit = any(c.get("type") == "PORTFOLIO_CORE_HIT" for c in conflicts)

        if thesis.conflict_flag or (has_core_hit and gate.verdict == "PASS_DEEP"):
            thesis.priority_tier = "HIGH"
        elif has_core_hit or gate.verdict == "PASS_DEEP":
            thesis.priority_tier = "MEDIUM"
        else:
            thesis.priority_tier = "NORMAL"

        if thesis.conflict_flag:
            conflict_count += 1

        # 持久化到 SQLite theses 表（无论 route_to_table1 真假，均照常落库供 Stage 2 / Stage 4 Drift 使用）
        rec = thesis.to_store_record()
        store.upsert_thesis(rec)
        recent_theses.insert(0, rec)
        cards.append(thesis)

        # 仅 PASS_DEEP 且 route_to_table1=True（默认 True）的文章同步至飞书表 1
        if gate.verdict == "PASS_DEEP":
            raw_meta = article.raw_meta if isinstance(article.raw_meta, Mapping) else {}
            if source_route_to_table1 is not None:
                should_route_table1 = bool(route_map.get(article.source_key, raw_meta.get("route_to_table1", True)))
            elif "route_to_table1" in raw_meta:
                should_route_table1 = bool(raw_meta["route_to_table1"])
            else:
                should_route_table1 = bool(route_map.get(article.source_key, True))

            if not should_route_table1:
                skipped_non_inbox_articles.append(
                    {
                        "article_id": article.article_id,
                        "source_key": article.source_key,
                        "title": article.title,
                    }
                )
                if not dry_run:
                    store.update_article_gate(
                        article.article_id,
                        gate_verdict=gate.verdict,
                        gate_score=gate.score,
                        gate_reason=gate.reason,
                        status="TRIAGED",
                    )
            elif sync_service is not None:
                sync_res = sync_article_to_feishu(
                    article,
                    thesis,
                    sync_service,
                    existing_records=feishu_records_cache,
                    dry_run=dry_run,
                )
                feishu_results.append(sync_res)
                rid = sync_res.get("record_id")
                # 批内建新行后同步更新本地缓存，防同批出现相同 URL/article_id 重复建行
                if feishu_records_cache is not None and not sync_res.get("matched_existing") and sync_res.get("patch"):
                    feishu_records_cache.append(
                        {
                            "record_id": str(rid or f"planned_{article.article_id}"),
                            "fields": dict(sync_res["patch"]),
                        }
                    )
                if rid and not dry_run:
                    store.update_article_gate(
                        article.article_id,
                        gate_verdict=gate.verdict,
                        gate_score=gate.score,
                        gate_reason=gate.reason,
                        feishu_record_id=str(rid),
                        status="TRIAGED",
                    )
                elif not dry_run:
                    store.update_article_gate(
                        article.article_id,
                        gate_verdict=gate.verdict,
                        gate_score=gate.score,
                        gate_reason=gate.reason,
                        status="TRIAGED",
                    )

    return {
        "triaged_count": len(cards),
        "conflict_count": conflict_count,
        "feishu_synced_count": sum(1 for r in feishu_results if r.get("written")),
        "feishu_planned_count": len(feishu_results),
        "skipped_non_inbox_source": len(skipped_non_inbox_articles),
        "skipped_non_inbox_articles": skipped_non_inbox_articles,
        "theses": [c.to_dict() for c in cards],
        "feishu_results": feishu_results,
    }
