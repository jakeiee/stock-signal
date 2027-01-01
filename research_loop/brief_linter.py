"""Stage 2 投研简报递归进化机检门禁（纯确定性、零 LLM、离线可测）。

内置 6 条硬门禁（LINT-01 ~ LINT-06），用于把每次人工/红队复盘发现的缺陷固化为不可回退的代码拦截：
- LINT-01：必须含非空 `executable_rules`，且明确区分原书/原始策略规则与本土化约束（不得偷梁换柱）；
- LINT-02：主策略回测窗口须 >= 120 个月（10 年，落实 R-007），若 < 120 月且未声明客观上市受限/短样本隔离则直接 FAIL；
- LINT-03：策略类简报（再平衡/均线/配置/风险平价）`counterfactual_study.mode` 禁止停留在 `asset_compare` 单资产表，必须含组合或策略回测数据；
- LINT-04：配置/再平衡类简报正文必须包含明确的「内部权重分配与痛感线/参数由来说明」（如胆小鬼/懒人模型或效率前沿表）；
- LINT-05：读者体验与零冗余检查（无独立重复 R-002 章节、`SpecV1` JSON 须折叠在 `<details>` 内、摘要无裸 URL、
          `require_native_redteam=True` 时禁现 `LLM_DISABLED_BY_CONFIG`、`require_chart=True` 时 PNG 须真实存在且非空）；
- LINT-06：数据溯源完整性（`DATA_UNAVAILABLE` 严禁填 0）。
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
    """简报 6 项硬门禁机检总报告。"""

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
    if isinstance(cf, Mapping) and str(cf.get("mode") or "") in ("rebalance_portfolio", "trend_10m"):
        return True
    # 仅取正文前 1200 字辅助判断主题，避免附录噪音误触
    parts.append(_strip_details_blocks(markdown_text)[:1200])
    joined = "\n".join(parts).lower()
    return any(kw in joined for kw in _STRATEGY_KEYWORDS)


def _is_allocation_brief(brief: Any, markdown_text: str) -> bool:
    cf = _get(brief, "counterfactual_study", None)
    if isinstance(cf, Mapping) and str(cf.get("mode") or "") == "rebalance_portfolio":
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
    if mode == "rebalance_portfolio":
        primary_rows: List[Mapping[str, Any]] = []
        source_label = ""
        frontier = [r for r in (cf.get("allocation_frontier_rows") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
        book_models = [r for r in (cf.get("book_model_portfolios") or []) if isinstance(r, Mapping) and r.get("status") == "OK"]
        if frontier or book_models:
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
        isinstance(cf, Mapping) and bool(cf.get("book_model_portfolios"))
    )
    pct_hits = len(_PERCENT_TOKEN_RE.findall(body))
    has_weights = has_weight_marker and pct_hits >= 3

    has_pain = any(m in body_low for m in _PAIN_PARAM_MARKERS) or (
        isinstance(cf, Mapping) and bool(cf.get("allocation_frontier_rows"))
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
    if require_chart:
        cf = _get(brief, "counterfactual_study", None)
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
        detail="无独立重复 R-002 章节、SpecV1 已折叠、摘要无裸 URL，红队与图表交付校验全部通过。",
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
            "allocation_frontier_rows",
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


def lint_research_brief(
    brief: Any,
    markdown_text: str,
    *,
    require_native_redteam: bool = False,
    require_chart: bool = False,
) -> BriefLintReport:
    """对 Stage 2 简报对象与渲染 Markdown 执行 6 项确定性硬门禁机检。"""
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
