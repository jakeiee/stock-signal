"""投研闭环统一编排管道（ingest -> gate -> triage -> verify -> action -> drift | monthly: feedback -> srs）。

架构与边界守卫：
- `feishu_inbox` 启用且未传 `--no-feishu` 时，由本业务层通过 `DecisionSyncService`
  读取飞书表 1 `inbox` 视图中「有外部原文但无 article_id」的行，标准化字段后传入
  `data_access.content.feishu_inbox_adapter.fetch_inbox_articles(inbox_rows)`，
  严守 `data_access` 零反向依赖业务包；
- `official_filing` 渠道统一经 `data_access.content.official_filing_adapter.fetch_official_filings` 采集；
- `--dry-run` 全流程试跑但严格 0 写飞书表 1/表 2/表 3、0 覆盖生产月报且 0 发 Webhook；
- `--no-table2` 显式禁止飞书表 2 草案写入；
- `--check` 纯健康检查，零写入副作用；
- V2 月度闭环（`feedback` / `srs` / `monthly` / `run_sync_guardrails`）严禁修改 `config/*.json`。
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from data_access.content.feishu_inbox_adapter import fetch_inbox_articles
from data_access.content.models import (
    DEFAULT_CONTENT_CACHE_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_SOURCES_CONFIG_PATH,
    CanonicalArticle,
    load_content_sources,
    utc_now_iso,
)
from data_access.content.official_filing_adapter import fetch_official_filings
from data_access.content.rss_adapter import fetch_rss_source
from data_access.content.store import ResearchLoopStore
from data_access.content.weread_adapter import fetch_weread_articles
from data_access.market.settlement_series import SeriesProviderProtocol, SettlementSeriesProvider
from data_access.paths import OUTPUTS_DIR, PROJECT_ROOT
from decision_ops.alert_card import send_webhook_card
from decision_ops.feishu_bitable import BitableAdapter, create_bitable_adapter
from decision_ops.sync_service import (
    DEFAULT_AUDIT_DB_PATH,
    DEFAULT_CONFIG_PATH,
    DecisionSyncService,
    SyncAuditLedger,
    _extract_cell_text,
    load_sync_config,
)
from research_loop.gating import (
    DEFAULT_DECISION_SYNC_PATH,
    DEFAULT_HOLDINGS_PATH,
    DEFAULT_TARGET_PORTFOLIO_PATH,
    EntityDictionary,
    GateResult,
    evaluate_article_gate,
    load_entity_dictionary,
)
from research_loop.stage1_triage import (
    DEFAULT_POSITION_CONFIG_PATH,
    ThesisCard,
    extract_url_from_feishu_cell,
    triage_articles,
)
from research_loop.stage2_verify import (
    DEFAULT_BRIEFS_OUTPUT_DIR,
    verify_theses,
)
from research_loop.stage3_action import (
    DEFAULT_TRADE_DISCIPLINE_PATH,
    DEFAULT_TRADE_JOURNAL_DB_PATH,
    build_research_digest_card,
    generate_action_proposals,
    send_research_digest_card,
)
from research_loop.srs_engine import (
    build_srs_monthly_card,
    compute_all_source_srs,
    render_srs_monthly_report,
)
from research_loop.stage4_drift import (
    DEFAULT_SIGNAL_SNAPSHOT_PATH,
    detect_narrative_drift,
)
from research_loop.stage5_feedback import (
    DEFAULT_ACTIVE_GUARDRAILS_PATH,
    run_stage5_feedback,
    sync_approved_guardrails,
)


def _extract_feishu_url_cell(val: Any) -> str:
    return extract_url_from_feishu_cell(val)


def _filter_unprocessed_inbox_rows(
    records: Sequence[Mapping[str, Any]],
    field_map: Mapping[str, Mapping[str, Any]],
    *,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """筛出飞书表 1 收件箱中「有外部原文且尚未回填 article_id」的记录并标准化字段名。"""
    col_url = str((field_map.get("external_url") or {}).get("name") or "外部原文")
    col_aid = str((field_map.get("article_id") or {}).get("name") or "article_id")
    col_title = str((field_map.get("title") or {}).get("name") or "文章标题")
    col_author = str((field_map.get("author") or {}).get("name") or "作者")
    col_date = str((field_map.get("published_at") or {}).get("name") or "发布日期")

    selected: List[Dict[str, Any]] = []
    for rec in records:
        fields = rec.get("fields") or {}
        if _extract_cell_text(fields.get(col_aid)):
            continue
        ext_url = _extract_feishu_url_cell(fields.get(col_url))
        if not ext_url:
            continue
        enriched_fields = dict(fields)
        enriched_fields.setdefault("url", ext_url)
        title = _extract_cell_text(fields.get(col_title))
        if title:
            enriched_fields.setdefault("title", title)
        author = _extract_cell_text(fields.get(col_author))
        if author:
            enriched_fields.setdefault("author", author)
        pub = fields.get(col_date)
        if pub is not None:
            enriched_fields.setdefault("published_at", pub)
        selected.append(
            {
                "record_id": str(rec.get("record_id") or ""),
                "fields": enriched_fields,
            }
        )
        if len(selected) >= max(1, int(limit)):
            break
    return selected


class ResearchLoopPipeline:
    """多源投研闭环端到端编排器。"""

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        content_cache_dir: Optional[Path] = None,
        sources_config_path: Path = DEFAULT_SOURCES_CONFIG_PATH,
        decision_sync_config_path: Path = DEFAULT_DECISION_SYNC_PATH,
        holdings_path: Path = DEFAULT_HOLDINGS_PATH,
        target_portfolio_path: Path = DEFAULT_TARGET_PORTFOLIO_PATH,
        position_config_path: Path = DEFAULT_POSITION_CONFIG_PATH,
        trade_discipline_path: Path = DEFAULT_TRADE_DISCIPLINE_PATH,
        trade_journal_db_path: Path = DEFAULT_TRADE_JOURNAL_DB_PATH,
        signal_snapshot_path: Path = DEFAULT_SIGNAL_SNAPSHOT_PATH,
        briefs_output_dir: Optional[Path] = None,
        srs_output_dir: Optional[Path] = None,
        guardrails_output_path: Optional[Path] = None,
        no_feishu: bool = False,
        no_table2: bool = False,
        bitable_adapter: Optional[BitableAdapter] = None,
        series_provider: Optional[SeriesProviderProtocol] = None,
        feishu_adapter_mode: str = "auto",
        lark_cli_bin: Optional[str] = None,
        allow_live_qdii: bool = False,
        webhook_url: Optional[str] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self.content_cache_dir = Path(content_cache_dir) if content_cache_dir is not None else DEFAULT_CONTENT_CACHE_DIR
        self.sources_config_path = Path(sources_config_path)
        self.decision_sync_config_path = Path(decision_sync_config_path)
        self.holdings_path = Path(holdings_path)
        self.target_portfolio_path = Path(target_portfolio_path)
        self.position_config_path = Path(position_config_path)
        self.trade_discipline_path = Path(trade_discipline_path)
        self.trade_journal_db_path = Path(trade_journal_db_path)
        self.signal_snapshot_path = Path(signal_snapshot_path)
        self.briefs_output_dir = Path(briefs_output_dir) if briefs_output_dir is not None else DEFAULT_BRIEFS_OUTPUT_DIR
        self.srs_output_dir = Path(srs_output_dir) if srs_output_dir is not None else OUTPUTS_DIR
        self.guardrails_output_path = (
            Path(guardrails_output_path) if guardrails_output_path is not None else DEFAULT_ACTIVE_GUARDRAILS_PATH
        )
        self.no_feishu = no_feishu
        self.no_table2 = no_table2
        self._bitable_adapter = bitable_adapter
        self.series_provider: SeriesProviderProtocol = series_provider or SettlementSeriesProvider()
        self.feishu_adapter_mode = feishu_adapter_mode
        self.lark_cli_bin = lark_cli_bin
        self.allow_live_qdii = allow_live_qdii
        self.webhook_url = webhook_url

        self._store: Optional[ResearchLoopStore] = None
        self._entity_dict: Optional[EntityDictionary] = None
        self._sync_service: Optional[DecisionSyncService] = None

    @property
    def store(self) -> ResearchLoopStore:
        return self.get_store()

    def get_store(self) -> ResearchLoopStore:
        if self._store is None:
            self._store = ResearchLoopStore(
                db_path=self.db_path,
                content_cache_dir=self.content_cache_dir,
            )
        return self._store

    def get_entity_dict(self) -> EntityDictionary:
        if self._entity_dict is None:
            self._entity_dict = load_entity_dictionary(
                holdings_path=self.holdings_path,
                target_portfolio_path=self.target_portfolio_path,
                decision_sync_path=self.decision_sync_config_path,
            )
        return self._entity_dict

    def get_sync_service(self) -> Optional[DecisionSyncService]:
        if self.no_feishu:
            return None
        if self._sync_service is not None:
            return self._sync_service
        if not self.decision_sync_config_path.is_file():
            return None
        cfg = load_sync_config(self.decision_sync_config_path)
        adapter = self._bitable_adapter or create_bitable_adapter(
            mode=self.feishu_adapter_mode,
            lark_cli_bin=self.lark_cli_bin,
        )
        self._sync_service = DecisionSyncService(
            config=cfg,
            bitable=adapter,
            series_provider=self.series_provider,
            audit_ledger=SyncAuditLedger(DEFAULT_AUDIT_DB_PATH),
            holdings_path=self.holdings_path,
        )
        return self._sync_service

    # ── 0. 健康检查（--check，无副作用）──────────────────────────────────────

    def check_health(self) -> Dict[str, Any]:
        """检查配置、信源清单、本地数据库目录与可选飞书连接，绝不产生任何写入副作用。"""
        errors: List[str] = []
        warnings: List[str] = []

        configs = {
            "content_sources": self.sources_config_path,
            "decision_sync": self.decision_sync_config_path,
            "target_portfolio": self.target_portfolio_path,
            "position_config": self.position_config_path,
        }
        config_status: Dict[str, bool] = {}
        for k, path in configs.items():
            exists = path.is_file()
            config_status[k] = exists
            if not exists:
                errors.append(f"缺少配置文件: {path}")

        trade_disc_exists = self.trade_discipline_path.is_file()
        config_status["trade_discipline"] = trade_disc_exists
        if not trade_disc_exists:
            warnings.append(f"交易纪律配置不存在（将使用默认频次与冷静期约束）: {self.trade_discipline_path}")

        if not self.holdings_path.is_file():
            warnings.append(f"持仓文件不存在（将仅依赖目标组合词典）: {self.holdings_path}")

        all_sources = load_content_sources(self.sources_config_path, enabled_only=False)
        enabled_sources = [s for s in all_sources if s.get("enabled")]
        if not enabled_sources:
            errors.append("config/content_sources.json 中无启用信源")

        entity_dict = self.get_entity_dict()
        feishu_check: Dict[str, Any] = {"skipped": self.no_feishu}
        if not self.no_feishu:
            try:
                svc = self.get_sync_service()
                if svc is None:
                    warnings.append("未初始化 DecisionSyncService")
                else:
                    feishu_check = svc.check_health()
                    if not feishu_check.get("ok"):
                        warnings.append(f"飞书健康检查未通过: {feishu_check.get('errors')}")
            except Exception as exc:  # noqa: BLE001
                feishu_check = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                warnings.append(f"飞书探活异常（可用 --no-feishu 离线运行）: {exc}")

        return {
            "ok": len(errors) == 0,
            "db_path": str(self.db_path),
            "db_exists": self.db_path.is_file(),
            "briefs_output_dir": str(self.briefs_output_dir),
            "configs": config_status,
            "sources_total": len(all_sources),
            "sources_enabled": len(enabled_sources),
            "enabled_source_keys": [str(s.get("source_key")) for s in enabled_sources],
            "entity_dict_counts": {
                "holdings": len(entity_dict.holdings_codes),
                "target_core": len(entity_dict.target_core_codes),
                "target_satellite": len(entity_dict.target_satellite_codes),
                "all_known": len(entity_dict.all_known_codes),
            },
            "llm_mode": "LLM_DISABLED_BY_CONFIG (pure_deterministic_mvp)",
            "feishu": feishu_check,
            "errors": errors,
            "warnings": warnings,
        }

    # ── 1. Stage 0: 多源采集与三级去重落库（ingest）──────────────────────────

    def _select_sources(self, source_filter: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        sources = load_content_sources(self.sources_config_path, enabled_only=True)
        if not source_filter:
            return sources
        wanted = {s.strip() for item in source_filter for s in str(item).split(",") if s.strip()}
        matched = [s for s in sources if s.get("source_key") in wanted]
        if matched:
            return matched
        # 若用户显式点名了 disabled 源，也允许读取全量清单按名运行
        all_sources = load_content_sources(self.sources_config_path, enabled_only=False)
        return [s for s in all_sources if s.get("source_key") in wanted]

    def run_ingest(
        self,
        *,
        sources: Optional[Sequence[str]] = None,
        limit: int = 5,
        fetch_remote_wechat: bool = False,
    ) -> Dict[str, Any]:
        """采集指定/全部启用信源并执行 L1/L2/L3 三级去重落盘。"""
        store = self.get_store()
        selected = self._select_sources(sources)
        source_reports: List[Dict[str, Any]] = []
        ingested_articles: List[CanonicalArticle] = []
        seen_batch_aids: set[str] = set()

        for src in selected:
            source_key = str(src.get("source_key") or "")
            channel = str(src.get("channel_type") or "")
            started_at = utc_now_iso()
            t0 = time.monotonic()

            fetched: List[CanonicalArticle] = []
            status = "OK"
            err_summary = ""

            try:
                if channel == "feishu_inbox":
                    if self.no_feishu:
                        status = "SKIPPED"
                        err_summary = "skipped by --no-feishu"
                    else:
                        svc = self.get_sync_service()
                        if svc is None:
                            status = "SKIPPED"
                            err_summary = "sync_service unavailable"
                        else:
                            inbox_view = ((svc.config.get("tables") or {}).get("articles") or {}).get("views", {}).get("inbox")
                            rows = svc.bitable.list_records(
                                svc.base_token,
                                svc.articles_table_id,
                                view_id=inbox_view,
                            )
                            fmap = (svc.config.get("field_map") or {}).get("articles") or {}
                            inbox_rows = _filter_unprocessed_inbox_rows(rows, fmap, limit=limit)
                            res = fetch_inbox_articles(inbox_rows)
                            fetched = list(res.get("articles") or []) if res.available else []
                            status = str(res.get("status") or ("OK" if res.available else "ERROR"))
                            if not res.available:
                                err_summary = str(res.error or "fetch_inbox_articles failed")
                elif channel == "wechat":
                    res = fetch_weread_articles(
                        src,
                        include_cached_local=True,
                        fetch_remote_body=fetch_remote_wechat,
                    )
                    fetched = list(res.get("articles") or [])[: max(1, int(limit))] if res.available else []
                    status = str(res.get("status") or ("OK" if res.available else "ERROR"))
                    if not res.available:
                        err_summary = str(res.error or "fetch_weread_articles failed")
                elif channel == "rss":
                    res = fetch_rss_source(src, max_items=max(1, int(limit)))
                    fetched = list(res.get("articles") or []) if res.available else []
                    status = str(res.get("status") or ("OK" if res.available else "ERROR"))
                    if not res.available:
                        err_summary = str(res.error or "fetch_rss_source failed")
                elif channel == "official_filing":
                    res = fetch_official_filings(src, max_items=max(1, int(limit)))
                    fetched = list(res.get("articles") or []) if res.available else []
                    status = str(res.get("status") or ("OK" if res.available else "ERROR"))
                    if not res.available:
                        err_summary = str(res.error or "fetch_official_filings failed")
                else:
                    status = "SKIPPED"
                    err_summary = f"unsupported channel_type={channel!r}"
            except Exception as exc:  # noqa: BLE001
                status = "ERROR"
                err_summary = f"{type(exc).__name__}: {exc}"

            inserted_cnt = 0
            dedup_cnt = 0
            updated_cnt = 0
            for art in fetched:
                up = store.upsert_article(art, write_markdown=True)
                action = up.get("action")
                if action == "inserted":
                    inserted_cnt += 1
                    if art.article_id not in seen_batch_aids:
                        seen_batch_aids.add(art.article_id)
                        ingested_articles.append(art)
                elif action == "updated":
                    updated_cnt += 1
                    if art.article_id not in seen_batch_aids:
                        seen_batch_aids.add(art.article_id)
                        ingested_articles.append(art)
                else:
                    dedup_cnt += 1
                    if action == "near_duplicate" and art.article_id not in seen_batch_aids:
                        seen_batch_aids.add(art.article_id)
                        ingested_articles.append(art)

            duration_ms = int((time.monotonic() - t0) * 1000)
            store.record_source_run(
                source_key=source_key,
                channel_type=channel,
                status=status,
                started_at=started_at,
                duration_ms=duration_ms,
                fetched_count=len(fetched),
                inserted_count=inserted_cnt,
                dedup_count=dedup_cnt,
                error_summary=err_summary,
                meta={"updated_count": updated_cnt, "limit": limit},
            )
            source_reports.append(
                {
                    "source_key": source_key,
                    "channel_type": channel,
                    "status": status,
                    "fetched": len(fetched),
                    "inserted": inserted_cnt,
                    "updated": updated_cnt,
                    "dedup": dedup_cnt,
                    "duration_ms": duration_ms,
                    "error": err_summary,
                }
            )

        return {
            "sources_run": len(source_reports),
            "fetched_total": sum(r["fetched"] for r in source_reports),
            "inserted_total": sum(r["inserted"] for r in source_reports),
            "dedup_total": sum(r["dedup"] for r in source_reports),
            "source_reports": source_reports,
            "articles": ingested_articles,
        }

    # ── 2. Gate 0 + 确定性质量评分（gate）────────────────────────────────────

    def run_gate(
        self,
        *,
        articles: Optional[Sequence[CanonicalArticle]] = None,
        sources: Optional[Sequence[str]] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """对新采集或未门控文章执行 Gate 0 规则闸门与确定性质量评分。"""
        store = self.get_store()
        dic = self.get_entity_dict()
        source_topic_map = {
            str(s.get("source_key")): list(s.get("topics") or [])
            for s in load_content_sources(self.sources_config_path, enabled_only=False)
        }

        if articles is None:
            rows = store.list_articles(limit=limit, include_body=True)
            if sources:
                wanted = {s.strip() for item in sources for s in str(item).split(",") if s.strip()}
                rows = [r for r in rows if r.get("source_key") in wanted]
            target_articles = [CanonicalArticle.from_dict(r) for r in rows]
        else:
            target_articles = list(articles)

        # 读取近 7 天标题池用于新颖度计算
        since_7d = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_rows = store.list_articles(since=since_7d, limit=300, include_body=False)
        recent_titles = [str(r.get("title") or "") for r in recent_rows if r.get("title")]

        gated_pairs: List[Tuple[CanonicalArticle, GateResult]] = []
        verdict_counts: Dict[str, int] = {"PASS_DEEP": 0, "PASS_DIGEST": 0, "REJECT": 0}

        for art in target_articles:
            res = evaluate_article_gate(
                art,
                entity_dict=dic,
                recent_titles=recent_titles,
                source_topics=source_topic_map.get(art.source_key),
            )
            store.update_article_gate(
                art.article_id,
                gate_verdict=res.verdict,
                gate_score=res.score,
                gate_reason=res.reason,
                status="GATED",
            )
            verdict_counts[res.verdict] = verdict_counts.get(res.verdict, 0) + 1
            gated_pairs.append((art, res))

        return {
            "gated_count": len(gated_pairs),
            "verdict_counts": verdict_counts,
            "items": [
                {
                    "article_id": art.article_id,
                    "source_key": art.source_key,
                    "title": art.title,
                    "verdict": g.verdict,
                    "score": g.score,
                    "topic": g.topic,
                    "reason": g.reason,
                    "reject_reason": g.reject_reason,
                    "flags": g.flags,
                }
                for art, g in gated_pairs
            ],
            "gated_pairs": gated_pairs,
        }

    # ── 3. Stage 1 分诊、冲突检测与飞书表 1 入库（triage）────────────────────

    def run_triage(
        self,
        *,
        gated_pairs: Optional[Sequence[Tuple[CanonicalArticle, GateResult]]] = None,
        sources: Optional[Sequence[str]] = None,
        dry_run: bool = False,
        limit: int = 100,
    ) -> Dict[str, Any]:
        store = self.get_store()
        dic = self.get_entity_dict()
        if gated_pairs is None:
            gate_out = self.run_gate(sources=sources, limit=limit)
            pairs = gate_out["gated_pairs"]
        else:
            pairs = list(gated_pairs)

        sync_service = None if self.no_feishu else self.get_sync_service()
        source_route_map = {
            str(s.get("source_key")): bool(s.get("route_to_table1", True))
            for s in load_content_sources(self.sources_config_path, enabled_only=False)
            if s.get("source_key")
        }
        out = triage_articles(
            store,
            pairs,
            entity_dict=dic,
            sync_service=sync_service,
            source_route_to_table1=source_route_map,
            dry_run=dry_run,
        )
        out["article_map"] = {art.article_id: art for art, _ in pairs}
        return out

    # ── 4. Stage 2 确定性定量核验（verify）───────────────────────────────────

    def run_verify(
        self,
        *,
        theses_dicts: Optional[Sequence[Mapping[str, Any]]] = None,
        article_map: Optional[Mapping[str, CanonicalArticle]] = None,
        as_of: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        store = self.get_store()
        dic = self.get_entity_dict()
        as_of_date = (as_of or date.today().isoformat())[:10]

        pairs: List[Tuple[ThesisCard, Optional[CanonicalArticle]]] = []
        if theses_dicts is not None:
            for td in theses_dicts:
                card = ThesisCard(
                    thesis_id=str(td["thesis_id"]),
                    article_id=str(td["article_id"]),
                    source_key=str(td.get("source_key") or ""),
                    source_tier=str(td.get("source_tier") or "B"),
                    author_name=str(td.get("author_name") or ""),
                    title=str(td.get("title") or ""),
                    published_at=str(td.get("published_at") or ""),
                    canonical_url=str(td.get("canonical_url") or ""),
                    topic=str(td.get("topic") or "其他"),
                    assets=list(td.get("assets") or []),
                    primary_asset=str(td.get("primary_asset") or ""),
                    related_etf_sectors=str(td.get("related_etf_sectors") or ""),
                    direction=str(td.get("direction") or "NEUTRAL"),
                    horizon=str(td.get("horizon") or "MEDIUM"),
                    core_summary=str(td.get("core_summary") or ""),
                    numeric_claims=list(td.get("numeric_claims") or []),
                    confidence=float(td.get("confidence") or 0.5),
                    conflicts=list(td.get("conflicts") or []),
                    conflict_flag=bool(td.get("conflict_flag")),
                    priority_tier=str(td.get("priority_tier") or "NORMAL"),
                    ai_gate_status=str(td.get("ai_gate_status") or "PASS"),
                    gate_score=float(td.get("gate_score") or 0.0),
                    gate_verdict=str(td.get("gate_verdict") or ""),
                )
                art = (article_map or {}).get(card.article_id) or store.load_article(card.article_id, include_body=True)
                pairs.append((card, art))
        else:
            stored_rows = store.list_theses(limit=limit)
            for row in stored_rows:
                ev = row.get("evidence") if isinstance(row.get("evidence"), Mapping) else {}
                art = store.load_article(str(row["article_id"]), include_body=True)
                assets = list(ev.get("assets") or [a for a in str(row.get("asset_scope") or "").split(",") if a])
                card = ThesisCard(
                    thesis_id=str(row["thesis_id"]),
                    article_id=str(row["article_id"]),
                    source_key=str(ev.get("source_key") or (art.source_key if art else "")),
                    source_tier=str(ev.get("source_tier") or (art.source_tier if art else "B")),
                    author_name=art.author_name if art else "",
                    title=str(ev.get("title") or (art.title if art else "")),
                    published_at=art.published_at if art else "",
                    canonical_url=art.canonical_url if art else "",
                    topic=str(ev.get("topic") or "其他"),
                    assets=assets,
                    primary_asset=str(ev.get("primary_asset") or (assets[0] if assets else "")),
                    related_etf_sectors=str(ev.get("related_etf_sectors") or ""),
                    direction=str(row.get("direction") or "NEUTRAL"),
                    horizon=str(row.get("horizon") or "MEDIUM"),
                    core_summary=str(row.get("claim_text") or ""),
                    numeric_claims=list(ev.get("numeric_claims") or []),
                    confidence=float(row.get("confidence") or 0.5),
                    conflicts=list(row.get("conflict_with") or []),
                    conflict_flag=bool(row.get("conflict_flag")),
                    priority_tier=str(ev.get("priority_tier") or "NORMAL"),
                    ai_gate_status=str(ev.get("ai_gate_status") or "PASS"),
                    gate_score=float(ev.get("gate_score") or 0.0),
                    gate_verdict=str(ev.get("gate_verdict") or ""),
                )
                pairs.append((card, art))

        return verify_theses(
            store,
            pairs,
            as_of=as_of_date,
            provider=self.series_provider,
            entity_dict=dic,
            allow_live_qdii=self.allow_live_qdii,
            outputs_dir=self.briefs_output_dir,
            write_markdown=True,
        )

    # ── 5. Stage 3 受控行动提案（action）─────────────────────────────────────

    def run_action(
        self,
        *,
        briefs: Optional[Sequence[Mapping[str, Any]]] = None,
        article_map: Optional[Mapping[str, CanonicalArticle]] = None,
        as_of: Optional[str] = None,
        now_iso: Optional[str] = None,
        dry_run: bool = False,
        no_table2: Optional[bool] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        store = self.get_store()
        as_of_date = (as_of or date.today().isoformat())[:10]
        disable_table2 = self.no_table2 if no_table2 is None else bool(no_table2)

        target_briefs: List[Dict[str, Any]] = []
        if briefs is not None:
            target_briefs = [dict(b) for b in briefs]
        else:
            stored = store.list_research_briefs(limit=limit)
            theses_by_id = {t["thesis_id"]: t for t in store.list_theses(limit=max(limit * 2, 200))}
            arts_by_id = {a["article_id"]: a for a in store.list_articles(limit=max(limit * 2, 200))}
            for row in stored:
                metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
                th = theses_by_id.get(str(row.get("thesis_id") or "")) or {}
                th_ev = th.get("evidence") if isinstance(th.get("evidence"), Mapping) else {}
                art = arts_by_id.get(str(row.get("article_id") or "")) or {}
                target_briefs.append(
                    {
                        "brief_id": row.get("brief_id"),
                        "article_id": row.get("article_id"),
                        "thesis_id": row.get("thesis_id"),
                        "as_of": metrics.get("as_of") or as_of_date,
                        "title": th_ev.get("title") or art.get("title") or row.get("article_id"),
                        "source_key": th_ev.get("source_key") or art.get("source_key") or "",
                        "direction": th.get("direction") or "NEUTRAL",
                        "horizon": th.get("horizon") or "MEDIUM",
                        "primary_asset": metrics.get("primary_asset") or th_ev.get("primary_asset") or "",
                        "verdict": row.get("verdict") or "",
                        "guardrails": metrics.get("guardrails") or [],
                        "eval_spec": row.get("eval_spec") or {},
                        "kill_spec": row.get("kill_spec") or {},
                    }
                )

        sync_service = None if (self.no_feishu or disable_table2) else self.get_sync_service()
        tp_cfg = None
        pos_cfg = None
        hold_cfg = None
        disc_cfg = None
        if self.target_portfolio_path.is_file():
            import json as _json

            tp_cfg = _json.loads(self.target_portfolio_path.read_text(encoding="utf-8"))
        if self.position_config_path.is_file():
            import json as _json

            pos_cfg = _json.loads(self.position_config_path.read_text(encoding="utf-8"))
        if self.holdings_path.is_file():
            import json as _json

            hold_cfg = _json.loads(self.holdings_path.read_text(encoding="utf-8"))
        if self.trade_discipline_path.is_file():
            import json as _json

            disc_cfg = _json.loads(self.trade_discipline_path.read_text(encoding="utf-8"))

        return generate_action_proposals(
            store,
            target_briefs,
            as_of=as_of_date,
            now_iso=now_iso,
            article_map=article_map,
            sync_service=sync_service,
            dry_run=dry_run,
            no_table2=disable_table2,
            target_portfolio=tp_cfg,
            position_config=pos_cfg,
            holdings_config=hold_cfg,
            trade_discipline=disc_cfg,
            trade_journal_db_path=self.trade_journal_db_path,
        )

    # ── 6. Stage 4 Narrative Drift 逻辑漂移监测（drift）───────────────────────

    def run_drift(
        self,
        *,
        watch_records: Optional[Sequence[Mapping[str, Any]]] = None,
        recent_theses: Optional[Sequence[Mapping[str, Any]]] = None,
        as_of: Optional[str] = None,
        now_iso: Optional[str] = None,
        dry_run: bool = False,
        send_p0_webhook: bool = False,
        limit: int = 100,
    ) -> Dict[str, Any]:
        store = self.get_store()
        dic = self.get_entity_dict()
        as_of_date = (as_of or date.today().isoformat())[:10]
        sync_service = None if self.no_feishu else self.get_sync_service()
        return detect_narrative_drift(
            store,
            watch_records=watch_records,
            recent_theses=recent_theses,
            sync_service=sync_service,
            entity_dict=dic,
            holdings_path=self.holdings_path,
            signal_snapshot_path=self.signal_snapshot_path,
            as_of=as_of_date,
            now_iso=now_iso,
            dry_run=dry_run,
            send_p0_webhook=send_p0_webhook and (not dry_run),
            webhook_url=self.webhook_url,
            limit=limit,
        )

    # ── 7. Stage 5 三轴归因、表 3 草案与护栏同步（feedback / sync_guardrails）──

    def run_feedback(
        self,
        *,
        dry_run: bool = False,
        sync_guardrails: bool = False,
        as_of: Optional[str] = None,
        decisions_override: Optional[Sequence[Mapping[str, Any]]] = None,
        existing_rules_override: Optional[Sequence[Mapping[str, Any]]] = None,
        rules_override: Optional[Sequence[Mapping[str, Any]]] = None,
        guardrails_output_path: Optional[Path] = None,
        min_recurrence: int = 2,
        group_by_asset: bool = False,
    ) -> Dict[str, Any]:
        """Stage 5 闭环反馈：拉取表 2 已结算预测 → 联结实盘账本 → 三轴归因 → 表 3 草案待审。

        `--no-feishu` 且未注入 `decisions_override` 时安全返回 `status="FEISHU_SKIPPED"`，绝不崩溃。
        """
        as_of_date = (as_of or date.today().isoformat())[:10]
        resolved_guardrails_path = (
            Path(guardrails_output_path) if guardrails_output_path is not None else self.guardrails_output_path
        )
        sync_service = None if self.no_feishu else self.get_sync_service()
        feishu_skipped = sync_service is None and decisions_override is None

        res = run_stage5_feedback(
            store=self.store,
            sync_service=sync_service,
            trade_db_path=self.trade_journal_db_path,
            decisions_override=decisions_override,
            existing_rules_override=existing_rules_override,
            rules_override=rules_override,
            guardrails_output_path=resolved_guardrails_path,
            min_recurrence=min_recurrence,
            group_by_asset=group_by_asset,
            sync_guardrails=sync_guardrails,
            dry_run=dry_run,
            as_of=as_of_date,
        )
        res["status"] = "FEISHU_SKIPPED" if feishu_skipped else "OK"
        res["feishu_skipped"] = feishu_skipped
        return res

    def run_sync_guardrails(
        self,
        *,
        dry_run: bool = False,
        as_of: Optional[str] = None,
        rules_override: Optional[Sequence[Mapping[str, Any]]] = None,
        output_path: Optional[Path] = None,
        summary_md_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """显式只读同步飞书表 3 人类已批准规则（已注入生效 / 升维为代码校验）至热区 JSON。"""
        as_of_date = (as_of or date.today().isoformat())[:10]
        resolved_out = Path(output_path) if output_path is not None else self.guardrails_output_path
        sync_service = None if self.no_feishu else self.get_sync_service()

        if sync_service is None and rules_override is None:
            return {
                "ok": True,
                "status": "FEISHU_SKIPPED",
                "feishu_skipped": True,
                "dry_run": dry_run,
                "as_of": as_of_date,
                "output_path": str(resolved_out),
                "summary_md_path": str(summary_md_path) if summary_md_path is not None else None,
                "total_rules_scanned": 0,
                "active_count": 0,
                "payload": None,
            }

        res = sync_approved_guardrails(
            sync_service=sync_service,
            rules_override=rules_override,
            output_path=resolved_out,
            summary_md_path=summary_md_path,
            dry_run=dry_run,
            as_of=as_of_date,
        )
        res["status"] = "OK"
        res["feishu_skipped"] = False
        return res

    # ── 8. V2 信源信誉进化与 Canary 抽检（srs）────────────────────────────────

    def run_srs(
        self,
        *,
        dry_run: bool = False,
        send_card: bool = False,
        as_of: Optional[str] = None,
        sources: Optional[Sequence[Mapping[str, Any]]] = None,
        post_mortems: Optional[Sequence[Mapping[str, Any]]] = None,
        output_dir: Optional[Path] = None,
        write_file: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """计算全量信源动态置信加权 SRS、5% Canary 误杀抽检、渲染月报并可选推送飞书卡片。

        `dry_run=True` 时默认不落盘覆盖生产月报，且严格零 Webhook 网络请求。
        """
        as_of_date = (as_of or date.today().isoformat())[:10]
        resolved_out_dir = Path(output_dir) if output_dir is not None else self.srs_output_dir
        should_write_file = (not dry_run) if write_file is None else bool(write_file)

        srs_res = compute_all_source_srs(
            self.store,
            sources=sources,
            post_mortems=post_mortems,
            as_of_date=as_of_date,
            dry_run=dry_run,
        )
        report_md = render_srs_monthly_report(
            srs_res,
            output_dir=resolved_out_dir,
            write_file=should_write_file,
        )
        planned_path = resolved_out_dir / f"srs_monthly_report_{srs_res['period_month']}.md"

        card = build_srs_monthly_card(srs_res)
        if send_card:
            if dry_run:
                card_push: Dict[str, Any] = {
                    "sent": False,
                    "skipped": True,
                    "dry_run": True,
                    "reason": "dry_run enabled",
                    "would_send": card is not None,
                }
            elif card is None:
                card_push = {
                    "sent": False,
                    "skipped": True,
                    "dry_run": False,
                    "reason": "NO_SRS_DATA_ZERO_PUSH",
                    "would_send": False,
                }
            else:
                card_push = send_webhook_card(
                    card,
                    webhook_url=self.webhook_url,
                    dry_run=False,
                )
                card_push.setdefault("skipped", not bool(card_push.get("sent")))
                card_push.setdefault("would_send", True)
        else:
            card_push = {
                "sent": False,
                "skipped": True,
                "dry_run": dry_run,
                "reason": "send_card_not_enabled",
                "would_send": card is not None,
            }

        srs_res["ok"] = True
        srs_res["report_written"] = should_write_file
        srs_res["report_path"] = str(planned_path) if should_write_file else None
        srs_res["report_planned_path"] = str(planned_path)
        srs_res["report_markdown"] = report_md
        srs_res["card_push"] = card_push
        return srs_res

    # ── 9. 统一入口（run）────────────────────────────────────────────────────

    def run(
        self,
        *,
        stage: str = "all",
        sources: Optional[Sequence[str]] = None,
        limit: int = 5,
        dry_run: bool = False,
        as_of: Optional[str] = None,
        send_digest: bool = False,
        no_table2: Optional[bool] = None,
        sync_guardrails: bool = False,
        send_srs_card: bool = False,
    ) -> Dict[str, Any]:
        as_of_date = (as_of or date.today().isoformat())[:10]
        disable_table2 = self.no_table2 if no_table2 is None else bool(no_table2)
        summary: Dict[str, Any] = {
            "ok": True,
            "stage": stage,
            "as_of": as_of_date,
            "dry_run": dry_run,
            "no_feishu": self.no_feishu,
            "no_table2": disable_table2,
            "db_path": str(self.db_path),
            "llm_mode": "LLM_DISABLED_BY_CONFIG",
        }

        if stage == "ingest":
            ing = self.run_ingest(sources=sources, limit=limit)
            summary["ingest"] = {k: v for k, v in ing.items() if k != "articles"}
            if sync_guardrails:
                summary["guardrails_sync"] = self.run_sync_guardrails(dry_run=dry_run, as_of=as_of_date)
            return summary

        if stage == "gate":
            g = self.run_gate(sources=sources, limit=max(limit * 10, 50))
            summary["gate"] = {k: v for k, v in g.items() if k != "gated_pairs"}
            if sync_guardrails:
                summary["guardrails_sync"] = self.run_sync_guardrails(dry_run=dry_run, as_of=as_of_date)
            return summary

        if stage == "triage":
            tr = self.run_triage(sources=sources, dry_run=dry_run, limit=max(limit * 10, 50))
            summary["triage"] = {k: v for k, v in tr.items() if k != "article_map"}
            if sync_guardrails:
                summary["guardrails_sync"] = self.run_sync_guardrails(dry_run=dry_run, as_of=as_of_date)
            return summary

        if stage == "verify":
            vr = self.run_verify(as_of=as_of_date, limit=max(limit * 10, 50))
            summary["verify"] = vr
            if sync_guardrails:
                summary["guardrails_sync"] = self.run_sync_guardrails(dry_run=dry_run, as_of=as_of_date)
            return summary

        if stage == "action":
            act = self.run_action(
                as_of=as_of_date,
                dry_run=dry_run,
                no_table2=disable_table2,
                limit=max(limit * 10, 50),
            )
            summary["action"] = act
            if sync_guardrails:
                summary["guardrails_sync"] = self.run_sync_guardrails(dry_run=dry_run, as_of=as_of_date)
            return summary

        if stage == "drift":
            dr = self.run_drift(
                as_of=as_of_date,
                dry_run=dry_run,
                send_p0_webhook=send_digest and (not dry_run),
                limit=max(limit * 10, 100),
            )
            summary["drift"] = dr
            if send_digest:
                summary["digest"] = send_research_digest_card(
                    summary,
                    webhook_url=self.webhook_url,
                    dry_run=dry_run,
                )
            if sync_guardrails:
                summary["guardrails_sync"] = self.run_sync_guardrails(dry_run=dry_run, as_of=as_of_date)
            return summary

        if stage == "feedback":
            fb = self.run_feedback(
                dry_run=dry_run,
                sync_guardrails=sync_guardrails,
                as_of=as_of_date,
            )
            summary["feedback"] = fb
            return summary

        if stage == "srs":
            srs = self.run_srs(
                dry_run=dry_run,
                send_card=send_srs_card,
                as_of=as_of_date,
            )
            summary["srs"] = srs
            if sync_guardrails:
                summary["guardrails_sync"] = self.run_sync_guardrails(dry_run=dry_run, as_of=as_of_date)
            return summary

        if stage == "monthly":
            fb = self.run_feedback(
                dry_run=dry_run,
                sync_guardrails=sync_guardrails,
                as_of=as_of_date,
            )
            # dry_run=True 时 feedback 不落库 post_mortems；合并内存归因结果供 SRS 预览
            merged_pms: Optional[List[Mapping[str, Any]]] = None
            fb_pms = list(fb.get("post_mortems") or [])
            if dry_run and fb_pms:
                by_did: Dict[str, Mapping[str, Any]] = {}
                for row in self.store.list_post_mortems(limit=5000):
                    did = str(row.get("decision_record_id") or row.get("postmortem_id") or "")
                    if did:
                        by_did[did] = row
                for row in fb_pms:
                    did = str(row.get("decision_record_id") or row.get("postmortem_id") or "")
                    if did:
                        by_did[did] = row
                merged_pms = list(by_did.values())
            srs = self.run_srs(
                dry_run=dry_run,
                send_card=send_srs_card,
                as_of=as_of_date,
                post_mortems=merged_pms,
            )
            summary["feedback"] = fb
            summary["srs"] = srs
            return summary

        # stage == "all"（保持日常 ingest -> gate -> triage -> verify -> action -> drift）
        ing = self.run_ingest(sources=sources, limit=limit)
        g = self.run_gate(articles=ing["articles"], sources=sources)
        tr = self.run_triage(gated_pairs=g["gated_pairs"], dry_run=dry_run)
        vr = self.run_verify(
            theses_dicts=tr["theses"],
            article_map=tr.get("article_map"),
            as_of=as_of_date,
        )
        act = self.run_action(
            briefs=vr["briefs"],
            article_map=tr.get("article_map"),
            as_of=as_of_date,
            dry_run=dry_run,
            no_table2=disable_table2,
        )
        dr = self.run_drift(
            recent_theses=tr["theses"],
            as_of=as_of_date,
            dry_run=dry_run,
            send_p0_webhook=send_digest and (not dry_run),
        )
        summary["ingest"] = {k: v for k, v in ing.items() if k != "articles"}
        summary["gate"] = {k: v for k, v in g.items() if k != "gated_pairs"}
        summary["triage"] = {k: v for k, v in tr.items() if k != "article_map"}
        summary["verify"] = vr
        summary["action"] = act
        summary["drift"] = dr

        if send_digest:
            summary["digest"] = send_research_digest_card(
                summary,
                webhook_url=self.webhook_url,
                dry_run=dry_run,
            )
        else:
            summary["digest"] = {
                "sent": False,
                "skipped": True,
                "dry_run": dry_run,
                "reason": "send_digest_not_enabled",
                "would_send": build_research_digest_card(summary) is not None,
            }
        if sync_guardrails:
            summary["guardrails_sync"] = self.run_sync_guardrails(dry_run=dry_run, as_of=as_of_date)
        return summary
