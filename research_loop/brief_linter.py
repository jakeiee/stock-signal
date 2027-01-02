"""Stage 2 投研简报递归进化机检门禁（纯确定性、零 LLM、离线可测）。

内置 10 条硬门禁（LINT-01 至 LINT-10），用于把每次人工/红队复盘发现的缺陷固化为不可回退的代码拦截：
- LINT-01：必须含非空 `executable_rules`，且明确区分原书/原始策略规则与本土化约束（不得偷梁换柱）；
- LINT-02：主策略回测窗口须 >= 120 个月（10 年，落实 R-007），若 < 120 月且未声明客观上市受限/短样本隔离则直接 FAIL；
- LINT-03：策略类简报（再平衡/均线/配置/风险平价/债券久期）`counterfactual_study.mode` 禁止停留在 `asset_compare` 单资产表，必须含组合或策略回测数据；
- LINT-04：配置/再平衡/债券久期类简报正文必须包含明确的「内部权重分配与痛感线/参数由来说明」（如胆小鬼/懒人模型、效率前沿表或久期凸性/回本年数压力表）；
- LINT-05：读者体验与零冗余检查（无独立重复 R-002 章节、`SpecV1` JSON 须折叠在 `<details>` 内、摘要无裸 URL、
          `require_native_redteam=True` 时禁现 `LLM_DISABLED_BY_CONFIG`、`require_chart=True` 时 PNG 须真实存在且非空）；
- LINT-06：数据溯源完整性（`DATA_UNAVAILABLE` 严禁填 0）；
- LINT-07：组合大类配比与内部单标的权重 100% 明示（真固收 + 纯权益 + 商品/黄金 = 100%），严禁把含黄金/商品组合标成“100%权益”或“6大跨市场核心”；
- LINT-08：策略类长周期简报必须同时包含分宏观/债熊周期切片（`regime_breakdown_rows`）与滚动 5Y 年化分布（`rolling_5y_stats`：中位数/最差5年/胜率），禁止仅给单一点对点 CAGR；
- LINT-09：Markdown 排版与话题隔离门禁（正文同段落禁现 >=2 个 ASCII `~` 防止 GFM 误渲染删除线；债券主题简报禁现权益前沿串台词或被 513500/513100 权益 QDII 溢价触发 R-002 VETO）；
- LINT-10：跨书体系合流与明确结论定档门禁（正文必须含「体系合流决策卡」节，命中合法槽位 `SLOT-1` 至 `SLOT-6`，明确四选一结论定档，并写出跨书/护栏关系与闭环回写清单）。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

MIN_LONG_HORIZON_MONTHS: int = 120

_STRATEGY_KEYWORDS: Tuple[str, ...] = (
    "再平衡",
    "均线",
    "趋势跟踪",
    "资产配置",
    "股债比例",
    "固定比例",
    "风险平价",
    "有效资产管理",
    "修正久期",
    "哑铃型",
    "子弹型",
    "阶梯型",
    "rebalancing",
    "trend following",
    "asset allocation",
    "risk parity",
    "10m",
    "200日",
)

_ALLOCATION_KEYWORDS: Tuple[str, ...] = (
    "再平衡",
    "资产配置",
    "股债比例",
    "固定比例",
    "有效资产管理",
    "风险平价",
    "股债平衡",
    "修正久期",
    "哑铃型",
    "阶梯型",
    "rebalancing",
    "asset allocation",
    "risk parity",
)

_ORIGINAL_RULE_MARKERS: Tuple[str, ...] = (
    "原书",
    "原始规则",
    "原始策略",
    "原著",
    "原策略",
    "原版",
    "核心策略规则",
    "策略规则",
    "经典规则",
)

_LOCALIZATION_MARKERS: Tuple[str, ...] = (
    "本土",
    "本地化",
    "中国",
    "移植约束",
    "实盘约束",
    "国内",
    "qdii",
    "r-002",
    "r-008",
    "短融",
    "cn10y",
    "511360",
    "511010",
    "a股",
)

_WEIGHT_STRUCTURE_MARKERS: Tuple[str, ...] = (
    "内部权重",
    "权重分配",
    "胆小鬼",
    "懒人",
    "配比明细",
    "权重表",
    "配置明细",
    "成分权重",
    "精确内部配比",
    "哑铃",
    "阶梯",
    "子弹",
    "25%×4",
    "25%x4",
    "40%债/60%股",
    "45%债/55%股",
)

_PAIN_PARAM_MARKERS: Tuple[str, ...] = (
    "痛感线",
    "最大可承受回撤",
    "效率前沿",
    "压力回撤",
    "参数由来",
    "熊市压力",
    "权益-50%",
    "权益 -50%",
    "回撤痛感",
    "风险承受",
    "回本年数",
    "+100bp",
    "利率冲击",
    "修正久期",
)

_SHORT_SAMPLE_DECLARATION_MARKERS: Tuple[str, ...] = (
    "short_sample_warn",
    "上市时间受限",
    "客观上市受限",
    "短样本隔离",
    "样本不足 120 月",
    "样本不足120月",
    "样本不足 10 年",
    "样本不足10年",
    "受上市时间限制",
    "上市较晚",
)

_NUMERIC_METRIC_KEYS: Tuple[str, ...] = (
    "value",
    "cagr_pct",
    "local_cagr_pct",
    "unhedged_cny_cagr_pct",
    "band_cagr_pct",
    "band_mdd_pct",
    "bh_cagr_pct",
    "bh_mdd_pct",
    "ann_cagr_pct",
    "ann_mdd_pct",
    "strat_cagr_pct",
    "strat_mdd_pct",
    "excess_cagr_pct",
    "return_1y_pct",
    "mdd_1y_pct",
    "return_5y_pct",
    "mdd_5y_pct",
    "stress_bear_mdd_pct",
)

_BARE_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_DUP_R002_HEADING_RE = re.compile(r"^#{2,3}\s+(?:\d+\.?\s*)?R-002\b", re.MULTILINE)
_PNG_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)]+\.png)\)", re.IGNORECASE)
_PERCENT_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?%")
_TLDR_SINGLE_PRIMARY_RE = re.compile(r"主标的\s*[：:]\s*([^\n|]+)")
_HIGH_VOL_SATELLITE_RE = re.compile(r"(?:恒生科技|513180|机器人|562500|工业有色|560860|科创50|588000|创业板|159915)")
_TAKEAWAY_BLOCKQUOTE_RE = re.compile(r"^\s*>\s*\*\*([^*]*结论[^*]*)\*\*\s*[：:]\s*(.*)$", re.MULTILINE)
_HOLLOW_TAKEAWAY_RE = re.compile(r"^(?:待补充|暂无|略|todo|tbd|n/a|无|-+|占位)$", re.IGNORECASE)
_DECISION_IMPLICATION_MARKERS: Tuple[str, ...] = (
    "决策含义",
    "决策启示",
    "对组合",
    "必须",
    "严禁",
    "绝不",
    "不可",
    "底仓",
    "必需品",
    "放弃",
    "锁定",
    "改造成",
    "防线",
    "分桶",
    "切忌",
    "坚持",
    "意味着",
    "印证",
)
_BANNED_GOLD_MISNOMER_RE = re.compile(r"6\s*大(?:跨市场)?核心(?:权益)?")
_MISLABEL_PURE_EQUITY_RE = re.compile(r"(?:100%\s*(?:权益|股|纯股)|0%\s*债\s*/\s*100%\s*股|40%\s*债\s*/\s*60%\s*股)")
_COMMODITY_TOKEN_RE = re.compile(r"(?:黄金|518880|idxtr:gold|gold:etf|\bGLD\b)", re.IGNORECASE)
_ZERO_GOLD_PHRASE_RE = re.compile(r"(?:商品\s*/\s*黄金\s*0+(?:\.0+)?%|0+(?:\.0+)?%\s*(?:商品\s*/\s*)?黄金|不含黄金)")


def _line_has_positive_commodity_holding(line: str) -> bool:
    """判定某行是否实际包含正权重的黄金/商品持仓（排除“商品/黄金 0%”或“不含黄金”的显式零值声明）。"""
    cleaned = _ZERO_GOLD_PHRASE_RE.sub("", line or "")
    return bool(_COMMODITY_TOKEN_RE.search(cleaned))

_PORTFOLIO_TABLE_KEYS: Tuple[str, ...] = (
    "index_20y_frontier_pure_equity_rows",
    "index_20y_frontier_with_gold_rows",
    "index_20y_book_model_portfolios",
    "allocation_frontier_rows",
    "allocation_frontier_with_gold_rows",
    "book_model_portfolios",
    "multi_asset_portfolio_rows",
    "bond_swap_portfolio_rows",
    "bond_swap_30y_short_rows",
)

_REGIME_MD_MARKERS: Tuple[str, ...] = (
    "分宏观周期",
    "宏观周期切片",
    "分周期切片",
    "分债熊周期",
    "债熊周期切片",
    "2004通胀",
    "2013钱荒",
    "2008全球危机",
    "2008危机",
    "多周期切片",
)

_BOND_CROSS_CONTAMINATION_TERMS: Tuple[str, ...] = (
    "纯股票 5 市场",
    "原书胆小鬼",
    "原书「胆小鬼组合」",
    "懒人四资产",
)
_EQUITY_QDII_R002_CODE_RE = re.compile(r"\b(?:513500|513100)\b")
_INLINE_CODE_SPAN_RE = re.compile(r"`[^`\n]+`")

_ROLLING_5Y_MD_MARKERS: Tuple[str, ...] = (
    "滚动 5y",
    "滚动5y",
    "滚动 5 年",
    "滚动5年",
    "60m 窗口",
    "60m窗口",
)

_PLAYBOOK_SLOT_ID_RE = re.compile(r"\bSLOT-[1-6]\b")
_CONVERGENCE_HEADING_RE = re.compile(r"^#{2,4}\s+.*体系合流决策卡.*$", re.MULTILINE)
_CANONICAL_DECISION_TIERS: Tuple[str, ...] = (
    "A-沉淀新规则并更新目标蓝图",
    "B-仅沉淀规则草案待审",
    "C-强化现有体系（不动仓、不改参）",
    "D-证伪或暂不采纳",
)
_RELATION_TYPE_MARKERS: Tuple[str, ...] = (
    "强化验证",
    "参数细化",
    "修正冲突",
    "证伪淘汰",
)
_WRITEBACK_TARGET_MARKERS: Tuple[str, ...] = (
    "classic_books.json",
    "investment-playbook.md",
    "target_portfolio.json",
    "表 3",
    "表3",
    "无参数变更",
    "不动实盘",
    "不采纳",
)


@dataclass
class LintCheckItem:
    """单条简报机检门禁结果。"""

    rule_id: str
    name: str
    passed: bool
    status: str  # PASS | FAIL
    detail: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class BriefLintReport:
    """简报 10 项硬门禁机检总报告（LINT-01 至 LINT-10）。"""

    article_id: str
    brief_id: str
    passed: bool
    passed_count: int
    total_count: int
    checks: List[LintCheckItem] = field(default_factory=list)
    failed_rule_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "article_id": self.article_id,
            "brief_id": self.brief_id,
            "passed": self.passed,
            "passed_count": self.passed_count,
            "total_count": self.total_count,
            "failed_rule_ids": list(self.failed_rule_ids),
            "checks": [c.to_dict() for c in self.checks],
        }


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _strip_details_blocks(markdown_text: str) -> str:
    return re.sub(r"<details>.*?</details>", "", markdown_text or "", flags=re.DOTALL | re.IGNORECASE)


def _extract_tldr_block(markdown_text: str) -> str:
    """仅提取 TL;DR 决策卡连续引用块。"""
    lines = (markdown_text or "").splitlines()
    captured: List[str] = []
    in_tldr = False
    for line in lines:
        s = line.strip()
        if s.startswith("> **TL;DR"):
            in_tldr = True
            captured.append(line)
            continue
        if in_tldr:
            if s.startswith(">"):
                captured.append(line)
                continue
            break
    return "\n".join(captured)


def _extract_tldr_and_core_summary(markdown_text: str) -> str:
    """提取 TL;DR 决策卡与第 1 节核心理念段落用于检查裸 URL。"""
    lines = (markdown_text or "").splitlines()
    captured: List[str] = []
    in_tldr = False
    for line in lines:
        s = line.strip()
        if s.startswith("> **TL;DR"):
            in_tldr = True
            captured.append(line)
            continue
        if in_tldr:
            if s.startswith(">"):
                captured.append(line)
                continue
            in_tldr = False
        if s.startswith("**核心理念**"):
            captured.append(line)
    return "\n".join(captured)


def _is_strategy_brief(brief: Any, markdown_text: str) -> bool:
    parts: List[str] = [
        str(_get(brief, "title", "") or ""),
        str(_get(brief, "direction", "") or ""),
    ]
    rules = _get(brief, "executable_rules", None) or []
    if isinstance(rules, (list, tuple)):
        parts.extend(str(r) for r in rules)
    cf = _get(brief, "counterfactual_study", None)
    if isinstance(cf, Mapping) and str(cf.get("mode") or "") in ("rebalance_portfolio", "trend_10m", "bond_duration"):
        return True
    # 仅取正文前 1200 字辅助判断主题，避免附录噪音误触
    parts.append(_strip_details_blocks(markdown_text)[:1200])
    joined = "\n".join(parts).lower()
    return any(kw in joined for kw in _STRATEGY_KEYWORDS)


def _is_allocation_brief(brief: Any, markdown_text: str) -> bool:
    cf = _get(brief, "counterfactual_study", None)
    if isinstance(cf, Mapping) and str(cf.get("mode") or "") in ("rebalance_portfolio", "bond_duration"):
        return True
    parts: List[str] = [str(_get(brief, "title", "") or "")]
    rules = _get(brief, "executable_rules", None) or []
    if isinstance(rules, (list, tuple)):
        parts.extend(str(r) for r in rules)
    parts.append(_strip_details_blocks(markdown_text)[:1000])
    joined = "\n".join(parts).lower()
    return any(kw in joined for kw in _ALLOCATION_KEYWORDS)


def _check_lint_01_rules_and_boundary(brief: Any) -> LintCheckItem:
    """LINT-01：必须含非空 executable_rules，且区分原书/原始规则与本土化约束。"""
    raw_rules = _get(brief, "executable_rules", None) or []
    rules = [str(r).strip() for r in raw_rules if str(r).strip()] if isinstance(raw_rules, (list, tuple)) else []
    if not rules:
        return LintCheckItem(
            rule_id="LINT-01",
            name="可执行规则与原书/本土边界隔离",
            passed=False,
            status="FAIL",
            detail="executable_rules 为空：读者不看原文无法直接照做，必须补齐可执行操作规则。",
        )

    joined = "\n".join(rules)
    joined_low = joined.lower()
    has_original = any(m in joined_low for m in _ORIGINAL_RULE_MARKERS)
    has_local = any(m in joined_low for m in _LOCALIZATION_MARKERS)
    if not (has_original and has_local):
        missing = []
        if not has_original:
            missing.append("原书/原始策略规则标识")
        if not has_local:
            missing.append("中国本土化/实盘约束标识")
        return LintCheckItem(
            rule_id="LINT-01",
            name="可执行规则与原书/本土边界隔离",
            passed=False,
            status="FAIL",
            detail=f"共 {len(rules)} 条 executable_rules，但未清晰区分原书规则与本土化约束（缺少：{'、'.join(missing)}），存在偷梁换柱风险。",
        )

    return LintCheckItem(
        rule_id="LINT-01",
        name="可执行规则与原书/本土边界隔离",
        passed=True,
        status="PASS",
        detail=f"包含 {len(rules)} 条可执行规则，且明确隔离原书原始规则与本土化实盘约束。",
    )


def _extract_primary_window_months(cf: Mapping[str, Any]) -> Tuple[int, str, bool]:
    """提取主回测窗口最大月数、来源表名以及是否全行均为显式短样本警告。"""
    mode = str(cf.get("mode") or "")
    if mode == "bond_duration":
        cn_long = [
            r for r in (cf.get("cn_bond_long_cycle_summary") or [])
            if isinstance(r, Mapping) and r.get("status") == "OK"
        ]
        rows = [r for r in (cf.get("rows") or []) if isinstance(r, Mapping) and r.get("status", "OK") == "OK"]
        primary_rows = cn_long or rows
        source_label = "cn_bond_long_cycle_summary/rows"
    elif mode == "rebalance_portfolio":
        primary_rows: List[Mapping[str, Any]] = []
        source_label = ""
        idx20_f = [r for r in (cf.get("index_20y_frontier_pure_equity_rows") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
        idx20_b = [r for r in (cf.get("index_20y_book_model_portfolios") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
        frontier = [r for r in (cf.get("allocation_frontier_rows") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
        book_models = [r for r in (cf.get("book_model_portfolios") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
        if idx20_f or idx20_b:
            primary_rows = idx20_f + idx20_b
            source_label = "index_20y_frontier_pure_equity_rows/index_20y_book_model_portfolios"
        elif frontier or book_models:
            primary_rows = frontier + book_models
            source_label = "allocation_frontier_rows/book_model_portfolios"
        else:
            multi = [r for r in (cf.get("multi_asset_portfolio_rows") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
            rows = [r for r in (cf.get("rows") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
            single = [r for r in (cf.get("portfolio_single_index_rows") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
            primary_rows = multi or rows or single
            source_label = "multi_asset_portfolio_rows/rows"
    else:
        rows = [r for r in (cf.get("rows") or []) if isinstance(r, Mapping) and r.get("status", "OK") == "OK"]
        bench = [r for r in (cf.get("benchmark_pool_rows") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
        primary_rows = rows + bench
        source_label = "rows/benchmark_pool_rows"

    if not primary_rows:
        return 0, source_label or "none", False

    months_vals = [int(r.get("months") or 0) for r in primary_rows]
    max_m = max(months_vals) if months_vals else 0
    all_marked_short = all(bool(r.get("short_sample_warn")) for r in primary_rows)
    return max_m, source_label, all_marked_short


def _check_lint_02_long_horizon_r007(brief: Any, markdown_text: str) -> LintCheckItem:
    """LINT-02：主策略回测窗口须 >= 120 个月（10 年，落实 R-007），不足须声明客观上市受限/短样本隔离。"""
    is_strat = _is_strategy_brief(brief, markdown_text)
    cf = _get(brief, "counterfactual_study", None)

    if not isinstance(cf, Mapping) or cf.get("status") != "OK":
        if not is_strat:
            return LintCheckItem(
                rule_id="LINT-02",
                name="R-007 长周期跨牛熊窗口 (>=120月)",
                passed=True,
                status="PASS",
                detail="非策略回测简报，无主策略回测窗口要求。",
            )
        return LintCheckItem(
            rule_id="LINT-02",
            name="R-007 长周期跨牛熊窗口 (>=120月)",
            passed=False,
            status="FAIL",
            detail="策略类简报缺少有效 counterfactual_study 回测数据，无法校验 >=120 个月跨周期要求。",
        )

    max_m, src_lbl, all_marked_short = _extract_primary_window_months(cf)
    if max_m >= MIN_LONG_HORIZON_MONTHS:
        return LintCheckItem(
            rule_id="LINT-02",
            name="R-007 长周期跨牛熊窗口 (>=120月)",
            passed=True,
            status="PASS",
            detail=f"主策略回测窗口达 {max_m} 个月（{max_m / 12.0:.1f} 年，来源 {src_lbl}），满足 R-007 >=120 月跨周期铁律。",
        )

    # 窗口 < 120 月时，必须同时具备显式客观上市受限/短样本隔离声明才可放行
    explicit_flag = bool(cf.get("short_sample_limitation_declared")) or (
        str(cf.get("window_role") or "") == "SHORT_SAMPLE_ONLY_OBJECTIVE"
    )
    body_low = _strip_details_blocks(markdown_text).lower()
    has_md_declaration = any(m in body_low for m in _SHORT_SAMPLE_DECLARATION_MARKERS)

    if (explicit_flag or all_marked_short) and has_md_declaration:
        return LintCheckItem(
            rule_id="LINT-02",
            name="R-007 长周期跨牛熊窗口 (>=120月)",
            passed=True,
            status="PASS",
            detail=f"主回测窗口为 {max_m} 个月 (<120月)，但已显式声明客观上市受限并做短样本隔离标注。",
        )

    return LintCheckItem(
        rule_id="LINT-02",
        name="R-007 长周期跨牛熊窗口 (>=120月)",
        passed=False,
        status="FAIL",
        detail=(
            f"主策略回测窗口仅 {max_m} 个月 (<{MIN_LONG_HORIZON_MONTHS} 月，来源 {src_lbl}) 且未声明客观上市受限/短样本隔离，"
            "疑似被晚上市 ETF（如短融 511360 / 恒生科技 513180）静默截断，违背 R-007。"
        ),
    )


def _check_lint_03_strategy_mode_not_asset_compare(brief: Any, markdown_text: str) -> LintCheckItem:
    """LINT-03：策略类简报禁止停留在 asset_compare 单资产表，必须含组合或策略回测数据。"""
    if not _is_strategy_brief(brief, markdown_text):
        return LintCheckItem(
            rule_id="LINT-03",
            name="策略类简报禁止降级为单资产对比表",
            passed=True,
            status="PASS",
            detail="非策略类简报，不强制要求组合/策略回测模式。",
        )

    cf = _get(brief, "counterfactual_study", None)
    if not isinstance(cf, Mapping) or cf.get("status") != "OK":
        return LintCheckItem(
            rule_id="LINT-03",
            name="策略类简报禁止降级为单资产对比表",
            passed=False,
            status="FAIL",
            detail="策略类简报缺少有效的策略/组合回测结果（counterfactual_study 缺失或 SKIPPED）。",
        )

    mode = str(cf.get("mode") or "")
    if mode == "asset_compare":
        return LintCheckItem(
            rule_id="LINT-03",
            name="策略类简报禁止降级为单资产对比表",
            passed=False,
            status="FAIL",
            detail="策略类简报 counterfactual_study.mode 仍停留在 asset_compare 单资产表，必须切至组合/策略实测模式（如 rebalance_portfolio 或 trend_10m）。",
        )

    has_data = any(
        bool(cf.get(k))
        for k in (
            "cn_bond_long_cycle_summary",
            "duration_convexity_rows",
            "bond_swap_portfolio_rows",
            "index_20y_frontier_pure_equity_rows",
            "index_20y_book_model_portfolios",
            "allocation_frontier_rows",
            "book_model_portfolios",
            "portfolio_single_index_rows",
            "multi_asset_portfolio_rows",
            "rows",
            "benchmark_pool_rows",
        )
    )
    if not has_data:
        return LintCheckItem(
            rule_id="LINT-03",
            name="策略类简报禁止降级为单资产对比表",
            passed=False,
            status="FAIL",
            detail=f"策略模式 mode={mode!r} 下未产出任何组合或策略回测数据行。",
        )

    return LintCheckItem(
        rule_id="LINT-03",
        name="策略类简报禁止降级为单资产对比表",
        passed=True,
        status="PASS",
        detail=f"策略类简报已运行真实策略/组合回测模式（mode={mode}），包含有效策略实测数据。",
    )


def _check_lint_04_weights_and_pain_line(brief: Any, markdown_text: str) -> LintCheckItem:
    """LINT-04：配置/再平衡类简报正文必须包含内部权重分配与痛感线/参数由来说明。"""
    if not _is_allocation_brief(brief, markdown_text):
        return LintCheckItem(
            rule_id="LINT-04",
            name="配置类简报内部权重与痛感线由来说明",
            passed=True,
            status="PASS",
            detail="非资产配置/再平衡类简报，无需校验内部权重与痛感线表。",
        )

    body = _strip_details_blocks(markdown_text)
    body_low = body.lower()
    cf = _get(brief, "counterfactual_study", None)

    has_weight_marker = any(m in body_low for m in _WEIGHT_STRUCTURE_MARKERS) or (
        isinstance(cf, Mapping) and bool(cf.get("book_model_portfolios") or cf.get("bond_swap_portfolio_rows"))
    )
    pct_hits = len(_PERCENT_TOKEN_RE.findall(body))
    has_weights = has_weight_marker and pct_hits >= 3

    has_pain = any(m in body_low for m in _PAIN_PARAM_MARKERS) or (
        isinstance(cf, Mapping) and bool(cf.get("allocation_frontier_rows") or cf.get("duration_convexity_rows"))
    )

    if has_weights and has_pain:
        return LintCheckItem(
            rule_id="LINT-04",
            name="配置类简报内部权重与痛感线由来说明",
            passed=True,
            status="PASS",
            detail="正文已明确展示内部权重分配结构（含原书模型/组合明细）与痛感线/效率前沿参数由来。",
        )

    missing: List[str] = []
    if not has_weights:
        missing.append("明确的内部权重分配明细（如胆小鬼/懒人组合权重表）")
    if not has_pain:
        missing.append("痛感线/股债比例参数由来说明（如痛感线对照表或效率前沿扫描）")
    return LintCheckItem(
        rule_id="LINT-04",
        name="配置类简报内部权重与痛感线由来说明",
        passed=False,
        status="FAIL",
        detail=f"配置/再平衡类简报正文缺少：{'；'.join(missing)}。",
    )


def _check_lint_05_reader_experience(
    brief: Any,
    markdown_text: str,
    *,
    require_native_redteam: bool,
    require_chart: bool,
) -> LintCheckItem:
    """LINT-05：读者体验与零冗余检查（无重复 R-002 节、SpecV1 折叠、摘要无裸 URL、原生红队与 PNG 实存）。"""
    issues: List[str] = []
    md = markdown_text or ""

    # 1) 无独立重复 R-002 章节
    if _DUP_R002_HEADING_RE.search(md):
        issues.append("存在独立重复的 R-002 标题章节（应合并至第 3 节 R-001~R-009 体检表）")

    # 2) SpecV1 JSON 须折叠在 <details> 内
    body_outside_details = _strip_details_blocks(md)
    if re.search(r'"(?:eval_spec|kill_spec)"', body_outside_details):
        issues.append("SpecV1 JSON 暴露在 <details> 折叠区之外")

    # 3) 摘要 / TL;DR 与核心理念无裸 URL
    summary_block = _extract_tldr_and_core_summary(md)
    if _BARE_URL_RE.search(summary_block):
        issues.append("TL;DR 决策卡或核心理念段落夹带裸 URL")

    # 4) require_native_redteam=True 时禁现 LLM_DISABLED_BY_CONFIG
    if require_native_redteam:
        rt_status = str(_get(brief, "llm_redteam_status", "") or "")
        if rt_status == "LLM_DISABLED_BY_CONFIG" or "LLM_DISABLED_BY_CONFIG" in md:
            issues.append("启用原生红队门禁但仍存在 LLM_DISABLED_BY_CONFIG")

    # 5) require_chart=True 时 PNG 须真实存在且非空，且正文已嵌入图片链接
    cf = _get(brief, "counterfactual_study", None)
    if require_chart:
        chart_abs = str(cf.get("chart_abs_path") or "").strip() if isinstance(cf, Mapping) else ""
        chart_rel = str(cf.get("chart_rel_path") or "").strip() if isinstance(cf, Mapping) else ""
        resolved_path: Optional[Path] = Path(chart_abs) if chart_abs else None
        if resolved_path is None and chart_rel:
            md_path_str = str(_get(brief, "markdown_path", "") or "").strip()
            if md_path_str:
                resolved_path = Path(md_path_str).parent / chart_rel
        if resolved_path is None or not resolved_path.is_file() or resolved_path.stat().st_size <= 0:
            issues.append(f"对比图 PNG 不存在或为空 ({resolved_path or '未提供路径'})")
        if not _PNG_IMAGE_RE.search(md):
            issues.append("正文未嵌入 PNG 对比图 Markdown 引用")

    # 6) 多资产组合框架简报 TL;DR 禁止单只标的（尤其高波卫星如恒生科技 513180）冒充框架主标的
    is_rebalance_fw = isinstance(cf, Mapping) and str(cf.get("mode") or "") == "rebalance_portfolio"
    tldr_block = _extract_tldr_block(md)
    m_primary = _TLDR_SINGLE_PRIMARY_RE.search(tldr_block)
    if m_primary:
        primary_val = m_primary.group(1).strip()
        if is_rebalance_fw or (_is_allocation_brief(brief, md) and _HIGH_VOL_SATELLITE_RE.search(primary_val)):
            issues.append(
                f"多资产组合框架简报 TL;DR 禁止显示单只「主标的：{primary_val}」冒充框架适用范围，"
                "须改标「适用范围：多资产组合框架（固收 + 跨市场权益 + 商品）」"
            )

    # 7) 正文各节结论块须包含明确「判断 + 决策含义（So What）」，禁止空洞占位或纯抄表复述数字
    for m_tk in _TAKEAWAY_BLOCKQUOTE_RE.finditer(body_outside_details):
        tk_label = m_tk.group(1).strip()
        tk_body = m_tk.group(2).strip()
        if len(tk_body) < 16 or _HOLLOW_TAKEAWAY_RE.match(tk_body):
            issues.append(f"结论块「{tk_label}」为空洞占位或过短，缺少决策含义")
            break
        if not any(marker in tk_body for marker in _DECISION_IMPLICATION_MARKERS):
            issues.append(f"结论块「{tk_label}」仅复述数字而缺少明确决策含义（如“决策含义/必须/严禁/底仓”等判断）")
            break

    if issues:
        return LintCheckItem(
            rule_id="LINT-05",
            name="读者体验、零冗余与图表/红队交付完整性",
            passed=False,
            status="FAIL",
            detail="；".join(issues),
        )

    return LintCheckItem(
        rule_id="LINT-05",
        name="读者体验、零冗余与图表/红队交付完整性",
        passed=True,
        status="PASS",
        detail="无独立重复 R-002 章节、SpecV1 已折叠、摘要无裸 URL、多资产 TL;DR 适用范围与结论块决策含义校验通过，红队与图表交付完整。",
    )


def _is_zero_filled(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return float(val) == 0.0
    if isinstance(val, str):
        s = val.strip().rstrip("%")
        if not s:
            return False
        try:
            return float(s) == 0.0
        except ValueError:
            return False
    return False


def _check_lint_06_data_provenance(brief: Any, markdown_text: str) -> LintCheckItem:
    """LINT-06：数据溯源完整性（DATA_UNAVAILABLE 严禁填 0）。"""
    violations: List[str] = []

    # 1) 检查 brief.evidence
    evidence = _get(brief, "evidence", None) or []
    for ev in evidence:
        status = str(_get(ev, "status", "") or "").upper()
        val = _get(ev, "value", None)
        if status == "DATA_UNAVAILABLE" and _is_zero_filled(val):
            violations.append(f"evidence[{_get(ev, 'series_id', '?')}.{_get(ev, 'metric', '?')}] DATA_UNAVAILABLE 填入了 0")

    # 2) 检查 qdii_check.items
    qdii = _get(brief, "qdii_check", None)
    if isinstance(qdii, Mapping):
        for item in qdii.get("items") or []:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("verdict") or "").upper() == "DATA_UNAVAILABLE":
                for k in ("premium_pct", "static_premium_pct"):
                    if _is_zero_filled(item.get(k)):
                        violations.append(f"qdii_check[{item.get('code', '?')}.{k}] DATA_UNAVAILABLE 填入了 0")

    # 3) 检查 counterfactual_study 各数据表
    cf = _get(brief, "counterfactual_study", None)
    if isinstance(cf, Mapping):
        for tbl_key in (
            "cn_bond_long_cycle_summary",
            "bond_swap_portfolio_rows",
            "bond_swap_30y_short_rows",
            "bond_standalone_rows",
            "us_bond_comparison_rows",
            "index_20y_series_meta",
            "index_20y_frontier_pure_equity_rows",
            "index_20y_frontier_with_gold_rows",
            "index_20y_book_model_portfolios",
            "allocation_frontier_rows",
            "allocation_frontier_with_gold_rows",
            "book_model_portfolios",
            "portfolio_single_index_rows",
            "multi_asset_portfolio_rows",
            "short_window_supplement_rows",
            "benchmark_pool_rows",
            "rows",
            "global_assets_probe",
        ):
            rows = cf.get(tbl_key)
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
                continue
            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                if str(r.get("status") or "").upper() == "DATA_UNAVAILABLE":
                    for mk in _NUMERIC_METRIC_KEYS:
                        if mk in r and _is_zero_filled(r.get(mk)):
                            ident = r.get("code") or r.get("portfolio_id") or r.get("series_id") or "?"
                            violations.append(f"{tbl_key}[{ident}.{mk}] DATA_UNAVAILABLE 填入了 0")

    # 4) 检查 Markdown 表格行：同一行状态为 DATA_UNAVAILABLE 时数值列严禁填 0 / 0.0 / 0.0000 / 0.00%
    for line in (markdown_text or "").splitlines():
        if "|" not in line or "DATA_UNAVAILABLE" not in line:
            continue
        cells = [c.strip().strip("`* ") for c in line.strip().strip("|").split("|")]
        if any(c == "DATA_UNAVAILABLE" for c in cells):
            for c in cells:
                if re.fullmatch(r"[+-]?0+(?:\.0+)?%?", c):
                    violations.append(f"Markdown 表格中 DATA_UNAVAILABLE 行疑似填入零值: {line[:80]}")
                    break

    if violations:
        return LintCheckItem(
            rule_id="LINT-06",
            name="数据溯源完整性（DATA_UNAVAILABLE 严禁填 0）",
            passed=False,
            status="FAIL",
            detail="；".join(violations[:5]),
        )

    return LintCheckItem(
        rule_id="LINT-06",
        name="数据溯源完整性（DATA_UNAVAILABLE 严禁填 0）",
        passed=True,
        status="PASS",
        detail="全部证据、QDII 核验与回测数据表均严格遵守 Fail-Closed，零 DATA_UNAVAILABLE 填 0 违规。",
    )


def _check_lint_07_portfolio_transparency(brief: Any, markdown_text: str) -> LintCheckItem:
    """LINT-07：组合大类与内部权重 100% 明示（真固收 + 纯权益 + 商品/黄金 = 100%），禁商品冒充权益。"""
    if not _is_allocation_brief(brief, markdown_text):
        return LintCheckItem(
            rule_id="LINT-07",
            name="组合大类与内部权重 100% 透明（禁商品冒充权益）",
            passed=True,
            status="PASS",
            detail="非资产配置/再平衡类简报，无需校验组合大类拆解与商品归类。",
        )

    violations: List[str] = []
    cf = _get(brief, "counterfactual_study", None)
    checked_rows = 0

    if isinstance(cf, Mapping):
        for tbl_key in _PORTFOLIO_TABLE_KEYS:
            rows = cf.get(tbl_key)
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
                continue
            for r in rows:
                if not isinstance(r, Mapping) or str(r.get("status") or "").upper() != "OK":
                    continue
                checked_rows += 1
                ident = str(r.get("portfolio_id") or r.get("bond_weight_pct") or r.get("name") or "?")

                ac = r.get("asset_class_breakdown")
                if not isinstance(ac, Mapping):
                    violations.append(f"{tbl_key}[{ident}] 缺少 asset_class_breakdown 大类拆解")
                    continue
                try:
                    b_p = float(ac.get("bond_pct"))
                    e_p = float(ac.get("equity_pct"))
                    c_p = float(ac.get("commodity_pct"))
                except (TypeError, ValueError):
                    violations.append(f"{tbl_key}[{ident}] asset_class_breakdown 缺少数值型 bond_pct/equity_pct/commodity_pct")
                    continue
                if abs((b_p + e_p + c_p) - 100.0) > 0.5:
                    violations.append(f"{tbl_key}[{ident}] 大类配比加总={b_p + e_p + c_p:.2f}% != 100%")

                hb = r.get("holdings_breakdown")
                if not isinstance(hb, Sequence) or isinstance(hb, (str, bytes)) or len(hb) == 0:
                    violations.append(f"{tbl_key}[{ident}] 缺少 holdings_breakdown 单标的精确权重")
                    continue

                w_sum = 0.0
                has_gold_holding = False
                for h in hb:
                    if not isinstance(h, Mapping):
                        continue
                    try:
                        w_sum += float(h.get("weight_pct"))
                    except (TypeError, ValueError):
                        pass
                    h_ac = str(h.get("asset_class") or "").lower()
                    h_text = f"{h.get('series_id', '')} {h.get('code', '')} {h.get('name', '')}"
                    if h_ac == "commodity" or _COMMODITY_TOKEN_RE.search(h_text):
                        if float(h.get("weight_pct") or 0.0) > 0.0:
                            has_gold_holding = True

                if abs(w_sum - 100.0) > 0.5:
                    violations.append(f"{tbl_key}[{ident}] holdings_breakdown 权重加总={w_sum:.2f}% != 100%")

                if has_gold_holding:
                    if c_p <= 0.0:
                        violations.append(f"{tbl_key}[{ident}] 含黄金/商品持仓但 commodity_pct=0（商品冒充权益）")
                    label_blob = f"{r.get('name', '')} {r.get('short_name', '')} {r.get('pain_tier_label', '')}"
                    if _MISLABEL_PURE_EQUITY_RE.search(label_blob) or _BANNED_GOLD_MISNOMER_RE.search(label_blob):
                        violations.append(f"{tbl_key}[{ident}] 含黄金组合被误标为纯权益或“6大跨市场核心”: {label_blob.strip()}")

    # 正文（折叠附录外）检查：严禁出现“6大跨市场核心”或把含黄金表格行标为“100%权益 / 40%债/60%股”
    body = _strip_details_blocks(markdown_text)
    for line in body.splitlines():
        if _BANNED_GOLD_MISNOMER_RE.search(line):
            # 允许在明确禁止说明语境中提及（如“严禁标成 6大跨市场核心”）
            if not any(k in line for k in ("严禁", "禁止", "不得", "不可")):
                violations.append(f"正文仍出现模糊误称“6大跨市场核心”: {line.strip()[:80]}")
        if "|" in line and _line_has_positive_commodity_holding(line) and _MISLABEL_PURE_EQUITY_RE.search(line):
            if not any(k in line for k in ("严禁", "禁止", "原书设计权重", "原书推荐")):
                violations.append(f"Markdown 表格中含黄金组合被误标为纯权益/40%债60%股: {line.strip()[:80]}")

    has_md_transparency = ("真固收" in body and ("纯权益" in body or "纯股" in body)) or (
        "不含黄金" in body and "商品/黄金" in body
    )
    if not has_md_transparency:
        violations.append("正文未显式声明「真固收 + 纯权益 + 商品/黄金」透明大类拆解")

    if checked_rows == 0 and not has_md_transparency:
        violations.append("配置类简报未检出任何带透明大类与单标的权重的组合实测行")

    if violations:
        return LintCheckItem(
            rule_id="LINT-07",
            name="组合大类与内部权重 100% 透明（禁商品冒充权益）",
            passed=False,
            status="FAIL",
            detail="；".join(violations[:5]),
        )

    return LintCheckItem(
        rule_id="LINT-07",
        name="组合大类与内部权重 100% 透明（禁商品冒充权益）",
        passed=True,
        status="PASS",
        detail=f"全部 {checked_rows} 条实测组合均已 100% 明示真固收/纯权益/商品黄金配比与单标的精确权重，零商品冒充权益违规。",
    )


def _check_lint_08_regimes_and_rolling_5y(brief: Any, markdown_text: str) -> LintCheckItem:
    """LINT-08：策略类长周期简报必须同时包含分宏观周期切片与滚动 5Y 年化分布，禁仅给点对点 CAGR。"""
    if not _is_strategy_brief(brief, markdown_text):
        return LintCheckItem(
            rule_id="LINT-08",
            name="分宏观周期切片与滚动 5Y 年化中位数门禁",
            passed=True,
            status="PASS",
            detail="非策略类简报，不强制要求分周期切片与滚动 5Y 分布。",
        )

    cf = _get(brief, "counterfactual_study", None)
    if not isinstance(cf, Mapping) or cf.get("status") != "OK":
        return LintCheckItem(
            rule_id="LINT-08",
            name="分宏观周期切片与滚动 5Y 年化中位数门禁",
            passed=False,
            status="FAIL",
            detail="策略类简报缺少有效 counterfactual_study，无法核验分宏观周期切片与滚动 5Y 年化分布。",
        )

    max_m, _, _ = _extract_primary_window_months(cf)
    if bool(cf.get("short_sample_limitation_declared")) and max_m < 72:
        return LintCheckItem(
            rule_id="LINT-08",
            name="分宏观周期切片与滚动 5Y 年化中位数门禁",
            passed=True,
            status="PASS",
            detail=f"主窗仅 {max_m} 月 (<72月) 且已显式声明客观上市受限，豁免滚动 5Y (60M) 窗口要求。",
        )

    issues: List[str] = []

    regimes = [
        r for r in (cf.get("regime_breakdown_rows") or [])
        if isinstance(r, Mapping) and str(r.get("status") or "").upper() == "OK" and r.get("portfolios")
    ]
    if len(regimes) < 2:
        issues.append(f"缺少有效的分宏观周期切片 regime_breakdown_rows（当前仅 {len(regimes)} 段，至少需要 2 段）")

    roll_rows = [
        r for r in (cf.get("rolling_5y_stats") or [])
        if isinstance(r, Mapping)
        and str(r.get("status") or "").upper() == "OK"
        and int(r.get("window_count") or 0) > 0
        and r.get("median_cagr_pct") is not None
        and r.get("min_cagr_pct") is not None
        and r.get("positive_win_rate_pct") is not None
    ]
    if len(roll_rows) < 2:
        issues.append(f"缺少有效的滚动 5Y 年化分布 rolling_5y_stats（当前仅 {len(roll_rows)} 条，至少需要 2 条）")

    body_low = _strip_details_blocks(markdown_text).lower()
    if not any(m in body_low for m in _REGIME_MD_MARKERS):
        issues.append("正文未渲染分宏观周期切片表（缺少分周期年化与回撤对比）")
    has_roll_md = (
        any(m in body_low for m in _ROLLING_5Y_MD_MARKERS)
        and ("中位" in body_low)
        and ("胜率" in body_low or "最差" in body_low)
    )
    if not has_roll_md:
        issues.append("正文未渲染滚动 5Y 年化中位数 / 最差 5 年 / 正收益胜率分布表")

    if issues:
        return LintCheckItem(
            rule_id="LINT-08",
            name="分宏观周期切片与滚动 5Y 年化中位数门禁",
            passed=False,
            status="FAIL",
            detail="；".join(issues),
        )

    n_win = int(roll_rows[0]["window_count"])
    return LintCheckItem(
        rule_id="LINT-08",
        name="分宏观周期切片与滚动 5Y 年化中位数门禁",
        passed=True,
        status="PASS",
        detail=f"已包含 {len(regimes)} 个宏观周期切片与 {len(roll_rows)} 条滚动 5Y 分布统计（{n_win} 个 60M 窗口，含中位数/最差5年/胜率）。",
    )


def _is_bond_topic_brief(brief: Any, markdown_text: str) -> bool:
    """判定简报是否属于债券主题（用于 LINT-09 债券/权益串台与 R-002 误伤拦截）。"""
    cf = _get(brief, "counterfactual_study", None)
    if isinstance(cf, Mapping) and str(cf.get("mode") or "") == "bond_duration":
        return True
    topic = str(_get(brief, "topic", "") or "").strip()
    if topic == "债券":
        return True
    tldr = _extract_tldr_block(markdown_text)
    if "主题：`债券`" in tldr or "主题：债券" in tldr:
        return True
    return False


def _find_tilde_strikethrough_paragraphs(markdown_text: str) -> List[str]:
    """扫描 Markdown 正文，定位同段落/同表行内出现 >=2 个 ASCII `~`（会触发 GFM 删除线）的位置。

    跳过 fenced code block（```...```）与 inline code（`...`）。
    """
    violations: List[str] = []
    lines = (markdown_text or "").splitlines()
    in_fence = False
    para_lines: List[Tuple[int, str]] = []

    def _flush_para() -> None:
        if not para_lines:
            return
        if all(ln.lstrip().startswith("|") for _, ln in para_lines):
            for lineno, raw_ln in para_lines:
                cleaned = _INLINE_CODE_SPAN_RE.sub("", raw_ln)
                if cleaned.count("~") >= 2:
                    snippet = raw_ln.strip()[:72]
                    violations.append(f"L{lineno} 表行含 {cleaned.count('~')} 个 `~` 触发删除线: {snippet}")
        else:
            joined_clean = "\n".join(_INLINE_CODE_SPAN_RE.sub("", ln) for _, ln in para_lines)
            cnt = joined_clean.count("~")
            if cnt >= 2:
                first_ln = para_lines[0][0]
                snippet = " ".join(ln.strip() for _, ln in para_lines)[:72]
                violations.append(f"L{first_ln} 段落含 {cnt} 个 `~` 触发删除线: {snippet}")
        para_lines.clear()

    for idx, raw_line in enumerate(lines, 1):
        stripped = raw_line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            _flush_para()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped:
            _flush_para()
            continue
        para_lines.append((idx, raw_line))
    _flush_para()
    return violations


def _check_lint_09_markdown_and_topic_isolation(brief: Any, markdown_text: str) -> LintCheckItem:
    """LINT-09：Markdown 排版（防 `~...~` 删除线）与债券主题隔离门禁（防权益前沿串台与 R-002 误伤）。"""
    violations: List[str] = []

    # (a) 扫描正文（跳过 fenced code block 与 inline code），禁止同段落出现 >=2 个 ASCII `~`
    tilde_hits = _find_tilde_strikethrough_paragraphs(markdown_text)
    violations.extend(tilde_hits[:3])

    # (b) 债券主题简报隔离检查：严禁出现权益前沿串台词，严禁被 513500/513100 权益 QDII 溢价触发 R-002 VETO
    if _is_bond_topic_brief(brief, markdown_text):
        body = _strip_details_blocks(markdown_text)
        for term in _BOND_CROSS_CONTAMINATION_TERMS:
            if term in body:
                violations.append(f"债券主题简报出现权益前沿串台词「{term}」")

        guardrails = _get(brief, "guardrails", None) or []
        qdii_check = _get(brief, "qdii_check", None)
        qdii_codes: List[str] = []
        if isinstance(qdii_check, Mapping):
            for it in qdii_check.get("items") or []:
                if isinstance(it, Mapping) and str(it.get("code") or "") in ("513500", "513100"):
                    qdii_codes.append(str(it.get("code")))
        for g in guardrails:
            rid = str(_get(g, "rule_id", "") or "")
            g_verdict = str(_get(g, "verdict", "") or "").upper()
            g_detail = str(_get(g, "detail", "") or "")
            if rid == "R-002" and g_verdict == "VETO":
                if qdii_codes or _EQUITY_QDII_R002_CODE_RE.search(g_detail) or "QDII" in g_detail:
                    violations.append(
                        f"债券主题简报被权益 QDII ({'/'.join(qdii_codes) or '513500/513100'}) 溢价误触发 R-002 VETO"
                    )
                    break

    if violations:
        return LintCheckItem(
            rule_id="LINT-09",
            name="Markdown 删除线排版与债券话题隔离门禁",
            passed=False,
            status="FAIL",
            detail="；".join(violations[:5]),
        )

    return LintCheckItem(
        rule_id="LINT-09",
        name="Markdown 删除线排版与债券话题隔离门禁",
        passed=True,
        status="PASS",
        detail="正文零成对 ASCII `~` 删除线风险，且债券主题无权益前沿串台或权益 QDII R-002 误伤。",
    )


def _extract_convergence_card_section(markdown_text: str) -> str:
    """提取正文中「体系合流决策卡」小节内容（截至下一同级/上级标题或分隔线）。"""
    body = _strip_details_blocks(markdown_text)
    m = _CONVERGENCE_HEADING_RE.search(body)
    if not m:
        return ""
    rest = body[m.end() :]
    end_match = re.search(r"(?m)^(?:---|#{2,3}\s+|<details>)", rest)
    return rest[: end_match.start()] if end_match else rest


def _check_lint_10_system_convergence_card(brief: Any, markdown_text: str) -> LintCheckItem:
    """LINT-10：跨书体系合流与明确结论定档门禁（必含槽位 SLOT-1..6、四选一定档、护栏关系与回写清单）。"""
    card_text = _extract_convergence_card_section(markdown_text)
    if not card_text.strip():
        return LintCheckItem(
            rule_id="LINT-10",
            name="跨书体系合流与明确结论定档门禁",
            passed=False,
            status="FAIL",
            detail="正文缺少「体系合流决策卡」章节（须位于第 5 节末尾，明确目标槽位、跨书关系、四选一定档与回写清单）。",
        )

    issues: List[str] = []

    # 1) 至少命中 1 个合法槽位 SLOT-1..SLOT-6
    slots_hit = sorted(set(_PLAYBOOK_SLOT_ID_RE.findall(card_text)))
    if not slots_hit:
        issues.append("未命中任何合法目标体系槽位（须在 SLOT-1 至 SLOT-6 中明确标注）")

    # 2) 明确四选一结论定档，禁止含糊或同时并列多个定档
    tier_line = ""
    for line in card_text.splitlines():
        if "结论定档" in line:
            tier_line = line
            break
    matched_tiers = [t for t in _CANONICAL_DECISION_TIERS if t in (tier_line or card_text)]
    if not matched_tiers:
        issues.append(
            "未明确标出四选一规范结论定档（须精确命中 A-沉淀新规则并更新目标蓝图 / B-仅沉淀规则草案待审 / C-强化现有体系（不动仓、不改参） / D-证伪或暂不采纳 之一）"
        )
    elif tier_line and len([t for t in _CANONICAL_DECISION_TIERS if t in tier_line]) > 1:
        issues.append(f"结论定档行同时出现多个档位，存在含糊定档: {tier_line.strip()[:72]}")

    # 3) 明确写出跨书/护栏关系及 4 类关系标签之一
    has_rel_label = ("跨书与护栏关系" in card_text or "跨书关系" in card_text or "护栏关系" in card_text)
    has_rel_type = any(m in card_text for m in _RELATION_TYPE_MARKERS)
    if not (has_rel_label and has_rel_type):
        issues.append("缺少明确的跨书与护栏关系标注（须包含 强化验证 / 参数细化 / 修正冲突 / 证伪淘汰 之一）")

    # 4) 明确写出闭环回写清单
    has_wb_label = "闭环回写清单" in card_text or "回写清单" in card_text
    has_wb_target = any(m in card_text for m in _WRITEBACK_TARGET_MARKERS)
    if not (has_wb_label and has_wb_target):
        issues.append("缺少明确的闭环回写清单（须具体列出 classic_books.json / investment-playbook.md / 表 3 / target_portfolio.json 或明确无参数变更）")

    if issues:
        return LintCheckItem(
            rule_id="LINT-10",
            name="跨书体系合流与明确结论定档门禁",
            passed=False,
            status="FAIL",
            detail="；".join(issues),
        )

    return LintCheckItem(
        rule_id="LINT-10",
        name="跨书体系合流与明确结论定档门禁",
        passed=True,
        status="PASS",
        detail=f"已包含体系合流决策卡：槽位 {'/'.join(slots_hit)}，结论定档 `{matched_tiers[0]}`，跨书护栏关系与闭环回写清单完整。",
    )


def lint_research_brief(
    brief: Any,
    markdown_text: str,
    *,
    require_native_redteam: bool = False,
    require_chart: bool = False,
) -> BriefLintReport:
    """对 Stage 2 简报对象与渲染 Markdown 执行 10 项确定性硬门禁机检（LINT-01 至 LINT-10）。"""
    checks: List[LintCheckItem] = [
        _check_lint_01_rules_and_boundary(brief),
        _check_lint_02_long_horizon_r007(brief, markdown_text),
        _check_lint_03_strategy_mode_not_asset_compare(brief, markdown_text),
        _check_lint_04_weights_and_pain_line(brief, markdown_text),
        _check_lint_05_reader_experience(
            brief,
            markdown_text,
            require_native_redteam=require_native_redteam,
            require_chart=require_chart,
        ),
        _check_lint_06_data_provenance(brief, markdown_text),
        _check_lint_07_portfolio_transparency(brief, markdown_text),
        _check_lint_08_regimes_and_rolling_5y(brief, markdown_text),
        _check_lint_09_markdown_and_topic_isolation(brief, markdown_text),
        _check_lint_10_system_convergence_card(brief, markdown_text),
    ]
    failed_ids = [c.rule_id for c in checks if not c.passed]
    passed_count = sum(1 for c in checks if c.passed)
    return BriefLintReport(
        article_id=str(_get(brief, "article_id", "") or ""),
        brief_id=str(_get(brief, "brief_id", "") or ""),
        passed=len(failed_ids) == 0,
        passed_count=passed_count,
        total_count=len(checks),
        checks=checks,
        failed_rule_ids=failed_ids,
    )
