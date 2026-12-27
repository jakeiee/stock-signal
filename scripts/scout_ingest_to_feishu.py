#!/usr/bin/env python3
"""AI 投研精选安全入库与下游确定性衔接桥接器（路径 1）。

职责与红线：
1. 接收 `daily-research-scout` Skill 产出的中文结构化精读 JSON 数组（文件或 stdin `-`）；
2. 强校验必填项（`title`、`external_url` 须 `http(s)://`、`core_thesis`）；
3. 过 `research_loop.gating` 的法定格式/行政公告黑名单（`STATUTORY_FILING_NOISE`）与营销软文黑名单硬拦截；
4. 构造 `CanonicalArticle` + L1/L2/L3 三层去重指纹，幂等落库 `var/research_loop.db`；
5. 调用 `research_loop.stage1_triage` 提取关联 ETF/板块与 4 类护栏冲突，优先保留 Skill 提供的高质量中文
   5 列（自动确保 `可保留的证据` 内嵌 `原文链接: <url>`），经 `DecisionSyncService.upsert_article_record`
   严格走写权限防火墙入库飞书表 1（绝不覆写人类不可写列与存量非空人工单元格）；
6. 传入 `--run-verify` 时，仅对本批通过的新文触发 Stage 2 `verify_theses` 确定性定量核验，产出
   `outputs/research_briefs/<article_id>.md`，并在 JSON 结果中返回每篇的 `record_id`、`brief_path`、`verdict`。

用法示例：
  # 干跑预演（0 写飞书）并产出 Stage 2 定量核验简报
  PYTHONPATH=. .venv/bin/python scripts/scout_ingest_to_feishu.py --input /tmp/scout_batch.json --dry-run --run-verify --json

  # 正式入库飞书表 1 并触发本批新文 Stage 2 定量核验
  PYTHONPATH=. .venv/bin/python scripts/scout_ingest_to_feishu.py --input /tmp/scout_batch.json --run-verify --json

  # 从 stdin 读取 JSON 且仅本地落库（跳过飞书）
  cat /tmp/scout_batch.json | PYTHONPATH=. .venv/bin/python scripts/scout_ingest_to_feishu.py --input - --no-feishu --run-verify --json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_dotenv_if_present(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ and val:
            os.environ[key] = val


_load_dotenv_if_present(ROOT / ".env")

from data_access.content.dedup import canonicalize_url, enrich_article_fingerprints
from data_access.content.models import (
    DEFAULT_CONTENT_CACHE_DIR,
    DEFAULT_DB_PATH,
    CanonicalArticle,
)
from data_access.content.store import ResearchLoopStore
from data_access.market.settlement_series import SeriesProviderProtocol, SettlementSeriesProvider
from decision_ops.feishu_bitable import BitableAdapter, create_bitable_adapter
from decision_ops.sync_service import (
    DEFAULT_AUDIT_DB_PATH,
    DEFAULT_CONFIG_PATH,
    DEFAULT_HOLDINGS_PATH,
    DecisionSyncService,
    SyncAuditLedger,
    load_sync_config,
)
from research_loop.gating import (
    DEFAULT_DECISION_SYNC_PATH,
    DEFAULT_TARGET_PORTFOLIO_PATH,
    EntityDictionary,
    FEISHU_AI_GATE_STATUS_OPTIONS,
    FEISHU_TOPICS,
    GateResult,
    _detect_spam_matches,
    _detect_statutory_filing_noise,
    load_entity_dictionary,
    map_feishu_topic,
    pretag_article,
)
from research_loop.stage1_triage import (
    DEFAULT_POSITION_CONFIG_PATH,
    DIRECTIONS,
    HORIZONS,
    ThesisCard,
    _build_core_thesis_text,
    _build_counterexamples_limits_text,
    _build_falsification_condition_text,
    _build_feishu_conflict_summary,
    _build_next_check_text,
    _build_retained_evidence_text,
    _generate_thesis_id,
    _match_existing_feishu_article,
    _normalize_date_for_feishu,
    _safe_load_json,
    detect_thesis_conflicts,
    extract_thesis_card,
)
from research_loop.stage2_verify import (
    DEFAULT_BRIEFS_OUTPUT_DIR,
    verify_theses,
)

DEFAULT_SOURCE_KEY = "ai_scout_web"
DEFAULT_SOURCE_TIER = "A"
VALID_TIERS = frozenset({"S", "A", "B", "C"})

_BARE_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _strip_bare_urls(text: str) -> str:
    cleaned = _BARE_URL_RE.sub("", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _ensure_evidence_has_url(evidence_text: str, canonical_url: str) -> str:
    """确保写入表 1 `可保留的证据` 内嵌 `原文链接: <url>`。"""
    base = (evidence_text or "").strip()
    url = (canonical_url or "").strip()
    if not url:
        return base[:800]
    url_line = f"原文链接: {url}"
    if url_line in base or f"原文链接：{url}" in base:
        return base[:800]
    if url in base and ("原文链接:" in base or "原文链接：" in base):
        return base[:800]
    if base:
        # 预留末尾原文链接空间，避免截断丢失 URL
        max_body = max(80, 800 - len(url_line) - 1)
        if len(base) > max_body:
            base = base[: max_body - 3].rstrip() + "..."
        return f"{base}\n{url_line}"
    return url_line


def _parse_input_items(raw_payload: Any) -> List[Dict[str, Any]]:
    if isinstance(raw_payload, list):
        items = raw_payload
    elif isinstance(raw_payload, Mapping):
        for key in ("articles", "items", "records"):
            candidate = raw_payload.get(key)
            if isinstance(candidate, list):
                items = candidate
                break
        else:
            raise ValueError("输入 JSON 对象缺少 `articles` / `items` 列表字段，请传入 JSON 数组")
    else:
        raise ValueError("输入 JSON 顶层必须为文章数组 `[ {...}, ... ]`")

    result: List[Dict[str, Any]] = []
    for idx, elem in enumerate(items):
        if not isinstance(elem, Mapping):
            raise ValueError(f"第 {idx + 1} 条记录不是 JSON 对象")
        result.append(dict(elem))
    return result


def _validate_scout_item(item: Mapping[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    title = _clean_text(item.get("title"))
    external_url = _clean_text(
        item.get("external_url") or item.get("canonical_url") or item.get("url")
    )
    core_thesis = _clean_text(item.get("core_thesis"))

    errors: List[str] = []
    if not title:
        errors.append("缺少必填字段 title")
    if not external_url:
        errors.append("缺少必填字段 external_url")
    elif not external_url.lower().startswith(("http://", "https://")):
        errors.append(f"external_url 必须以 http:// 或 https:// 开头 (got {external_url!r})")
    if not core_thesis:
        errors.append("缺少必填字段 core_thesis")

    if errors:
        return None, "；".join(errors)

    source_key = _clean_text(item.get("source_key")) or DEFAULT_SOURCE_KEY
    source_tier = _clean_text(item.get("source_tier")).upper() or DEFAULT_SOURCE_TIER
    if source_tier not in VALID_TIERS:
        source_tier = DEFAULT_SOURCE_TIER

    author = _clean_text(item.get("author") or item.get("author_name")) or source_key
    published_at_raw = _clean_text(item.get("published_at"))
    published_at = _normalize_date_for_feishu(published_at_raw) or published_at_raw

    raw_topic = _clean_text(item.get("topic"))
    topic = raw_topic if raw_topic in FEISHU_TOPICS else ""

    raw_stance = _clean_text(item.get("stance") or item.get("direction")).upper()
    stance = raw_stance if raw_stance in DIRECTIONS else ""

    raw_horizon = _clean_text(item.get("horizon")).upper()
    horizon = raw_horizon if raw_horizon in HORIZONS else ""

    ai_gate_score: Optional[float] = None
    if item.get("ai_gate_score") is not None and str(item.get("ai_gate_score")).strip() != "":
        try:
            ai_gate_score = round(max(0.0, min(5.0, float(item["ai_gate_score"]))), 2)
        except (TypeError, ValueError):
            ai_gate_score = None

    normalized = {
        "title": title,
        "author": author,
        "published_at": published_at,
        "external_url": canonicalize_url(external_url) or external_url,
        "source_key": source_key,
        "source_tier": source_tier,
        "topic": topic,
        "stance": stance,
        "horizon": horizon,
        "ai_gate_score": ai_gate_score,
        "core_thesis": core_thesis,
        "retained_evidence": _clean_text(item.get("retained_evidence")),
        "counterexamples_limits": _clean_text(item.get("counterexamples_limits")),
        "falsification_condition": _clean_text(item.get("falsification_condition")),
        "next_check": _clean_text(item.get("next_check")),
        "body_excerpt": _clean_text(item.get("body_excerpt")),
    }
    return normalized, None


def _build_canonical_article(item: Mapping[str, Any]) -> CanonicalArticle:
    """基于 Skill 精读字段构造 `CanonicalArticle` 并补齐 L1/L2/L3 三层指纹。"""
    md_sections: List[str] = []
    if item["core_thesis"]:
        md_sections.append(f"## 核心主张\n\n{item['core_thesis']}")
    if item["body_excerpt"]:
        md_sections.append(f"## 关键摘录与数据\n\n{item['body_excerpt']}")
    if item["retained_evidence"]:
        md_sections.append(f"## 可保留的证据\n\n{item['retained_evidence']}")
    if item["counterexamples_limits"]:
        md_sections.append(f"## 反例与局限\n\n{item['counterexamples_limits']}")
    if item["falsification_condition"]:
        md_sections.append(f"## 改判条件\n\n{item['falsification_condition']}")
    if item["next_check"]:
        md_sections.append(f"## 下一步核查\n\n{item['next_check']}")

    clean_md = "\n\n".join(md_sections).strip()
    plain_parts = [
        item["body_excerpt"],
        item["core_thesis"],
        item["retained_evidence"],
        item["counterexamples_limits"],
        item["falsification_condition"],
    ]
    plain_text = "\n\n".join(p for p in plain_parts if p).strip()

    article = CanonicalArticle(
        article_id="",
        source_key=item["source_key"],
        channel_type="ai_scout",
        source_tier=item["source_tier"],
        author_name=item["author"],
        title=item["title"],
        canonical_url=item["external_url"],
        published_at=item["published_at"],
        clean_markdown=clean_md,
        plain_text=plain_text,
        raw_meta={
            "origin": "daily-research-scout",
            "route_to_table1": True,
            "skill_topic": item["topic"],
            "skill_stance": item["stance"],
            "skill_horizon": item["horizon"],
            "skill_ai_gate_score": item["ai_gate_score"],
        },
    )
    return enrich_article_fingerprints(article)


def _compose_feishu_proposed_fields(
    article: CanonicalArticle,
    thesis: ThesisCard,
    item: Mapping[str, Any],
    *,
    run_verify: bool = False,
) -> Dict[str, Any]:
    """优先保留 Skill 高质量中文 5 列内容，同时融合确定性护栏提醒与原文链接。"""
    has_high_guardrail = any(
        c.get("type") == "GUARDRAIL_CONFLICT" and c.get("severity") == "HIGH"
        for c in thesis.conflicts
    )
    ai_gate_status = "FAIL-缺源或口径冲突" if has_high_guardrail else thesis.ai_gate_status
    if ai_gate_status not in FEISHU_AI_GATE_STATUS_OPTIONS:
        ai_gate_status = "PASS"

    core_thesis_clean = _strip_bare_urls(item["core_thesis"])
    core_thesis_text = (core_thesis_clean or _build_core_thesis_text(thesis))[:600]

    raw_evidence = item["retained_evidence"] or _build_retained_evidence_text(article, thesis)
    retained_evidence_text = _ensure_evidence_has_url(raw_evidence, article.canonical_url)

    counter_base = item["counterexamples_limits"] or _build_counterexamples_limits_text(thesis)
    guardrail_notes: List[str] = []
    for c in thesis.conflicts:
        if c.get("type") == "GUARDRAIL_CONFLICT":
            rid = str(c.get("rule_id") or "")
            if rid and rid not in counter_base:
                guardrail_notes.append(f"[程序护栏补注 {rid}/{c.get('severity', 'WARN')}] {c.get('detail', '')}")
    if guardrail_notes:
        counter_text = (counter_base + "\n" + "\n".join(guardrail_notes[:2]))[:700]
    else:
        counter_text = counter_base[:700]

    falsification_text = (item["falsification_condition"] or _build_falsification_condition_text(thesis))[:500]

    next_check_base = item["next_check"] or _build_next_check_text(article, thesis)
    brief_hint = f"outputs/research_briefs/{article.article_id}.md"
    if run_verify and brief_hint not in next_check_base:
        if len(next_check_base) + len(brief_hint) + 18 <= 500:
            next_check_base = f"{next_check_base}\nStage 2 定量简报: {brief_hint}"
    next_check_text = next_check_base[:500]

    proposed: Dict[str, Any] = {
        # script_fill_if_empty_fields（仅空单元格补填，绝不覆写存量人工内容）
        "title": article.title,
        "author": article.author_name or article.source_key,
        "topic": thesis.topic if thesis.topic in FEISHU_TOPICS else "其他",
        "core_thesis": core_thesis_text,
        "retained_evidence": retained_evidence_text,
        "counterexamples_limits": counter_text,
        "falsification_condition": falsification_text,
        "next_check": next_check_text,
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
    return proposed


def _create_default_sync_service(
    *,
    adapter_mode: str = "auto",
    lark_cli_bin: Optional[str] = None,
    bitable_adapter: Optional[BitableAdapter] = None,
    series_provider: Optional[SeriesProviderProtocol] = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
    audit_db_path: Path = DEFAULT_AUDIT_DB_PATH,
    holdings_path: Path = DEFAULT_HOLDINGS_PATH,
) -> DecisionSyncService:
    cfg = load_sync_config(config_path)
    adapter = bitable_adapter or create_bitable_adapter(mode=adapter_mode, lark_cli_bin=lark_cli_bin)
    return DecisionSyncService(
        config=cfg,
        bitable=adapter,
        series_provider=series_provider or SettlementSeriesProvider(),
        audit_ledger=SyncAuditLedger(audit_db_path),
        holdings_path=holdings_path,
    )


def ingest_scout_batch(
    raw_items: Sequence[Mapping[str, Any]],
    *,
    db_path: Path = DEFAULT_DB_PATH,
    content_cache_dir: Optional[Path] = None,
    briefs_output_dir: Path = DEFAULT_BRIEFS_OUTPUT_DIR,
    dry_run: bool = False,
    no_feishu: bool = False,
    run_verify: bool = False,
    as_of: Optional[str] = None,
    allow_live_qdii: bool = False,
    adapter_mode: str = "auto",
    lark_cli_bin: Optional[str] = None,
    sync_service: Optional[DecisionSyncService] = None,
    bitable_adapter: Optional[BitableAdapter] = None,
    series_provider: Optional[SeriesProviderProtocol] = None,
    entity_dict: Optional[EntityDictionary] = None,
    position_config: Optional[Mapping[str, Any]] = None,
    audit_db_path: Path = DEFAULT_AUDIT_DB_PATH,
) -> Dict[str, Any]:
    """执行 AI 投研精选批次的安全入库、写防火墙入表 1 与可选 Stage 2 定量核验。"""
    as_of_date = (as_of or date.today().isoformat())[:10]
    store = ResearchLoopStore(
        db_path=db_path,
        content_cache_dir=content_cache_dir or DEFAULT_CONTENT_CACHE_DIR,
    )
    dic = entity_dict or load_entity_dictionary(
        holdings_path=DEFAULT_HOLDINGS_PATH,
        target_portfolio_path=DEFAULT_TARGET_PORTFOLIO_PATH,
        decision_sync_path=DEFAULT_DECISION_SYNC_PATH,
    )
    pos_cfg = position_config if position_config is not None else _safe_load_json(DEFAULT_POSITION_CONFIG_PATH)
    provider: SeriesProviderProtocol = series_provider or SettlementSeriesProvider()

    svc: Optional[DecisionSyncService] = None
    feishu_records_cache: Optional[List[Dict[str, Any]]] = None
    if not no_feishu:
        svc = sync_service or _create_default_sync_service(
            adapter_mode=adapter_mode,
            lark_cli_bin=lark_cli_bin,
            bitable_adapter=bitable_adapter,
            series_provider=provider,
            audit_db_path=audit_db_path,
        )
        feishu_records_cache = list(
            svc.bitable.list_records(svc.base_token, svc.articles_table_id)
        )

    recent_theses = store.list_theses(limit=300)
    field_map = ((svc.config.get("field_map") or {}).get("articles") or {}) if svc is not None else {}

    item_results: List[Dict[str, Any]] = []
    passed_for_verify: List[Tuple[ThesisCard, CanonicalArticle, Dict[str, Any]]] = []

    counts = {
        "total": len(raw_items),
        "accepted": 0,
        "rejected_validation": 0,
        "rejected_statutory": 0,
        "rejected_spam": 0,
        "dedup_skipped": 0,
        "feishu_written": 0,
        "feishu_planned": 0,
        "verified": 0,
    }

    for idx, raw_item in enumerate(raw_items):
        normalized, err = _validate_scout_item(raw_item)
        if err or normalized is None:
            counts["rejected_validation"] += 1
            item_results.append(
                {
                    "index": idx,
                    "title": _clean_text(raw_item.get("title")),
                    "status": "REJECTED",
                    "reject_reason": "VALIDATION_ERROR",
                    "detail": err or "校验失败",
                    "record_id": None,
                    "brief_path": None,
                    "verdict": None,
                }
            )
            continue

        article = _build_canonical_article(normalized)
        full_text = f"{article.title}\n{article.plain_text or article.clean_markdown}"

        # 1) Gate 0 法定格式/行政公告硬拦截（安全网，不可绕过）
        statutory_hits = _detect_statutory_filing_noise(article)
        if statutory_hits:
            counts["rejected_statutory"] += 1
            item_results.append(
                {
                    "index": idx,
                    "article_id": article.article_id,
                    "title": article.title,
                    "external_url": article.canonical_url,
                    "status": "REJECTED",
                    "reject_reason": "STATUTORY_FILING_NOISE",
                    "detail": f"Gate0[STATUTORY_FILING_NOISE]: 命中法定格式/行政公告噪音黑名单 ({', '.join(statutory_hits[:3])})",
                    "record_id": None,
                    "brief_path": None,
                    "verdict": None,
                }
            )
            continue

        # 2) Gate 0 强营销/垃圾软文黑名单硬拦截
        spam_hits = _detect_spam_matches(full_text)
        if spam_hits:
            counts["rejected_spam"] += 1
            item_results.append(
                {
                    "index": idx,
                    "article_id": article.article_id,
                    "title": article.title,
                    "external_url": article.canonical_url,
                    "status": "REJECTED",
                    "reject_reason": "SPAM_BLACKLIST",
                    "detail": f"Gate0[SPAM_BLACKLIST]: 命中营销软文黑名单 ({', '.join(spam_hits[:3])})",
                    "record_id": None,
                    "brief_path": None,
                    "verdict": None,
                }
            )
            continue

        # 3) 标的预标 + 主题映射 + 三层去重落库 SQLite
        pretag = pretag_article(article, dic)
        article.assets = list(pretag.matched_series)
        topic = normalized["topic"] or map_feishu_topic(article, pretag)
        if topic not in FEISHU_TOPICS:
            topic = "其他"

        upsert_res = store.upsert_article(article, write_markdown=True)
        if upsert_res["action"] in ("duplicate", "near_duplicate"):
            counts["dedup_skipped"] += 1
            item_results.append(
                {
                    "index": idx,
                    "article_id": article.article_id,
                    "title": article.title,
                    "external_url": article.canonical_url,
                    "status": "DUPLICATE",
                    "match_level": upsert_res.get("match_level"),
                    "duplicate_of": upsert_res.get("duplicate_of"),
                    "detail": f"三层去重跳过 ({upsert_res.get('match_level')} -> {upsert_res.get('duplicate_of')})",
                    "record_id": None,
                    "brief_path": None,
                    "verdict": None,
                }
            )
            continue

        # 4) Stage 1 ThesisCard 抽取 + 保留 Skill 方向/周期/核心主张 + 4 类冲突检测
        gate_score = normalized["ai_gate_score"] if normalized["ai_gate_score"] is not None else 4.0
        gate_res = GateResult(
            article_id=article.article_id,
            verdict="PASS_DEEP",
            score=gate_score,
            reason=f"AI精选入库(score={gate_score:.2f}, topic={topic})",
            topic=topic,
            ai_gate_status="PASS",
            flags=["AI_SCOUT_CURATED"],
            pretag=pretag,
            llm_gate1_status="SKILL_CURATED",
        )
        thesis = extract_thesis_card(article, gate_result=gate_res, entity_dict=dic)
        if normalized["stance"]:
            thesis.direction = normalized["stance"]
        if normalized["horizon"]:
            thesis.horizon = normalized["horizon"]
        clean_core_summary = _strip_bare_urls(normalized["core_thesis"])
        if clean_core_summary:
            thesis.core_summary = (
                clean_core_summary[:177].rstrip() + "..."
                if len(clean_core_summary) > 180
                else clean_core_summary
            )
        thesis.thesis_id = _generate_thesis_id(article.article_id, thesis.primary_asset, thesis.direction)

        conflicts = detect_thesis_conflicts(
            thesis,
            article_text=article.plain_text or article.clean_markdown,
            recent_theses=recent_theses,
            entity_dict=dic,
            position_config=pos_cfg,
        )
        thesis.conflicts = conflicts
        real_conflicts = [c for c in conflicts if c.get("type") != "PORTFOLIO_CORE_HIT"]
        thesis.conflict_flag = len(real_conflicts) > 0
        has_core_hit = any(c.get("type") == "PORTFOLIO_CORE_HIT" for c in conflicts)
        if thesis.conflict_flag or has_core_hit:
            thesis.priority_tier = "HIGH"
        else:
            thesis.priority_tier = "MEDIUM"

        thesis_rec = thesis.to_store_record()
        store.upsert_thesis(thesis_rec)
        recent_theses.insert(0, thesis_rec)

        # 5) 严格经 DecisionSyncService.upsert_article_record 写权限防火墙同步至飞书表 1
        feishu_sync_res: Optional[Dict[str, Any]] = None
        record_id: Optional[str] = None
        if svc is not None:
            matched_rid, matched_fields = _match_existing_feishu_article(
                feishu_records_cache or [],
                article_id=article.article_id,
                canonical_url=article.canonical_url,
                title=article.title,
                field_map=field_map,
            )
            proposed = _compose_feishu_proposed_fields(
                article,
                thesis,
                normalized,
                run_verify=run_verify,
            )
            feishu_sync_res = svc.upsert_article_record(
                proposed,
                record_id=matched_rid,
                existing_fields=matched_fields if matched_rid else None,
                dry_run=dry_run,
                strict=True,
            )
            feishu_sync_res["matched_existing"] = bool(matched_rid)
            counts["feishu_planned"] += 1
            if feishu_sync_res.get("written"):
                counts["feishu_written"] += 1
            record_id = feishu_sync_res.get("record_id") or matched_rid

            # 更新批内缓存，防止同批出现重复 URL/title 时重复建行
            if feishu_records_cache is not None and not matched_rid and feishu_sync_res.get("patch"):
                feishu_records_cache.append(
                    {
                        "record_id": str(record_id or f"planned_{article.article_id}"),
                        "fields": dict(feishu_sync_res["patch"]),
                    }
                )

        store.update_article_gate(
            article.article_id,
            gate_verdict="PASS_DEEP",
            gate_score=thesis.gate_score,
            gate_reason=gate_res.reason,
            feishu_record_id=str(record_id) if (record_id and not dry_run) else None,
            status="TRIAGED",
        )

        counts["accepted"] += 1
        entry: Dict[str, Any] = {
            "index": idx,
            "article_id": article.article_id,
            "thesis_id": thesis.thesis_id,
            "title": article.title,
            "external_url": article.canonical_url,
            "topic": thesis.topic,
            "stance": thesis.direction,
            "horizon": thesis.horizon,
            "ai_gate_score": thesis.gate_score,
            "related_etf_sectors": thesis.related_etf_sectors,
            "conflict_flag": thesis.conflict_flag,
            "status": "ACCEPTED",
            "store_action": upsert_res["action"],
            "record_id": record_id,
            "feishu_written": bool(feishu_sync_res.get("written")) if feishu_sync_res else False,
            "feishu_matched_existing": bool(feishu_sync_res.get("matched_existing")) if feishu_sync_res else False,
            "feishu_skipped_notes": list(feishu_sync_res.get("skipped_notes") or []) if feishu_sync_res else [],
            "brief_id": None,
            "brief_path": None,
            "verdict": None,
        }
        item_results.append(entry)
        passed_for_verify.append((thesis, article, entry))

    # 6) 可选 Stage 2 确定性定量核验（仅针对本批通过的新文）
    verify_summary: Optional[Dict[str, Any]] = None
    if run_verify and passed_for_verify:
        verify_summary = verify_theses(
            store,
            [(th, art) for th, art, _ in passed_for_verify],
            as_of=as_of_date,
            provider=provider,
            entity_dict=dic,
            position_config=pos_cfg,
            allow_live_qdii=allow_live_qdii,
            outputs_dir=briefs_output_dir,
            write_markdown=True,
            force_all=True,
        )
        brief_by_aid = {
            str(b.get("article_id")): b for b in (verify_summary.get("briefs") or [])
        }
        for _, art, entry in passed_for_verify:
            b = brief_by_aid.get(art.article_id)
            if b:
                entry["brief_id"] = b.get("brief_id")
                entry["brief_path"] = b.get("markdown_path")
                entry["verdict"] = b.get("verdict")
        counts["verified"] = int(verify_summary.get("verified_count") or 0)

    return {
        "ok": True,
        "as_of": as_of_date,
        "dry_run": dry_run,
        "no_feishu": no_feishu,
        "run_verify": run_verify,
        "db_path": str(db_path),
        "counts": counts,
        "items": item_results,
        "verify": {
            "verified_count": verify_summary.get("verified_count", 0),
            "verdict_counts": verify_summary.get("verdict_counts", {}),
        }
        if verify_summary is not None
        else None,
    }


def _print_human_summary(result: Mapping[str, Any]) -> None:
    c = result.get("counts") or {}
    print(
        f"[scout_ingest] ok={result.get('ok')} as_of={result.get('as_of')} "
        f"dry_run={result.get('dry_run')} no_feishu={result.get('no_feishu')} run_verify={result.get('run_verify')}"
    )
    print(
        f"  counts: total={c.get('total', 0)} accepted={c.get('accepted', 0)} "
        f"dedup={c.get('dedup_skipped', 0)} rejected_statutory={c.get('rejected_statutory', 0)} "
        f"rejected_spam={c.get('rejected_spam', 0)} rejected_validation={c.get('rejected_validation', 0)} "
        f"feishu_written={c.get('feishu_written', 0)}/{c.get('feishu_planned', 0)} verified={c.get('verified', 0)}"
    )
    for item in result.get("items") or []:
        st = item.get("status")
        title = (item.get("title") or "")[:48]
        if st == "ACCEPTED":
            print(
                f"  - [ACCEPTED] {item.get('article_id')} | {title} | "
                f"record_id={item.get('record_id') or '-'} | verdict={item.get('verdict') or '-'} | "
                f"brief={item.get('brief_path') or '-'}"
            )
        else:
            print(
                f"  - [{st}] {title} | reason={item.get('reject_reason') or item.get('match_level') or '-'} | "
                f"{item.get('detail') or ''}"
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI 投研精选安全入库桥接器：校验 + 法定文件黑名单 + 三层去重 + 飞书表 1 写防火墙 + 可选 Stage 2 定量核验。"
    )
    parser.add_argument(
        "--input",
        required=True,
        help="输入 JSON 文件路径，或传入 `-` 从 stdin 读取文章数组 JSON",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="试跑模式：严格 0 写入飞书表 1（传 --run-verify 时照常产出 Stage 2 定量简报供审阅）",
    )
    parser.add_argument(
        "--adapter",
        choices=["auto", "lark-cli", "openapi"],
        default="auto",
        help="飞书多维表格访问适配器（默认 auto：有 APP_ID/SECRET 走 openapi，否则本机 lark-cli）",
    )
    parser.add_argument(
        "--no-feishu",
        action="store_true",
        help="跳过飞书读写，仅本地 SQLite 落库与可选 Stage 2 核验",
    )
    parser.add_argument(
        "--run-verify",
        action="store_true",
        help="对本批通过的新文自动触发 Stage 2 定量核验，产出 outputs/research_briefs/<article_id>.md",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="SQLite 持久化路径（默认 var/research_loop.db）",
    )
    parser.add_argument(
        "--briefs-dir",
        type=Path,
        default=DEFAULT_BRIEFS_OUTPUT_DIR,
        help="Stage 2 定量核验简报输出目录（默认 outputs/research_briefs）",
    )
    parser.add_argument(
        "--as-of",
        default=date.today().isoformat(),
        help="Stage 2 定量核验截面日期 YYYY-MM-DD（默认今日）",
    )
    parser.add_argument(
        "--live-qdii",
        action="store_true",
        help="允许 Stage 2 实时联网查询 QDII 溢价",
    )
    parser.add_argument("--lark-cli-bin", default=None, help="显式指定 lark-cli 可执行文件路径")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出完整结果")
    return parser


def _read_raw_input(input_arg: str) -> Any:
    if input_arg == "-":
        raw_text = sys.stdin.read()
    else:
        path = Path(input_arg)
        if not path.is_file():
            raise FileNotFoundError(f"输入 JSON 文件不存在: {path}")
        raw_text = path.read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ValueError("输入 JSON 为空")
    return json.loads(raw_text)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    sync_service: Optional[DecisionSyncService] = None,
    series_provider: Optional[SeriesProviderProtocol] = None,
    content_cache_dir: Optional[Path] = None,
    audit_db_path: Path = DEFAULT_AUDIT_DB_PATH,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        raw_payload = _read_raw_input(args.input)
        items = _parse_input_items(raw_payload)
    except Exception as exc:  # noqa: BLE001
        err_out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if args.as_json:
            print(json.dumps(err_out, ensure_ascii=False, indent=2))
        else:
            print(f"[scout_ingest ERROR] {err_out['error']}", file=sys.stderr)
        return 1

    result = ingest_scout_batch(
        items,
        db_path=args.db_path,
        content_cache_dir=content_cache_dir,
        briefs_output_dir=args.briefs_dir,
        dry_run=args.dry_run,
        no_feishu=args.no_feishu,
        run_verify=args.run_verify,
        as_of=args.as_of,
        allow_live_qdii=args.live_qdii,
        adapter_mode=args.adapter,
        lark_cli_bin=args.lark_cli_bin,
        sync_service=sync_service,
        series_provider=series_provider,
        audit_db_path=audit_db_path,
    )

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human_summary(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
