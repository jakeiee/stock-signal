"""投研闭环核心引擎全离线单元测试。

覆盖范围（100% 离线、零外部 LLM Key、零真实网络/飞书写入）：
1. L1/L2/L3 三级去重（URL 规范化、文本 SHA-256、14 日滑窗 SimHash 近重复）；
2. Gate 0 硬规则闸门（重复稿、纯图 NEEDS_OCR 不误杀、篇幅门槛、营销黑名单、标题党无证据）与确定性打分/主题映射；
3. Stage 1 ThesisCard 规则抽取、7 日滑窗聚类与 4 类冲突检测（跨信源对立、挑战持仓、R-001~R-009 护栏、核心命中）；
4. 飞书表 1 幂等写入与写权限防火墙（严禁触碰人类不可写列、`ai_gate_status` 合法枚举、`--dry-run` 零写飞书）；
5. Stage 2 纯确定性定量核验（含 `DATA_UNAVAILABLE` fail-closed、QDII R-002 溢价缓存、R-001~R-009 护栏、`SpecV1` 编译与探活、Markdown 落盘）；
6. 编排层 `feishu_inbox` 零反向依赖桥接与 CLI `--check` / `--dry-run`。
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from unittest import mock

from data_access.content.dedup import enrich_article_fingerprints
from data_access.content.models import CanonicalArticle
from data_access.content.store import ResearchLoopStore
from data_access.contracts import DataResult
from data_access.market.settlement_series import PointObservation, WindowObservation
from data_access.paths import PROJECT_ROOT
from decision_ops.spec_schema import validate_spec_json
from decision_ops.sync_service import (
    DecisionSyncService,
    SyncAuditLedger,
    WriteFirewallViolation,
    filter_writable_patch,
    load_sync_config,
)
from research_loop.gating import (
    FEISHU_AI_GATE_STATUS_OPTIONS,
    FEISHU_TOPICS,
    EntityDictionary,
    evaluate_article_gate,
    load_entity_dictionary,
)
from research_loop.pipeline import ResearchLoopPipeline
from research_loop.srs_engine import (
    build_srs_monthly_card,
    compute_all_source_srs,
    render_srs_monthly_report,
    sample_canary_mis_kills,
)
from research_loop.stage1_triage import (
    detect_thesis_conflicts,
    extract_thesis_card,
    sync_article_to_feishu,
    triage_articles,
)
from research_loop.stage2_verify import verify_thesis
from research_loop.stage3_action import (
    build_action_proposal,
    build_research_digest_card,
    build_spec_v11_specs,
    generate_action_proposals,
    query_trade_journal_activity,
    send_research_digest_card,
    sync_proposal_to_feishu_table2,
)
from research_loop.stage4_drift import (
    detect_narrative_drift,
    extract_active_watch_items,
    probe_signal_state,
)
from research_loop.stage5_feedback import (
    RULE_LIFECYCLE_DRAFT,
    load_active_guardrails,
    load_settled_decisions,
    run_stage5_feedback,
    submit_rule_patch_to_feishu,
    sync_approved_guardrails,
)
from scripts import run_research_loop


class FakeBitableAdapter:
    """离线可观测飞书多维表格内存 mock。"""

    adapter_name = "fake-bitable"

    def __init__(self, records_by_table: Optional[Dict[str, List[Dict[str, Any]]]] = None) -> None:
        self.records_by_table: Dict[str, List[Dict[str, Any]]] = {
            k: [dict(r) for r in v] for k, v in (records_by_table or {}).items()
        }
        self.writes: List[Dict[str, Any]] = []
        self._seq = 1

    def list_fields(self, base_token: str, table_id: str) -> List[Dict[str, Any]]:
        return []

    def list_records(
        self,
        base_token: str,
        table_id: str,
        *,
        view_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        return list(self.records_by_table.get(table_id, []))

    def upsert_record(
        self,
        base_token: str,
        table_id: str,
        fields: Mapping[str, Any],
        *,
        record_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        rid = record_id or f"recMock{self._seq:03d}"
        if record_id is None:
            self._seq += 1
        self.writes.append({"table_id": table_id, "record_id": rid, "fields": dict(fields)})
        rows = self.records_by_table.setdefault(table_id, [])
        for row in rows:
            if row["record_id"] == rid:
                row["fields"].update(fields)
                return {"ok": True, "data": {"record": {"record_id": rid}}}
        rows.append({"record_id": rid, "fields": dict(fields)})
        return {"ok": True, "data": {"record": {"record_id": rid}}}


class FakeSeriesProvider:
    """离线可注入的 SettlementSeriesProvider mock（支持正常序列与缺失 fail-closed）。"""

    def __init__(
        self,
        points: Optional[Dict[str, PointObservation]] = None,
        windows: Optional[Dict[str, WindowObservation]] = None,
    ) -> None:
        self.points = points or {}
        self.windows = windows or {}

    def get_point_as_of(
        self,
        series_id: str,
        as_of: str,
        adjust: str = "hfq",
        max_staleness_days: Optional[int] = None,
    ) -> PointObservation:
        if series_id in self.points:
            return self.points[series_id]
        return PointObservation(
            available=False,
            status="DATA_UNAVAILABLE",
            currency="UNKNOWN",
            source="fake_provider",
            reason=f"DATA_UNAVAILABLE: {series_id} missing",
        )

    def get_window_as_of(
        self,
        series_id: str,
        start_date: str,
        as_of: str,
        adjust: str = "hfq",
        max_staleness_days: Optional[int] = None,
    ) -> WindowObservation:
        if series_id in self.windows:
            return self.windows[series_id]
        return WindowObservation(
            available=False,
            status="DATA_UNAVAILABLE",
            currency="UNKNOWN",
            source="fake_provider",
            reason=f"DATA_UNAVAILABLE: {series_id} window missing",
        )


def _make_rich_dividend_article(article_id: str = "art_div_001", source_key: str = "weread_hulu") -> CanonicalArticle:
    body = (
        "## 红利低波 512890 估值与国债利率实证复盘\n\n"
        "### 一、当前估值与股息率利差\n\n"
        "- 当前红利低波 ETF (512890) 调和平均市盈率 PE2 约 7.1 倍，市净率 PB 约 0.88 倍，股息率 5.3%，"
        "相对 CN10Y 十年期国债收益率 1.75% 利差超过 355 bp，处于过去五年滚动窗口的较高赔率区间。\n"
        "- 与此同时，沪深300 ETF (510300) 的股债性价比 ERP 仍位于中性偏低位置，横向对比中证红利与红利低波的现金流稳定性显著更强。\n\n"
        "### 二、2015-2026 历史全收益回测与回撤特征\n\n"
        "- 我们在 2015-2026 年 5年滚动窗口样本中严格采用全收益指数与后复权净值回测，扣除管理费、托管费与红利税后，"
        "红利低波年化收益 CAGR 达 9.2%，最大回撤 -18.4%，年化波动率低于沪深300与创业板指，且与成长风格相关性显著偏低。\n"
        "- 在资产配置框架中，将永续宽基核心（510300、512890、513500）与真固收底仓（511360短融ETF、511010国债ETF）组合再平衡，"
        "能够将全周期回撤控制在可承受范围内。\n\n"
        "### 三、风险、前提与口径边界\n\n"
        "- 核心风险与前提：红利低波本质仍是低波权益股票，极端股灾中仍会同跌，不可替代短融ETF(511360)或5年国债ETF(511010)充当零回撤现金防守垫；"
        "同时须留意 2026-12 编制修订对旧历史分位的折价参考边界，绝不盲从全历史扩张分位。\n"
        "- 结论：在 3-5 年中长期持有周期下，当股息率与 CN10Y 利差维持高位且 PE2 <= 7.20 时，512890 具备明确配置价值与看多赔率，建议按月度窗口分批建仓。"
    )
    art = CanonicalArticle(
        article_id=article_id,
        source_key=source_key,
        channel_type="wechat",
        source_tier="A",
        author_name="葫芦军师",
        title="红利低波512890股息率与估值实证：低估具备配置价值",
        canonical_url="https://mp.weixin.qq.com/s/test_div_001",
        published_at="2026-12-26",
        clean_markdown=body,
        plain_text=body,
        image_count=2,
    )
    return enrich_article_fingerprints(art)


class ResearchLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "research_loop.db"
        self.cache_dir = self.tmp_dir / "content_articles"
        self.briefs_dir = self.tmp_dir / "research_briefs"
        self.store = ResearchLoopStore(db_path=self.db_path, content_cache_dir=self.cache_dir)
        self.entity_dict = EntityDictionary(
            holdings_codes={"513180": "恒生科技ETF华夏", "562500": "机器人ETF华夏"},
            target_core_codes={"511360": "短融ETF", "511010": "国债ETF", "510300": "沪深300ETF", "512890": "红利低波ETF", "513500": "标普500ETF"},
            target_satellite_codes={"513180": "恒生科技ETF华夏", "562500": "机器人ETF华夏"},
            all_known_codes={
                "511360": "短融ETF",
                "511010": "国债ETF",
                "510300": "沪深300ETF",
                "512890": "红利低波ETF",
                "513500": "标普500ETF",
                "513180": "恒生科技ETF华夏",
                "562500": "机器人ETF华夏",
                "518880": "黄金ETF",
            },
            name_to_code={
                "红利低波": "512890",
                "沪深300": "510300",
                "标普500": "513500",
                "短融": "511360",
                "国债etf": "511010",
                "恒生科技": "513180",
                "机器人": "562500",
                "黄金": "518880",
            },
        )
        self.sync_config = load_sync_config()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ── 1. 三层去重测试 ───────────────────────────────────────────────────────

    def test_three_layer_dedup_l1_l2_l3(self) -> None:
        base = _make_rich_dividend_article("art_base")
        r0 = self.store.upsert_article(base)
        self.assertEqual("inserted", r0["action"])

        # L1: 同规范 URL（带跟踪参数）-> duplicate
        dup_l1 = CanonicalArticle(
            article_id="art_dup_l1",
            source_key="rss_mirror",
            channel_type="rss",
            source_tier="A",
            title="镜像标题",
            canonical_url="https://mp.weixin.qq.com/s/test_div_001?utm_source=wechat&spm=123",
            plain_text="完全不同的正文但相同规范 URL",
        )
        r1 = self.store.upsert_article(dup_l1)
        self.assertEqual("duplicate", r1["action"])
        self.assertEqual("L1_URL", r1["match_level"])

        # L2: 不同 URL 但同清洗正文（仅多免责声明页脚）-> duplicate
        dup_l2 = CanonicalArticle(
            article_id="art_dup_l2",
            source_key="rss_mirror",
            channel_type="rss",
            source_tier="A",
            title="同文转载",
            canonical_url="https://example.com/repost/div_001",
            plain_text=base.plain_text + "\n\n免责声明：本文仅供参考，不构成任何投资建议。\n点击阅读原文关注公众号",
        )
        r2 = self.store.upsert_article(dup_l2)
        self.assertEqual("duplicate", r2["action"])
        self.assertEqual("L2_CONTENT", r2["match_level"])

        # L3: 不同 URL 且细微改写 -> SimHash 近重复（标记 near_dup_of）
        dup_l3 = CanonicalArticle(
            article_id="art_dup_l3",
            source_key="rss_mirror",
            channel_type="rss",
            source_tier="A",
            title="红利低波512890与国债利差实证（转载版）",
            canonical_url="https://example.com/near_dup/div_001",
            plain_text=base.plain_text.replace("分批建仓", "逐步定投配置"),
        )
        r3 = self.store.upsert_article(dup_l3)
        self.assertEqual("near_duplicate", r3["action"])
        self.assertEqual("L3_SIMHASH", r3["match_level"])
        self.assertEqual("art_base", dup_l3.near_dup_of)

        # Gate 0 对 near_dup_of 非空稿件必须 REJECT
        g = evaluate_article_gate(dup_l3, entity_dict=self.entity_dict)
        self.assertEqual("REJECT", g.verdict)
        self.assertIn("DUPLICATE", g.flags)

    # ── 2. Gate 0 规则闸门与确定性评分 ────────────────────────────────────────

    def test_gate0_rules_and_deterministic_scoring(self) -> None:
        # (a) 纯图长文 -> PASS_DIGEST + NEEDS_OCR 不误杀
        img_art = CanonicalArticle(
            article_id="art_img_only",
            source_key="weread_hulu",
            channel_type="wechat",
            source_tier="A",
            title="2026国债收益率曲线图解",
            plain_text="见下方图表",
            word_count=5,
            image_count=6,
        )
        g_img = evaluate_article_gate(img_art, entity_dict=self.entity_dict)
        self.assertEqual("PASS_DIGEST", g_img.verdict)
        self.assertIn("NEEDS_OCR", g_img.flags)
        self.assertEqual("DATA_UNAVAILABLE", g_img.ai_gate_status)

        # (b) 营销软文黑名单 -> REJECT
        spam_art = CanonicalArticle(
            article_id="art_spam",
            source_key="blog_x",
            channel_type="rss",
            source_tier="B",
            title="红利ETF分析",
            plain_text=("沪深300与红利低波机会来了，限时早鸟名额有限，扫码领牛股并加V进私域群获取开户返佣。" * 15),
        )
        g_spam = evaluate_article_gate(spam_art, entity_dict=self.entity_dict)
        self.assertEqual("REJECT", g_spam.verdict)
        self.assertIn("SPAM_BLACKLIST", g_spam.flags)

        # (c) 标题党且无数字/实体 -> REJECT
        cb_art = CanonicalArticle(
            article_id="art_clickbait",
            source_key="blog_x",
            channel_type="rss",
            source_tier="B",
            title="震惊！明天满仓赶紧上车，错过拍断大腿！",
            plain_text=("今天盘面风云突变，大家一定要保持好心态，情绪面全面升温，切勿盲目追涨杀跌，多看少动静待花开。" * 12),
        )
        g_cb = evaluate_article_gate(cb_art, entity_dict=self.entity_dict)
        self.assertEqual("REJECT", g_cb.verdict)
        self.assertIn("CLICKBAIT_NO_EVIDENCE", g_cb.flags)

        # (d) 非 Tier S 短文 -> REJECT，但 Tier S 或人工 #精读放行
        short_a = CanonicalArticle(
            article_id="art_short_a",
            source_key="blog_a",
            channel_type="rss",
            source_tier="A",
            title="短评沪深300",
            plain_text="沪深300 今日上涨 1.2%，估值偏低，值得关注。",
        )
        self.assertEqual("REJECT", evaluate_article_gate(short_a, entity_dict=self.entity_dict).verdict)

        short_manual = CanonicalArticle(
            article_id="art_manual_deep",
            source_key="feishu_inbox",
            channel_type="feishu_inbox",
            source_tier="S",
            title="#精读 FOMC 声明要点",
            plain_text="FOMC 维持政策利率 4.25% 不变，US10Y 变动 5bp，强调通胀风险。",
        )
        g_manual = evaluate_article_gate(short_manual, entity_dict=self.entity_dict)
        self.assertEqual("PASS_DEEP", g_manual.verdict)
        self.assertIn("MANUAL_DEEP", g_manual.flags)
        self.assertIn(g_manual.topic, FEISHU_TOPICS)
        self.assertEqual("债券", g_manual.topic)

        # (e) 高证据密度专业文 -> PASS_DEEP + 精确主题枚举 + 零 LLM Key 默认关闭
        rich = _make_rich_dividend_article()
        g_rich = evaluate_article_gate(rich, entity_dict=self.entity_dict)
        self.assertEqual("PASS_DEEP", g_rich.verdict)
        self.assertGreaterEqual(g_rich.score, 3.4)
        self.assertIn(g_rich.topic, FEISHU_TOPICS)
        self.assertEqual("红利", g_rich.topic)
        self.assertEqual("LLM_DISABLED_BY_CONFIG", g_rich.llm_gate1_status)

        # (f) 7 日重复标题会压低新颖度分
        g_repeat = evaluate_article_gate(
            rich,
            entity_dict=self.entity_dict,
            recent_titles=["红利低波512890股息率与估值实证：低估具备配置价值（复发）"],
        )
        self.assertLess(g_repeat.score_breakdown["novelty"], g_rich.score_breakdown["novelty"])

    # ── 3. Stage 1 抽取、4 类冲突检测与飞书表 1 写权限防火墙 ──────────────────

    def test_stage1_triage_conflicts_and_feishu_firewall(self) -> None:
        # 构造先入库的看空 512890 论点（来自不同信源，7 日滑窗内）
        bear_art = CanonicalArticle(
            article_id="art_bear_div",
            source_key="bond_vigilantes",
            channel_type="rss",
            source_tier="A",
            title="红利低波512890高估警惕回调风险，恒生科技513180看空减仓",
            canonical_url="https://example.com/bear_div",
            published_at="2026-12-25",
            plain_text=(
                "红利低波(512890)当前高估昂贵存在回调风险，建议减仓回避；"
                "同时恒生科技(513180)下行风险扩大，看空减仓，资金回流短融511360。" * 10
            ),
        )
        enrich_article_fingerprints(bear_art)
        self.store.upsert_article(bear_art)
        g_bear = evaluate_article_gate(bear_art, entity_dict=self.entity_dict)
        card_bear = extract_thesis_card(bear_art, gate_result=g_bear, entity_dict=self.entity_dict)
        self.assertEqual("BEARISH", card_bear.direction)
        self.store.upsert_thesis(card_bear.to_store_record())

        # 新文章看多 512890 -> 触发跨信源对立 + 核心池命中
        bull_art = _make_rich_dividend_article("art_bull_div", source_key="weread_hulu")
        self.store.upsert_article(bull_art)
        g_bull = evaluate_article_gate(bull_art, entity_dict=self.entity_dict)

        # 再构造一篇触碰 R-002 / R-006 / R-004 的文章（挑战护栏）
        risky_art = CanonicalArticle(
            article_id="art_risky_rules",
            source_key="alpha_architect",
            channel_type="rss",
            source_tier="A",
            title="纳指513100溢价率8.5%照买不误，恒生科技513180静态PE低估值抄底",
            canonical_url="https://example.com/risky_rules",
            published_at="2026-12-26",
            plain_text=(
                "标普500与纳指513100虽然场内溢价率 8.5%，但依然看多追高具备性价比；"
                "同时采用算术平均PE计算，恒生科技513180处于PE分位底部，建议低估值抄底增配；"
                "另外美联储降息长债必涨，同时可长期持有C类基金省事。" * 6
            ),
        )
        enrich_article_fingerprints(risky_art)
        self.store.upsert_article(risky_art)
        g_risky = evaluate_article_gate(risky_art, entity_dict=self.entity_dict)
        card_risky = extract_thesis_card(risky_art, gate_result=g_risky, entity_dict=self.entity_dict)
        risky_conflicts = detect_thesis_conflicts(
            card_risky,
            article_text=risky_art.plain_text,
            recent_theses=self.store.list_theses(),
            entity_dict=self.entity_dict,
        )
        rule_ids = {c.get("rule_id") for c in risky_conflicts if c.get("type") == "GUARDRAIL_CONFLICT"}
        self.assertTrue({"R-002", "R-004", "R-006", "R-009"}.issubset(rule_ids))

        # 挑战持仓（对 holdings 中 513180 看空）
        bear_conflicts = detect_thesis_conflicts(
            card_bear,
            article_text=bear_art.plain_text,
            recent_theses=[],
            entity_dict=self.entity_dict,
        )
        self.assertTrue(any(c.get("type") == "HOLDINGS_CHALLENGE" for c in bear_conflicts))
        self.assertTrue(any(c.get("type") == "PORTFOLIO_CORE_HIT" for c in bear_conflicts))

        # 飞书表 1 幂等写入 + dry_run 零写入 + 人类列防火墙拦截
        articles_tid = self.sync_config["tables"]["articles"]["table_id"]
        bitable = FakeBitableAdapter({articles_tid: []})
        svc = DecisionSyncService(
            config=self.sync_config,
            bitable=bitable,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "audit.db"),
        )

        # dry_run=True -> 0 次飞书写入
        res_dry = triage_articles(
            self.store,
            [(bull_art, g_bull)],
            entity_dict=self.entity_dict,
            sync_service=svc,
            dry_run=True,
        )
        self.assertEqual(1, res_dry["triaged_count"])
        self.assertEqual(1, res_dry["conflict_count"])  # 跨信源对立
        self.assertEqual(0, res_dry["feishu_synced_count"])
        self.assertEqual(0, len(bitable.writes))

        # 正式写入 -> 建行 1 次；再跑一次 -> 匹配同 article_id 且无 diff，幂等 0 新增
        res_real1 = triage_articles(
            self.store,
            [(bull_art, g_bull)],
            entity_dict=self.entity_dict,
            sync_service=svc,
            dry_run=False,
        )
        self.assertEqual(1, res_real1["feishu_synced_count"])
        self.assertEqual(1, len(bitable.writes))
        written_fields = bitable.writes[0]["fields"]
        self.assertEqual("art_bull_div", written_fields["article_id"])
        self.assertIn(written_fields["AI门禁状态"], FEISHU_AI_GATE_STATUS_OPTIONS)
        self.assertIn(written_fields["主题"], FEISHU_TOPICS)
        # 绝不包含任何人类列
        for human_col in ("R0分诊动作", "分诊完成", "评估进度", "我的初判", "我的结论", "AI 参考评读"):
            self.assertNotIn(human_col, written_fields)

        # 二次幂等调用：匹配已有记录，不重复建行
        res_real2 = sync_article_to_feishu(
            bull_art,
            extract_thesis_card(bull_art, gate_result=g_bull, entity_dict=self.entity_dict),
            svc,
            dry_run=False,
        )
        self.assertTrue(res_real2["matched_existing"])
        self.assertEqual(1, len(bitable.records_by_table[articles_tid]))

        # [P0 回归] 飞书表 1 存量记录 `外部原文` 存 Markdown 链接 `[公众号](https://...)` 且标题简写时必须精确匹配不重复建行
        existing_md_row = {
            "record_id": "reczz28nNZXPh841",
            "fields": {
                "文章标题": "红利基金估值口径",
                "外部原文": "[公众号](https://mp.weixin.qq.com/s/1rqNlX8ZQMAULX6Q6aAsig?utm_source=wx)",
                "我的初判": "人类已填写初判不可覆盖",
            },
        }
        md_bitable = FakeBitableAdapter({articles_tid: [existing_md_row]})
        md_svc = DecisionSyncService(
            config=self.sync_config,
            bitable=md_bitable,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "audit_md.db"),
        )
        hulu_art = _make_rich_dividend_article("weread_hulu_md_test", source_key="weread_hulu")
        hulu_art.canonical_url = "https://mp.weixin.qq.com/s/1rqNlX8ZQMAULX6Q6aAsig"
        hulu_art.title = "红利基金估值口径？红利基金加权估值跟踪方法"
        g_hulu = evaluate_article_gate(hulu_art, entity_dict=self.entity_dict)
        card_hulu = extract_thesis_card(hulu_art, gate_result=g_hulu, entity_dict=self.entity_dict)
        res_md = sync_article_to_feishu(hulu_art, card_hulu, md_svc, dry_run=False)
        self.assertTrue(res_md["matched_existing"])
        self.assertFalse(res_md["is_create"])
        self.assertEqual("reczz28nNZXPh841", res_md["record_id"])
        self.assertEqual(1, len(md_bitable.records_by_table[articles_tid]))
        self.assertEqual("人类已填写初判不可覆盖", md_bitable.records_by_table[articles_tid][0]["fields"]["我的初判"])

        # [P1 回归] 正文含裸图片 URL 时，Stage 1 core_summary 必须剥离裸 URL
        url_heavy_art = CanonicalArticle(
            article_id="art_url_strip",
            source_key="bond_vigilantes",
            channel_type="rss",
            source_tier="A",
            title="Treasury Duration and Yield Curve Review",
            plain_text=(
                "https://bondvigilantes.com/wp-content/uploads/2026/12/chart_1234567890_yield_curve_5pct.png "
                "US10Y Treasury yields rose 25 bps to 4.35%, signaling attractive duration risk-reward over a 5-year horizon. "
                "See more charts at https://bondvigilantes.com/wp-content/uploads/2026/12/extra_chart.jpg for details."
            ),
        )
        url_card = extract_thesis_card(url_heavy_art, entity_dict=self.entity_dict)
        self.assertNotIn("https://", url_card.core_summary)
        self.assertNotIn("http://", url_card.core_summary)

        # 防火墙显式验证：企图写入人类列必抛 WriteFirewallViolation
        for forbidden_key in ("r0_triage_action", "triage_done", "my_initial_view", "my_conclusion", "eval_progress"):
            with self.assertRaises(WriteFirewallViolation):
                filter_writable_patch(
                    {forbidden_key: "越权写入"},
                    {},
                    self.sync_config,
                    table_key="articles",
                    is_create=True,
                    strict=True,
                )

    # ── 4. Stage 2 纯确定性定量核验（含 DATA_UNAVAILABLE 与 SpecV1 校验）───────

    def test_stage2_deterministic_verify_and_spec_probe(self) -> None:
        rich = _make_rich_dividend_article("art_stage2_ok")
        self.store.upsert_article(rich)
        g = evaluate_article_gate(rich, entity_dict=self.entity_dict)
        thesis = extract_thesis_card(rich, gate_result=g, entity_dict=self.entity_dict)

        provider = FakeSeriesProvider(
            points={
                "etf:512890": PointObservation(True, "OK", 1.18, "2026-12-26", "CNY", "mock_etf"),
                "dy:csindex:H30269": PointObservation(True, "OK", 5.32, "2026-12-26", "PCT", "mock_csindex"),
                "val:csindex:H30269:pe2": PointObservation(True, "OK", 7.12, "2026-12-26", "RATIO", "mock_csindex"),
                "macro:CN10Y": PointObservation(True, "OK", 1.75, "2026-12-26", "PCT", "mock_bond"),
                "etf:511360": PointObservation(True, "OK", 100.12, "2026-12-26", "CNY", "mock_etf"),
                "etf:511010": PointObservation(True, "OK", 112.40, "2026-12-26", "CNY", "mock_etf"),
                "etf:510300": PointObservation(True, "OK", 3.92, "2026-12-26", "CNY", "mock_etf"),
            },
            windows={
                "etf:512890": WindowObservation(
                    True, "OK", 1.05, "2025-12-26", 1.18, "2026-12-26", 1.22, -0.04, -0.08, "CNY", "mock_etf"
                ),
                "etf:511360": WindowObservation(
                    True, "OK", 98.5, "2025-12-26", 100.12, "2026-12-26", 100.15, -0.001, -0.002, "CNY", "mock_etf"
                ),
                "etf:511010": WindowObservation(
                    True, "OK", 108.0, "2025-12-26", 112.40, "2026-12-26", 113.0, -0.01, -0.015, "CNY", "mock_etf"
                ),
                "etf:510300": WindowObservation(
                    True, "OK", 3.60, "2025-12-26", 3.92, "2026-12-26", 4.10, -0.05, -0.09, "CNY", "mock_etf"
                ),
            },
        )

        brief = verify_thesis(
            thesis,
            article=rich,
            as_of="2026-12-27",
            provider=provider,
            store=self.store,
            outputs_dir=self.briefs_dir,
            write_markdown=True,
        )

        self.assertEqual("LLM_DISABLED_BY_CONFIG", brief.llm_redteam_status)
        self.assertTrue(brief.spec_probe.applicable)
        self.assertEqual("VALID", brief.spec_probe.eval_validation_status)
        self.assertEqual("VALID", brief.spec_probe.kill_validation_status)
        self.assertTrue(validate_spec_json(brief.spec_probe.eval_spec).valid)
        self.assertTrue(validate_spec_json(brief.spec_probe.kill_spec).valid)
        self.assertNotEqual("DATA_UNAVAILABLE", brief.spec_probe.eval_probe_status)
        self.assertEqual(9, len(brief.guardrails))  # R-001 ~ R-009 全覆盖
        self.assertTrue(Path(brief.markdown_path).is_file())
        md_text = Path(brief.markdown_path).read_text(encoding="utf-8")
        self.assertIn("LLM_DISABLED_BY_CONFIG", md_text)
        self.assertIn("etf:512890", md_text)
        # [P2 回归] 非 QDII 简报章节号严格连续 1..5 不跳号
        for sec_heading in ("## 1. ", "## 2. ", "## 3. ", "## 4. ", "## 5. "):
            self.assertIn(sec_heading, md_text)

        # SQLite research_briefs 已落盘
        stored_briefs = self.store.list_research_briefs(article_id="art_stage2_ok")
        self.assertEqual(1, len(stored_briefs))
        self.assertEqual(brief.brief_id, stored_briefs[0]["brief_id"])

        # 数据全缺失时严格 fail-closed -> DATA_UNAVAILABLE
        empty_brief = verify_thesis(
            thesis,
            article=rich,
            as_of="2026-12-27",
            provider=FakeSeriesProvider(),
            store=self.store,
            outputs_dir=self.briefs_dir,
            write_markdown=False,
        )
        self.assertEqual("DATA_UNAVAILABLE", empty_brief.verdict)
        self.assertTrue(all(ev.status == "DATA_UNAVAILABLE" and ev.value is None for ev in empty_brief.evidence))

        # 触发 R-002 高溢价 VETO
        qdii_art = CanonicalArticle(
            article_id="art_qdii_veto",
            source_key="blog_qdii",
            channel_type="rss",
            source_tier="A",
            title="标普500 ETF 513500 溢价率 7.8% 继续看多增配",
            plain_text="标普500 ETF 513500 当前场内溢价率 7.8%，我们仍然看多美股建议增配买入。" * 10,
        )
        enrich_article_fingerprints(qdii_art)
        qdii_thesis = extract_thesis_card(qdii_art, entity_dict=self.entity_dict)
        qdii_brief = verify_thesis(
            qdii_thesis,
            article=qdii_art,
            as_of="2026-12-27",
            provider=FakeSeriesProvider(),
            outputs_dir=self.briefs_dir,
            write_markdown=False,
        )
        self.assertEqual("VETO", qdii_brief.verdict)
        r002 = next(x for x in qdii_brief.guardrails if x.rule_id == "R-002")
        self.assertEqual("VETO", r002.verdict)

    # ── 5. 业务层 feishu_inbox 桥接与 CLI --check / --dry-run ─────────────────

    def test_feishu_inbox_bridge_and_cli_check_dry_run(self) -> None:
        articles_tid = self.sync_config["tables"]["articles"]["table_id"]
        inbox_rows = [
            {
                "record_id": "recInbox01",
                "fields": {
                    "文章标题": "#精读 十年期美债久期分析",
                    "作者": "人工投喂",
                    "外部原文": "[公众号](https://example.com/us10y-duration)",
                    "article_id": "",
                },
            },
            {
                "record_id": "recAlreadyDone",
                "fields": {
                    "文章标题": "已处理文章",
                    "外部原文": "https://example.com/done",
                    "article_id": "feishu_inbox_existing",
                },
            },
        ]
        bitable = FakeBitableAdapter({articles_tid: inbox_rows})
        captured_rows: List[Dict[str, Any]] = []

        def _fake_fetch_inbox(rows: List[Dict[str, Any]], timeout: int = 15) -> DataResult:
            captured_rows.extend(rows)
            art = CanonicalArticle(
                article_id="feishu_inbox_mock01",
                source_key="feishu_inbox",
                channel_type="feishu_inbox",
                source_tier="S",
                author_name="人工投喂",
                title="#精读 十年期美债久期分析",
                canonical_url="https://example.com/us10y-duration",
                published_at="2026-12-27",
                plain_text=(
                    "US10Y 十年期美债收益率 4.25%，长债久期敏感度上升 25bp，"
                    "在股债平衡配置中需控制 511010 国债ETF 久期风险，不可盲目赌美联储首次降息长债必涨。" * 4
                ),
            )
            enrich_article_fingerprints(art)
            return DataResult.ok(
                {"status": "OK", "source_key": "feishu_inbox", "articles": [art], "count": 1, "failed_count": 0, "errors": []},
                source="feishu_inbox",
            )

        pipeline = ResearchLoopPipeline(
            db_path=self.db_path,
            content_cache_dir=self.cache_dir,
            briefs_output_dir=self.briefs_dir,
            no_feishu=False,
            bitable_adapter=bitable,
            series_provider=FakeSeriesProvider(
                points={"macro:US10Y": PointObservation(True, "OK", 4.25, "2026-12-26", "PCT", "mock_fred")}
            ),
        )
        with mock.patch("research_loop.pipeline.fetch_inbox_articles", side_effect=_fake_fetch_inbox):
            out = pipeline.run(stage="all", sources=["feishu_inbox"], limit=5, dry_run=True, as_of="2026-12-27")

        # 仅将缺失 article_id 且有外部原文的 1 条行传给 data_access.content.feishu_inbox_adapter
        self.assertEqual(1, len(captured_rows))
        self.assertEqual("recInbox01", captured_rows[0]["record_id"])
        self.assertEqual("https://example.com/us10y-duration", captured_rows[0]["fields"]["url"])
        self.assertEqual(1, out["ingest"]["fetched_total"])
        self.assertEqual(1, out["gate"]["verdict_counts"]["PASS_DEEP"])
        # dry_run=True 严格 0 次飞书写入
        self.assertEqual(0, len(bitable.writes))

        # CLI --check --no-feishu --json（无副作用，不新建不存在的 DB）
        fresh_db = self.tmp_dir / "nonexistent_check.db"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_research_loop.main(["--check", "--no-feishu", "--db-path", str(fresh_db), "--json"])
        self.assertEqual(0, rc)
        check_payload = json.loads(buf.getvalue())
        self.assertTrue(check_payload["ok"])
        self.assertFalse(fresh_db.exists())
        self.assertGreaterEqual(check_payload["sources_enabled"], 1)

        # CLI --stage all --dry-run --no-feishu --source weread_hulu --json（全离线 mock 跑通，零污染 outputs/）
        mock_weread_art = _make_rich_dividend_article("weread_cli_001")
        with (
            mock.patch(
                "research_loop.pipeline.fetch_weread_articles",
                return_value=DataResult.ok(
                    {"status": "OK", "articles": [mock_weread_art], "count": 1},
                    source="weread_hulu",
                ),
            ),
            mock.patch("research_loop.pipeline.SettlementSeriesProvider", return_value=FakeSeriesProvider()),
            mock.patch("research_loop.pipeline.DEFAULT_BRIEFS_OUTPUT_DIR", self.briefs_dir),
            mock.patch("research_loop.pipeline.DEFAULT_CONTENT_CACHE_DIR", self.cache_dir),
        ):
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = run_research_loop.main(
                    [
                        "--stage",
                        "all",
                        "--dry-run",
                        "--no-feishu",
                        "--source",
                        "weread_hulu",
                        "--limit",
                        "2",
                        "--db-path",
                        str(self.tmp_dir / "cli_run.db"),
                        "--as-of",
                        "2026-12-27",
                        "--json",
                    ]
                )
        self.assertEqual(0, rc2)
        run_payload = json.loads(buf2.getvalue())
        self.assertTrue(run_payload["ok"])
        self.assertEqual(1, run_payload["ingest"]["fetched_total"])
        self.assertEqual(1, run_payload["triage"]["triaged_count"])
        self.assertEqual(1, run_payload["verify"]["verified_count"])
        self.assertIn("action", run_payload)
        self.assertIn("drift", run_payload)

    # ── 6. Stage 1 视频文稿导语过滤 + L0 官方公告入库 ─────────────────────────

    def test_stage1_summary_skips_video_intro_and_l0_official_filing_ingest(self) -> None:
        vid_art = CanonicalArticle(
            article_id="art_video_intro",
            source_key="weread_hulu",
            channel_type="wechat",
            source_tier="A",
            title="红利低波估值拆解",
            plain_text=(
                "本文是同名视频的文稿，欢迎收看本期节目，点击上方关注公众号。"
                "免责声明：本文仅供参考，不构成任何投资建议。"
                "核心结论：当前红利低波 512890 调和平均 PE2 约 7.1 倍，股息率 5.3%，相对 CN10Y 利差仍具备 3-5 年配置价值。"
            ),
        )
        card = extract_thesis_card(vid_art, entity_dict=self.entity_dict)
        self.assertNotIn("同名视频的文稿", card.core_summary)
        self.assertNotIn("免责声明", card.core_summary)
        self.assertIn("512890", card.core_summary)

        # L0 官方公告接入 pipeline.run_ingest (channel_type == "official_filing")
        l0_art = CanonicalArticle(
            article_id="l0_csindex_001",
            source_key="csindex_announce",
            channel_type="official_filing",
            source_tier="S",
            author_name="中证指数公司",
            title="关于修订中证红利低波动指数编制方案的公告",
            canonical_url="https://www.csindex.com.cn/announce/test_001",
            published_at="2026-12-27",
            plain_text=(
                "中证指数有限公司决定修订中证红利低波动指数（H30269，对应 512890 红利低波ETF）编制方案，"
                "涉及样本筛选及权重上限调整，自 2027 年 1 月起正式生效，历史回测与估值分位须折价参考。"
            ),
            raw_meta={"parser": "csindex_json", "related_codes": ["512890"]},
        )
        enrich_article_fingerprints(l0_art)

        pipeline = ResearchLoopPipeline(
            db_path=self.db_path,
            content_cache_dir=self.cache_dir,
            briefs_output_dir=self.briefs_dir,
            no_feishu=True,
            series_provider=FakeSeriesProvider(),
        )
        with mock.patch(
            "research_loop.pipeline.fetch_official_filings",
            return_value=DataResult.ok(
                {"status": "OK", "articles": [l0_art], "count": 1, "errors": []},
                source="csindex_announce",
            ),
        ):
            ing = pipeline.run_ingest(sources=["csindex_announce"], limit=2)

        self.assertEqual(1, ing["fetched_total"])
        self.assertEqual(1, ing["inserted_total"])
        stored = self.store.list_articles(channel_type="official_filing")
        self.assertEqual(1, len(stored))
        self.assertEqual("l0_csindex_001", stored[0]["article_id"])
        self.assertEqual("S", stored[0]["source_tier"])

    # ── 7. Stage 3 三重硬约束（观察期拦截 / 观察期外 24h 冷静期 / 纪律阻断）────

    def test_stage3_three_hard_constraints_and_spec_v11(self) -> None:
        # 1) 观察期内（2026-12-27 ~ 2027-01-31）：R2/R2+ 提案必须标记 OBSERVATION_WINDOW_BLOCKED 并降级 R1
        brief_512890 = {
            "brief_id": "br_obs_001",
            "article_id": "art_obs_001",
            "thesis_id": "th_obs_001",
            "as_of": "2026-12-28",
            "title": "红利低波512890具备中长期配置价值，建议分批建仓",
            "source_key": "weread_hulu",
            "direction": "BULLISH",
            "horizon": "LONG",
            "primary_asset": "etf:512890",
            "verdict": "VERIFIED_PASS",
            "guardrails": [],
        }
        prop_obs = build_action_proposal(
            brief_512890,
            as_of="2026-12-28",
            trade_journal_db_path=self.tmp_dir / "missing_journal.db",
        )
        self.assertIsNotNone(prop_obs)
        assert prop_obs is not None
        self.assertEqual("OBSERVATION_WINDOW_BLOCKED", prop_obs.status)
        self.assertEqual("MONITOR_ONLY_R1", prop_obs.action_type)
        self.assertEqual("R1纯预测", prop_obs.risk_tier)
        self.assertIn(prop_obs.original_action_type, ("POSITION_CHANGE_R2", "OVERRIDE_ALERT_R2_PLUS"))
        self.assertTrue(any(v["code"] == "OBSERVATION_WINDOW_BLOCKED" for v in prop_obs.violations))
        # 无 trade_journal.db 时不新建文件且安全返回 0
        self.assertFalse((self.tmp_dir / "missing_journal.db").exists())
        self.assertEqual(0, query_trade_journal_activity("2027-02-15", db_path=self.tmp_dir / "missing_journal.db")["weekly_trades"])

        # 2) VETO 简报不生成行动提案
        veto_brief = dict(brief_512890, verdict="VETO")
        self.assertIsNone(build_action_proposal(veto_brief, as_of="2027-02-15"))

        # 3) 观察期外（2027-02-15）：港股风险簇/单标超限 + 真固收不足 -> COOLING_24H + cooling_until (+24h)
        brief_hk_add = {
            "brief_id": "br_hk_001",
            "article_id": "art_hk_001",
            "thesis_id": "th_hk_001",
            "as_of": "2027-02-15",
            "title": "恒生科技 513180 左侧抄底补仓机会",
            "source_key": "alpha_architect",
            "direction": "BULLISH",
            "horizon": "LONG",
            "primary_asset": "etf:513180",
            "verdict": "VERIFIED_PASS",
            "guardrails": [],
        }
        synthetic_holdings = {
            "holdings": [
                {"code": "513180", "weight_pct": 0.14},
                {"code": "159217", "weight_pct": 0.10},
                {"code": "511010", "weight_pct": 0.10},
            ]
        }
        prop_cool = build_action_proposal(
            brief_hk_add,
            as_of="2027-02-15",
            now_iso="2027-02-15T10:00:00Z",
            holdings_config=synthetic_holdings,
            trade_journal_db_path=self.tmp_dir / "no_journal.db",
        )
        self.assertIsNotNone(prop_cool)
        assert prop_cool is not None
        self.assertEqual("COOLING_24H", prop_cool.status)
        self.assertEqual("OVERRIDE_ALERT_R2_PLUS", prop_cool.action_type)
        self.assertEqual("2027-02-16T10:00:00Z", prop_cool.cooling_until)
        v_codes = {v["code"] for v in prop_cool.violations}
        self.assertTrue({"SINGLE_ETF_CAP_EXCEEDED", "HK_CLUSTER_CAP_EXCEEDED"}.issubset(v_codes))
        # 同时验证 513180 命中 10M 均线卫星池 -> 自动挂载 Spec v1.1 ma_ratio < 1.0 (window_months=10)
        self.assertEqual("1.1", prop_cool.kill_spec.get("version"))
        self.assertTrue(validate_spec_json(prop_cool.kill_spec).valid)
        self.assertEqual("ma_ratio", prop_cool.kill_spec["rules"][0]["metric"])
        self.assertEqual(10, prop_cool.kill_spec["rules"][0]["window_months"])
        self.assertEqual(1.0, prop_cool.kill_spec["rules"][0]["threshold"])

        # 4) 观察期外触发交易纪律红线（周频 >= 2 & 同标冷静期 < 5 天）-> 阻断 R2 并记录 violations
        tj_db = self.tmp_dir / "trade_journal.db"
        with closing(sqlite3.connect(str(tj_db))) as conn:
            conn.execute(
                """
                CREATE TABLE trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_date TEXT NOT NULL,
                    etf_code TEXT NOT NULL,
                    action TEXT NOT NULL
                )
                """
            )
            conn.executemany(
                "INSERT INTO trades (trade_date, etf_code, action) VALUES (?, ?, ?)",
                [
                    ("2027-02-12", "510300", "BUY"),
                    ("2027-02-14", "512890", "BUY"),
                ],
            )
            conn.commit()

        prop_disc = build_action_proposal(
            dict(brief_512890, as_of="2027-02-15"),
            as_of="2027-02-15",
            trade_journal_db_path=tj_db,
        )
        self.assertIsNotNone(prop_disc)
        assert prop_disc is not None
        self.assertEqual("DISCIPLINE_BLOCKED", prop_disc.status)
        self.assertEqual("MONITOR_ONLY_R1", prop_disc.action_type)
        self.assertEqual("R1纯预测", prop_disc.risk_tier)
        d_codes = {v["code"] for v in prop_disc.violations}
        self.assertIn("WEEKLY_TRADE_LIMIT", d_codes)
        self.assertIn("SAME_SYMBOL_COOLDOWN", d_codes)

        # 5) Spec v1.1 自动挂载校验：QDII (513500 / 159941) & 卫星池 (562500 / 513120)
        for qcode in ("513500", "513100", "159941"):
            _, k_qdii, ver, _ = build_spec_v11_specs(f"etf:{qcode}")
            self.assertEqual("1.1", ver)
            self.assertTrue(validate_spec_json(k_qdii).valid)
            self.assertEqual("qdii_premium", k_qdii["rules"][0]["metric"])
            self.assertEqual(f"qdii:{qcode}", k_qdii["rules"][0]["series"])
            self.assertEqual(5.0, k_qdii["rules"][0]["threshold"])

        for scode in ("562500", "560860", "513180", "513120"):
            _, k_ma, ver, _ = build_spec_v11_specs(f"etf:{scode}")
            self.assertEqual("1.1", ver)
            self.assertTrue(validate_spec_json(k_ma).valid)
            self.assertEqual("ma_ratio", k_ma["rules"][0]["metric"])
            self.assertEqual(f"etf:{scode}", k_ma["rules"][0]["symbol"])
            self.assertEqual("<", k_ma["rules"][0]["op"])
            self.assertEqual(1.0, k_ma["rules"][0]["threshold"])
            self.assertEqual(10, k_ma["rules"][0]["window_months"])

    # ── 8. Stage 3 飞书表 2 create_only 防火墙、幂等去重与 SQLite 落库 ────────

    def test_stage3_table2_create_only_firewall_and_dedup(self) -> None:
        decisions_tid = self.sync_config["tables"]["decisions"]["table_id"]
        bitable = FakeBitableAdapter({decisions_tid: []})
        svc = DecisionSyncService(
            config=self.sync_config,
            bitable=bitable,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "audit_t2.db"),
        )

        # 先将文章写入本地 store 并带有表 1 feishu_record_id
        art = _make_rich_dividend_article("art_t2_001")
        self.store.upsert_article(art, feishu_record_id="recArtT1_001")

        brief_qdii = {
            "brief_id": "br_t2_001",
            "article_id": "art_t2_001",
            "thesis_id": "th_t2_001",
            "as_of": "2026-12-27",
            "title": "标普500 ETF 513500 低溢价建仓观察命题",
            "source_key": "elm_wealth",
            "direction": "BULLISH",
            "horizon": "LONG",
            "primary_asset": "etf:513500",
            "verdict": "VERIFIED_PASS",
            "guardrails": [],
        }

        # dry_run=True -> 0 次表 2 写入
        out_dry = generate_action_proposals(
            self.store,
            [brief_qdii],
            as_of="2026-12-27",
            sync_service=svc,
            dry_run=True,
            no_table2=False,
        )
        self.assertEqual(1, out_dry["proposal_count"])
        self.assertEqual(0, out_dry["table2_created_count"])
        self.assertEqual(0, len(bitable.writes))

        # no_table2=True -> 即使 dry_run=False 仍 0 次表 2 写入
        out_no_t2 = generate_action_proposals(
            self.store,
            [brief_qdii],
            as_of="2026-12-27",
            sync_service=svc,
            dry_run=False,
            no_table2=True,
        )
        self.assertEqual(0, out_no_t2["table2_created_count"])
        self.assertEqual(0, len(bitable.writes))

        # 正式建行 -> 仅写 create_only_draft_fields，物理不碰 6 个人类核心列
        out_real = generate_action_proposals(
            self.store,
            [brief_qdii],
            as_of="2026-12-27",
            sync_service=svc,
            dry_run=False,
            no_table2=False,
        )
        self.assertEqual(1, out_real["table2_created_count"])
        self.assertEqual(1, len(bitable.writes))
        written = bitable.writes[0]["fields"]
        self.assertEqual("标普500 ETF 513500 低溢价建仓观察命题", written["预测命题"])
        self.assertEqual(["recArtT1_001"], written["来源文章"])
        self.assertEqual("R1纯预测", written["风险档位"])  # 观察期内降级 R1
        self.assertIn("qdii_premium", written["失效监控Spec"])
        for human_col in ("人类三行原件", "事前把握度", "抽检与异议", "一手源抽检笔记", "纪律执行状态", "推理质量"):
            self.assertNotIn(human_col, written)

        # 二次调用 -> 按 source_article record_id 去重，不重复建行
        out_dup = generate_action_proposals(
            self.store,
            [brief_qdii],
            as_of="2026-12-27",
            sync_service=svc,
            dry_run=False,
            no_table2=False,
        )
        self.assertEqual(0, out_dup["table2_created_count"])
        self.assertEqual(1, out_dup["table2_existing_count"])
        self.assertEqual(1, len(bitable.records_by_table[decisions_tid]))

        # 表 2 人类列写防火墙验证：企图写入人类列必抛 WriteFirewallViolation
        for forbidden_col in ("human_3line_thesis", "prob_bucket", "spot_check_dissent", "discipline_status", "human_reasoning_grade"):
            with self.assertRaises(WriteFirewallViolation):
                svc.safe_upsert_table_record("decisions", {forbidden_col: "越权"}, record_id=None, strict=True)

        # SQLite action_proposals 表落库检查
        stored_props = self.store.list_action_proposals(article_id="art_t2_001")
        self.assertEqual(1, len(stored_props))
        self.assertEqual("OBSERVATION_WINDOW_BLOCKED", stored_props[0]["status"])

    # ── 9. Stage 4 Narrative Drift + 旁路 signal_state + 72h 冷却 + 0 推送 ───

    def test_stage4_drift_detection_72h_cooldown_and_zero_push_digest(self) -> None:
        # 构造表 2 监测记录：2 条活跃 + 1 条闭环锁定 + 1 条已结算（后两条必须被排除）
        watch_records = [
            {
                "record_id": "recWatchHK",
                "fields": {
                    "预测命题": "恒生科技 513180 站上 10M 均线看多持有",
                    "风险档位": "R2实盘决策",
                    "纪律执行状态": "正常监测",
                    "自动结算状态": "PENDING",
                    "判定规则Spec": json.dumps(
                        {"version": "1.0", "logic": "ALL", "rules": [{"metric": "return_pct", "symbol": "etf:513180", "op": ">=", "threshold": 0.05}]}
                    ),
                },
            },
            {
                "record_id": "recWatchQDII",
                "fields": {
                    "预测命题": "标普500 513500 低溢价长期定投看多",
                    "风险档位": "R1纯预测",
                    "纪律执行状态": "",
                    "自动结算状态": "PENDING",
                    "判定规则Spec": json.dumps(
                        {"version": "1.0", "logic": "ALL", "rules": [{"metric": "return_pct", "symbol": "etf:513500", "op": ">=", "threshold": 0.05}]}
                    ),
                },
            },
            {
                "record_id": "recLockedSkip",
                "fields": {
                    "预测命题": "513180 已锁定复盘",
                    "风险档位": "R2实盘决策",
                    "纪律执行状态": "闭环锁定",
                    "自动结算状态": "PENDING",
                },
            },
            {
                "record_id": "recSettledSkip",
                "fields": {
                    "预测命题": "513500 已到期结算",
                    "风险档位": "R1纯预测",
                    "纪律执行状态": "",
                    "自动结算状态": "SETTLED",
                },
            },
        ]

        active_watches = extract_active_watch_items(watch_records, entity_dict=self.entity_dict)
        self.assertEqual(["recWatchHK", "recWatchQDII"], [w["record_id"] for w in active_watches])

        # 旁路 signal_state 探测：缺失文件时优雅标记 SIGNAL_UNAVAILABLE
        sig_missing = probe_signal_state("2026-12-27", snapshot_path=self.tmp_dir / "nonexistent_signal.json")
        self.assertEqual("SIGNAL_UNAVAILABLE", sig_missing["status"])
        self.assertFalse(sig_missing["available"])

        # 构造近期 PASS_DEEP 方向反转 + L0 暂停申购公告 + R-002 护栏告警
        theses = [
            {
                "thesis_id": "th_rev_hk",
                "article_id": "art_rev_hk",
                "source_key": "bond_vigilantes",
                "source_tier": "A",
                "title": "恒生科技 513180 盈利下修看空减仓",
                "core_summary": "恒生科技 513180 下行风险扩大，看空建议减仓。",
                "direction": "BEARISH",
                "assets": ["etf:513180"],
                "gate_verdict": "PASS_DEEP",
                "conflicts": [],
            },
            {
                "thesis_id": "th_l0_qdii",
                "article_id": "art_l0_qdii",
                "source_key": "core_etf_filings",
                "source_tier": "S",
                "channel_type": "official_filing",
                "title": "博时标普500ETF(513500)关于暂停申购业务的公告",
                "core_summary": "因外汇额度紧张，513500 自即日起暂停申购业务。",
                "direction": "NEUTRAL",
                "assets": ["etf:513500"],
                "gate_verdict": "PASS_DEEP",
                "conflicts": [
                    {
                        "type": "GUARDRAIL_CONFLICT",
                        "rule_id": "R-002",
                        "severity": "HIGH",
                        "detail": "513500 溢价率 6.8% 触发 R-002 溢价红线",
                    }
                ],
            },
        ]

        t0 = "2026-12-27T10:00:00Z"
        dr1 = detect_narrative_drift(
            self.store,
            watch_records=watch_records,
            recent_theses=theses,
            entity_dict=self.entity_dict,
            signal_snapshot_path=self.tmp_dir / "nonexistent_signal.json",
            as_of="2026-12-27",
            now_iso=t0,
            dry_run=True,
        )
        self.assertEqual(2, dr1["watch_count"])
        self.assertEqual(0, dr1["suppressed_count"])
        drift_types = {a["drift_type"] for a in dr1["active_alerts"]}
        self.assertEqual({"STANCE_REVERSAL", "L0_FILING_EVENT", "GUARDRAIL_BREACH"}, drift_types)
        # 重仓 513180 立场反转 & 513500 L0 暂停申购均为 P0_IMMEDIATE
        self.assertGreaterEqual(dr1["p0_count"], 2)
        self.assertEqual("SIGNAL_UNAVAILABLE", dr1["signal_state"]["status"])

        # 24 小时后（72h 冷却期内）再次运行 -> 全部非升级告警必须被静默抑制
        t_within = "2026-12-28T10:00:00Z"
        dr2 = detect_narrative_drift(
            self.store,
            watch_records=watch_records,
            recent_theses=theses,
            entity_dict=self.entity_dict,
            signal_snapshot_path=self.tmp_dir / "nonexistent_signal.json",
            as_of="2026-12-28",
            now_iso=t_within,
            dry_run=True,
        )
        self.assertEqual(0, dr2["active_count"])
        self.assertEqual(dr1["active_count"], dr2["suppressed_count"])
        self.assertTrue(all(a["suppression_reason"] == "COOLDOWN_72H" for a in dr2["suppressed_alerts"]))

        # 80 小时后（超过 72h 冷却期）再次运行 -> 冷却解除，重新活跃
        t_after = "2026-12-30T18:00:00Z"
        dr3 = detect_narrative_drift(
            self.store,
            watch_records=watch_records,
            recent_theses=theses,
            entity_dict=self.entity_dict,
            signal_snapshot_path=self.tmp_dir / "nonexistent_signal.json",
            as_of="2026-12-30",
            now_iso=t_after,
            dry_run=True,
        )
        self.assertEqual(dr1["active_count"], dr3["active_count"])
        self.assertEqual(0, dr3["suppressed_count"])

        # 防刷屏 20:45 日终卡：无新 PASS_DEEP、无新提案、无新活跃 Drift -> 严格返回 None & 0 推送
        empty_summary = {
            "as_of": "2026-12-28",
            "gate": {"verdict_counts": {"PASS_DEEP": 0, "PASS_DIGEST": 0, "REJECT": 2}, "items": []},
            "action": {"proposals": []},
            "drift": dr2,  # 全部被 72h 冷却抑制，active_alerts 为空
        }
        self.assertIsNone(build_research_digest_card(empty_summary))
        with mock.patch("decision_ops.alert_card.requests.post") as mock_post:
            push_empty = send_research_digest_card(empty_summary, webhook_url="https://example.invalid/hook", dry_run=False)
            self.assertFalse(push_empty["sent"])
            self.assertTrue(push_empty["skipped"])
            self.assertEqual("NO_NEW_ITEMS_ZERO_PUSH", push_empty["reason"])
            mock_post.assert_not_called()

            # 有活跃 Drift 时生成单张卡片；dry_run=True 下严格 0 网络请求
            non_empty_summary = {
                "as_of": "2026-12-27",
                "gate": {"verdict_counts": {"PASS_DEEP": 1}, "items": [{"verdict": "PASS_DEEP", "source_key": "core_etf_filings", "title": "513500 暂停申购", "topic": "海外投资", "score": 4.2}]},
                "action": {"proposals": [{"action_type": "MONITOR_ONLY_R1", "risk_tier": "R1纯预测", "primary_asset": "etf:513500", "direction": "BULLISH", "title": "513500 观察", "status": "OBSERVATION_WINDOW_BLOCKED", "spec_version": "1.1"}]},
                "drift": dr1,
            }
            card = build_research_digest_card(non_empty_summary)
            self.assertIsNotNone(card)
            assert card is not None
            self.assertEqual("interactive", card["msg_type"])
            push_dry = send_research_digest_card(non_empty_summary, webhook_url="https://example.invalid/hook", dry_run=True)
            self.assertFalse(push_dry["sent"])
            self.assertTrue(push_dry["dry_run"])
            mock_post.assert_not_called()

    # ── 10. Stage 4 回归：跨标的护栏域隔离 + 72h P1->P0 升级穿透时间窗 ────────

    def test_stage4_guardrail_domain_isolation_and_p1_to_p0_windowed_escalation(self) -> None:
        # 回归 1：多标的文章（含 512890 + 511010）触发 R-003，不得对仅含 510300/511360 的表 2 记录误报 R-003
        watch_unrelated = [
            {
                "record_id": "recWatch300Cash",
                "fields": {
                    "预测命题": "沪深300(510300) vs 短融现金(511360) 估值再平衡",
                    "风险档位": "R2实盘决策",
                    "纪律执行状态": "正常监测",
                    "自动结算状态": "PENDING",
                    "判定规则Spec": json.dumps(
                        {
                            "version": "1.0",
                            "logic": "ALL",
                            "rules": [{"metric": "excess_return_pct", "symbol": "etf:510300", "benchmark": "etf:511360", "op": ">=", "threshold": 0.05}],
                        }
                    ),
                },
            },
            {
                "record_id": "recWatchDiv512890",
                "fields": {
                    "预测命题": "红利低波(512890) 估值与股息率配置观察",
                    "风险档位": "R2实盘决策",
                    "纪律执行状态": "正常监测",
                    "自动结算状态": "PENDING",
                    "判定规则Spec": json.dumps(
                        {
                            "version": "1.0",
                            "logic": "ALL",
                            "rules": [{"metric": "return_pct", "symbol": "etf:512890", "op": ">=", "threshold": 0.05}],
                        }
                    ),
                },
            },
        ]
        hulu_r003_thesis = [
            {
                "thesis_id": "th_hulu_r003",
                "article_id": "art_hulu_r003",
                "source_key": "weread_hulu",
                "source_tier": "A",
                "title": "红利基金估值口径",
                "core_summary": "讨论红利低波 512890 历史分位与国债 511010 对比。",
                "direction": "NEUTRAL",
                "assets": ["etf:512890", "etf:510880", "etf:511010"],
                "gate_verdict": "PASS_DEEP",
                "conflicts": [
                    {
                        "type": "GUARDRAIL_CONFLICT",
                        "rule_id": "R-003",
                        "severity": "WARN",
                        "detail": "红利低波/恒生科技曾发生编制修订，历史分位须折价参考",
                    }
                ],
            }
        ]
        dr_dom = detect_narrative_drift(
            self.store,
            watch_records=watch_unrelated,
            recent_theses=hulu_r003_thesis,
            entity_dict=self.entity_dict,
            signal_snapshot_path=self.tmp_dir / "missing_sig.json",
            as_of="2026-12-27",
            now_iso="2026-12-27T12:00:00Z",
            dry_run=True,
        )
        # 仅 recWatchDiv512890 命中 R-003，recWatch300Cash (510300/511360) 绝不可被误报
        self.assertEqual(1, dr_dom["active_count"])
        self.assertEqual("recWatchDiv512890", dr_dom["active_alerts"][0]["watch_record_id"])
        self.assertEqual("etf:512890", dr_dom["active_alerts"][0]["asset_id"])
        self.assertEqual("GUARDRAIL_BREACH", dr_dom["active_alerts"][0]["drift_type"])

        # 回归 2：72h 冷却 P1->P0 升级穿透仅看窗口内记录，10 天前过期 P0 不得阻断窗口内 P1->P0 升级
        from research_loop.stage4_drift import _has_cooldown_with_escalation

        fp_esc = "fp_p1_to_p0_test"
        # 10 天前的过期 P0
        self.store.record_drift_alert(
            {
                "alert_id": "dr_old_p0_10d",
                "watch_record_id": "recEscWatch",
                "fingerprint": fp_esc,
                "drift_type": "GUARDRAIL_BREACH",
                "severity": "P0_IMMEDIATE",
                "asset_id": "etf:513500",
                "article_id": "art_old_p0",
                "summary": "10天前旧P0",
                "suppressed": False,
                "created_at": "2026-12-17T10:00:00Z",
            }
        )
        # 1 小时前的 P1
        self.store.record_drift_alert(
            {
                "alert_id": "dr_recent_p1_1h",
                "watch_record_id": "recEscWatch",
                "fingerprint": fp_esc,
                "drift_type": "GUARDRAIL_BREACH",
                "severity": "P1_DIGEST",
                "asset_id": "etf:513500",
                "article_id": "art_recent_p1",
                "summary": "1小时前P1",
                "suppressed": False,
                "created_at": "2026-12-27T11:00:00Z",
            }
        )
        now_esc = "2026-12-27T12:00:00Z"
        # 同样 P1 -> 仍在冷却期内，必须抑制 (True)
        self.assertTrue(_has_cooldown_with_escalation(self.store, "recEscWatch", fp_esc, "P1_DIGEST", now_esc, 72))
        # 升级为 P0 -> 窗口内仅 P1，10天前旧 P0 已过期，必须允许穿透 (False)
        self.assertFalse(_has_cooldown_with_escalation(self.store, "recEscWatch", fp_esc, "P0_IMMEDIATE", now_esc, 72))

        # 若窗口内已有 P0，则新 P0 必须被抑制 (True)
        self.store.record_drift_alert(
            {
                "alert_id": "dr_recent_p0_30m",
                "watch_record_id": "recEscWatch",
                "fingerprint": fp_esc,
                "drift_type": "GUARDRAIL_BREACH",
                "severity": "P0_IMMEDIATE",
                "asset_id": "etf:513500",
                "article_id": "art_recent_p0",
                "summary": "30分钟前P0",
                "suppressed": False,
                "created_at": "2026-12-27T11:30:00Z",
            }
        )
        self.assertTrue(_has_cooldown_with_escalation(self.store, "recEscWatch", fp_esc, "P0_IMMEDIATE", now_esc, 72))

    # ── 11. V2 Stage 5: 25 样本三轴归因 + 模拟 trade_journal.db + 表 3 草案防火墙 ──

    def _build_v2_trade_journal_db(self, db_path: Path) -> None:
        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute(
                """
                CREATE TABLE trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_date TEXT NOT NULL,
                    trade_time TEXT DEFAULT '',
                    etf_code TEXT NOT NULL,
                    etf_name TEXT DEFAULT '',
                    action TEXT NOT NULL,
                    shares REAL DEFAULT 0,
                    price REAL DEFAULT 0,
                    amount REAL DEFAULT 0,
                    fee REAL DEFAULT 0,
                    strategy_tag TEXT DEFAULT '',
                    reason TEXT DEFAULT '',
                    source TEXT DEFAULT 'mock'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE broker_position_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    snapshot_date TEXT NOT NULL,
                    etf_code TEXT NOT NULL,
                    etf_name TEXT DEFAULT '',
                    current_price REAL,
                    avg_buy_price REAL,
                    return_pct REAL,
                    weight_pct REAL,
                    shares REAL,
                    note TEXT DEFAULT ''
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO trades (
                    trade_date, trade_time, etf_code, etf_name, action,
                    shares, price, amount, fee, strategy_tag, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    # 513180 在 2026-10 窗口内短周期频繁反手 + 实盘亏损（触发 trade_journal 纪律偏差）
                    ("2026-10-05", "10:00", "513180", "恒生科技ETF", "BUY", 1000, 1.00, 1000, 1, "计划建仓", "按计划"),
                    ("2026-10-08", "14:00", "513180", "恒生科技ETF", "SELL", 1000, 0.94, 940, 1, "恐慌止损", "情绪反手"),
                    # 562500 在 2026-10 窗口内连续追高加仓（触发 chase_buy_detected）
                    ("2026-10-10", "10:30", "562500", "机器人ETF", "BUY", 1000, 1.00, 1000, 1, "试仓", "初始买入"),
                    ("2026-10-12", "13:30", "562500", "机器人ETF", "BUY", 1000, 1.05, 1050, 1, "追高", "盘中情绪追涨"),
                ],
            )
            conn.commit()

    def _build_v2_25_decisions(self) -> List[Dict[str, Any]]:
        """构造 25 条已结算决策（5 类归因全覆盖）+ 2 条未结算记录（应被自动过滤）。"""
        records: List[Dict[str, Any]] = []

        # 1) EXECUTION_DISCIPLINE_ERROR x 4（2 条由 trade_journal.db 联结检出，2 条由表 2 纪律列检出）
        records.append(
            {
                "record_id": "recV2Exec01",
                "fields": {
                    "预测命题": "恒生科技 513180 估值修复看多（实盘频繁反手）",
                    "风险档位": "R2实盘决策",
                    "观察起点": "2026-10-04",
                    "复盘日期": "2026-10-20",
                    "自动结算状态": "SETTLED",
                    "客观结算结果": "HIT",
                    "含息实际收益(%)": 8.5,
                    "相对基准超额(%)": 5.0,
                    "事前把握度": "70%",
                    "推理质量": "合理",
                    "纪律执行状态": "正常监测",
                },
            }
        )
        records.append(
            {
                "record_id": "recV2Exec02",
                "fields": {
                    "预测命题": "机器人 562500 动量突破观察（实盘追高加仓）",
                    "风险档位": "R2实盘决策",
                    "观察起点": "2026-10-09",
                    "复盘日期": "2026-10-25",
                    "自动结算状态": "SETTLED",
                    "客观结算结果": "HIT",
                    "含息实际收益(%)": 6.2,
                    "相对基准超额(%)": 3.5,
                    "事前把握度": "70%",
                    "推理质量": "合理",
                    "纪律执行状态": "正常监测",
                },
            }
        )
        for i in (3, 4):
            records.append(
                {
                    "record_id": f"recV2Exec0{i}",
                    "fields": {
                        "预测命题": f"红利低波 512890 纪律偏离样本 {i}",
                        "风险档位": "R2实盘决策",
                        "观察起点": f"2026-09-0{i}",
                        "复盘日期": f"2026-09-2{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "MISS",
                        "含息实际收益(%)": -4.2,
                        "事前把握度": "60%",
                        "推理质量": "合理",
                        "纪律执行状态": "情绪追高偏离计划",
                    },
                }
            )

        # 2) DATA_OR_FACT_ERROR x 4（2 条由表 2 抽检异议检出，2 条由 Store Stage 2 VETO 简报回溯检出）
        for i in (1, 2):
            records.append(
                {
                    "record_id": f"recV2Fact0{i}",
                    "fields": {
                        "预测命题": f"标普500 513500 溢价口径失实样本 {i}",
                        "风险档位": "R1纯预测",
                        "观察起点": f"2026-09-1{i}",
                        "复盘日期": f"2026-10-1{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "MISS",
                        "含息实际收益(%)": -5.1,
                        "事前把握度": "70%",
                        "抽检与异议": "反驳：原引数据口径有误",
                        "一手源抽检笔记": "实测溢价率与原文数据不一致",
                    },
                }
            )
        for i, frid in ((3, "recArtFactVeto3"), (4, "recArtFactVeto4")):
            records.append(
                {
                    "record_id": f"recV2Fact0{i}",
                    "fields": {
                        "预测命题": f"黄金 518880 Stage2核验VETO样本 {i}",
                        "来源文章": [frid],
                        "风险档位": "R1纯预测",
                        "观察起点": f"2026-09-1{i}",
                        "复盘日期": f"2026-10-1{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "MISS",
                        "含息实际收益(%)": -3.0,
                        "事前把握度": "60%",
                        "抽检与异议": "无异议",
                    },
                }
            )

        # 3) SOURCE_LOGIC_ERROR x 4（2 条 Q4 盲区 + 2 条 Q3 狗屎运）
        for i in (1, 2):
            records.append(
                {
                    "record_id": f"recV2LogicQ4_{i}",
                    "fields": {
                        "预测命题": f"沪深300 510300 Q4逻辑盲区样本 {i}",
                        "风险档位": "R1纯预测",
                        "观察起点": f"2026-08-1{i}",
                        "复盘日期": f"2026-09-1{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "MISS",
                        "含息实际收益(%)": -6.0,
                        "事前把握度": "60%",
                        "推理质量": "推理有误，关键前提缺失",
                    },
                }
            )
        for i in (3, 4):
            records.append(
                {
                    "record_id": f"recV2LogicQ3_{i}",
                    "fields": {
                        "预测命题": f"国债 511010 Q3狗屎运样本 {i}",
                        "风险档位": "R1纯预测",
                        "观察起点": f"2026-08-2{i}",
                        "复盘日期": f"2026-09-2{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "HIT",
                        "含息实际收益(%)": 2.4,
                        "事前把握度": "60%",
                        "推理质量": "证据不足，逻辑存在漏洞",
                    },
                }
            )

        # 4) MARKET_TIMING_ERROR x 4（2 条高把握度>=80% MISS + 2 条 Q2 节奏错配）
        for i in (1, 2):
            records.append(
                {
                    "record_id": f"recV2TimingHi_{i}",
                    "fields": {
                        "预测命题": f"恒生科技 513180 过度自信80%落空样本 {i}",
                        "风险档位": "R1纯预测",
                        "观察起点": f"2026-07-1{i}",
                        "复盘日期": f"2026-08-1{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "MISS",
                        "含息实际收益(%)": -8.0,
                        "事前把握度": "90%",
                        "推理质量": "合理",
                    },
                }
            )
        for i in (3, 4):
            records.append(
                {
                    "record_id": f"recV2TimingQ2_{i}",
                    "fields": {
                        "预测命题": f"红利低波 512890 节奏窗口错配样本 {i}",
                        "风险档位": "R1纯预测",
                        "观察起点": f"2026-07-2{i}",
                        "复盘日期": f"2026-08-2{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "MISS",
                        "含息实际收益(%)": -2.8,
                        "事前把握度": "70%",
                        "推理质量": "合理",
                        "失效监控状态": "TRIGGERED",
                    },
                }
            )

        # 5) 正向 GOOD_PROCESS_HIT x 6 + GOOD_PROCESS_BAD_LUCK x 3（合计 9 条，不触发错题补丁）
        for i in range(1, 7):
            records.append(
                {
                    "record_id": f"recV2GoodHit0{i}",
                    "fields": {
                        "预测命题": f"红利低波 512890 正向命中样本 {i}",
                        "风险档位": "R1纯预测",
                        "观察起点": f"2026-06-0{i}",
                        "复盘日期": f"2026-07-0{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "HIT",
                        "含息实际收益(%)": 6.5,
                        "相对基准超额(%)": 4.2,
                        "事前把握度": "80%",
                        "推理质量": "有充分支持",
                        "纪律执行状态": "按约执行",
                    },
                }
            )
        for i in range(1, 4):
            records.append(
                {
                    "record_id": f"recV2BadLuck0{i}",
                    "fields": {
                        "预测命题": f"沪深300 510300 小样本正常失手样本 {i}",
                        "风险档位": "R1纯预测",
                        "观察起点": f"2026-06-1{i}",
                        "复盘日期": f"2026-07-1{i}",
                        "自动结算状态": "SETTLED",
                        "客观结算结果": "MISS",
                        "含息实际收益(%)": -1.5,
                        "事前把握度": "50%",
                        "推理质量": "有充分支持",
                        "纪律执行状态": "按约执行",
                    },
                }
            )

        # 6) 2 条未结算记录（PENDING / DATA_UNAVAILABLE），必须被 load_settled_decisions 过滤
        records.append(
            {
                "record_id": "recV2PendingSkip",
                "fields": {
                    "预测命题": "未到期预测",
                    "自动结算状态": "PENDING",
                    "客观结算结果": "PENDING",
                },
            }
        )
        records.append(
            {
                "record_id": "recV2DataUnavailSkip",
                "fields": {
                    "预测命题": "缺数据预测",
                    "自动结算状态": "DATA_UNAVAILABLE",
                    "客观结算结果": "DATA_UNAVAILABLE",
                },
            }
        )
        return records

    def test_v2_stage5_25_sample_attribution_and_table3_firewall(self) -> None:
        tj_db = self.tmp_dir / "v2_trade_journal.db"
        self._build_v2_trade_journal_db(tj_db)

        # 在 store 中预置 2 篇与 VETO 简报关联的文章，验证 Stage 5 可沿 source_article 回溯 Stage 2 简报
        for idx, frid in ((3, "recArtFactVeto3"), (4, "recArtFactVeto4")):
            art = CanonicalArticle(
                article_id=f"art_fact_veto_{idx}",
                source_key="blog_fact",
                channel_type="rss",
                source_tier="B",
                title=f"黄金 518880 口径争议原文 {idx}",
                canonical_url=f"https://example.com/fact_veto_{idx}",
                published_at=f"2026-09-1{idx}",
                plain_text=f"专题样本 {idx}：黄金 518880 实际利率因子与伦敦金折溢价数据核对记录，样本编号 {idx * 97}。",
            )
            self.store.upsert_article(art, feishu_record_id=frid, write_markdown=False)
            self.store.upsert_thesis(
                {
                    "thesis_id": f"th_fact_veto_{idx}",
                    "article_id": art.article_id,
                    "claim_text": f"黄金 518880 口径争议论点 {idx}",
                    "asset_scope": "etf:518880",
                    "direction": "BULLISH",
                }
            )
            self.store.upsert_research_brief(
                {
                    "brief_id": f"br_fact_veto_{idx}",
                    "article_id": art.article_id,
                    "thesis_id": f"th_fact_veto_{idx}",
                    "verdict": "VETO",
                    "summary_md": "口径冲突：原文引用收益率与官方序列矛盾",
                    "metrics": {"fact_conflict": True},
                }
            )

        decisions_all = self._build_v2_25_decisions()
        decisions_tid = self.sync_config["tables"]["decisions"]["table_id"]
        rules_tid = self.sync_config["tables"]["rules"]["table_id"]
        bitable = FakeBitableAdapter({decisions_tid: decisions_all, rules_tid: []})
        svc = DecisionSyncService(
            config=self.sync_config,
            bitable=bitable,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "audit_v2_stage5.db"),
        )

        # 1) 验证过滤掉 2 条未结算记录后精确为 25 条
        settled = load_settled_decisions(svc)
        self.assertEqual(25, len(settled))

        # 2) 小样本红线校验（N=15 < 20）：严格 OBSERVATION_ONLY_SMALL_SAMPLE 且不给调参建议
        fb_small = run_stage5_feedback(
            store=self.store,
            sync_service=svc,
            trade_db_path=tj_db,
            decisions_override=decisions_all[:15],
            sync_guardrails=False,
            dry_run=True,
            as_of="2026-12-27",
        )
        self.assertEqual(15, fb_small["settled_count"])
        self.assertEqual("OBSERVATION_ONLY_SMALL_SAMPLE", fb_small["parameter_tuning_gate"])
        self.assertEqual([], fb_small["parameter_tuning_advice"])
        self.assertEqual(0, len(bitable.writes))  # dry_run 零写入

        # 3) 全量 25 样本正式运行：三轴精确归因 + trade_journal.db 联结 + 4 条表 3 草案待审
        pipeline = ResearchLoopPipeline(
            db_path=self.db_path,
            content_cache_dir=self.cache_dir,
            briefs_output_dir=self.briefs_dir,
            trade_journal_db_path=tj_db,
            guardrails_output_path=self.tmp_dir / "active_guardrails.json",
            no_feishu=False,
            bitable_adapter=bitable,
            series_provider=FakeSeriesProvider(),
        )
        fb_full = pipeline.run_feedback(dry_run=False, sync_guardrails=False, as_of="2026-12-27")
        self.assertEqual("OK", fb_full["status"])
        self.assertEqual(25, fb_full["settled_count"])
        self.assertTrue(fb_full["trade_journal_available"])
        self.assertEqual(4, fb_full["trade_journal_total_trades"])
        self.assertEqual(
            {
                "EXECUTION_DISCIPLINE_ERROR": 4,
                "DATA_OR_FACT_ERROR": 4,
                "SOURCE_LOGIC_ERROR": 4,
                "MARKET_TIMING_ERROR": 4,
                "GOOD_PROCESS_HIT": 6,
                "GOOD_PROCESS_BAD_LUCK": 3,
            },
            fb_full["cause_counts"],
        )
        self.assertEqual("OFFLINE_BACKTEST_ADVISORY_ONLY", fb_full["parameter_tuning_gate"])
        self.assertTrue(all(a.get("auto_apply") is False for a in fb_full["parameter_tuning_advice"]))
        self.assertEqual(25, fb_full["post_mortems_persisted"])
        self.assertEqual(25, len(self.store.list_post_mortems(limit=100)))

        # 验证所有归因权重之和精确 = 1.0，且 trade_journal 样本确实关联到了实盘交割单
        pm_by_id = {p["decision_record_id"]: p for p in fb_full["post_mortems"]}
        for pm in fb_full["post_mortems"]:
            self.assertAlmostEqual(1.0, sum(pm["breakdown_weights"].values()), places=4)
        self.assertGreater(pm_by_id["recV2Exec01"]["trade_summary"]["matched_trades"], 0)
        self.assertTrue(pm_by_id["recV2Exec01"]["trade_summary"]["rapid_roundtrip"])
        self.assertTrue(pm_by_id["recV2Exec02"]["trade_summary"]["chase_buy_detected"])
        self.assertEqual("blog_fact", pm_by_id["recV2Fact03"]["source_key"])

        # 验证表 3 新建 4 条 "草案待审" 补丁，且未触碰人类不可写列（生效版本）
        self.assertEqual(4, fb_full["rules_created_count"])
        self.assertEqual(4, len(bitable.writes))
        for w in bitable.writes:
            self.assertEqual(rules_tid, w["table_id"])
            self.assertEqual(RULE_LIFECYCLE_DRAFT, w["fields"]["审批与生命周期"])
            self.assertNotIn("生效版本", w["fields"])

        # 4) 二次重跑 -> 100% 幂等去重，0 新增行
        fb_rerun = pipeline.run_feedback(dry_run=False, sync_guardrails=False, as_of="2026-12-27")
        self.assertEqual(0, fb_rerun["rules_created_count"])
        self.assertEqual(4, fb_rerun["rules_skipped_duplicate_count"])
        self.assertEqual(4, len(bitable.records_by_table[rules_tid]))

        # 5) 写权限防火墙：试图写入 "已注入生效" / "升维为代码校验" / 人类不可写列 100% 触发 WriteFirewallViolation
        for illegal_status in ("已注入生效", "升维为代码校验"):
            illegal_patch = {
                "rule_id_name": "AUTO-RULE-HACK-000001",
                "root_cause": "行为纪律偏差",
                "linked_cases": ["recV2Exec01"],
                "feedback_target": ["个人红线卡"],
                "patch_text": "试图绕过审批直接生效",
                "lifecycle_status": illegal_status,
                "feishu_fields": {
                    "rule_id_name": "AUTO-RULE-HACK-000001",
                    "root_cause": "行为纪律偏差",
                    "linked_cases": ["recV2Exec01"],
                    "feedback_target": ["个人红线卡"],
                    "patch_text": "试图绕过审批直接生效",
                    "lifecycle_status": illegal_status,
                },
            }
            with self.assertRaises(WriteFirewallViolation):
                submit_rule_patch_to_feishu(illegal_patch, svc, existing_rules=[], dry_run=False, strict=True)
            with self.assertRaises(WriteFirewallViolation):
                svc.safe_upsert_table_record(
                    "rules",
                    {"rule_id_name": "DIRECT-HACK", "lifecycle_status": illegal_status},
                    record_id=None,
                    strict=True,
                )
        with self.assertRaises(WriteFirewallViolation):
            svc.safe_upsert_table_record(
                "rules",
                {"rule_id_name": "VER-HACK", "effective_version": "v9.9", "lifecycle_status": RULE_LIFECYCLE_DRAFT},
                record_id=None,
                strict=True,
            )

    # ── 12. V2 SRS 三档冷启动压测（N=0/5/25）+ L0/框架源 + Canary 幂等 + 零改 config ──

    def test_v2_srs_cold_start_n0_n5_n25_canary_and_zero_config_mutation(self) -> None:
        cfg_sources_path = PROJECT_ROOT / "config" / "content_sources.json"
        cfg_weights_path = PROJECT_ROOT / "config" / "signal_weights.json"
        before_sources_sha = hashlib.sha256(cfg_sources_path.read_bytes()).hexdigest()
        before_weights_sha = hashlib.sha256(cfg_weights_path.read_bytes()).hexdigest()

        srs_db = self.tmp_dir / "srs_stress.db"
        srs_store = ResearchLoopStore(db_path=srs_db, content_cache_dir=self.tmp_dir / "srs_cache")
        as_of = "2026-12-27"

        sources_cfg = [
            {"source_key": "hq_alpha", "name": "高质阿尔法源", "channel_type": "rss", "source_tier": "A", "enabled": True},
            {"source_key": "l0_official", "name": "官方披露源", "channel_type": "official_filing", "source_tier": "S", "enabled": True},
            {"source_key": "fw_edu", "name": "框架科普源", "channel_type": "wechat", "source_style": "framework", "source_tier": "A", "enabled": True},
            {"source_key": "noisy_spam", "name": "高软文噪音源", "channel_type": "rss", "source_tier": "B", "enabled": True},
        ]

        # 构造 hq_alpha：20 篇彼此独立的高分 PASS_DEEP + 20 条 VERIFIED_PASS + 连续 3 次采集 ERROR（绝不扣内容分）
        distinct_topics = [
            "半导体晶圆厂资本开支周期", "电力公用事业自由现金流", "十年期国债期限利差结构",
            "标普500回购收益率拆解", "银行净息差与拨备覆盖率", "煤炭长协煤价与股息安全垫",
            "黄金央行购金与实际利率", "消费龙头库存周期拐点", "运营商资本开支见顶回落",
            "医药创新药出海授权现金流", "港股互联网股东回报率", "汽车出海单车毛利测算",
            "铜矿供给资本开支约束", "原油裂解价差与库存分位", "航运集装箱运价周期",
            "保险利差损与新业务价值", "白酒批价与渠道去库节奏", "机械设备海外订单增速",
            "光伏硅料产能出清曲线", "航空客座率与汇率弹性",
        ]
        for i, topic_txt in enumerate(distinct_topics, start=1):
            aid = f"hq_art_{i:02d}"
            uniq_seed = hashlib.sha256(f"hq-unique-{i}-{topic_txt}".encode("utf-8")).hexdigest()
            art = CanonicalArticle(
                article_id=aid,
                source_key="hq_alpha",
                channel_type="rss",
                source_tier="A",
                title=f"专题研究：{topic_txt}（实证 #{i}）",
                canonical_url=f"https://example.com/hq/{i}",
                published_at="2026-12-10",
                plain_text=f"{topic_txt}。样本编号 {uniq_seed}，历史滚动窗口实证数据与回撤检验完备，估值分位 {i * 3}%。",
            )
            srs_store.upsert_article(art, write_markdown=False)
            srs_store.update_article_gate(aid, gate_verdict="PASS_DEEP", gate_score=4.7, gate_reason="HIGH_EVIDENCE", status="GATED")
            srs_store.upsert_thesis(
                {
                    "thesis_id": f"th_hq_{i:02d}",
                    "article_id": aid,
                    "claim_text": f"{topic_txt} 深度实证论点",
                    "asset_scope": "etf:512890",
                    "direction": "BULLISH",
                }
            )
            srs_store.upsert_research_brief(
                {
                    "brief_id": f"br_hq_{i:02d}",
                    "article_id": aid,
                    "thesis_id": f"th_hq_{i:02d}",
                    "verdict": "VERIFIED_PASS",
                    "created_at": "2026-12-20T08:00:00Z",
                }
            )
        for k in range(3):
            srs_store.record_source_run(
                source_key="hq_alpha",
                channel_type="rss",
                status="ERROR",
                started_at=f"2026-12-2{k + 1}T08:00:00Z",
                error_summary="HTTP 503 upstream timeout",
            )

        # 构造 l0_official（L0 官方源）与 fw_edu（框架源）
        for sk, ch, tier in (("l0_official", "official_filing", "S"), ("fw_edu", "wechat", "A")):
            for i in range(1, 7):
                aid = f"{sk}_art_{i:02d}"
                topic_txt = distinct_topics[(i * 3) % len(distinct_topics)]
                uniq_seed = hashlib.sha256(f"{sk}-{i}-{topic_txt}".encode("utf-8")).hexdigest()
                art = CanonicalArticle(
                    article_id=aid,
                    source_key=sk,
                    channel_type=ch,
                    source_tier=tier,
                    title=f"{sk} {topic_txt} 报告 #{i}",
                    canonical_url=f"https://example.com/{sk}/{i}",
                    published_at="2026-12-15",
                    plain_text=f"{sk} 正式披露/方法论：{topic_txt}，校验摘要 {uniq_seed}，指标值 {i * 7.5}。",
                )
                srs_store.upsert_article(art, write_markdown=False)
                srs_store.update_article_gate(aid, gate_verdict="PASS_DEEP", gate_score=4.5, gate_reason="OK", status="GATED")
                srs_store.upsert_thesis(
                    {
                        "thesis_id": f"th_{sk}_{i:02d}",
                        "article_id": aid,
                        "claim_text": f"{sk} 论点 #{i}",
                        "asset_scope": "etf:510300",
                        "direction": "FRAMEWORK",
                    }
                )
                srs_store.upsert_research_brief(
                    {
                        "brief_id": f"br_{sk}_{i:02d}",
                        "article_id": aid,
                        "thesis_id": f"th_{sk}_{i:02d}",
                        "verdict": "VERIFIED_PASS",
                        "created_at": "2026-12-20T08:00:00Z",
                    }
                )

        # 构造 noisy_spam：20 篇近 30 天 REJECT/软文（触发 >40% 归档提案 + 进入 Canary 5% 盲抽池）
        for i, topic_txt in enumerate(distinct_topics, start=1):
            aid = f"spam_art_{i:02d}"
            uniq_seed = hashlib.sha256(f"spam-{i}-{topic_txt}".encode("utf-8")).hexdigest()
            art = CanonicalArticle(
                article_id=aid,
                source_key="noisy_spam",
                channel_type="rss",
                source_tier="B",
                title=f"震惊！{topic_txt} 限时领牛股 #{i}",
                canonical_url=f"https://example.com/spam/{i}",
                published_at="2026-12-20",
                plain_text=f"扫码领牛股 {topic_txt} 私域群 {uniq_seed}",
            )
            srs_store.upsert_article(art, write_markdown=False)
            srs_store.update_article_gate(
                aid,
                gate_verdict="REJECT",
                gate_score=0.8,
                gate_reason="SPAM_BLACKLIST: 营销软文",
                status="GATED",
            )

        def _make_hq_pms(count: int) -> List[Dict[str, Any]]:
            return [
                {
                    "postmortem_id": f"pm_hq_{i:02d}",
                    "decision_record_id": f"rec_hq_{i:02d}",
                    "source_key": "hq_alpha",
                    "settled_at": "2026-12-18",
                    "outcome": "HIT",
                    "brier_score": 0.08,
                    "excess_pct": 6.0,
                    "primary_cause": "GOOD_PROCESS_HIT",
                }
                for i in range(1, count + 1)
            ]

        # 档位 1: N = 0（纯冷启动：无锚定失真，hq_alpha 仍 > 80，严格 OBSERVATION_ONLY_SMALL_SAMPLE）
        res_n0 = compute_all_source_srs(srs_store, sources=sources_cfg, post_mortems=[], as_of_date=as_of, dry_run=True)
        by_sk0 = {r["source_key"]: r for r in res_n0["sources"]}
        self.assertEqual("OBSERVATION_ONLY_SMALL_SAMPLE", res_n0["governance_gate"])
        self.assertFalse(res_n0["config_mutated"])
        hq0 = by_sk0["hq_alpha"]
        self.assertEqual("PROCESS_ONLY", hq0["weighting_mode"])
        self.assertIsNone(hq0["srs_outcome"])
        self.assertFalse(hq0["outcome_certified"])
        self.assertEqual(hq0["srs_process"], hq0["srs_composite"])
        self.assertGreater(hq0["srs_composite"], 80.0)
        self.assertEqual(0.0, hq0["effective_weights"]["M4_calib"])
        self.assertEqual(0.0, hq0["effective_weights"]["M5_alpha"])
        # 采集故障告警存在但绝不扣内容 SRS
        self.assertTrue(hq0["collector_health"]["alert"])
        self.assertEqual("FAILING", hq0["collector_health"]["status"])
        self.assertEqual(1.0, hq0["pen_promo"])

        # 档位 2: N = 5（小样本过渡：平滑动态配权，outcome 未认证，仍 OBSERVATION_ONLY_SMALL_SAMPLE）
        res_n5 = compute_all_source_srs(
            srs_store, sources=sources_cfg, post_mortems=_make_hq_pms(5), as_of_date=as_of, dry_run=True
        )
        by_sk5 = {r["source_key"]: r for r in res_n5["sources"]}
        self.assertEqual("OBSERVATION_ONLY_SMALL_SAMPLE", res_n5["governance_gate"])
        hq5 = by_sk5["hq_alpha"]
        self.assertEqual("DYNAMIC_CONFIDENCE", hq5["weighting_mode"])
        self.assertIsNone(hq5["srs_outcome"])
        self.assertFalse(hq5["outcome_certified"])
        self.assertGreater(hq5["srs_composite"], 80.0)
        self.assertGreater(hq5["effective_weights"]["M4_calib"], 0.0)
        self.assertLess(hq5["effective_weights"]["M4_calib"], 0.25)

        # 档位 3: N = 25（达标解锁：PROPOSAL_READY + outcome_certified + 提案 A->S）
        res_n25 = compute_all_source_srs(
            srs_store, sources=sources_cfg, post_mortems=_make_hq_pms(25), as_of_date=as_of, dry_run=False
        )
        by_sk25 = {r["source_key"]: r for r in res_n25["sources"]}
        self.assertEqual("PROPOSAL_READY", res_n25["governance_gate"])
        hq25 = by_sk25["hq_alpha"]
        self.assertTrue(hq25["outcome_certified"])
        self.assertIsNotNone(hq25["srs_outcome"])
        self.assertEqual("S", hq25["proposed_tier"])
        self.assertEqual("PROPOSE_UPGRADE", hq25["proposal_action"])

        # L0 官方源受保护定级 S；框架源自适应 PROCESS_ONLY；高软文源提议归档
        self.assertEqual("PROCESS_ONLY", by_sk25["l0_official"]["weighting_mode"])
        self.assertEqual("S", by_sk25["l0_official"]["proposed_tier"])
        self.assertEqual("PROCESS_ONLY", by_sk25["fw_edu"]["weighting_mode"])
        self.assertEqual(0.0, by_sk25["fw_edu"]["effective_weights"]["M4_calib"])
        self.assertEqual("Archived", by_sk25["noisy_spam"]["proposed_tier"])
        self.assertEqual("PROPOSE_ARCHIVE", by_sk25["noisy_spam"]["proposal_action"])

        # 5% Canary 误杀盲抽（20 篇 REJECT -> ceil(20*0.05)=1 篇）且二次重跑确定性幂等
        self.assertEqual(1, len(res_n25["canary_audits"]))
        first_canary_aid = res_n25["canary_audits"][0]["article_id"]
        canary_rerun = sample_canary_mis_kills(srs_store, period_month="2026-12", as_of_date=as_of, dry_run=False)
        self.assertEqual(1, len(canary_rerun))
        self.assertEqual(first_canary_aid, canary_rerun[0]["article_id"])
        self.assertTrue(canary_rerun[0]["already_recorded"])
        self.assertEqual(1, len(srs_store.list_canary_audits(period_month="2026-12")))

        # 月报渲染落盘 + 交互卡片 + dry_run 零落盘零推送验证
        srs_out_dir = self.tmp_dir / "srs_reports"
        md_text = render_srs_monthly_report(res_n25, output_dir=srs_out_dir, write_file=True)
        self.assertIn("信源信誉进化月报（SRS）| 2026-12", md_text)
        self.assertTrue((srs_out_dir / "srs_monthly_report_2026-12.md").is_file())
        card = build_srs_monthly_card(res_n25)
        self.assertIsNotNone(card)
        assert card is not None
        self.assertEqual("interactive", card["msg_type"])

        dry_srs_dir = self.tmp_dir / "srs_dry_dir"
        pipe_srs = ResearchLoopPipeline(
            db_path=srs_db,
            srs_output_dir=dry_srs_dir,
            no_feishu=True,
            series_provider=FakeSeriesProvider(),
        )
        with mock.patch("decision_ops.alert_card.requests.post") as mock_post:
            dry_out = pipe_srs.run_srs(dry_run=True, send_card=True, as_of=as_of, sources=sources_cfg)
            self.assertFalse(dry_out["report_written"])
            self.assertIsNone(dry_out["report_path"])
            self.assertFalse(dry_srs_dir.exists())
            self.assertFalse(dry_out["card_push"]["sent"])
            self.assertTrue(dry_out["card_push"]["dry_run"])
            mock_post.assert_not_called()

        # 字节级断言 config/content_sources.json 与 config/signal_weights.json 零修改
        self.assertEqual(before_sources_sha, hashlib.sha256(cfg_sources_path.read_bytes()).hexdigest())
        self.assertEqual(before_weights_sha, hashlib.sha256(cfg_weights_path.read_bytes()).hexdigest())

    # ── 13. V2 --sync-guardrails 仅同步已批准规则且物理禁写 config/ ───────────

    def test_v2_sync_guardrails_approved_only_and_forbid_config_dir(self) -> None:
        rules_tid = self.sync_config["tables"]["rules"]["table_id"]
        mock_rules = [
            {
                "record_id": "recRuleDraft",
                "fields": {
                    "规则ID与名称": "AUTO-RULE-EXEC-000001",
                    "根因分类": "行为纪律偏差",
                    "审批与生命周期": "草案待审",
                    "可执行补丁文本": "未审批草案不应导出",
                },
            },
            {
                "record_id": "recRuleDeprecated",
                "fields": {
                    "规则ID与名称": "AUTO-RULE-OLD-000002",
                    "根因分类": "概率过度自信",
                    "审批与生命周期": "已废弃",
                    "可执行补丁文本": "已废弃规则不应导出",
                },
            },
            {
                "record_id": "recRuleActive",
                "fields": {
                    "规则ID与名称": "R-PROMPT-001",
                    "根因分类": "推理逻辑盲区",
                    "回流落点": ["Prompt1-快审", "Prompt3-红队"],
                    "审批与生命周期": "已注入生效",
                    "生效版本": "v1.2",
                    "可执行补丁文本": "强制核查指数编制修订口径",
                },
            },
            {
                "record_id": "recRuleCode",
                "fields": {
                    "规则ID与名称": "R-CODE-002",
                    "根因分类": "AI口径或事实错",
                    "回流落点": ["stock-signal代码校验"],
                    "审批与生命周期": "升维为代码校验",
                    "生效版本": "v2.0",
                    "可执行补丁文本": "QDII 溢价超 5% 硬拦截",
                },
            },
        ]
        bitable = FakeBitableAdapter({rules_tid: mock_rules})
        guardrails_out = self.tmp_dir / "active_guardrails.json"
        pipeline = ResearchLoopPipeline(
            db_path=self.db_path,
            guardrails_output_path=guardrails_out,
            no_feishu=False,
            bitable_adapter=bitable,
            series_provider=FakeSeriesProvider(),
        )
        res = pipeline.run_sync_guardrails(dry_run=False, as_of="2026-12-27")
        self.assertTrue(res["ok"])
        self.assertEqual("OK", res["status"])
        self.assertEqual(4, res["total_rules_scanned"])
        self.assertEqual(2, res["active_count"])
        self.assertTrue(guardrails_out.is_file())
        self.assertEqual(0, len(bitable.writes))  # 严格只读，0 次飞书写入

        loaded = load_active_guardrails(guardrails_out)
        self.assertEqual(2, loaded["active_count"])
        exported_names = {r["rule_id_name"] for r in loaded["rules"]}
        self.assertEqual({"R-PROMPT-001", "R-CODE-002"}, exported_names)

        # 物理禁止写入 config/ 目录
        with self.assertRaises(PermissionError):
            sync_approved_guardrails(
                rules_override=mock_rules,
                output_path=PROJECT_ROOT / "config" / "active_guardrails.json",
                dry_run=True,
                as_of="2026-12-27",
            )

        # CLI 单独执行 --sync-guardrails --dry-run --no-feishu --json 不崩溃且返回 FEISHU_SKIPPED
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_research_loop.main(
                [
                    "--sync-guardrails",
                    "--dry-run",
                    "--no-feishu",
                    "--db-path",
                    str(self.tmp_dir / "sync_only.db"),
                    "--as-of",
                    "2026-12-27",
                    "--json",
                ]
            )
        self.assertEqual(0, rc)
        payload = json.loads(buf.getvalue())
        self.assertEqual("sync_guardrails", payload["stage"])
        self.assertEqual("FEISHU_SKIPPED", payload["guardrails_sync"]["status"])

    # ── 14. V2 CLI --stage monthly --dry-run --no-feishu 冒烟与零副作用验证 ────

    def test_v2_cli_monthly_dry_run_no_feishu_smoke(self) -> None:
        monthly_db = self.tmp_dir / "cli_monthly.db"
        dry_out_dir = self.tmp_dir / "cli_monthly_outputs"

        with (
            mock.patch("research_loop.pipeline.OUTPUTS_DIR", dry_out_dir),
            mock.patch("decision_ops.alert_card.requests.post") as mock_post,
        ):
            # 1) 文本摘要输出冒烟
            buf_txt = io.StringIO()
            with redirect_stdout(buf_txt):
                rc_txt = run_research_loop.main(
                    [
                        "--stage",
                        "monthly",
                        "--dry-run",
                        "--no-feishu",
                        "--send-srs-card",
                        "--db-path",
                        str(monthly_db),
                        "--as-of",
                        "2026-12-27",
                    ]
                )
            self.assertEqual(0, rc_txt)
            txt = buf_txt.getvalue()
            self.assertIn("stage=monthly", txt)
            self.assertIn("feedback: status=FEISHU_SKIPPED", txt)
            self.assertIn("OBSERVATION_ONLY_SMALL_SAMPLE", txt)
            self.assertIn("srs: period=2026-12", txt)
            self.assertIn("canary=", txt)

            # 2) JSON 输出冒烟
            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc_json = run_research_loop.main(
                    [
                        "--stage",
                        "monthly",
                        "--dry-run",
                        "--no-feishu",
                        "--send-srs-card",
                        "--db-path",
                        str(monthly_db),
                        "--as-of",
                        "2026-12-27",
                        "--json",
                    ]
                )
            self.assertEqual(0, rc_json)
            data = json.loads(buf_json.getvalue())
            self.assertTrue(data["ok"])
            self.assertEqual("monthly", data["stage"])
            self.assertEqual("FEISHU_SKIPPED", data["feedback"]["status"])
            self.assertEqual("OBSERVATION_ONLY_SMALL_SAMPLE", data["feedback"]["parameter_tuning_gate"])
            self.assertFalse(data["srs"]["report_written"])
            self.assertFalse(data["srs"]["card_push"]["sent"])
            self.assertTrue(data["srs"]["card_push"]["dry_run"])
            self.assertFalse(dry_out_dir.exists())
            mock_post.assert_not_called()

    # ── 15. GitHub Actions 无头 CI：--adapter openapi 显式适配器透传 ────────────

    def test_cli_adapter_flag_openapi_for_headless_ci(self) -> None:
        import os

        from decision_ops.feishu_bitable import BitableError, OpenApiAdapter

        parser = run_research_loop.build_parser()
        self.assertEqual("auto", parser.parse_args([]).adapter)
        self.assertEqual("openapi", parser.parse_args(["--adapter", "openapi"]).adapter)

        captured: Dict[str, Any] = {}
        real_cls = run_research_loop.ResearchLoopPipeline

        def _spy(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return real_cls(**kwargs)

        with mock.patch.object(run_research_loop, "ResearchLoopPipeline", side_effect=_spy):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_research_loop.main(
                    [
                        "--check",
                        "--no-feishu",
                        "--adapter",
                        "openapi",
                        "--db-path",
                        str(self.tmp_dir / "ci_adapter.db"),
                        "--json",
                    ]
                )
        self.assertEqual(0, rc)
        self.assertEqual("openapi", captured["feishu_adapter_mode"])

        # 有 APP_ID/SECRET 且无 lark-cli：显式 openapi 必须创建 OpenApiAdapter（零网络）
        with mock.patch.dict(os.environ, {"FEISHU_APP_ID": "cli_x", "FEISHU_APP_SECRET": "sec_x"}):
            pipe = real_cls(db_path=self.tmp_dir / "ci_adapter2.db", feishu_adapter_mode="openapi")
            svc = pipe.get_sync_service()
            self.assertIsNotNone(svc)
            self.assertIsInstance(svc.bitable, OpenApiAdapter)

        # 缺凭证时显式 openapi 快速失败（而非静默回退到不存在的 lark-cli）
        with mock.patch.dict(os.environ, {"FEISHU_APP_ID": "", "FEISHU_APP_SECRET": ""}):
            pipe = real_cls(db_path=self.tmp_dir / "ci_adapter3.db", feishu_adapter_mode="openapi")
            with self.assertRaises(BitableError):
                pipe.get_sync_service()

    def test_ingest_weread_missing_cookie_and_cache_is_graceful(self) -> None:
        """CI 无本地 downloads/ 与微信读书 Cookie：weread_hulu 单源返回 UNAVAILABLE，不使整体失败。"""
        missing_json = self.tmp_dir / "no_such_weread.json"
        src = {
            "source_key": "weread_hulu",
            "channel_type": "wechat",
            "enabled": True,
            "source_tier": "A",
            "mp_name": "ci_missing_mp",
            "weread_articles_path": str(missing_json),
            "content_cache_dir": str(self.tmp_dir / "no_cache_dir"),
        }
        pipe = ResearchLoopPipeline(db_path=self.tmp_dir / "ci_weread.db", no_feishu=True)
        with mock.patch.object(pipe, "_select_sources", return_value=[src]):
            ing = pipe.run_ingest(limit=3)
        self.assertEqual(1, ing["sources_run"])
        self.assertEqual(0, ing["fetched_total"])
        self.assertIn(ing["source_reports"][0]["status"], {"UNAVAILABLE", "ERROR", "SKIPPED"})
        self.assertEqual([], ing["articles"])

    def test_stage1_sync_article_via_openapi_handles_url_field_and_diagnostics(self) -> None:
        """端到端回归：经真实 OpenApiAdapter 同步表 1，自动转换 type=15 URL 与 type=5 DateTime，零 1254068 报错。"""
        from decision_ops.feishu_bitable import BitableError, OpenApiAdapter

        articles_tid = self.sync_config["tables"]["articles"]["table_id"]
        sent_payloads: List[Dict[str, Any]] = []
        existing_rows: List[Dict[str, Any]] = [
            {
                "record_id": "recExistingOa1",
                "fields": {
                    "文章标题": "存量红利文",
                    "外部原文": {"link": "https://mp.weixin.qq.com/s/existing_oa_01", "text": "公众号"},
                    "发布日期": 1798214400000,
                    "我的初判": "人类手写初判不可覆写",
                },
            }
        ]

        class _Resp:
            def __init__(self, status_code: int, payload: Dict[str, Any]):
                self.status_code = status_code
                self._payload = payload
                self.text = str(payload)

            def json(self):
                return self._payload

        def fake_openapi(method, url, headers=None, params=None, json=None, timeout=30):
            if url.endswith("/tenant_access_token/internal"):
                return _Resp(200, {"code": 0, "tenant_access_token": "t-stage1"})
            if "/fields" in url:
                return _Resp(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {"field_id": "fld0ikps2T", "field_name": "文章标题", "type": 1, "ui_type": "Text"},
                                {"field_id": "flduHPb9iW", "field_name": "作者", "type": 1, "ui_type": "Text"},
                                {"field_id": "fldgyTNYuD", "field_name": "发布日期", "type": 5, "ui_type": "DateTime"},
                                {"field_id": "fld0jOdiIy", "field_name": "外部原文", "type": 15, "ui_type": "Url"},
                                {"field_id": "fldCKlP4vi", "field_name": "主题", "type": 3, "ui_type": "SingleSelect"},
                                {"field_id": "fldJQJrfZ7", "field_name": "article_id", "type": 1, "ui_type": "Text"},
                                {"field_id": "fld45Ctqq7", "field_name": "信源与等级", "type": 1, "ui_type": "Text"},
                                {"field_id": "fldESIoNbu", "field_name": "关联ETF/板块", "type": 1, "ui_type": "Text"},
                                {"field_id": "fldt2UCkf7", "field_name": "AI门禁状态", "type": 3, "ui_type": "SingleSelect"},
                                {"field_id": "fldAHRX7jH", "field_name": "AI门控评分", "type": 2, "ui_type": "Number"},
                                {"field_id": "fldi5fmGY7", "field_name": "AI论点与冲突摘要", "type": 1, "ui_type": "Text"},
                            ],
                            "has_more": False,
                        },
                    },
                )
            if "/records" in url and method == "GET":
                return _Resp(200, {"code": 0, "data": {"items": existing_rows, "has_more": False}})
            if "/records" in url and method in ("POST", "PUT"):
                fields_payload = (json or {}).get("fields") or {}
                if "外部原文" in fields_payload:
                    uv = fields_payload["外部原文"]
                    if not isinstance(uv, dict) or not str(uv.get("link") or "").startswith(("http://", "https://")):
                        return _Resp(200, {"code": 1254068, "msg": "URLFieldConvFail"})
                if "发布日期" in fields_payload and not isinstance(fields_payload["发布日期"], int):
                    return _Resp(200, {"code": 1254064, "msg": "DatetimeFieldConvFail"})
                sent_payloads.append({"method": method, "url": url, "fields": dict(fields_payload)})
                rid = "recCreatedOa1" if method == "POST" else "recExistingOa1"
                return _Resp(200, {"code": 0, "data": {"record": {"record_id": rid}}})
            raise AssertionError(f"Unexpected OpenAPI request: {method} {url}")

        adapter = OpenApiAdapter(app_id="cli_demo", app_secret="sec_demo")
        svc = DecisionSyncService(
            config=self.sync_config,
            bitable=adapter,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "oa_stage1.db"),
        )

        # (a) 新文章创建：外部原文自动转为 {link, text}，发布日期自动转为 int 毫秒时间戳
        new_art = _make_rich_dividend_article("art_oa_new_01")
        g_new = evaluate_article_gate(new_art, entity_dict=self.entity_dict)
        card_new = extract_thesis_card(new_art, gate_result=g_new, entity_dict=self.entity_dict)
        with mock.patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_openapi):
            res_new = sync_article_to_feishu(new_art, card_new, svc, dry_run=False)
        self.assertTrue(res_new["written"])
        self.assertEqual("recCreatedOa1", res_new["record_id"])
        self.assertEqual("POST", sent_payloads[0]["method"])
        self.assertEqual(
            {"link": new_art.canonical_url, "text": new_art.canonical_url},
            sent_payloads[0]["fields"]["外部原文"],
        )
        self.assertIsInstance(sent_payloads[0]["fields"]["发布日期"], int)

        # (b) 匹配存量 OpenAPI 记录（外部原文为 dict）：走 PUT 更新且不覆盖非空标题/外部原文/人类列
        upd_art = _make_rich_dividend_article("art_oa_upd_01")
        upd_art.canonical_url = "https://mp.weixin.qq.com/s/existing_oa_01"
        g_upd = evaluate_article_gate(upd_art, entity_dict=self.entity_dict)
        card_upd = extract_thesis_card(upd_art, gate_result=g_upd, entity_dict=self.entity_dict)
        with mock.patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_openapi):
            res_upd = sync_article_to_feishu(upd_art, card_upd, svc, dry_run=False)
        self.assertTrue(res_upd["matched_existing"])
        self.assertEqual("recExistingOa1", res_upd["record_id"])
        self.assertEqual("PUT", sent_payloads[1]["method"])
        self.assertNotIn("文章标题", sent_payloads[1]["fields"])
        self.assertNotIn("外部原文", sent_payloads[1]["fields"])
        self.assertNotIn("我的初判", sent_payloads[1]["fields"])

        # (c) 本地 PDF file:// URI 自动跳过 external_url，避免触发 OpenAPI URLFieldConvFail
        pdf_art = _make_rich_dividend_article("art_oa_pdf_01")
        pdf_art.canonical_url = "file:///tmp/research_note.pdf"
        g_pdf = evaluate_article_gate(pdf_art, entity_dict=self.entity_dict)
        card_pdf = extract_thesis_card(pdf_art, gate_result=g_pdf, entity_dict=self.entity_dict)
        with mock.patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_openapi):
            res_pdf = sync_article_to_feishu(pdf_art, card_pdf, svc, dry_run=False)
        self.assertTrue(res_pdf["written"])
        self.assertNotIn("外部原文", sent_payloads[2]["fields"])

        # (d) 写入失败时附带完整文章与表字段诊断上下文
        def fake_openapi_fail(method, url, headers=None, params=None, json=None, timeout=30):
            if "/records" in url and method == "POST":
                return _Resp(200, {"code": 1254060, "msg": "TextFieldConvFail"})
            return fake_openapi(method, url, headers=headers, params=params, json=json, timeout=timeout)

        with mock.patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_openapi_fail):
            with self.assertRaises(BitableError) as ctx:
                sync_article_to_feishu(new_art, card_new, svc, dry_run=False)
        err_msg = str(ctx.exception)
        self.assertIn("art_oa_new_01", err_msg)
        self.assertIn("adapter=openapi", err_msg)
        self.assertIn(articles_tid, err_msg)

    # ── 16. 收件箱提纯：法定格式噪音硬拦截 + route_to_table1 解耦 + 5 可见列回填 ──

    def test_gate0_blocks_statutory_filing_noise_even_tier_s_and_manual_deep(self) -> None:
        noisy_titles = [
            "博时标普500交易型开放式指数证券投资基金基金合同",
            "上证红利交易型开放式指数证券投资基金托管协议",
            "博时标普500交易型开放式指数证券投资基金更新招募说明书",
            "华泰柏瑞沪深300ETF基金产品资料概要更新",
            "盈富基金發行章程及基金說明書",
            "某ETF份额发售公告与上市交易公告书",
            "2026年12月资产净值公告",
            "关于2027年节假日休市安排的通知",
            "人民银行关于储值账户运营与支付机构变更许可公告",
        ]
        for idx, title in enumerate(noisy_titles):
            art = CanonicalArticle(
                article_id=f"stat_noise_{idx}",
                source_key="core_etf_filings",
                channel_type="official_filing",
                source_tier="S",
                author_name="交易所公告",
                title=title,
                canonical_url=f"https://example.com/filing/{idx}.pdf",
                published_at="2026-12-27T08:00:00Z",
                language="zh",
                plain_text="沪深300(510300)与标普500(513500)基金份额持有人大会及合同条款，股息率5.8%，收益率8.2%。" * 8,
                image_count=5,
                raw_meta={"manual_deep": True, "force_deep": True},
            )
            res = evaluate_article_gate(art, entity_dict=self.entity_dict)
            self.assertEqual("REJECT", res.verdict, msg=f"Must reject statutory filing: {title}")
            self.assertEqual("STATUTORY_FILING_NOISE", res.reject_reason, msg=title)
            self.assertIn("STATUTORY_FILING_NOISE", res.flags)
            self.assertEqual(0.0, res.score)

        # 正向对照：普通策略干货正文顺带提及“招募说明书/基金合同”，绝不误杀
        strategy_art = _make_rich_dividend_article("strategy_mentions_prospectus")
        strategy_art.plain_text += "\n\n附注：筛选ETF前建议顺手翻一下招募说明书和基金合同里的管理费与托管费条款。"
        strategy_art.clean_markdown = strategy_art.plain_text
        res_ok = evaluate_article_gate(strategy_art, entity_dict=self.entity_dict)
        self.assertEqual("PASS_DEEP", res_ok.verdict)
        self.assertIsNone(res_ok.reject_reason)

    def test_route_to_table1_false_skips_feishu_but_keeps_sqlite_and_drift(self) -> None:
        from research_loop.stage4_drift import detect_narrative_drift

        # 1) L0 实质性暂停申购公告（非格式噪音，PASS_DEEP，但 route_to_table1=False）
        l0_art = CanonicalArticle(
            article_id="art_l0_suspend_513500",
            source_key="core_etf_filings",
            channel_type="official_filing",
            source_tier="S",
            author_name="博时基金",
            title="博时标普500ETF(513500)关于暂停申购业务及溢价风险提示公告",
            canonical_url="https://example.com/l0/513500-suspend",
            published_at="2026-12-27T09:00:00Z",
            language="zh",
            plain_text=(
                "博时标普500ETF(513500)近期场内交易价格显著高于参考净值，溢价率达 6.8%，"
                "因外汇额度紧张，基金管理人决定自2026年12月28日起暂停申购业务。"
                "投资者高溢价追买可能面临较大回撤风险，建议密切关注折溢价率变化。" * 4
            ),
        )
        # 2) 策略干货博客（PASS_DEEP 且 route_to_table1=True）
        blog_art = CanonicalArticle(
            article_id="art_ern_tips_01",
            source_key="earlyretirementnow",
            channel_type="rss",
            source_tier="A",
            author_name="Karsten Jeske",
            title="Can a TIPS Allocation Raise Safe Withdrawal Rate and Bond Duration Balance?",
            canonical_url="https://earlyretirementnow.com/2026/12/20/tips-swr/",
            published_at="2026-12-20T10:00:00Z",
            language="en",
            plain_text=(
                "## Empirical Asset Allocation and Bond TIPS Study\n\n"
                "Using historical data from 1926 to 2026, we backtest a 60/40 equity and fixed income portfolio "
                "combining S&P 500 index funds (513500), 10-year Treasury bonds (US10Y, 511010), and TIPS.\n\n"
                "When real yield rises by 80 bps to 2.2% and CAPE stands at 32.5, adding a 20% TIPS ladder "
                "reduces max drawdown from 34.5% to 21.8% while improving safe withdrawal rate by 0.45%.\n\n"
                "However, caveats and limitations exist: inflation shocks and duration risk can hurt long-term bonds "
                "if policy rate stays elevated. Rebalancing discipline remains essential for portfolio construction.\n"
            ) * 3,
        )

        self.store.upsert_article(l0_art, write_markdown=False)
        self.store.upsert_article(blog_art, write_markdown=False)
        g_l0 = evaluate_article_gate(l0_art, entity_dict=self.entity_dict)
        g_blog = evaluate_article_gate(blog_art, entity_dict=self.entity_dict)
        self.assertEqual("PASS_DEEP", g_l0.verdict)
        self.assertEqual("PASS_DEEP", g_blog.verdict)

        articles_tid = self.sync_config["tables"]["articles"]["table_id"]
        bitable = FakeBitableAdapter(records_by_table={articles_tid: []})
        svc = DecisionSyncService(
            config=self.sync_config,
            bitable=bitable,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "route_t1.db"),
        )

        triage_out = triage_articles(
            self.store,
            [(l0_art, g_l0), (blog_art, g_blog)],
            entity_dict=self.entity_dict,
            sync_service=svc,
            dry_run=False,
        )
        # 2 篇全部落库 SQLite theses，但仅策略博客写入表 1，L0 公告计入 skipped_non_inbox_source
        self.assertEqual(2, triage_out["triaged_count"])
        self.assertEqual(1, triage_out["skipped_non_inbox_source"])
        self.assertEqual(1, triage_out["feishu_synced_count"])
        self.assertEqual(1, len(bitable.writes))
        self.assertEqual("art_ern_tips_01", bitable.writes[0]["fields"]["article_id"])

        # L0 公告虽未污染表 1，但照常喂给 Stage 4 Drift 监测触发 L0_FILING_EVENT
        watch_records = [
            {
                "record_id": "recWatchQdii",
                "fields": {
                    "预测命题": "标普500ETF(513500) 长期配置",
                    "风险档位": "R2实盘决策",
                    "纪律执行状态": "正常监测",
                    "自动结算状态": "PENDING",
                    "判定规则Spec": json.dumps(
                        {
                            "version": "1.0",
                            "kind": "price_return",
                            "series": "etf:513500",
                            "operator": "gt",
                            "threshold": 0.0,
                            "window_days": 90,
                        }
                    ),
                },
            }
        ]
        # 透传 channel_type 供 Stage 4 识别 L0_FILING_EVENT
        drift_theses = [
            {**t, "channel_type": "official_filing" if t["source_key"] == "core_etf_filings" else "rss"}
            for t in triage_out["theses"]
        ]
        dr = detect_narrative_drift(
            self.store,
            watch_records=watch_records,
            recent_theses=drift_theses,
            entity_dict=self.entity_dict,
            signal_snapshot_path=self.tmp_dir / "missing_sig.json",
            as_of="2026-12-27",
            now_iso="2026-12-27T12:00:00Z",
            dry_run=True,
        )
        drift_types = {a["drift_type"] for a in dr["active_alerts"]}
        self.assertIn("L0_FILING_EVENT", drift_types)

    def test_stage1_populates_five_visible_columns_and_protects_human_cells(self) -> None:
        articles_tid = self.sync_config["tables"]["articles"]["table_id"]
        human_row = {
            "record_id": "recHumanRow01",
            "fields": {
                "文章标题": "人类已评估红利文章",
                "外部原文": "https://mp.weixin.qq.com/s/human_protected_01",
                "核心主张": "人类手写核心主张，绝不可被覆写",
                "可保留的证据": "人类手写证据笔记",
                "我的初判": "人类初判不可动",
                "R0分诊动作": "升R2研究",
            },
        }
        bitable = FakeBitableAdapter(records_by_table={articles_tid: [human_row]})
        svc = DecisionSyncService(
            config=self.sync_config,
            bitable=bitable,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "visible_cols.db"),
        )

        # (1) 新行创建：5 个可见列全部自动填满，且核心主张无裸 URL、可保留的证据含原文链接
        new_art = _make_rich_dividend_article("art_visible_new_01")
        g_new = evaluate_article_gate(new_art, entity_dict=self.entity_dict)
        card_new = extract_thesis_card(new_art, gate_result=g_new, entity_dict=self.entity_dict)
        res_new = sync_article_to_feishu(new_art, card_new, svc, dry_run=False)
        self.assertTrue(res_new["written"])
        created_fields = bitable.writes[0]["fields"]
        for col in ("核心主张", "可保留的证据", "反例与局限", "改判条件", "下一步核查"):
            self.assertIn(col, created_fields, msg=f"Missing visible col: {col}")
            self.assertTrue(str(created_fields[col]).strip(), msg=f"Empty visible col: {col}")
        self.assertNotIn("http://", created_fields["核心主张"])
        self.assertNotIn("https://", created_fields["核心主张"])
        self.assertIn("原文链接:", created_fields["可保留的证据"])
        self.assertIn(new_art.canonical_url, created_fields["可保留的证据"])
        self.assertIn("outputs/research_briefs/art_visible_new_01.md", created_fields["下一步核查"])

        # (2) 存量人工行更新：非空人工列 100% 保护不覆写，仅空单元格安全补填
        upd_art = _make_rich_dividend_article("art_visible_upd_01")
        upd_art.canonical_url = "https://mp.weixin.qq.com/s/human_protected_01"
        g_upd = evaluate_article_gate(upd_art, entity_dict=self.entity_dict)
        card_upd = extract_thesis_card(upd_art, gate_result=g_upd, entity_dict=self.entity_dict)
        res_upd = sync_article_to_feishu(upd_art, card_upd, svc, dry_run=False)
        self.assertTrue(res_upd["matched_existing"])
        self.assertTrue(res_upd["written"])
        upd_fields = bitable.writes[1]["fields"]
        # 已由人类填写的列绝不出现在 patch 中
        self.assertNotIn("核心主张", upd_fields)
        self.assertNotIn("可保留的证据", upd_fields)
        self.assertNotIn("我的初判", upd_fields)
        self.assertNotIn("R0分诊动作", upd_fields)
        # 原本为空的 3 个可见列可被安全补填
        self.assertIn("反例与局限", upd_fields)
        self.assertIn("改判条件", upd_fields)
        self.assertIn("下一步核查", upd_fields)

    # ── 17. 路径 1：scout_ingest_to_feishu.py 安全入库、黑名单、写防火墙与 Stage 2 闭环 ──

    def test_scout_ingest_to_feishu_chinese_fields_firewall_blacklist_and_dry_run_verify(self) -> None:
        from scripts import scout_ingest_to_feishu

        articles_tid = self.sync_config["tables"]["articles"]["table_id"]
        human_protected_url = "https://elmwealth.com/existing-bond-stock-balance"
        existing_human_row = {
            "record_id": "recScoutHuman01",
            "fields": {
                "文章标题": "人类已精读股债平衡原稿",
                "外部原文": human_protected_url,
                "核心主张": "人类手写核心主张，绝不可被AI覆写",
                "可保留的证据": "人类手写证据笔记，绝不可被AI覆写",
                "我的初判": "人类手写初判不可动",
                "R0分诊动作": "升R2研究",
            },
        }
        bitable = FakeBitableAdapter(records_by_table={articles_tid: [existing_human_row]})
        svc = DecisionSyncService(
            config=self.sync_config,
            bitable=bitable,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "scout_audit.db"),
        )

        batch_items = [
            # 1) 正常中文结构化精读（含英文译题、中文 5 列、不含原文链接，验证自动内嵌）
            {
                "title": "用TIPS阶梯与国债久期平衡提升安全提取率（Can TIPS Improve SWR?）",
                "author": "Early Retirement Now",
                "published_at": "2026-12-22",
                "external_url": "https://earlyretirementnow.com/2026/12/22/tips-duration-swr/",
                "source_key": "ai_scout_web",
                "topic": "资产配置",
                "stance": "HEDGE",
                "horizon": "LONG",
                "ai_gate_score": 4.5,
                "core_thesis": "高 CAPE 环境下用短中久期国债（511010/US10Y）与低溢价标普500（513500）组合，可显著压降最大回撤。",
                "retained_evidence": "1926-2026 历史回测显示，20% 久期阶梯使最大回撤由 34.5% 降至 21.8%，安全提取率提升 0.45%。",
                "counterexamples_limits": "滞胀期股债相关性转正会削弱长久期保护（R-009）；QDII 513500 须严控场内溢价 <=2%（R-002）。",
                "falsification_condition": "若 513500 场内静态溢价 >=5% 或 US10Y 实际利率持续破位，则重新评估久期敞口。",
                "next_check": "核对 513500 QDII 溢价与 511010 久期占比后完成 R0 分诊。",
                "body_excerpt": "基于 1926-2026 数据，标普500（513500）CAPE 32.5 与国债ETF（511010）/ US10Y 配合，最大回撤 21.8%，股息率与实际利率显著影响安全提取率。",
            },
            # 2) 法定基金合同噪音：必须被 gating.STATUTORY_FILING_NOISE 硬拦截
            {
                "title": "博时标普500交易型开放式指数证券投资基金基金合同",
                "author": "博时基金",
                "published_at": "2026-12-23",
                "external_url": "https://example.com/statutory/contract-513500.pdf",
                "topic": "海外投资",
                "core_thesis": "基金合同条款全文。",
                "retained_evidence": "法定格式文件不应入表。",
                "body_excerpt": "基金合同与托管协议条款。",
            },
            # 3) 命中存量人工记录：非空人工列 100% 保护不被覆写，空列安全补填
            {
                "title": "AI改写标题不应覆盖存量人类标题",
                "author": "Elm Wealth",
                "published_at": "2026-12-21",
                "external_url": human_protected_url,
                "source_key": "ai_scout_web",
                "topic": "红利",
                "stance": "BULLISH",
                "horizon": "LONG",
                "ai_gate_score": 4.3,
                "core_thesis": "AI核心主张不应覆写人类已填核心主张。",
                "retained_evidence": "AI证据不应覆写人类已填证据。",
                "counterexamples_limits": "AI补填的红队反例与局限（原单元格为空，允许补填）。",
                "falsification_condition": "AI补填的改判条件（原单元格为空，允许补填）。",
                "next_check": "AI补填的下一步核查（原单元格为空，允许补填）。",
                "body_excerpt": "红利低波（512890）全收益股息率 5.6%，PE2 为 6.8 倍，具备长期配置性价比。",
            },
        ]

        scout_db = self.tmp_dir / "scout_live.db"
        scout_cache = self.tmp_dir / "scout_cache"
        scout_briefs = self.tmp_dir / "scout_briefs"
        res = scout_ingest_to_feishu.ingest_scout_batch(
            batch_items,
            db_path=scout_db,
            content_cache_dir=scout_cache,
            briefs_output_dir=scout_briefs,
            dry_run=False,
            no_feishu=False,
            run_verify=True,
            as_of="2026-12-27",
            sync_service=svc,
            series_provider=FakeSeriesProvider(),
            entity_dict=self.entity_dict,
        )

        self.assertTrue(res["ok"])
        self.assertEqual(3, res["counts"]["total"])
        self.assertEqual(2, res["counts"]["accepted"])
        self.assertEqual(1, res["counts"]["rejected_statutory"])
        self.assertEqual(2, res["counts"]["feishu_written"])
        self.assertEqual(2, res["counts"]["verified"])

        # 验证第 1 篇：保留中文 5 列内容 + 自动内嵌原文链接 + 产出 Stage 2 简报
        item0 = res["items"][0]
        self.assertEqual("ACCEPTED", item0["status"])
        self.assertTrue(item0["record_id"])
        self.assertTrue(item0["brief_path"])
        self.assertTrue(Path(item0["brief_path"]).is_file())
        self.assertIn(item0["verdict"], {"VERIFIED_PASS", "WARN", "VETO", "DATA_UNAVAILABLE"})

        write0_fields = bitable.writes[0]["fields"]
        self.assertEqual(
            "高 CAPE 环境下用短中久期国债（511010/US10Y）与低溢价标普500（513500）组合，可显著压降最大回撤。",
            write0_fields["核心主张"],
        )
        self.assertIn("1926-2026 历史回测显示", write0_fields["可保留的证据"])
        self.assertIn("原文链接: https://earlyretirementnow.com/2026/12/22/tips-duration-swr", write0_fields["可保留的证据"])
        self.assertIn("滞胀期股债相关性转正", write0_fields["反例与局限"])
        self.assertIn("513500 场内静态溢价 >=5%", write0_fields["改判条件"])
        self.assertIn("核对 513500 QDII 溢价", write0_fields["下一步核查"])
        for forbidden_col in ("R0分诊动作", "分诊完成", "评估进度", "评估日期", "我的初判", "我的结论", "AI 参考评读"):
            self.assertNotIn(forbidden_col, write0_fields)

        # 验证第 2 篇：法定基金合同被确定性硬拦截，0 写入表 1、0 产出简报
        item1 = res["items"][1]
        self.assertEqual("REJECTED", item1["status"])
        self.assertEqual("STATUTORY_FILING_NOISE", item1["reject_reason"])
        self.assertIsNone(item1["record_id"])
        self.assertIsNone(item1["brief_path"])

        # 验证第 3 篇：命中存量人类行，100% 保护非空人工列不覆写，仅补填空列
        item2 = res["items"][2]
        self.assertEqual("ACCEPTED", item2["status"])
        self.assertTrue(item2["feishu_matched_existing"])
        self.assertEqual("recScoutHuman01", item2["record_id"])
        write1_fields = bitable.writes[1]["fields"]
        for protected_col in ("文章标题", "外部原文", "核心主张", "可保留的证据", "我的初判", "R0分诊动作"):
            self.assertNotIn(protected_col, write1_fields, msg=f"Protected cell overwritten: {protected_col}")
        self.assertIn("反例与局限", write1_fields)
        self.assertIn("改判条件", write1_fields)
        self.assertIn("下一步核查", write1_fields)

        # 验证 CLI `--dry-run --run-verify --json`：0 写飞书但照常产出 Stage 2 定量简报
        dry_json_path = self.tmp_dir / "scout_dry_batch.json"
        dry_json_path.write_text(json.dumps([batch_items[0]], ensure_ascii=False), encoding="utf-8")
        dry_bitable = FakeBitableAdapter(records_by_table={articles_tid: []})
        dry_svc = DecisionSyncService(
            config=self.sync_config,
            bitable=dry_bitable,
            series_provider=FakeSeriesProvider(),
            audit_ledger=SyncAuditLedger(self.tmp_dir / "scout_dry_audit.db"),
        )
        dry_briefs_dir = self.tmp_dir / "scout_dry_briefs"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = scout_ingest_to_feishu.main(
                [
                    "--input",
                    str(dry_json_path),
                    "--dry-run",
                    "--run-verify",
                    "--db-path",
                    str(self.tmp_dir / "scout_dry.db"),
                    "--briefs-dir",
                    str(dry_briefs_dir),
                    "--as-of",
                    "2026-12-27",
                    "--json",
                ],
                sync_service=dry_svc,
                series_provider=FakeSeriesProvider(),
                content_cache_dir=self.tmp_dir / "scout_dry_cache",
            )
        self.assertEqual(0, rc)
        self.assertEqual(0, len(dry_bitable.writes))  # --dry-run 严格 0 写飞书
        dry_payload = json.loads(buf.getvalue())
        self.assertTrue(dry_payload["ok"])
        self.assertTrue(dry_payload["dry_run"])
        self.assertEqual(0, dry_payload["counts"]["feishu_written"])
        self.assertEqual(1, dry_payload["counts"]["feishu_planned"])
        self.assertEqual(1, dry_payload["counts"]["verified"])
        dry_item = dry_payload["items"][0]
        self.assertEqual("ACCEPTED", dry_item["status"])
        self.assertTrue(dry_item["brief_path"])
        self.assertTrue(Path(dry_item["brief_path"]).is_file())
        self.assertIn(dry_item["verdict"], {"VERIFIED_PASS", "WARN", "VETO", "DATA_UNAVAILABLE"})
        # --dry-run 严格 0 污染生产 DB：不存在的 db_path 不会被新建
        self.assertFalse((self.tmp_dir / "scout_dry.db").exists())
        self.assertFalse(dry_payload["db_written"])

    # ── 18. AGENT_NATIVE_REDTEAM：原生脱敏红队渲染、两步刷新、dry-run 零污染、嵌套 record_id 与 Stage 3 衔接 ──

    def test_agent_native_redteam_render_attach_dryrun_db_safety_record_id_and_stage3(self) -> None:
        from decision_ops.sync_service import extract_record_id_from_response
        from research_loop.stage2_verify import verify_theses
        from scripts import scout_ingest_to_feishu

        # 1) 嵌套 lark-cli 响应 record_id 提取（sibling record_id、camelCase、list、跳过 fields 内关联 ID）
        self.assertEqual(
            "recSib01",
            extract_record_id_from_response(
                {"ok": True, "data": {"created": True, "record_id": "recSib01", "record": {"文章标题": "demo"}}}
            ),
        )
        self.assertEqual(
            "recCamel02",
            extract_record_id_from_response(
                {"ok": True, "data": {"records": [{"recordId": "recCamel02", "fields": {"来源文章": [{"id": "recWrong"}]}}]}}
            ),
        )
        self.assertEqual(
            "recList03",
            extract_record_id_from_response({"ok": True, "data": {"record_id_list": ["recList03"]}}),
        )
        self.assertIsNone(
            extract_record_id_from_response({"ok": True, "data": {"fields": {"来源文章": [{"id": "recOnlyInFields"}]}}})
        )

        # 2) Stage 2 verify_thesis / verify_theses 支持 AGENT_NATIVE_REDTEAM 与无红队回退
        rich = _make_rich_dividend_article("art_rt_native_01")
        self.store.upsert_article(rich)
        g = evaluate_article_gate(rich, entity_dict=self.entity_dict)
        thesis = extract_thesis_card(rich, gate_result=g, entity_dict=self.entity_dict)
        self.store.upsert_thesis(thesis.to_store_record())

        provider = FakeSeriesProvider(
            points={
                "etf:512890": PointObservation(True, "OK", 2.546, "2026-12-30", "CNY", "mock_etf"),
                "dy:csindex:H30269": PointObservation(True, "OK", 4.59, "2026-12-30", "PCT", "mock_csindex"),
                "val:csindex:H30269:pe2": PointObservation(True, "OK", 7.73, "2026-12-30", "RATIO", "mock_csindex"),
                "macro:CN10Y": PointObservation(True, "OK", 1.56, "2026-12-30", "PCT", "mock_bond"),
            },
            windows={
                "etf:512890": WindowObservation(
                    True, "OK", 2.35, "2025-12-30", 2.546, "2026-12-30", 2.68, -0.05, -0.1182, "CNY", "mock_etf"
                ),
            },
        )
        sample_rt = {
            "steelman_bear_case": "当前 512890 调和 PE2=7.73 已高于 7.20 建仓线，且股息率 4.59% 低于 5.1% 阈值，强行追高容易在风格切换时遭遇 -12%~-15% 回撤。",
            "base_rate_check": "512890 近 5Y 累计收益 +60.13% 但 1Y 最大回撤仍达 -11.82%，显著高于 511010 的 -0.25%，历史基准率不支持把红利当固收。",
            "blind_spots": [
                "跨指数口径差异：原文引用标普大盘红利低波50（2019年才实盘），与组合标的 H30269 编制规则不同",
                "未扣除红利税与年化费率损耗，且 H30269 在 2026-12 发生编制修订（R-003）",
            ],
            "spot_check_targets": [
                "中证官网核对 H30269 最新 PE2(7.73) 与股息率2(4.59%) 是否均未触发 target_portfolio 建仓阈值",
                "复核 2026-12 修订前后银行/能源行业权重上限变化",
            ],
            "confidence_grade": "中高",
            "summary": "框架扎实但当前实盘 PE2=7.73/股息率=4.59% 尚未触发建仓线，严禁追高或替代真固收。",
        }

        # (a) 传入 redteam_reviews_by_article -> AGENT_NATIVE_REDTEAM 完整渲染且零 LLM_DISABLED_BY_CONFIG
        v_res = verify_theses(
            self.store,
            [(thesis, rich)],
            as_of="2026-12-30",
            provider=provider,
            entity_dict=self.entity_dict,
            outputs_dir=self.briefs_dir,
            write_markdown=True,
            force_all=True,
            redteam_reviews_by_article={"art_rt_native_01": sample_rt},
        )
        self.assertEqual(1, v_res["verified_count"])
        b_dict = v_res["briefs"][0]
        self.assertEqual("AGENT_NATIVE_REDTEAM", b_dict["llm_redteam_status"])
        self.assertTrue(b_dict["redteam_review"]["blind_author"])
        md_rt = Path(b_dict["markdown_path"]).read_text(encoding="utf-8")
        self.assertIn("AGENT_NATIVE_REDTEAM", md_rt)
        self.assertNotIn("LLM_DISABLED_BY_CONFIG", md_rt)
        self.assertIn("## 1. 这篇文章到底讲了什么？（核心观点 + 可执行规则）", md_rt)
        self.assertIn("## 2. 套到我的组合上，实盘数据支持吗？（原文观点 vs 一手实盘逐条核对）", md_rt)
        self.assertIn("## 3. 撞上我的风控红线了吗？（R-001 至 R-009 合并体检）", md_rt)
        self.assertIn("## 4. 反方红队实测：这套方法什么时候会“打脸”？（实测数据 + 对比图）", md_rt)
        self.assertIn("## 5. 结论与下一步：我现在该做什么？", md_rt)
        self.assertIn("<details>", md_rt)
        self.assertIn("SpecV1 JSON", md_rt)
        self.assertIn("最强反方论证（Steelman Bear Case）", md_rt)
        self.assertIn("历史基准率检验（Base Rate Check）", md_rt)
        self.assertIn("核心盲区与口径陷阱", md_rt)
        self.assertIn("给你的复核抓手（1–2 项）", md_rt)
        self.assertIn("blind_author=True", md_rt)
        self.assertIn("中高", md_rt)

        # (b) 无 redteam_review 回退验证 -> LLM_DISABLED_BY_CONFIG
        fallback_brief = verify_thesis(
            thesis,
            article=rich,
            as_of="2026-12-30",
            provider=provider,
            outputs_dir=self.briefs_dir / "fallback",
            write_markdown=True,
        )
        self.assertEqual("LLM_DISABLED_BY_CONFIG", fallback_brief.llm_redteam_status)
        self.assertIsNone(fallback_brief.redteam_review)
        self.assertIn("LLM_DISABLED_BY_CONFIG", fallback_brief.summary_md)
        self.assertIn("## 4. 反方红队实测：这套方法什么时候会“打脸”？（实测数据 + 对比图）", fallback_brief.summary_md)
        self.assertIn("## 5. 结论与下一步：我现在该做什么？", fallback_brief.summary_md)
        self.assertIn("<details>", fallback_brief.summary_md)

        # 3) Stage 3 build_action_proposal 优先拼接 redteam_review + 严格走表 2 写防火墙
        prop = build_action_proposal(
            b_dict,
            as_of="2026-12-30",
            article_text=rich.plain_text,
            trade_journal_db_path=self.tmp_dir / "missing_journal.db",
        )
        self.assertIsNotNone(prop)
        assert prop is not None
        self.assertIn("AGENT_NATIVE_REDTEAM", prop.ai_redteam_summary)
        self.assertIn("框架扎实但当前实盘", prop.ai_redteam_summary)
        self.assertIn("中证官网核对", prop.ai_redteam_summary)
        self.assertNotIn("LLM_DISABLED_BY_CONFIG", prop.ai_redteam_summary)

        decisions_tid = self.sync_config["tables"]["decisions"]["table_id"]
        t2_bitable = FakeBitableAdapter(records_by_table={decisions_tid: []})
        t2_svc = DecisionSyncService(
            config=self.sync_config,
            bitable=t2_bitable,
            series_provider=provider,
            audit_ledger=SyncAuditLedger(self.tmp_dir / "t2_rt_audit.db"),
        )
        t2_res = sync_proposal_to_feishu_table2(prop, t2_svc, dry_run=False)
        self.assertTrue(t2_res["written"])
        t2_fields = t2_bitable.writes[0]["fields"]
        self.assertIn("AGENT_NATIVE_REDTEAM", t2_fields["AI红队摘要与抽检靶点"])
        for human_t2_col in ("我的结论", "最终结论", "实际交易记录", "纪律执行状态", "复盘归因"):
            self.assertNotIn(human_t2_col, t2_fields)

        # 4) scout_ingest_to_feishu：单步 redteam + 两步 --attach-redteam + 已有 DB 下 --dry-run 零污染 + 嵌套 lark-cli record_id
        class _SiblingRecordIdBitable(FakeBitableAdapter):
            def upsert_record(self, base_token, table_id, fields, *, record_id=None):
                res = super().upsert_record(base_token, table_id, fields, record_id=record_id)
                rid = res["data"]["record"]["record_id"]
                return {"ok": True, "data": {"created": record_id is None, "record_id": rid, "record": dict(fields)}}

        articles_tid = self.sync_config["tables"]["articles"]["table_id"]
        sib_bitable = _SiblingRecordIdBitable(records_by_table={articles_tid: []})
        sib_svc = DecisionSyncService(
            config=self.sync_config,
            bitable=sib_bitable,
            series_provider=provider,
            audit_ledger=SyncAuditLedger(self.tmp_dir / "sib_audit.db"),
        )
        prod_db = self.tmp_dir / "prod_scout.db"
        prod_cache = self.tmp_dir / "prod_cache"
        prod_briefs = self.tmp_dir / "prod_briefs"

        step1_item = {
            "title": "红利低波512890全收益归因测试稿",
            "author": "测试研究组",
            "published_at": "2026-12-30",
            "external_url": "https://example.com/redteam-two-step-article",
            "source_key": "ai_scout_test",
            "topic": "红利",
            "stance": "FRAMEWORK",
            "horizon": "LONG",
            "ai_gate_score": 4.4,
            "core_thesis": "红利低波 512890 长期超额收益来自股息再投资与低估值轮换。",
            "retained_evidence": "512890 股息率 4.59%，PE2 7.73，CN10Y 1.56%。",
            "counterexamples_limits": "短期受风格轮动干扰，本质仍是股票。",
            "falsification_condition": "若股息率与 CN10Y 利差收窄至 2.2% 以下则失效。",
            "next_check": "核对 Stage 2 简报。",
            "body_excerpt": "红利低波(512890/H30269)当前股息率约4.59%，PE2为7.73，CN10Y为1.56%。",
        }
        r_live = scout_ingest_to_feishu.ingest_scout_batch(
            [step1_item],
            db_path=prod_db,
            content_cache_dir=prod_cache,
            briefs_output_dir=prod_briefs,
            dry_run=False,
            no_feishu=False,
            run_verify=True,
            as_of="2026-12-30",
            sync_service=sib_svc,
            series_provider=provider,
            entity_dict=self.entity_dict,
        )
        self.assertTrue(r_live["ok"])
        self.assertEqual("recMock001", r_live["items"][0]["record_id"])  # 嵌套 sibling record_id 正确提取
        self.assertEqual("LLM_DISABLED_BY_CONFIG", r_live["items"][0]["llm_redteam_status"])
        aid_step1 = r_live["items"][0]["article_id"]
        writes_before_attach = len(sib_bitable.writes)

        # (a) 已有生产 DB 上运行 --dry-run：不同信源同 URL 触发 L1 去重，且绝不向生产 DB 写入新文章
        dup_dry_item = dict(step1_item, source_key="ai_scout_mirror")
        new_dry_item = dict(
            step1_item,
            title="仅干跑试探的债券骑乘文章",
            external_url="https://example.com/dryrun-only-bond-rolldown",
            core_thesis="3-5年国债511010在向上倾斜曲线具备骑乘优势。",
            body_excerpt="5年期国债ETF(511010)与CN10Y 1.56%期限利差分析。",
        )
        r_dry_existing = scout_ingest_to_feishu.ingest_scout_batch(
            [dup_dry_item, new_dry_item],
            db_path=prod_db,
            content_cache_dir=prod_cache,
            briefs_output_dir=self.tmp_dir / "dry_preview_briefs",
            dry_run=True,
            no_feishu=True,
            run_verify=True,
            as_of="2026-12-30",
            series_provider=provider,
            entity_dict=self.entity_dict,
        )
        self.assertEqual(1, r_dry_existing["counts"]["dedup_skipped"])
        self.assertEqual(1, r_dry_existing["counts"]["accepted"])
        self.assertFalse(r_dry_existing["db_written"])
        # 核验 prod_db 仍只有 1 篇文章、1 份简报（0 污染）
        prod_store = ResearchLoopStore(db_path=prod_db, content_cache_dir=prod_cache)
        self.assertEqual(1, len(prod_store.list_articles(limit=50)))
        self.assertEqual(1, len(prod_store.list_research_briefs(limit=50)))

        # (b) 两步 --attach-redteam CLI：更新 DB + 重渲染 Markdown，严格 0 写飞书表 1
        rt_json_path = self.tmp_dir / "attach_rt.json"
        rt_json_path.write_text(
            json.dumps({aid_step1: sample_rt}, ensure_ascii=False),
            encoding="utf-8",
        )
        buf_rt = io.StringIO()
        with redirect_stdout(buf_rt):
            rc_rt = scout_ingest_to_feishu.main(
                [
                    "--attach-redteam",
                    str(rt_json_path),
                    "--db-path",
                    str(prod_db),
                    "--briefs-dir",
                    str(prod_briefs),
                    "--no-chart",
                    "--json",
                ],
                series_provider=provider,
                content_cache_dir=prod_cache,
            )
        self.assertEqual(0, rc_rt)
        att_payload = json.loads(buf_rt.getvalue())
        self.assertTrue(att_payload["ok"])
        self.assertEqual("attach_redteam", att_payload["mode"])
        self.assertEqual(1, att_payload["counts"]["updated"])
        self.assertEqual(0, att_payload["counts"]["feishu_written"])
        self.assertEqual(writes_before_attach, len(sib_bitable.writes))  # 0 重复写飞书表 1
        self.assertEqual("AGENT_NATIVE_REDTEAM", att_payload["items"][0]["llm_redteam_status"])

        refreshed_md = Path(att_payload["items"][0]["brief_path"]).read_text(encoding="utf-8")
        self.assertIn("AGENT_NATIVE_REDTEAM", refreshed_md)
        self.assertNotIn("LLM_DISABLED_BY_CONFIG", refreshed_md)
        self.assertIn("最强反方论证（Steelman Bear Case）", refreshed_md)

        refreshed_db_briefs = prod_store.list_research_briefs(article_id=aid_step1)
        self.assertEqual("AGENT_NATIVE_REDTEAM", refreshed_db_briefs[0]["metrics"]["llm_redteam_status"])
        self.assertEqual("中高", refreshed_db_briefs[0]["metrics"]["redteam_review"]["confidence_grade"])

        # (c) 单步模式：输入 JSON 直接携带 redteam_review
        single_step_item = dict(new_dry_item, redteam_review=sample_rt)
        r_single = scout_ingest_to_feishu.ingest_scout_batch(
            [single_step_item],
            db_path=prod_db,
            content_cache_dir=prod_cache,
            briefs_output_dir=prod_briefs,
            dry_run=False,
            no_feishu=True,
            run_verify=True,
            as_of="2026-12-30",
            series_provider=provider,
            entity_dict=self.entity_dict,
        )
        self.assertTrue(r_single["ok"])
        self.assertEqual("AGENT_NATIVE_REDTEAM", r_single["items"][0]["llm_redteam_status"])
        single_md = Path(r_single["items"][0]["brief_path"]).read_text(encoding="utf-8")
        self.assertIn("AGENT_NATIVE_REDTEAM", single_md)
        self.assertNotIn("LLM_DISABLED_BY_CONFIG", single_md)

    def test_stage2_qdii_shadow_csv_staleness_live_refresh_and_cli_passthrough(self) -> None:
        from research_loop.stage2_verify import _check_qdii_r002
        from scripts import scout_ingest_to_feishu

        art = CanonicalArticle(
            article_id="art_qdii_shadow_test",
            source_key="ai_scout_test",
            channel_type="ai_scout",
            source_tier="A",
            title="标普500 513500 配置框架与溢价纪律",
            canonical_url="https://example.com/spx-513500-framework",
            published_at="2026-12-30",
            plain_text="长期配置标普500 ETF(513500)前必须核验场内溢价率。",
            clean_markdown="长期配置标普500 ETF(513500)前必须核验场内溢价率。",
        )
        enrich_article_fingerprints(art)
        thesis = extract_thesis_card(art, entity_dict=self.entity_dict)

        shadow_csv = self.tmp_dir / "qdii_iopv_shadow.csv"
        shadow_csv.write_text(
            "\n".join(
                [
                    "run_date,code,index,price,nav_ref_date,nav_ref,fut_ret,fx_ret,iopv_est,static_premium,iopv_premium,actual_nav_date,actual_nav,iopv_error_pct,static_error_pct",
                    "2026-12-10,513500,SPX,2.40,2026-12-09,2.30,0.0,0.0,2.30,4.35,3.80,,,,",
                    "2026-12-22,513500,SPX,2.572,2026-12-21,2.3315,0.0,0.0,2.32,10.32,10.89,,,,",
                    "2026-12-29,513500,SPX,2.45,2026-12-28,2.42,0.0,0.0,2.42,1.24,,",
                    "2027-01-05,513500,SPX,2.99,2027-01-04,2.40,0.0,0.0,2.40,24.58,24.58,,,,",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # 1) 防未来函数 + 优先 iopv_premium：as_of=2026-12-25 应命中 2026-12-22 (10.89% -> VETO)，忽略 12-29 与 01-05
        chk_1225, ev_1225 = _check_qdii_r002(
            thesis,
            art.plain_text,
            as_of="2026-12-25",
            allow_live_qdii=False,
            cache_search_dirs=(),
            shadow_path=shadow_csv,
        )
        self.assertEqual("VETO", chk_1225["status"])
        self.assertAlmostEqual(10.89, chk_1225["items"][0]["static_premium_pct"], places=2)
        self.assertEqual("iopv", chk_1225["items"][0]["premium_type"])
        self.assertEqual("2026-12-22", chk_1225["items"][0]["as_of_date"])
        self.assertEqual("qdii_iopv_premium", ev_1225[0].metric)

        # 2) iopv_premium 缺失时回退 static_premium：as_of=2026-12-30 命中 2026-12-29 (1.24% -> PASS)
        chk_1230, ev_1230 = _check_qdii_r002(
            thesis,
            art.plain_text,
            as_of="2026-12-30",
            allow_live_qdii=False,
            cache_search_dirs=(),
            shadow_path=shadow_csv,
        )
        self.assertEqual("PASS", chk_1230["status"])
        self.assertAlmostEqual(1.24, chk_1230["items"][0]["static_premium_pct"], places=2)
        self.assertEqual("static", chk_1230["items"][0]["premium_type"])
        self.assertEqual("2026-12-29", chk_1230["items"][0]["as_of_date"])

        # 3) 陈旧度门禁拒收：as_of=2026-12-21 时最新有效行是 2026-12-10（间隔 11 天 > 10 天）-> DATA_UNAVAILABLE
        chk_stale, ev_stale = _check_qdii_r002(
            thesis,
            art.plain_text,
            as_of="2026-12-21",
            allow_live_qdii=False,
            cache_search_dirs=(),
            shadow_path=shadow_csv,
            max_staleness_days=10,
        )
        self.assertEqual("DATA_UNAVAILABLE", chk_stale["status"])
        self.assertEqual("DATA_UNAVAILABLE", ev_stale[0].status)
        self.assertIn("过期", ev_stale[0].reason)

        # 4) allow_live_qdii=True：影子超过 3 天（2026-12-22 距 2026-12-28 为 6 天）触发实时拉取并覆盖为实时静态溢价
        mock_quotes = DataResult.ok(
            {"quotes": {"513500": {"name": "标普500ETF博时", "price": 2.45, "prev_close": 2.44, "time": "20261228150000"}}},
            source="Tencent qt.gtimg.cn",
        )
        mock_nav = DataResult.ok(
            {"nav": {"513500": {"nav_date": "2026-12-25", "nav": 2.36}}},
            source="Eastmoney f10/lsjz",
        )
        with mock.patch("research_loop.stage2_verify.qdii_screen.fetch_onshore_quotes", return_value=mock_quotes) as m_q, mock.patch(
            "research_loop.stage2_verify.qdii_screen.fetch_nav", return_value=mock_nav
        ) as m_n:
            chk_live, ev_live = _check_qdii_r002(
                thesis,
                art.plain_text,
                as_of="2026-12-28",
                allow_live_qdii=True,
                cache_search_dirs=(),
                shadow_path=shadow_csv,
                live_refresh_staleness_days=3,
            )
            self.assertEqual(1, m_q.call_count)
            self.assertEqual(1, m_n.call_count)
            # (2.45 / 2.36 - 1) * 100 = +3.81% -> WARN (>2% and <=5%)
            self.assertEqual("WARN", chk_live["status"])
            self.assertAlmostEqual(3.81, chk_live["items"][0]["static_premium_pct"], places=2)
            self.assertEqual("2026-12-25", chk_live["items"][0]["as_of_date"])
            self.assertIn("Tencent qt.gtimg.cn", ev_live[0].source)

        # 5) scripts/scout_ingest_to_feishu.py CLI `--live-qdii` 透传至 verify_theses(allow_live_qdii=True)
        in_json = self.tmp_dir / "live_qdii_batch.json"
        in_json.write_text(
            json.dumps(
                [
                    {
                        "title": "标普500 513500 定投溢价观察",
                        "author": "TestAuthor",
                        "published_at": "2026-12-30",
                        "external_url": "https://example.com/cli-live-qdii-test",
                        "topic": "海外投资",
                        "stance": "HEDGE",
                        "horizon": "LONG",
                        "core_thesis": "配置标普500 ETF(513500)需严守 R-002 溢价红线。",
                        "retained_evidence": "实盘跟踪 513500 场内溢价。",
                        "counterexamples_limits": "高溢价存在均值回归风险。",
                        "falsification_condition": "溢价超过 5% 一票否决。",
                        "next_check": "核对 Stage 2 溢价结果。",
                        "body_excerpt": "标普500 ETF(513500) 溢价监控测试。",
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        captured_kwargs: Dict[str, Any] = {}

        def _fake_verify_theses(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return {"verified_count": 1, "skipped_count": 0, "verdict_counts": {"VETO": 1}, "briefs": []}

        buf_cli = io.StringIO()
        with mock.patch.object(scout_ingest_to_feishu, "verify_theses", side_effect=_fake_verify_theses), redirect_stdout(
            buf_cli
        ):
            rc = scout_ingest_to_feishu.main(
                [
                    "--input",
                    str(in_json),
                    "--no-feishu",
                    "--run-verify",
                    "--live-qdii",
                    "--db-path",
                    str(self.tmp_dir / "cli_qdii.db"),
                    "--briefs-dir",
                    str(self.tmp_dir / "cli_qdii_briefs"),
                    "--as-of",
                    "2026-12-30",
                    "--json",
                ],
                series_provider=FakeSeriesProvider(),
                content_cache_dir=self.tmp_dir / "cli_qdii_cache",
            )
        self.assertEqual(0, rc)
        self.assertTrue(captured_kwargs.get("allow_live_qdii"))
        cli_out = json.loads(buf_cli.getvalue())
        self.assertTrue(cli_out["allow_live_qdii"])

    def test_brief_redesign_template_and_offline_counterfactual_charts(self) -> None:
        """离线单测：验证 5+1 重构简报模版、executable_rules/claim_comparisons 与 brief_charts 双模式回测及 PNG 生成。"""
        import numpy as np
        import pandas as pd
        from research_loop.brief_charts import (
            configure_matplotlib_cjk_font,
            run_counterfactual_backtest_and_chart,
        )
        from research_loop.stage2_verify import (
            EvidenceItem,
            ResearchBrief,
            attach_redteam_review_to_stored_brief,
            verify_thesis,
        )
        from scripts import scout_ingest_to_feishu

        # 构造全离线确定性日频价格供给器（实现 load_series + get_point_as_of + get_window_as_of）
        dates = pd.bdate_range("2021-01-04", "2026-12-30")
        n = len(dates)
        t = np.linspace(0, 1, n)

        # 513500: 稳健慢牛 + 轻微震荡
        spx_vals = 2.0 * np.exp(0.65 * t + 0.06 * np.sin(14 * np.pi * t))
        # 513180: 先深熊后剧烈震荡再下跌（必然触发切仓与鞭打）
        hk_vals = 1.0 * np.exp(-0.45 * t + 0.25 * np.sin(18 * np.pi * t) - 0.15 * np.cos(7 * np.pi * t))
        # 562500: 震荡上行带深回撤
        rob_vals = 1.0 * np.exp(0.22 * t + 0.22 * np.sin(10 * np.pi * t))
        # 560860: 周期强弹性
        met_vals = 1.0 * np.exp(0.35 * t + 0.28 * np.cos(9 * np.pi * t))
        # 511360: 真固收短融平稳复利（~2%/年）
        cash_vals = 100.0 * np.exp(0.02 * (n / 252.0) * t)

        series_frames = {
            "etf:513500": pd.DataFrame({"date": dates, "value": spx_vals}),
            "etf:513180": pd.DataFrame({"date": dates, "value": hk_vals}),
            "etf:562500": pd.DataFrame({"date": dates, "value": rob_vals}),
            "etf:560860": pd.DataFrame({"date": dates, "value": met_vals}),
            "etf:511360": pd.DataFrame({"date": dates, "value": cash_vals}),
        }

        class _OfflineHistoryProvider(FakeSeriesProvider):
            def __init__(self, frames: Dict[str, pd.DataFrame]) -> None:
                super().__init__()
                self._frames = frames

            def load_series(self, series_id: str, adjust: str = "hfq") -> DataResult:
                df = self._frames.get(series_id)
                if df is None:
                    return DataResult.failed("DATA_UNAVAILABLE", source="offline_mock")
                return DataResult.ok({"df": df.copy(), "currency": "CNY"}, source="offline_mock(hfq)")

            def get_point_as_of(self, series_id: str, as_of: str, adjust: str = "hfq", max_staleness_days=None):
                df = self._frames.get(series_id)
                if df is None:
                    return PointObservation(False, "DATA_UNAVAILABLE", source="offline_mock")
                sub = df[df["date"] <= pd.Timestamp(as_of)]
                if sub.empty:
                    return PointObservation(False, "DATA_UNAVAILABLE", source="offline_mock")
                row = sub.iloc[-1]
                return PointObservation(True, "OK", float(row["value"]), str(row["date"].date()), "CNY", "offline_mock(hfq)")

            def get_window_as_of(self, series_id: str, start_date: str, as_of: str, adjust: str = "hfq", max_staleness_days=None):
                df = self._frames.get(series_id)
                if df is None:
                    return WindowObservation(False, "DATA_UNAVAILABLE", source="offline_mock")
                sub = df[(df["date"] >= pd.Timestamp(start_date)) & (df["date"] <= pd.Timestamp(as_of))]
                if len(sub) < 2:
                    return WindowObservation(False, "DATA_UNAVAILABLE", source="offline_mock")
                vals = sub["value"].to_numpy(dtype=float)
                dd = float(np.min(vals / np.maximum.accumulate(vals) - 1.0))
                dd_entry = float(min(0.0, np.min(vals) / vals[0] - 1.0))
                return WindowObservation(
                    True,
                    "OK",
                    float(vals[0]),
                    str(sub["date"].iloc[0].date()),
                    float(vals[-1]),
                    str(sub["date"].iloc[-1].date()),
                    float(np.max(vals)),
                    dd_entry,
                    dd,
                    "CNY",
                    "offline_mock(hfq)",
                )

        mock_provider = _OfflineHistoryProvider(series_frames)

        # 1) 中文字体配置不报错
        chosen_font = configure_matplotlib_cjk_font()
        self.assertTrue(bool(chosen_font))

        # 2) trend_10m 模式：generate_chart=False 与 generate_chart=True 均正常工作，且生成非空 PNG
        trend_art = CanonicalArticle(
            article_id="art_trend_10m_chart_01",
            source_key="ai_scout_test",
            channel_type="ai_scout",
            source_tier="A",
            title="10个月均线趋势跟踪离线测试（Trend Following）",
            canonical_url="https://example.com/trend-10m-test",
            published_at="2026-12-30",
            plain_text="月频10个月均线策略：月底收盘高于10个月均线持有标普500(513500)/恒生科技(513180)/机器人(562500)/工业有色(560860)，低于则切回短融(511360)。",
            clean_markdown="月频10个月均线趋势跟踪策略测试。",
            raw_meta={
                "executable_rules": [
                    "月底收盘：价格 > 10个月均线持有标的；价格 <= 10个月均线切回短融 511360。",
                ]
            },
        )
        enrich_article_fingerprints(trend_art)
        self.store.upsert_article(trend_art)
        trend_thesis = extract_thesis_card(trend_art, entity_dict=self.entity_dict)
        trend_thesis.direction = "HEDGE"
        self.store.upsert_thesis(trend_thesis.to_store_record())

        chart_out_dir = self.tmp_dir / "chart_briefs"
        trend_brief = verify_thesis(
            trend_thesis,
            article=trend_art,
            as_of="2026-12-30",
            provider=mock_provider,
            store=self.store,
            outputs_dir=chart_out_dir,
            write_markdown=True,
            with_chart=True,
        )
        self.assertIsNotNone(trend_brief.counterfactual_study)
        assert trend_brief.counterfactual_study is not None
        self.assertEqual("OK", trend_brief.counterfactual_study["status"])
        self.assertEqual("trend_10m", trend_brief.counterfactual_study["mode"])
        self.assertEqual(4, len(trend_brief.counterfactual_study["rows"]))
        png_file = Path(trend_brief.counterfactual_study["chart_abs_path"])
        self.assertTrue(png_file.is_file())
        self.assertGreater(png_file.stat().st_size, 10_000)

        # 验证 5+1 模版结构完整、R-001~R-009 合并进第 3 节、SpecV1 折叠进 <details> 且正文人话化
        md = Path(trend_brief.markdown_path).read_text(encoding="utf-8")
        self.assertIn("TL;DR 决策卡", md)
        self.assertIn("具体操作规则（不看原文也能照做）", md)
        self.assertIn("月底收盘：价格 > 10个月均线持有标的", md)
        self.assertIn("## 3. 撞上我的风控红线了吗？（R-001 至 R-009 合并体检）", md)
        self.assertNotIn("## 3. R-002 QDII 溢价核查", md)
        self.assertIn("![反方实测对比图](charts/art_trend_10m_chart_01_counterfactual.png)", md)
        self.assertIn("后续盯哪两条线（人话版自动监测规则）", md)
        self.assertIn("<details>", md)
        self.assertIn("</details>", md)

        # 无图模式 generate_chart=False 仅跑回测不落盘 PNG
        no_png_dir = self.tmp_dir / "no_png_dir"
        study_no_png = run_counterfactual_backtest_and_chart(
            trend_brief,
            mock_provider,
            as_of="2026-12-30",
            output_dir=no_png_dir,
            chart_mode="trend_10m",
            generate_chart=False,
        )
        self.assertEqual("OK", study_no_png["status"])
        self.assertEqual("", study_no_png["chart_rel_path"])
        self.assertFalse((no_png_dir / "charts").exists())

        # 3) asset_compare 模式（通用资产对照）与 <2 序列优雅跳过
        generic_brief = ResearchBrief(
            brief_id="br_gen_01",
            article_id="art_generic_cmp_01",
            thesis_id="th_gen_01",
            as_of="2026-12-30",
            title="红利与短融标的走势对照测试",
            source_key="ai_scout_test",
            direction="FRAMEWORK",
            horizon="LONG",
            primary_asset="etf:513500",
            verdict="VERIFIED_PASS",
            evidence=[
                EvidenceItem("etf:513500", "latest", 3.2, "2026-12-30", "offline_mock", "CNY", "OK"),
                EvidenceItem("etf:511360", "latest", 112.0, "2026-12-30", "offline_mock", "CNY", "OK"),
            ],
        )
        cmp_study = run_counterfactual_backtest_and_chart(
            generic_brief,
            mock_provider,
            as_of="2026-12-30",
            output_dir=chart_out_dir,
            chart_mode="auto",
            generate_chart=True,
        )
        self.assertEqual("OK", cmp_study["status"])
        self.assertEqual("asset_compare", cmp_study["mode"])
        self.assertTrue(Path(cmp_study["chart_abs_path"]).is_file())

        # 不足 2 条价格序列时优雅跳过不报错
        single_brief = ResearchBrief(
            brief_id="br_single_01",
            article_id="art_single_01",
            thesis_id="th_single_01",
            as_of="2026-12-30",
            title="单宏观利率观点",
            source_key="ai_scout_test",
            direction="NEUTRAL",
            horizon="LONG",
            primary_asset="macro:CN10Y",
            verdict="VERIFIED_PASS",
            evidence=[EvidenceItem("macro:CN10Y", "latest", 1.56, "2026-12-30", "offline_mock", "PCT", "OK")],
        )
        skipped_study = run_counterfactual_backtest_and_chart(
            single_brief,
            mock_provider,
            as_of="2026-12-30",
            output_dir=chart_out_dir,
            chart_mode="auto",
            generate_chart=True,
        )
        self.assertEqual("SKIPPED", skipped_study["status"])
        self.assertEqual("", skipped_study["chart_rel_path"])

        # 4) --attach-redteam 支持透传 executable_rules / claim_comparisons 并重算对比图（0 写飞书）
        rt_override_path = self.tmp_dir / "rt_with_rules.json"
        rt_override_path.write_text(
            json.dumps(
                {
                    "art_trend_10m_chart_01": {
                        "executable_rules": ["月末站上10M均线持有，跌破10M均线次日切短融511360"],
                        "claim_comparisons": [
                            {
                                "claim": "破位切短融可压降回撤",
                                "live_data": "513180 实测 MDD 显著收敛",
                                "verdict": "✅ 印证",
                                "implication": "卫星仓坚持 10M 纪律",
                            }
                        ],
                        "redteam_review": {
                            "summary": "红队离线复测完成",
                            "steelman_bear_case": "震荡市存在鞭打损耗",
                            "base_rate_check": "511360 回撤极低",
                            "blind_spots": ["滑点风险"],
                            "spot_check_targets": ["月末核对 10M 均线"],
                            "confidence_grade": "高",
                        },
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        buf_att = io.StringIO()
        with redirect_stdout(buf_att):
            rc_att = scout_ingest_to_feishu.main(
                [
                    "--attach-redteam",
                    str(rt_override_path),
                    "--db-path",
                    str(self.store.db_path),
                    "--briefs-dir",
                    str(chart_out_dir),
                    "--with-chart",
                    "--json",
                ],
                series_provider=mock_provider,
                content_cache_dir=self.store.content_cache_dir,
            )
        self.assertEqual(0, rc_att)
        att_res = json.loads(buf_att.getvalue())
        self.assertTrue(att_res["ok"])
        self.assertEqual(0, att_res["counts"]["feishu_written"])
        self.assertTrue(Path(att_res["items"][0]["chart_path"]).is_file())
        updated_md = Path(att_res["items"][0]["brief_path"]).read_text(encoding="utf-8")
        self.assertIn("月末站上10M均线持有，跌破10M均线次日切短融511360", updated_md)
        self.assertIn("破位切短融可压降回撤", updated_md)
        self.assertIn("AGENT_NATIVE_REDTEAM", updated_md)

    def test_mainstream_11_benchmark_pool_discovery_and_classic_books_gate(self) -> None:
        """离线单测：校验 11 大主流指数横评、候选适配指数发现、短样本/缺数诚实标注、双模式画图及经典书单评分门禁。"""
        import numpy as np
        import pandas as pd
        from research_loop.brief_charts import (
            MAINSTREAM_BENCHMARK_POOL,
            MIN_FULL_SAMPLE_MONTHS,
            run_counterfactual_backtest_and_chart,
        )
        from research_loop.stage2_verify import (
            EvidenceItem,
            ResearchBrief,
            render_research_brief_markdown,
        )

        # 1) 校验 MAINSTREAM_BENCHMARK_POOL 11 只中港美主流指数完整性
        self.assertEqual(11, len(MAINSTREAM_BENCHMARK_POOL))
        sids = [item["series_id"] for item in MAINSTREAM_BENCHMARK_POOL]
        codes = [item["code"] for item in MAINSTREAM_BENCHMARK_POOL]
        self.assertEqual(11, len(set(sids)))
        self.assertEqual(11, len(set(codes)))
        self.assertTrue(all(s.startswith("etf:") for s in sids))
        mkt_counts: Dict[str, int] = {}
        for item in MAINSTREAM_BENCHMARK_POOL:
            mkt_counts[item["market"]] = mkt_counts.get(item["market"], 0) + 1
        self.assertEqual({"A股": 7, "港股": 2, "美股": 2}, mkt_counts)
        self.assertTrue(
            {"510300", "512890", "159915", "588000", "510500", "512100", "563300", "159920", "513180", "513500", "513100"}
            == set(codes)
        )

        # 2) 校验 config/classic_books.json 评分门禁（豆瓣 >= 8.0 或 Goodreads >= 4.0）与跨周期硬约束
        books_path = PROJECT_ROOT / "config" / "classic_books.json"
        self.assertTrue(books_path.is_file())
        books_cfg = json.loads(books_path.read_text(encoding="utf-8"))
        books = books_cfg.get("books") or []
        self.assertEqual(12, len(books))
        seen_book_ids = set()
        for b in books:
            for req_key in ("book_id", "title", "author", "rating_source", "rating", "min_cycle_years", "domains", "testable_modules", "status"):
                self.assertIn(req_key, b)
            self.assertNotIn(b["book_id"], seen_book_ids)
            seen_book_ids.add(b["book_id"])
            src = str(b["rating_source"])
            rating = float(b["rating"])
            if src == "豆瓣":
                self.assertGreaterEqual(rating, 8.0, f"{b['title']} 豆瓣评分低于 8.0")
            elif src == "Goodreads":
                self.assertGreaterEqual(rating, 4.0, f"{b['title']} Goodreads 评分低于 4.0")
            else:
                self.fail(f"{b['title']} 使用了未受支持的评分源: {src}")
            self.assertGreaterEqual(int(b["min_cycle_years"]), 10, f"{b['title']} 周期不足 10 年")
            self.assertGreaterEqual(len(b["testable_modules"]), 2)

        # 3) 构造 100% 离线 11 指数 + 短融供给器（含短样本 563300 与缺失 510500 验证 fail-closed）
        full_dates = pd.bdate_range("2020-01-02", "2026-12-30")
        n_full = len(full_dates)
        t_full = np.linspace(0, 1, n_full)
        short_dates = pd.bdate_range("2024-06-03", "2026-12-30")
        t_short = np.linspace(0, 1, len(short_dates))

        # 典型深度熊市+反弹波形：10M 均线显著增厚并压回撤（触发 高度适配(增厚+降波)）
        def _bear_wave(scale: float = 1.0) -> np.ndarray:
            return scale * np.piecewise(
                t_full,
                [t_full < 0.25, (t_full >= 0.25) & (t_full < 0.70), t_full >= 0.70],
                [
                    lambda x: 1.0 + 1.6 * x,
                    lambda x: 1.4 * np.exp(-2.1 * (x - 0.25)),
                    lambda x: 1.4 * np.exp(-2.1 * 0.45) * np.exp(1.4 * (x - 0.70)),
                ],
            )

        # 典型单边慢牛带微幅锯齿：10M 均线反跑输
        slow_bull = 2.0 * np.exp(0.85 * t_full + 0.05 * np.sin(24 * np.pi * t_full))
        cash_vals = 100.0 * np.exp(0.02 * (n_full / 252.0) * t_full)

        frames: Dict[str, pd.DataFrame] = {
            "etf:511360": pd.DataFrame({"date": full_dates, "value": cash_vals}),
            "etf:513500": pd.DataFrame({"date": full_dates, "value": slow_bull}),
            "etf:513100": pd.DataFrame({"date": full_dates, "value": slow_bull * 1.1}),
            "etf:512890": pd.DataFrame({"date": full_dates, "value": 1.0 * np.exp(0.55 * t_full + 0.04 * np.sin(22 * np.pi * t_full))}),
            "etf:513180": pd.DataFrame({"date": full_dates, "value": _bear_wave(1.0)}),
            "etf:159915": pd.DataFrame({"date": full_dates, "value": _bear_wave(1.2)}),
            "etf:588000": pd.DataFrame({"date": full_dates, "value": _bear_wave(0.95)}),
            "etf:159920": pd.DataFrame({"date": full_dates, "value": _bear_wave(1.1)}),
            "etf:512100": pd.DataFrame({"date": full_dates, "value": _bear_wave(1.05)}),
            "etf:510300": pd.DataFrame({"date": full_dates, "value": 3.0 * np.exp(0.15 * t_full + 0.12 * np.sin(10 * np.pi * t_full))}),
            "etf:563300": pd.DataFrame({"date": short_dates, "value": 1.0 * np.exp(0.25 * t_short + 0.15 * np.sin(6 * np.pi * t_short))}),
            # 故意省略 etf:510500 验证 fail-closed 标记 DATA_UNAVAILABLE
            "etf:562500": pd.DataFrame({"date": full_dates, "value": _bear_wave(0.85)}),
            "etf:560860": pd.DataFrame({"date": full_dates, "value": _bear_wave(1.3)}),
        }

        class _PoolOfflineProvider(FakeSeriesProvider):
            def load_series(self, series_id: str, adjust: str = "hfq") -> DataResult:
                df = frames.get(series_id)
                if df is None:
                    return DataResult.failed("DATA_UNAVAILABLE", source="offline_pool_mock")
                return DataResult.ok({"df": df.copy(), "currency": "CNY"}, source="offline_pool_mock(hfq)")

        pool_provider = _PoolOfflineProvider()
        sample_brief = ResearchBrief(
            brief_id="br_pool_10m",
            article_id="art_pool_10m_01",
            thesis_id="th_pool_10m_01",
            as_of="2026-12-30",
            title="10个月均线趋势跟踪跨市场测试",
            source_key="classic_book_study",
            direction="HEDGE",
            horizon="EVERGREEN",
            primary_asset="etf:513180",
            verdict="WARN",
            evidence=[
                EvidenceItem("etf:513180", "latest", 0.9, "2026-12-30", "offline_pool_mock", "CNY", "OK"),
                EvidenceItem("etf:513500", "latest", 4.5, "2026-12-30", "offline_pool_mock", "CNY", "OK"),
            ],
        )

        out_dir = self.tmp_dir / "pool_11_briefs"
        study = run_counterfactual_backtest_and_chart(
            sample_brief,
            pool_provider,
            as_of="2026-12-30",
            output_dir=out_dir,
            chart_mode="trend_10m",
            generate_chart=True,
            held_codes=("513180", "562500"),
            satellite_codes=("513180", "562500", "560860", "159217"),
            core_codes=("510300", "512890", "513500"),
        )
        self.assertEqual("OK", study["status"])
        self.assertEqual(11, study["benchmark_total_count"])
        self.assertEqual(10, study["benchmark_ok_count"])
        self.assertEqual(11, len(study["benchmark_pool_rows"]))

        by_code = {r["code"]: r for r in study["benchmark_pool_rows"]}
        # 缺数指数严格 fail-closed
        self.assertEqual("DATA_UNAVAILABLE", by_code["510500"]["status"])
        # 短样本指数严格标注 样本偏短(参考) 且月数 < 36
        self.assertEqual("OK", by_code["563300"]["status"])
        self.assertLess(by_code["563300"]["months"], MIN_FULL_SAMPLE_MONTHS)
        self.assertEqual("样本偏短(参考)", by_code["563300"]["fit_rating"])
        # 未持仓高适配候选指数（如 588000 / 159920 / 159915）必须进入 discovery_candidates
        cand_codes = {c["code"] for c in study["discovery_candidates"]}
        self.assertTrue({"588000", "159920"}.issubset(cand_codes))
        self.assertNotIn("513180", cand_codes)  # 已在卫星池，不重复作为候选发现

        # PNG 图非空落盘
        png_path = Path(study["chart_abs_path"])
        self.assertTrue(png_path.is_file())
        self.assertGreater(png_path.stat().st_size, 20_000)

        # Markdown 渲染包含 4.1 / 4.2 / 4.3 与候选适配指数高亮块
        sample_brief.counterfactual_study = study
        thesis = extract_thesis_card(
            CanonicalArticle(
                article_id="art_pool_10m_01",
                source_key="classic_book_study",
                channel_type="ai_scout",
                source_tier="A",
                title=sample_brief.title,
                plain_text="月频10个月均线趋势跟踪测试。",
            ),
            entity_dict=self.entity_dict,
        )
        md = render_research_brief_markdown(sample_brief, thesis)
        self.assertIn("### 4.1 我的关联标的实测", md)
        self.assertIn("### 4.2 11 大中港美主流指数横评发现", md)
        self.assertIn("候选适配指数发现", md)
        self.assertIn("DATA_UNAVAILABLE", md)
        self.assertIn("### 4.3 对比图", md)
        self.assertIn("![反方实测对比图](charts/art_pool_10m_01_counterfactual.png)", md)

        # 4) 通用 asset_compare 模式也生成 11 大主流指数近 1Y/5Y 全收益与回撤对照（短样本 5Y 标 None / 缺数标 DATA_UNAVAILABLE）
        gen_brief = ResearchBrief(
            brief_id="br_pool_gen",
            article_id="art_pool_gen_01",
            thesis_id="th_pool_gen_01",
            as_of="2026-12-30",
            title="宽基股债配置长期复利对照",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="LONG",
            primary_asset="etf:513500",
            verdict="VERIFIED_PASS",
            evidence=[
                EvidenceItem("etf:513500", "latest", 4.5, "2026-12-30", "offline_pool_mock", "CNY", "OK"),
                EvidenceItem("etf:511360", "latest", 114.0, "2026-12-30", "offline_pool_mock", "CNY", "OK"),
            ],
        )
        gen_study = run_counterfactual_backtest_and_chart(
            gen_brief,
            pool_provider,
            as_of="2026-12-30",
            output_dir=out_dir,
            chart_mode="asset_compare",
            generate_chart=False,
            held_codes=("513180",),
            satellite_codes=("513180",),
            core_codes=("510300", "512890", "513500"),
        )
        self.assertEqual("OK", gen_study["status"])
        self.assertEqual(11, len(gen_study["benchmark_pool_rows"]))
        gen_by_code = {r["code"]: r for r in gen_study["benchmark_pool_rows"]}
        self.assertEqual("DATA_UNAVAILABLE", gen_by_code["510500"]["status"])
        # 563300 仅 2024-06 起，不足 5Y，必须 fail-closed 标 None 而非造假
        self.assertIsNotNone(gen_by_code["563300"]["return_1y_pct"])
        self.assertIsNone(gen_by_code["563300"]["return_5y_pct"])
        self.assertIsNotNone(gen_by_code["513500"]["return_5y_pct"])
        gen_brief.counterfactual_study = gen_study
        gen_md = render_research_brief_markdown(gen_brief, thesis)
        self.assertIn("### 4.2 11 大中港美主流指数横评发现", gen_md)
        self.assertIn("近5Y 全收益 / MDD", gen_md)

    def test_rebalance_portfolio_mode_and_multi_asset_cross_market_offline(self) -> None:
        """离线单测：校验 rebalance_portfolio 路由、买入持有/年度/±5%阈值再平衡计算、11指数+6跨市场组合横评、PNG落盘与Markdown渲染。"""
        import numpy as np
        import pandas as pd
        from research_loop.brief_charts import (
            MIN_FULL_SAMPLE_MONTHS,
            _detect_chart_mode,
            _simulate_rebalance_portfolio,
            _to_monthly_last,
            run_counterfactual_backtest_and_chart,
        )
        from research_loop.stage2_verify import (
            EvidenceItem,
            ResearchBrief,
            render_research_brief_markdown,
        )

        # 1) 路由关键字测试
        for kw_title in (
            "《有效资产管理》拆解：股债固定比例与再平衡",
            "风险平价与跨市场分散实证",
            "资产配置核心框架",
            "固定比例股债比例长期研究",
        ):
            self.assertEqual("rebalance_portfolio", _detect_chart_mode({"title": kw_title}), msg=kw_title)
        self.assertEqual("trend_10m", _detect_chart_mode({"title": "10个月均线趋势跟踪策略"}))
        self.assertEqual("asset_compare", _detect_chart_mode({"title": "红利与黄金走势观察"}))

        # 2) 确定性合成数据（67+ 月）验证买入持有 vs 年度 vs ±5% 阈值再平衡数学行为
        full_dates = pd.bdate_range("2020-09-01", "2026-12-30")
        n_full = len(full_dates)
        t_full = np.linspace(0, 1, n_full)
        hk_dates = pd.bdate_range("2021-05-03", "2026-12-30")
        t_hk = np.linspace(0, 1, len(hk_dates))
        short_dates = pd.bdate_range("2024-06-03", "2026-12-30")
        t_short = np.linspace(0, 1, len(short_dates))

        bond_vals = 100.0 * np.exp(0.02 * (n_full / 252.0) * t_full)
        # 强烈均值回归震荡波（±5% 阈值再平衡应产生正向超额红利）
        osc_vals = 1.0 * np.exp(0.05 * t_full + 0.42 * np.sin(8 * np.pi * t_full))
        # 单边慢牛（买入持有收益高于再平衡，但再平衡稳定控制仓位）
        bull_vals = 2.0 * np.exp(0.72 * t_full + 0.05 * np.sin(10 * np.pi * t_full))
        # 单边深熊（恒生科技反例：机械再平衡频繁逆向补仓导致收益更差、回撤恶化）
        crash_vals = 1.0 * np.exp(-0.95 * t_hk + 0.14 * np.sin(12 * np.pi * t_hk))

        # 直接核验 _simulate_rebalance_portfolio：震荡市产生正红利，单边深熊产生负超额且触发多次再平衡
        m_bond = _to_monthly_last(pd.DataFrame({"date": full_dates, "value": bond_vals}))
        m_osc = _to_monthly_last(pd.DataFrame({"date": full_dates, "value": osc_vals}))
        s_bond = pd.Series(m_bond["value"].to_numpy(dtype=float), index=m_bond["ym"])
        d_bond = pd.Series(m_bond["date"].to_numpy(), index=m_bond["ym"])
        s_osc = pd.Series(m_osc["value"].to_numpy(dtype=float), index=m_osc["ym"])
        d_osc = pd.Series(m_osc["date"].to_numpy(), index=m_osc["ym"])

        sim_osc = _simulate_rebalance_portfolio(
            [("etf:511360", s_bond, d_bond), ("etf:588000", s_osc, d_osc)],
            [0.45, 0.55],
            band=0.05,
        )
        self.assertIsNotNone(sim_osc)
        assert sim_osc is not None
        self.assertEqual(0, sim_osc["buy_hold"]["rebalance_count"])
        self.assertGreaterEqual(sim_osc["annual"]["rebalance_count"], 5)
        self.assertGreater(sim_osc["threshold_5pct"]["rebalance_count"], 0)
        self.assertGreater(sim_osc["threshold_5pct"]["cagr_pct"], sim_osc["buy_hold"]["cagr_pct"])

        # 3) 完整离线供给器（11 指数 + 短融 + 欧日/黄金，故意省略 513030 验证部分可达优雅降级）
        frames: Dict[str, pd.DataFrame] = {
            "etf:511360": pd.DataFrame({"date": full_dates, "value": bond_vals}),
            "etf:510300": pd.DataFrame({"date": full_dates, "value": 3.0 * np.exp(0.08 * t_full + 0.15 * np.sin(6 * np.pi * t_full))}),
            "etf:512890": pd.DataFrame({"date": full_dates, "value": 1.5 * np.exp(0.55 * t_full + 0.04 * np.cos(8 * np.pi * t_full))}),
            "etf:159915": pd.DataFrame({"date": full_dates, "value": osc_vals * 1.1}),
            "etf:588000": pd.DataFrame({"date": full_dates, "value": osc_vals}),
            "etf:510500": pd.DataFrame({"date": full_dates, "value": 2.0 * np.exp(0.18 * t_full + 0.22 * np.sin(7 * np.pi * t_full))}),
            "etf:512100": pd.DataFrame({"date": full_dates, "value": 1.8 * np.exp(0.12 * t_full + 0.28 * np.cos(7 * np.pi * t_full))}),
            "etf:563300": pd.DataFrame({"date": short_dates, "value": 1.0 * np.exp(0.20 * t_short + 0.18 * np.sin(5 * np.pi * t_short))}),
            "etf:159920": pd.DataFrame({"date": full_dates, "value": 1.2 * np.exp(0.06 * t_full + 0.19 * np.sin(6 * np.pi * t_full + 0.3))}),
            "etf:513180": pd.DataFrame({"date": hk_dates, "value": crash_vals}),
            "etf:513500": pd.DataFrame({"date": full_dates, "value": bull_vals}),
            "etf:513100": pd.DataFrame({"date": full_dates, "value": 2.0 * np.exp(0.85 * t_full + 0.10 * np.sin(10 * np.pi * t_full))}),
            "etf:518880": pd.DataFrame({"date": full_dates, "value": 3.5 * np.exp(0.65 * t_full + 0.08 * np.cos(5 * np.pi * t_full))}),
            "etf:513520": pd.DataFrame({"date": full_dates, "value": 1.1 * np.exp(0.50 * t_full + 0.09 * np.sin(9 * np.pi * t_full))}),
            # 故意省略 etf:513030 验证全球扩展组自动用可达的 513520+518880 并如实标注 513030 DATA_UNAVAILABLE
        }

        class _RebOfflineProvider(FakeSeriesProvider):
            def load_series(self, series_id: str, adjust: str = "hfq") -> DataResult:
                df = frames.get(series_id)
                if df is None:
                    return DataResult.failed("DATA_UNAVAILABLE", source="offline_reb_mock")
                return DataResult.ok({"df": df.copy(), "currency": "CNY"}, source="offline_reb_mock(hfq)")

        reb_brief = ResearchBrief(
            brief_id="br_reb_01",
            article_id="art_reb_portfolio_01",
            thesis_id="th_reb_01",
            as_of="2026-12-30",
            title="《有效资产管理》拆解：股债固定比例底仓与阈值再平衡策略",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:513500",
            verdict="VETO",
            evidence=[
                EvidenceItem("etf:513500", "latest", 4.5, "2026-12-30", "offline_reb_mock", "CNY", "OK"),
                EvidenceItem("etf:511360", "latest", 114.0, "2026-12-30", "offline_reb_mock", "CNY", "OK"),
            ],
        )

        out_dir = self.tmp_dir / "reb_briefs"
        study = run_counterfactual_backtest_and_chart(
            reb_brief,
            _RebOfflineProvider(),
            as_of="2026-12-30",
            output_dir=out_dir,
            chart_mode="auto",
            generate_chart=True,
            held_codes=("513180", "159915"),
            satellite_codes=("513180",),
            core_codes=("510300", "512890", "513500"),
        )
        self.assertEqual("OK", study["status"])
        self.assertEqual("rebalance_portfolio", study["mode"])

        # 实验 A：11 只 mainstream 指数全部融入 45/55 股债组合
        single_rows = study["portfolio_single_index_rows"]
        self.assertEqual(11, len(single_rows))
        single_by_code = {r["code"]: r for r in single_rows}
        self.assertEqual("样本偏短(参考)", single_by_code["563300"]["fit_rating"])
        self.assertLess(single_by_code["563300"]["months"], MIN_FULL_SAMPLE_MONTHS)
        self.assertGreater(single_by_code["588000"]["excess_cagr_pct"], 0.0)
        self.assertIn("单边失血", single_by_code["513180"]["fit_rating"])
        self.assertLess(single_by_code["513180"]["band_cagr_pct"], 0.0)

        # 实验 B：6 大跨市场多资产组合严格同窗对齐
        multi_rows = study["multi_asset_portfolio_rows"]
        self.assertEqual(6, len(multi_rows))
        ok_multi = [r for r in multi_rows if r["status"] == "OK"]
        self.assertEqual(6, len(ok_multi))
        windows = {(r["sample_start"], r["sample_end"], r["months"]) for r in ok_multi}
        self.assertEqual(1, len(windows))  # 全部 6 组严格同窗！
        multi_by_id = {r["portfolio_id"]: r for r in ok_multi}
        self.assertIn("159920", multi_by_id["add_hsi"]["equity_codes"])
        self.assertIn("518880", multi_by_id["global_diversified"]["equity_codes"])
        self.assertIn("513520", multi_by_id["global_diversified"]["equity_codes"])
        self.assertNotIn("513030", multi_by_id["global_diversified"]["equity_codes"])
        # global_assets_probe 如实标注 513030 DATA_UNAVAILABLE
        probe_by_code = {p["code"]: p for p in study["global_assets_probe"]}
        self.assertEqual("OK", probe_by_code["518880"]["status"])
        self.assertEqual("OK", probe_by_code["513520"]["status"])
        self.assertEqual("DATA_UNAVAILABLE", probe_by_code["513030"]["status"])

        # PNG 落盘非空
        png_path = Path(study["chart_abs_path"])
        self.assertTrue(png_path.is_file())
        self.assertGreater(png_path.stat().st_size, 20_000)

        # Stage 2 Markdown 渲染验证 4.1 / 4.2 / 4.3
        reb_brief.counterfactual_study = study
        thesis = extract_thesis_card(
            CanonicalArticle(
                article_id="art_reb_portfolio_01",
                source_key="classic_book_study",
                channel_type="ai_scout",
                source_tier="A",
                title=reb_brief.title,
                plain_text="股债固定比例底仓与阈值再平衡策略实测。",
            ),
            entity_dict=self.entity_dict,
        )
        md = render_research_brief_markdown(reb_brief, thesis)
        self.assertIn("### 4.1 12+ 年长周期股债配比效率前沿扫描", md)
        self.assertIn("### 4.2 12+ 年长周期原书模型本土复刻 PK", md)
        self.assertIn("### 4.3 11 大主流指数融入「45%", md)
        self.assertIn("### 4.4 短上市标的补充对比窗（含红利低波/日经/恒生科技，SHORT_SAMPLE_WARN 隔离）", md)
        self.assertIn("### 4.5 组合策略实测对比图", md)
        self.assertIn("![组合策略实测对比图](charts/art_reb_portfolio_01_counterfactual.png)", md)
        self.assertIn("`513030` 德国DAX(`DATA_UNAVAILABLE`)", md)

    def test_long_horizon_allocation_frontier_and_book_model_portfolios_offline(self) -> None:
        """离线单测：校验 511010 长周期锚、>=120 月效率前沿(0%~80%债+极端熊市压力)、5 大原书模型复刻与短样本隔离。"""
        import numpy as np
        import pandas as pd
        from research_loop.brief_charts import (
            DEFAULT_LONG_HORIZON_BOND_SERIES_ID,
            FRONTIER_BOND_WEIGHTS,
            MIN_LONG_HORIZON_MONTHS,
            run_counterfactual_backtest_and_chart,
        )
        from research_loop.stage2_verify import (
            EvidenceItem,
            ResearchBrief,
            render_research_brief_markdown,
        )

        # 构造 13.8 年（2013-03 ~ 2026-12）长周期合成序列 + 晚上市短样本标的（511360/512890/513180/513520/563300）
        long_dates = pd.bdate_range("2013-03-25", "2026-12-30")
        t_long = np.linspace(0, 1, len(long_dates))
        dax_dates = pd.bdate_range("2014-09-05", "2026-12-30")
        t_dax = np.linspace(0, 1, len(dax_dates))
        hlv_dates = pd.bdate_range("2019-01-18", "2026-12-30")
        t_hlv = np.linspace(0, 1, len(hlv_dates))
        nky_dates = pd.bdate_range("2019-06-25", "2026-12-30")
        t_nky = np.linspace(0, 1, len(nky_dates))
        cash_dates = pd.bdate_range("2020-09-25", "2026-12-30")
        t_cash = np.linspace(0, 1, len(cash_dates))
        hk_dates = pd.bdate_range("2021-05-25", "2026-12-30")
        t_hk = np.linspace(0, 1, len(hk_dates))
        c2000_dates = pd.bdate_range("2023-09-14", "2026-12-30")
        t_c2000 = np.linspace(0, 1, len(c2000_dates))

        # 模拟跨越 2015 / 2018 / 2022 波动的长周期走势
        bond_5y = 100.0 * np.exp(0.032 * (len(long_dates) / 252.0) * t_long + 0.008 * np.sin(8 * np.pi * t_long))
        cash_short = 100.0 * np.exp(0.018 * (len(cash_dates) / 252.0) * t_cash)
        cn300 = 3.0 * np.exp(0.45 * t_long + 0.25 * np.sin(6 * np.pi * t_long))
        cn500 = 2.0 * np.exp(0.55 * t_long + 0.32 * np.sin(7 * np.pi * t_long))
        cyb = 1.5 * np.exp(0.65 * t_long + 0.38 * np.sin(7 * np.pi * t_long))
        hsi = 1.2 * np.exp(0.25 * t_long + 0.22 * np.cos(6 * np.pi * t_long))
        spx = 2.0 * np.exp(1.15 * t_long + 0.09 * np.sin(10 * np.pi * t_long))
        ndx = 2.0 * np.exp(1.45 * t_long + 0.14 * np.sin(10 * np.pi * t_long))
        gold = 2.5 * np.exp(0.95 * t_long + 0.10 * np.cos(5 * np.pi * t_long))
        dax = 1.0 * np.exp(0.70 * t_dax + 0.14 * np.sin(8 * np.pi * t_dax))

        frames: Dict[str, pd.DataFrame] = {
            "etf:511010": pd.DataFrame({"date": long_dates, "value": bond_5y}),
            "etf:511360": pd.DataFrame({"date": cash_dates, "value": cash_short}),
            "etf:510300": pd.DataFrame({"date": long_dates, "value": cn300}),
            "etf:510500": pd.DataFrame({"date": long_dates, "value": cn500}),
            "etf:159915": pd.DataFrame({"date": long_dates, "value": cyb}),
            "etf:512100": pd.DataFrame({"date": dax_dates, "value": 1.8 * np.exp(0.30 * t_dax + 0.28 * np.cos(7 * np.pi * t_dax))}),
            "etf:159920": pd.DataFrame({"date": long_dates, "value": hsi}),
            "etf:513500": pd.DataFrame({"date": long_dates, "value": spx}),
            "etf:513100": pd.DataFrame({"date": long_dates, "value": ndx}),
            "etf:513030": pd.DataFrame({"date": dax_dates, "value": dax}),
            "etf:518880": pd.DataFrame({"date": long_dates, "value": gold}),
            "etf:512890": pd.DataFrame({"date": hlv_dates, "value": 1.5 * np.exp(0.60 * t_hlv + 0.05 * np.sin(8 * np.pi * t_hlv))}),
            "etf:588000": pd.DataFrame({"date": cash_dates, "value": 1.0 * np.exp(0.08 * t_cash + 0.35 * np.sin(6 * np.pi * t_cash))}),
            "etf:513180": pd.DataFrame({"date": hk_dates, "value": 1.0 * np.exp(-0.85 * t_hk + 0.12 * np.sin(10 * np.pi * t_hk))}),
            "etf:513520": pd.DataFrame({"date": nky_dates, "value": 1.0 * np.exp(0.55 * t_nky + 0.08 * np.sin(8 * np.pi * t_nky))}),
            "etf:563300": pd.DataFrame({"date": c2000_dates, "value": 1.0 * np.exp(0.25 * t_c2000 + 0.18 * np.sin(5 * np.pi * t_c2000))}),
        }

        class _LongHorizonProvider(FakeSeriesProvider):
            def load_series(self, series_id: str, adjust: str = "hfq") -> DataResult:
                df = frames.get(series_id)
                if df is None:
                    return DataResult.failed("DATA_UNAVAILABLE", source="offline_long_mock")
                return DataResult.ok({"df": df.copy(), "currency": "CNY"}, source="offline_long_mock(hfq)")

        brief = ResearchBrief(
            brief_id="br_long_12y",
            article_id="art_long_12y_01",
            thesis_id="th_long_12y_01",
            as_of="2026-12-30",
            title="《有效资产管理》长周期效率前沿与原书模型复刻离线测试",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:513500",
            verdict="WARN",
            executable_rules=[
                "【原书核心策略规则】按痛感线确定固定股债配比并执行 ±5% 阈值再平衡。",
                "【中国本土化移植约束】美股 QDII 触发 R-002 >5% 严禁场内追高，CN10Y 低位以短融停泊。",
            ],
            evidence=[
                EvidenceItem("etf:511010", "latest", 145.0, "2026-12-30", "offline_long_mock", "CNY", "OK"),
                EvidenceItem("etf:513500", "latest", 5.1, "2026-12-30", "offline_long_mock", "CNY", "OK"),
            ],
        )

        out_dir = self.tmp_dir / "long_12y_briefs"
        study = run_counterfactual_backtest_and_chart(
            brief,
            _LongHorizonProvider(),
            as_of="2026-12-30",
            output_dir=out_dir,
            chart_mode="rebalance_portfolio",
            generate_chart=True,
            held_codes=("513180",),
            satellite_codes=("513180",),
            core_codes=("510300", "512890", "513500"),
        )
        self.assertEqual("OK", study["status"])
        self.assertEqual(DEFAULT_LONG_HORIZON_BOND_SERIES_ID, study["bond_series_id"])
        self.assertGreaterEqual(study["primary_window_months"], MIN_LONG_HORIZON_MONTHS)

        # 1) 补测 A：效率前沿 6 档（0%/20%/40%/45%/60%/80%）全部 >=120 月且压力回撤精确匹配 -50%*(1-bw)
        frontier = study["allocation_frontier_rows"]
        self.assertEqual(len(FRONTIER_BOND_WEIGHTS), len(frontier))
        self.assertEqual([0, 20, 40, 45, 60, 80], [r["bond_weight_pct"] for r in frontier])
        for r in frontier:
            self.assertGreaterEqual(r["months"], MIN_LONG_HORIZON_MONTHS)
            self.assertFalse(r["short_sample_warn"])
            expected_stress = round(-50.0 * (1.0 - r["bond_weight_pct"] / 100.0), 1)
            self.assertAlmostEqual(expected_stress, r["stress_bear_mdd_pct"], places=1)
        # 固收比例从 0% 提到 80%，组合实测回撤幅度显著收敛
        self.assertLess(abs(frontier[-1]["band_mdd_pct"]), abs(frontier[0]["band_mdd_pct"]))

        # 2) 补测 B：5 大原书模型严格同窗且 >=120 月（绝不被 511360/513180 截断成 67 月！）
        book_models = study["book_model_portfolios"]
        self.assertEqual(5, len(book_models))
        self.assertTrue(all(r["status"] == "OK" for r in book_models))
        bm_ids = [r["portfolio_id"] for r in book_models]
        self.assertEqual(
            ["bernstein_coward", "bernstein_lazy4", "simple_cn_us_45_55", "pure_cn_45_55", "pure_us_45_55"],
            bm_ids,
        )
        bm_windows = {(r["sample_start"], r["sample_end"], r["months"]) for r in book_models}
        self.assertEqual(1, len(bm_windows))
        self.assertGreaterEqual(book_models[0]["months"], 140)
        self.assertFalse(book_models[0]["short_sample_warn"])

        # 3) 实验 C：11 大指数在 511010 锚下，长历史标的 >=120 月，晚上市标的显式标 SHORT_SAMPLE_WARN
        single_by_code = {r["code"]: r for r in study["portfolio_single_index_rows"]}
        for long_code in ("510300", "159915", "510500", "159920", "513500", "513100", "512100"):
            self.assertGreaterEqual(single_by_code[long_code]["months"], MIN_LONG_HORIZON_MONTHS, msg=long_code)
            self.assertFalse(single_by_code[long_code]["short_sample_warn"], msg=long_code)
        for short_code in ("512890", "588000", "513180", "563300"):
            self.assertLess(single_by_code[short_code]["months"], MIN_LONG_HORIZON_MONTHS, msg=short_code)
            self.assertTrue(single_by_code[short_code]["short_sample_warn"], msg=short_code)

        # 4) 短上市补充窗严格隔离
        supp_rows = study["short_window_supplement_rows"]
        self.assertEqual(6, len(supp_rows))
        self.assertTrue(all(r["window_role"] == "SHORT_SAMPLE_SUPPLEMENT" for r in supp_rows))
        self.assertTrue(all(r["short_sample_warn"] for r in supp_rows))

        # 5) 双联高清对比图真实生成且非空
        png_path = Path(study["chart_abs_path"])
        self.assertTrue(png_path.is_file())
        self.assertGreater(png_path.stat().st_size, 20_000)

        # 6) Markdown 渲染 4.1 ~ 4.5 齐全
        brief.counterfactual_study = study
        thesis = extract_thesis_card(
            CanonicalArticle(
                article_id="art_long_12y_01",
                source_key="classic_book_study",
                channel_type="ai_scout",
                source_tier="A",
                title=brief.title,
                plain_text="股债效率前沿与胆小鬼、懒人四资产组合 12 年长周期实证。",
            ),
            entity_dict=self.entity_dict,
        )
        md = render_research_brief_markdown(brief, thesis)
        self.assertIn("4.1 12+ 年长周期股债配比效率前沿扫描", md)
        self.assertIn("4.2 12+ 年长周期原书模型本土复刻 PK", md)
        self.assertIn("4.3 11 大主流指数融入「45%5年国债(511010)+55%单指数」", md)
        self.assertIn("4.4 短上市标的补充对比窗", md)
        self.assertIn("SHORT_SAMPLE_WARN", md)

    def test_brief_linter_all_six_rules_pass_fail_and_strict_cli(self) -> None:
        """离线单测：覆盖 brief_linter.py LINT-01~LINT-08 全部 8 条门禁的 PASS/FAIL 分支与 --strict-lint CLI。"""
        from research_loop.brief_linter import lint_research_brief
        from research_loop.stage2_verify import (
            EvidenceItem,
            GuardrailCheck,
            ResearchBrief,
            SpecProbeResult,
        )
        from scripts import scout_ingest_to_feishu

        # 准备一个合法 PNG 占位文件供 LINT-05 require_chart=True 校验
        valid_png = self.tmp_dir / "valid_chart.png"
        valid_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 1024)

        good_brief = ResearchBrief(
            brief_id="br_lint_ok",
            article_id="art_lint_ok",
            thesis_id="th_lint_ok",
            as_of="2026-12-31",
            title="《有效资产管理》拆解：股债固定比例底仓与阈值再平衡策略",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:513500",
            verdict="VETO",
            llm_redteam_status="AGENT_NATIVE_REDTEAM",
            executable_rules=[
                "【原书核心策略规则】按最大可承受回撤痛感线确定 40%~45% 固收比例并执行 ±5% 阈值再平衡。",
                "【中国本土化移植约束】美股 QDII(513500) 溢价 >5% 触发 R-002 严禁追高，低利率下默认停泊短融 511360。",
            ],
            evidence=[
                EvidenceItem("etf:511010", "latest", 147.4, "2026-12-30", "mock", "CNY", "OK"),
                EvidenceItem("etf:513030", "return_5y", None, None, "mock", "CNY", "DATA_UNAVAILABLE", "missing"),
            ],
            qdii_check={
                "triggered": True,
                "status": "VETO",
                "items": [{"code": "513500", "premium_pct": 10.19, "static_premium_pct": 10.19, "verdict": "VETO"}],
            },
            guardrails=[GuardrailCheck("R-002", "QDII溢价铁律", "VETO", "溢价 >5%")],
            spec_probe=SpecProbeResult(applicable=False),
            counterfactual_study={
                "status": "OK",
                "mode": "rebalance_portfolio",
                "allocation_frontier_rows": [
                    {
                        "status": "OK",
                        "bond_weight_pct": 45,
                        "equity_weight_pct": 55.0,
                        "commodity_weight_pct": 0.0,
                        "months": 147,
                        "short_sample_warn": False,
                        "band_cagr_pct": 5.51,
                        "asset_class_breakdown": {
                            "bond_pct": 45.0,
                            "equity_pct": 55.0,
                            "commodity_pct": 0.0,
                            "total_pct": 100.0,
                            "summary": "真固收 45% + 纯权益 55% + 商品/黄金 0% = 100%",
                        },
                        "holdings_breakdown": [
                            {"series_id": "etf:511010", "code": "511010", "name": "5年国债", "asset_class": "bond", "weight_pct": 45.0},
                            {"series_id": "etf:510300", "code": "510300", "name": "沪深300", "asset_class": "equity", "weight_pct": 27.5},
                            {"series_id": "etf:513500", "code": "513500", "name": "标普500", "asset_class": "equity", "weight_pct": 27.5},
                        ],
                    }
                ],
                "book_model_portfolios": [
                    {
                        "status": "OK",
                        "portfolio_id": "bernstein_coward",
                        "name": "原书胆小鬼复刻（40%债/55%纯股/5%黄金）",
                        "short_name": "胆小鬼(40/55/5)",
                        "months": 147,
                        "short_sample_warn": False,
                        "band_cagr_pct": 6.58,
                        "asset_class_breakdown": {
                            "bond_pct": 40.0,
                            "equity_pct": 55.0,
                            "commodity_pct": 5.0,
                            "total_pct": 100.0,
                            "summary": "真固收 40% + 纯权益 55% + 商品/黄金 5% = 100%",
                        },
                        "holdings_breakdown": [
                            {"series_id": "etf:511010", "code": "511010", "name": "5年国债", "asset_class": "bond", "weight_pct": 40.0},
                            {"series_id": "etf:513500", "code": "513500", "name": "标普500", "asset_class": "equity", "weight_pct": 55.0},
                            {"series_id": "etf:518880", "code": "518880", "name": "黄金ETF", "asset_class": "commodity", "weight_pct": 5.0},
                        ],
                    }
                ],
                "regime_breakdown_rows": [
                    {
                        "status": "OK",
                        "regime_id": "regime_2008_gfc",
                        "regime_name": "2008全球危机",
                        "period_start": "2007-10",
                        "period_end": "2009-02",
                        "months": 16,
                        "portfolios": [{"portfolio_id": "bernstein_coward", "short_name": "胆小鬼", "cagr_pct": -20.7, "mdd_pct": -30.8}],
                    },
                    {
                        "status": "OK",
                        "regime_id": "regime_2022_2026",
                        "regime_name": "高息分化",
                        "period_start": "2022-01",
                        "period_end": "2026-12",
                        "months": 60,
                        "portfolios": [{"portfolio_id": "bernstein_coward", "short_name": "胆小鬼", "cagr_pct": 5.5, "mdd_pct": -11.4}],
                    },
                ],
                "rolling_5y_stats": [
                    {
                        "status": "OK",
                        "portfolio_id": "bernstein_coward",
                        "short_name": "胆小鬼(40/55/5)",
                        "window_count": 205,
                        "median_cagr_pct": 8.0,
                        "p25_cagr_pct": 6.9,
                        "p75_cagr_pct": 9.5,
                        "min_cagr_pct": 1.38,
                        "max_cagr_pct": 15.35,
                        "positive_win_rate_pct": 100.0,
                    },
                    {
                        "status": "OK",
                        "portfolio_id": "bench_hs300_tr",
                        "short_name": "100%沪深300TR",
                        "window_count": 205,
                        "median_cagr_pct": 4.76,
                        "p25_cagr_pct": 1.25,
                        "p75_cagr_pct": 11.26,
                        "min_cagr_pct": -15.83,
                        "max_cagr_pct": 32.22,
                        "positive_win_rate_pct": 82.0,
                    },
                ],
                "chart_rel_path": "charts/valid_chart.png",
                "chart_abs_path": str(valid_png),
            },
        )
        good_md = (
            "# 投研核验简报：有效资产管理\n\n"
            "> **TL;DR 决策卡**\n"
            "> - **一句话结论**：22 年全收益与 12.25 年实盘双层验证 45/55 痛感线与胆小鬼内部权重。\n\n"
            "## 1. 这篇文章到底讲了什么？\n\n"
            "**核心理念**：以短中期国债锁住痛感线，跨市场分散。\n\n"
            "原书痛感线与胆小鬼组合内部权重表（真固收 40% + 纯权益 55% + 商品/黄金 5% = 100%）：40% 511010 + 55% 权益 + 5% 黄金。\n\n"
            "## 3. 撞上我的风控红线了吗？（R-001 ~ R-009 合并体检）\n\n"
            "## 4. 反方红队实测\n\n"
            "### 4.0C 分宏观周期切片\n\n"
            "| 周期 | 胆小鬼 |\n| :--- | ---: |\n| 2008全球危机 | -20.7% / -30.8% |\n\n"
            "### 4.0D 滚动 5Y 年化收益分布\n\n"
            "| 组合 | 滚动 5Y 中位数 | 最差 5 年 | 5 年正收益胜率 |\n| :--- | ---: | ---: | ---: |\n| 胆小鬼 | +8.0% | +1.4% | 100.0% |\n\n"
            "![组合策略实测对比图](charts/valid_chart.png)\n\n"
            "## 5. 结论与下一步：我现在该做什么？\n\n"
            "### ④ 体系合流决策卡（跨书闭环落点）\n\n"
            "- **目标体系槽位**：`SLOT-1`（大类股债痛感配比）、`SLOT-3`（30% 永续权益选品与海外分散）\n"
            "- **跨书与护栏关系**：【参数细化】联动现行护栏 `R-001` 至 `R-013`（锚定 `R-011`/`R-012`）。\n"
            "- **明确结论定档**：**`A-沉淀新规则并更新目标蓝图`**\n"
            "- **闭环回写清单**：\n"
            "  1. `config/classic_books.json`：回写本书完成态与闭环元数据。\n"
            "  2. `docs/investment-playbook.md`：更新对应槽位与台账。\n\n"
            "<details>\n"
            "<summary>附录</summary>\n"
            "| `etf:513030` | `return_5y` | `DATA_UNAVAILABLE` | `-` | `CNY` | `mock` | `DATA_UNAVAILABLE` | missing |\n"
            "```json\n{\"eval_spec\": {}, \"kill_spec\": {}}\n```\n"
            "</details>\n"
        )

        # 基准全绿：10/10 PASS
        rep_ok = lint_research_brief(good_brief, good_md, require_native_redteam=True, require_chart=True)
        self.assertTrue(rep_ok.passed, msg=rep_ok.to_dict())
        self.assertEqual(10, rep_ok.passed_count)
        self.assertEqual(10, rep_ok.total_count)
        self.assertEqual([], rep_ok.failed_rule_ids)

        # LINT-07 FAIL：(a) 含黄金组合被标成“6大跨市场核心”或“100%权益”；(b) 缺少 asset_class_breakdown；(c) 黄金被算作 commodity_pct=0
        md_banned_misnomer = good_md + "\n本表采用 6大跨市场核心 回测。\n"
        self.assertIn("LINT-07", lint_research_brief(good_brief, md_banned_misnomer).failed_rule_ids)
        md_gold_as_eq = good_md + "\n| 原书胆小鬼（40%债/60%股） | 40%国债 + 55%股票 + 5%黄金(518880) |\n"
        self.assertIn("LINT-07", lint_research_brief(good_brief, md_gold_as_eq).failed_rule_ids)
        b_gold_hidden = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {
                    **good_brief.counterfactual_study,
                    "allocation_frontier_rows": [
                        {
                            "status": "OK",
                            "bond_weight_pct": 0,
                            "name": "0%债/100%权益",
                            "months": 147,
                            "asset_class_breakdown": {"bond_pct": 0.0, "equity_pct": 100.0, "commodity_pct": 0.0, "total_pct": 100.0},
                            "holdings_breakdown": [
                                {"series_id": "etf:510300", "code": "510300", "name": "沪深300", "asset_class": "equity", "weight_pct": 83.33},
                                {"series_id": "etf:518880", "code": "518880", "name": "黄金ETF", "asset_class": "commodity", "weight_pct": 16.67},
                            ],
                        }
                    ],
                },
            }
        )
        self.assertIn("LINT-07", lint_research_brief(b_gold_hidden, good_md).failed_rule_ids)
        b_no_breakdown = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {
                    **good_brief.counterfactual_study,
                    "allocation_frontier_rows": [{"status": "OK", "bond_weight_pct": 45, "months": 147}],
                },
            }
        )
        self.assertIn("LINT-07", lint_research_brief(b_no_breakdown, good_md).failed_rule_ids)

        # LINT-08 FAIL：(a) 缺少 regime_breakdown_rows；(b) 缺少 rolling_5y_stats；(c) 正文未渲染滚动 5Y 中位数/胜率
        b_no_regimes = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {**good_brief.counterfactual_study, "regime_breakdown_rows": []},
            }
        )
        self.assertIn("LINT-08", lint_research_brief(b_no_regimes, good_md).failed_rule_ids)
        b_no_roll = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {**good_brief.counterfactual_study, "rolling_5y_stats": []},
            }
        )
        self.assertIn("LINT-08", lint_research_brief(b_no_roll, good_md).failed_rule_ids)
        md_no_roll = good_md.replace("滚动 5Y 年化收益分布", "点对点收益汇总").replace("滚动 5Y 中位数", "年化收益").replace("5 年正收益胜率", "波动率")
        self.assertIn("LINT-08", lint_research_brief(good_brief, md_no_roll).failed_rule_ids)

        # LINT-01 FAIL：(a) executable_rules 为空；(b) 未区分原书规则与本土化约束
        b_no_rules = ResearchBrief(**{**good_brief.__dict__, "executable_rules": []})
        r01a = lint_research_brief(b_no_rules, good_md)
        self.assertIn("LINT-01", r01a.failed_rule_ids)
        b_mixed_rules = ResearchBrief(**{**good_brief.__dict__, "executable_rules": ["每月定投并保持固定比例。"]})
        r01b = lint_research_brief(b_mixed_rules, good_md)
        self.assertIn("LINT-01", r01b.failed_rule_ids)

        # LINT-02 FAIL：主回测窗口仅 67 月且未声明客观上市受限/短样本隔离
        b_short_silent = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {
                    "status": "OK",
                    "mode": "rebalance_portfolio",
                    "multi_asset_portfolio_rows": [
                        {"status": "OK", "portfolio_id": "core_cn_us", "months": 67, "short_sample_warn": False}
                    ],
                },
            }
        )
        r02_fail = lint_research_brief(b_short_silent, good_md)
        self.assertIn("LINT-02", r02_fail.failed_rule_ids)

        # LINT-02 PASS（显式声明客观上市受限 + 短样本隔离）
        b_short_declared = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {
                    "status": "OK",
                    "mode": "rebalance_portfolio",
                    "short_sample_limitation_declared": True,
                    "multi_asset_portfolio_rows": [
                        {"status": "OK", "portfolio_id": "core_cn_us", "months": 67, "short_sample_warn": True}
                    ],
                },
            }
        )
        r02_pass = lint_research_brief(b_short_declared, good_md + "\n注：受客观上市受限影响，本窗标 SHORT_SAMPLE_WARN。\n")
        self.assertNotIn("LINT-02", r02_pass.failed_rule_ids)

        # LINT-03 FAIL：策略类简报停留在 asset_compare 单资产表
        b_asset_cmp = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {
                    "status": "OK",
                    "mode": "asset_compare",
                    "rows": [{"status": "OK", "months": 140}],
                },
            }
        )
        r03_fail = lint_research_brief(b_asset_cmp, good_md)
        self.assertIn("LINT-03", r03_fail.failed_rule_ids)

        # LINT-04 FAIL：配置/再平衡类简报缺少内部权重与痛感线说明
        b_no_frontier = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {
                    "status": "OK",
                    "mode": "rebalance_portfolio",
                    "rows": [{"status": "OK", "months": 140}],
                },
            }
        )
        md_no_weights = "# 投研核验简报：资产配置与再平衡\n\n**核心理念**：长期持有。\n"
        r04_fail = lint_research_brief(b_no_frontier, md_no_weights)
        self.assertIn("LINT-04", r04_fail.failed_rule_ids)

        # LINT-05 FAIL：逐项测试独立重复 R-002 节 / SpecV1 暴露 / 摘要裸 URL / LLM_DISABLED_BY_CONFIG / 缺失 PNG
        md_dup_r002 = good_md + "\n## 3. R-002 QDII 溢价核查\n"
        self.assertIn("LINT-05", lint_research_brief(good_brief, md_dup_r002).failed_rule_ids)
        md_exposed_spec = good_md.replace("<details>", "").replace("</details>", "")
        self.assertIn("LINT-05", lint_research_brief(good_brief, md_exposed_spec).failed_rule_ids)
        md_bare_url = good_md.replace("22 年全收益与 12.25 年实盘双层验证", "见 https://example.com/raw 实测")
        self.assertIn("LINT-05", lint_research_brief(good_brief, md_bare_url).failed_rule_ids)
        b_no_rt = ResearchBrief(**{**good_brief.__dict__, "llm_redteam_status": "LLM_DISABLED_BY_CONFIG"})
        self.assertIn("LINT-05", lint_research_brief(b_no_rt, good_md, require_native_redteam=True).failed_rule_ids)
        b_missing_png = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {**good_brief.counterfactual_study, "chart_abs_path": str(self.tmp_dir / "nope.png")},
            }
        )
        self.assertIn("LINT-05", lint_research_brief(b_missing_png, good_md, require_chart=True).failed_rule_ids)

        # LINT-06 FAIL：(a) evidence DATA_UNAVAILABLE 填 0；(b) counterfactual 行填 0；(c) Markdown 表格填 0.0000
        b_zero_ev = ResearchBrief(
            **{
                **good_brief.__dict__,
                "evidence": [EvidenceItem("etf:513030", "latest", 0.0, None, "mock", "CNY", "DATA_UNAVAILABLE")],
            }
        )
        self.assertIn("LINT-06", lint_research_brief(b_zero_ev, good_md).failed_rule_ids)
        b_zero_cf = ResearchBrief(
            **{
                **good_brief.__dict__,
                "counterfactual_study": {
                    **good_brief.counterfactual_study,
                    "portfolio_single_index_rows": [
                        {"status": "DATA_UNAVAILABLE", "code": "563300", "band_cagr_pct": 0.0}
                    ],
                },
            }
        )
        self.assertIn("LINT-06", lint_research_brief(b_zero_cf, good_md).failed_rule_ids)
        md_zero_tbl = good_md.replace("`DATA_UNAVAILABLE` | `-`", "`0.0000` | `-`")
        self.assertIn("LINT-06", lint_research_brief(good_brief, md_zero_tbl).failed_rule_ids)

        # CLI `--strict-lint`：当简报未通过 6 项机检时返回非零退出码且输出 lint_report
        bad_art = CanonicalArticle(
            article_id="art_strict_lint_fail_01",
            source_key="classic_book_study",
            channel_type="ai_scout",
            source_tier="A",
            title="资产配置再平衡短窗口测试",
            canonical_url="https://example.com/strict-lint-test",
            published_at="2026-12-30",
            plain_text="固定比例股债再平衡策略测试。",
        )
        enrich_article_fingerprints(bad_art)
        self.store.upsert_article(bad_art, write_markdown=False)
        bad_th = extract_thesis_card(bad_art, entity_dict=self.entity_dict)
        self.store.upsert_thesis(bad_th.to_store_record())
        verify_thesis(
            bad_th,
            article=bad_art,
            as_of="2026-12-30",
            provider=FakeSeriesProvider(),
            store=self.store,
            outputs_dir=self.briefs_dir,
            write_markdown=True,
            with_chart=False,
        )
        rt_bad_path = self.tmp_dir / "strict_lint_rt.json"
        rt_bad_path.write_text(
            json.dumps(
                {
                    "art_strict_lint_fail_01": {
                        "executable_rules": ["固定比例45%债55%股，每年年末复位一次。"],
                        "redteam_review": {
                            "summary": "红队测试",
                            "steelman_bear_case": "反方",
                            "base_rate_check": "基准率",
                            "blind_spots": ["盲区"],
                            "spot_check_targets": ["抽检"],
                            "confidence_grade": "中",
                        },
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        buf_strict = io.StringIO()
        with redirect_stdout(buf_strict):
            rc_strict = scout_ingest_to_feishu.main(
                [
                    "--attach-redteam",
                    str(rt_bad_path),
                    "--db-path",
                    str(self.store.db_path),
                    "--briefs-dir",
                    str(self.briefs_dir),
                    "--no-chart",
                    "--strict-lint",
                    "--json",
                ],
                series_provider=FakeSeriesProvider(),
                content_cache_dir=self.store.content_cache_dir,
            )
        self.assertEqual(1, rc_strict)
        strict_payload = json.loads(buf_strict.getvalue())
        self.assertFalse(strict_payload["ok"])
        self.assertTrue(strict_payload["strict_lint"])
        self.assertFalse(strict_payload["lint_summary"]["all_passed"])
        self.assertIn("LINT-01", strict_payload["items"][0]["lint_report"]["failed_rule_ids"])

    def test_index_20y_regimes_rolling_5y_and_pure_vs_gold_frontier_offline(self) -> None:
        """离线单测：校验 20 年全收益指数层(含2008危机)、5大宏观周期切片、滚动5Y中位数、纯股vs含金前沿与8/8机检。"""
        import numpy as np
        import pandas as pd
        from research_loop.brief_charts import run_counterfactual_backtest_and_chart
        from research_loop.brief_linter import lint_research_brief
        from research_loop.stage2_verify import (
            EvidenceItem,
            GuardrailCheck,
            ResearchBrief,
            render_research_brief_markdown,
        )

        # 构造 22 年（2004-12 ~ 2026-12）合成日频序列，在 2008 年注入真实危机跌幅
        dates_22y = pd.bdate_range("2004-12-01", "2026-12-30")
        n = len(dates_22y)
        t = np.linspace(0.0, 22.0, n)
        # 在 2007-10 ~ 2009-02 构造大幅下跌冲击（指数级下跌约 -55%~-65%）
        crisis_mask = (dates_22y >= pd.Timestamp("2007-10-15")) & (dates_22y <= pd.Timestamp("2009-02-28"))
        crisis_dip = np.ones(n, dtype=float)
        idx_c = np.where(crisis_mask)[0]
        if len(idx_c) > 2:
            # 线性下杀至谷底后保持一段
            ramp = np.linspace(1.0, 0.38, len(idx_c))
            crisis_dip[idx_c] = ramp
            # 危机后温和恢复
            after_start = idx_c[-1] + 1
            rec_len = min(500, n - after_start)
            if rec_len > 0:
                crisis_dip[after_start : after_start + rec_len] = np.linspace(0.38, 0.85, rec_len)
                crisis_dip[after_start + rec_len :] = 0.85

        cn_bond = 100.0 * np.exp(0.042 * t + 0.006 * np.sin(2 * np.pi * t / 4.0))
        hs300 = 1000.0 * np.exp(0.065 * t + 0.22 * np.sin(2 * np.pi * t / 5.5)) * crisis_dip
        csi500 = 1000.0 * np.exp(0.075 * t + 0.26 * np.sin(2 * np.pi * t / 5.0)) * crisis_dip
        sp500 = 1000.0 * np.exp(0.095 * t + 0.09 * np.cos(2 * np.pi * t / 6.0)) * np.sqrt(crisis_dip)
        dax = 4000.0 * np.exp(0.072 * t + 0.14 * np.sin(2 * np.pi * t / 6.5)) * np.sqrt(crisis_dip)
        hsi = 10.0 * np.exp(0.055 * t + 0.18 * np.cos(2 * np.pi * t / 5.0)) * crisis_dip
        japan = 20.0 * np.exp(0.050 * t + 0.12 * np.sin(2 * np.pi * t / 7.0)) * np.sqrt(crisis_dip)
        gold = 45.0 * np.exp(0.088 * t + 0.10 * np.cos(2 * np.pi * t / 8.0))  # 黄金在 2008 显著抗跌

        meta_map: Dict[str, Dict[str, Any]] = {
            "idxtr:cn_bond": {"name": "中证全债全收益", "asset_class": "bond", "return_basis": "TOTAL_RETURN", "currency": "CNY", "launch_date": "2007-12-17"},
            "idxtr:cn_gov_bond": {"name": "中证国债全收益", "asset_class": "bond", "return_basis": "TOTAL_RETURN", "currency": "CNY", "launch_date": "2008-01-21"},
            "idxtr:hs300": {"name": "沪深300全收益", "asset_class": "equity", "return_basis": "TOTAL_RETURN", "currency": "CNY", "launch_date": "2005-04-08"},
            "idxtr:csi500": {"name": "中证500全收益", "asset_class": "equity", "return_basis": "TOTAL_RETURN", "currency": "CNY", "launch_date": "2007-01-15"},
            "idxtr:hsi": {"name": "港股全收益(EWH)", "asset_class": "equity", "return_basis": "TOTAL_RETURN", "currency": "USD", "launch_date": "1996-03-12"},
            "idxtr:hsi_price": {"name": "恒生指数(价格口径)", "asset_class": "equity", "return_basis": "PRICE_ONLY_UNDERSTATED", "currency": "HKD", "launch_date": "1969-11-24"},
            "idxtr:sp500": {"name": "标普500全收益", "asset_class": "equity", "return_basis": "TOTAL_RETURN", "currency": "USD", "launch_date": "1988-01-04"},
            "idxtr:ndx100": {"name": "纳指100全收益(QQQ)", "asset_class": "equity", "return_basis": "TOTAL_RETURN", "currency": "USD", "launch_date": "1999-03-10"},
            "idxtr:dax": {"name": "德国DAX全收益", "asset_class": "equity", "return_basis": "TOTAL_RETURN", "currency": "EUR", "launch_date": "1988-07-01"},
            "idxtr:japan": {"name": "日本全收益(EWJ)", "asset_class": "equity", "return_basis": "TOTAL_RETURN", "currency": "USD", "launch_date": "1996-03-12"},
            "idxtr:gold": {"name": "实物黄金(GLD)", "asset_class": "commodity", "return_basis": "TOTAL_RETURN", "currency": "USD", "launch_date": "2004-11-18"},
        }
        etf_dates = dates_22y[dates_22y >= pd.Timestamp("2014-09-01")]
        etf_mask = dates_22y >= pd.Timestamp("2014-09-01")
        frames_20y: Dict[str, pd.DataFrame] = {
            "idxtr:cn_bond": pd.DataFrame({"date": dates_22y, "value": cn_bond}),
            "idxtr:cn_gov_bond": pd.DataFrame({"date": dates_22y, "value": cn_bond * 0.99}),
            "idxtr:hs300": pd.DataFrame({"date": dates_22y, "value": hs300}),
            "idxtr:csi500": pd.DataFrame({"date": dates_22y, "value": csi500}),
            "idxtr:hsi": pd.DataFrame({"date": dates_22y, "value": hsi}),
            "idxtr:hsi_price": pd.DataFrame({"date": dates_22y, "value": hsi * 0.7}),
            "idxtr:sp500": pd.DataFrame({"date": dates_22y, "value": sp500}),
            "idxtr:ndx100": pd.DataFrame({"date": dates_22y, "value": sp500 * 1.15}),
            "idxtr:dax": pd.DataFrame({"date": dates_22y, "value": dax}),
            "idxtr:japan": pd.DataFrame({"date": dates_22y, "value": japan}),
            "idxtr:gold": pd.DataFrame({"date": dates_22y, "value": gold}),
            "etf:511010": pd.DataFrame({"date": etf_dates, "value": cn_bond[etf_mask]}),
            "etf:510300": pd.DataFrame({"date": etf_dates, "value": hs300[etf_mask]}),
            "etf:510500": pd.DataFrame({"date": etf_dates, "value": csi500[etf_mask]}),
            "etf:159920": pd.DataFrame({"date": etf_dates, "value": hsi[etf_mask]}),
            "etf:513500": pd.DataFrame({"date": etf_dates, "value": sp500[etf_mask]}),
            "etf:513030": pd.DataFrame({"date": etf_dates, "value": dax[etf_mask]}),
            "etf:518880": pd.DataFrame({"date": etf_dates, "value": gold[etf_mask]}),
        }

        class _Idx20YProvider(FakeSeriesProvider):
            def load_series(self, series_id: str, adjust: str = "hfq") -> DataResult:
                df = frames_20y.get(series_id)
                if df is None:
                    return DataResult.failed("DATA_UNAVAILABLE", source="offline_20y_mock")
                m = dict(meta_map.get(series_id, {"currency": "CNY", "return_basis": "TOTAL_RETURN"}))
                return DataResult.ok(
                    {"df": df.copy(), "currency": m.get("currency", "CNY"), "metadata": m, **m},
                    source="offline_20y_mock(tr)",
                )

        brief = ResearchBrief(
            brief_id="br_20y_offline",
            article_id="art_20y_offline_01",
            thesis_id="th_20y_offline_01",
            as_of="2026-12-30",
            title="《有效资产管理》20 年双层跨周期与滚动 5Y 离线实测",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:513500",
            verdict="WARN",
            llm_redteam_status="AGENT_NATIVE_REDTEAM",
            redteam_review={
                "model_source": "AGENT_NATIVE_REDTEAM",
                "blind_author": True,
                "confidence_grade": "高",
                "summary": "20 年全收益与滚动 5Y 离线验证通过。",
                "steelman_bear_case": "跨币种未对冲与低利率环境仍需审慎。",
                "base_rate_check": "20 年实测穿越 2008 危机。",
                "blind_spots": ["跨币种汇率未对冲"],
                "spot_check_targets": ["核对 R-002 溢价"],
            },
            executable_rules=[
                "【原书核心策略规则】按痛感线确定 40%~45% 固收比例并执行 ±5% 阈值再平衡。",
                "【中国本土化移植约束】美股 QDII 溢价 >5% 触发 R-002 严禁追高，低利率下默认停泊短融 511360。",
            ],
            evidence=[EvidenceItem("etf:511010", "latest", 145.0, "2026-12-30", "offline_20y_mock", "CNY", "OK")],
            guardrails=[GuardrailCheck("R-001", "全收益基准铁律", "PASS", "全收益对齐")],
        )

        out_dir = self.tmp_dir / "idx20y_briefs"
        study = run_counterfactual_backtest_and_chart(
            brief,
            _Idx20YProvider(),
            as_of="2026-12-30",
            output_dir=out_dir,
            chart_mode="rebalance_portfolio",
            generate_chart=True,
            held_codes=(),
            satellite_codes=(),
            core_codes=("510300", "513500"),
        )
        self.assertEqual("OK", study["status"])
        self.assertGreaterEqual(study["index_20y_months"], 240)
        self.assertGreaterEqual(study["primary_window_months"], 240)

        # 1) 元数据透明披露（含 PRICE_ONLY_UNDERSTATED 与 R-003 发布日）
        meta_by_sid = {m["series_id"]: m for m in study["index_20y_series_meta"]}
        self.assertEqual("PRICE_ONLY_UNDERSTATED", meta_by_sid["idxtr:hsi_price"]["return_basis"])
        self.assertIn("2007-12-17", meta_by_sid["idxtr:cn_bond"]["r003_prelaunch_note"])
        self.assertLess(float(meta_by_sid["idxtr:hs300"]["crisis_2008_mdd_pct"]), -40.0)

        # 2) 纯股票前沿（不含黄金）vs 含黄金前沿严格拆分且大类/单标的权重 100% 透明
        pure_f = study["index_20y_frontier_pure_equity_rows"]
        gold_f = study["index_20y_frontier_with_gold_rows"]
        self.assertEqual(6, len(pure_f))
        self.assertEqual(6, len(gold_f))
        for pr, gr in zip(pure_f, gold_f):
            self.assertEqual(0.0, pr["asset_class_breakdown"]["commodity_pct"])
            self.assertAlmostEqual(100.0, pr["asset_class_breakdown"]["total_pct"], places=1)
            self.assertAlmostEqual(100.0, sum(h["weight_pct"] for h in pr["holdings_breakdown"]), places=1)
            self.assertGreater(gr["asset_class_breakdown"]["commodity_pct"], 0.0)
            self.assertAlmostEqual(100.0, gr["asset_class_breakdown"]["total_pct"], places=1)
            self.assertAlmostEqual(100.0, sum(h["weight_pct"] for h in gr["holdings_breakdown"]), places=1)
        # 2008 危机下 0% 固收含黄金回撤应明显浅于 0% 固收纯股票
        self.assertGreater(gold_f[0]["band_mdd_pct"], pure_f[0]["band_mdd_pct"])

        # 3) 5 大宏观周期切片（涵盖 2008 全球危机）
        regimes = study["regime_breakdown_rows"]
        self.assertEqual(5, len(regimes))
        self.assertEqual("regime_2008_gfc", regimes[0]["regime_id"])
        self.assertGreaterEqual(len(regimes[0]["portfolios"]), 6)

        # 4) 滚动 5Y (60M) 年化分布（window_count >= 180）
        roll_stats = study["rolling_5y_stats"]
        self.assertGreaterEqual(len(roll_stats), 7)
        for rs in roll_stats:
            self.assertGreaterEqual(rs["window_count"], 180)
            self.assertLessEqual(rs["min_cagr_pct"], rs["p25_cagr_pct"])
            self.assertLessEqual(rs["p25_cagr_pct"], rs["median_cagr_pct"])
            self.assertLessEqual(rs["median_cagr_pct"], rs["p75_cagr_pct"])
            self.assertLessEqual(rs["p75_cagr_pct"], rs["max_cagr_pct"])
            self.assertGreaterEqual(rs["positive_win_rate_pct"], 0.0)
            self.assertLessEqual(rs["positive_win_rate_pct"], 100.0)

        # 5) 四联 PNG 非空且渲染 Markdown 一次性 8/8 PASS
        png_path = Path(study["chart_abs_path"])
        self.assertTrue(png_path.is_file())
        self.assertGreater(png_path.stat().st_size, 30_000)

        brief.counterfactual_study = study
        thesis = extract_thesis_card(
            CanonicalArticle(
                article_id="art_20y_offline_01",
                source_key="classic_book_study",
                channel_type="ai_scout",
                source_tier="A",
                title=brief.title,
                plain_text="20 年全收益指数跨周期与滚动 5Y 中位数实证。",
            ),
            entity_dict=self.entity_dict,
        )
        md = render_research_brief_markdown(brief, thesis)
        self.assertIn("适用范围：多资产组合框架（固收 + 跨市场权益 + 商品）", md)
        self.assertNotIn("主标的：恒生科技", md)
        for tk_key in (
            "frontier_gold_vs_pure_takeaway",
            "index_20y_takeaway",
            "regime_takeaway",
            "rolling_5y_takeaway",
            "frontier_takeaway",
            "book_model_takeaway",
        ):
            self.assertIn("决策含义", study.get(tk_key, ""), msg=f"{tk_key} 缺少决策含义")
        self.assertIn("4.0 20 年全收益指数层", md)
        self.assertIn("4.0A 20 年全收益效率前沿：纯股票 5 市场（不含黄金）vs 含黄金多资产", md)
        self.assertIn("4.0C 分宏观周期切片", md)
        self.assertIn("4.0D 滚动 5Y (60M) 年化收益分布", md)
        rep = lint_research_brief(brief, md, require_native_redteam=True, require_chart=True)
        self.assertTrue(rep.passed, msg=rep.to_dict())
        self.assertEqual(10, rep.passed_count)
        self.assertEqual(10, rep.total_count)

    def test_multi_asset_framework_tldr_scope_and_so_what_takeaways_linter(self) -> None:
        """回归单测：多资产框架 TL;DR 禁显单只高波主标的 + 结论块必须含决策含义（So What）+ LINT-05 拦截。"""
        from research_loop.brief_linter import lint_research_brief
        from research_loop.stage1_triage import ThesisCard
        from research_loop.stage2_verify import (
            EvidenceItem,
            ResearchBrief,
            SpecProbeResult,
            render_research_brief_markdown,
        )

        # Case A: rebalance_portfolio 框架，即使底层 primary_asset 误命中 513180，TL;DR 也须显示适用范围而非主标的
        fw_brief = ResearchBrief(
            brief_id="br_fw_scope_01",
            article_id="art_fw_scope_01",
            thesis_id="th_fw_scope_01",
            as_of="2026-12-31",
            title="《有效资产管理》拆解：股债固定比例底仓与阈值再平衡策略",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:513180",
            verdict="VETO",
            llm_redteam_status="AGENT_NATIVE_REDTEAM",
            executable_rules=[
                "【原书核心策略规则】按最大痛感线锁定 45% 真固收 + 55% 跨市场纯股。",
                "【中国本土化移植约束】QDII 溢价 >5% 触发 R-002 一票否决，暂泊短融 511360。",
            ],
            evidence=[
                EvidenceItem("etf:511010", "latest", 147.4, "2026-12-30", "mock", "CNY", "OK"),
                EvidenceItem("etf:510300", "latest", 4.1, "2026-12-30", "mock", "CNY", "OK"),
                EvidenceItem("etf:513500", "latest", 1.8, "2026-12-30", "mock", "CNY", "OK"),
            ],
            spec_probe=SpecProbeResult(applicable=False),
            counterfactual_study={"status": "OK", "mode": "rebalance_portfolio"},
        )
        fw_thesis = ThesisCard(
            thesis_id="th_fw_scope_01",
            article_id="art_fw_scope_01",
            source_key="classic_book_study",
            source_tier="A",
            author_name="伯恩斯坦",
            title=fw_brief.title,
            published_at="2026-12-30",
            canonical_url="",
            topic="资产配置",
            assets=["etf:511010", "etf:510300", "etf:513500", "etf:513180"],
            primary_asset="etf:513180",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            core_summary="以短中期国债锚定痛感线并跨市场分散再平衡。",
        )
        fw_md = render_research_brief_markdown(fw_brief, fw_thesis)
        self.assertIn("适用范围：多资产组合框架（固收 + 跨市场权益 + 商品）", fw_md)
        self.assertNotIn("主标的：恒生科技", fw_md)
        # 底层字段保持兼容不被破坏
        self.assertEqual("etf:513180", fw_brief.primary_asset)

        # Case B: 无 counterfactual_study，但 topic=="资产配置" / direction=="FRAMEWORK" 且命中 >=3 个跨资产标的
        fw_no_cf_brief = ResearchBrief(**{**fw_brief.__dict__, "counterfactual_study": None})
        fw_no_cf_md = render_research_brief_markdown(fw_no_cf_brief, fw_thesis)
        self.assertIn("适用范围：多资产组合框架（固收 + 跨市场权益 + 商品）", fw_no_cf_md)
        self.assertNotIn("主标的：", fw_no_cf_md)

        # Case C: 普通单标的研报仍正常显示「主标的：...」
        single_brief = ResearchBrief(
            **{
                **fw_brief.__dict__,
                "direction": "BULLISH",
                "horizon": "MEDIUM",
                "primary_asset": "etf:510300",
                "counterfactual_study": None,
                "evidence": [EvidenceItem("etf:510300", "latest", 4.1, "2026-12-30", "mock", "CNY", "OK")],
            }
        )
        single_thesis = ThesisCard(
            **{
                **fw_thesis.__dict__,
                "topic": "宽基估值",
                "direction": "BULLISH",
                "assets": ["etf:510300"],
                "primary_asset": "etf:510300",
            }
        )
        single_md = render_research_brief_markdown(single_brief, single_thesis)
        self.assertIn("主标的：沪深300ETF (510300)", single_md)
        self.assertNotIn("适用范围：多资产组合框架", single_md)

        # Case D: LINT-05 确定性拦截（1）TL;DR 误显主标的：恒生科技；（2）空洞结论占位；（3）纯抄表复述数字无决策含义
        base_md = (
            "# 投研核验简报：有效资产管理\n\n"
            "> **TL;DR 决策卡**\n"
            "> - **信源与定位**：`classic_book_study` (Tier A) | 主题：`资产配置` | 方向/周期：配置框架 / 常青原则 | 适用范围：多资产组合框架（固收 + 跨市场权益 + 商品）\n"
            "> - **一句话结论**：22年全收益实证验证45%真固收痛感线与跨市场分散。\n\n"
            "> **20 年全收益跨周期核心结论**：拉长至22年全周期，跨市场+5%黄金反超极简中美——胆小鬼年化+8.96%跑赢中美等权+8.45%；**决策含义**：单靠国内股债配不出稳健底仓，跨市场分散是必需品。\n"
        )
        self.assertNotIn("LINT-05", lint_research_brief(fw_brief, base_md).failed_rule_ids)

        md_bad_tldr = base_md.replace(
            "适用范围：多资产组合框架（固收 + 跨市场权益 + 商品）",
            "主标的：恒生科技ETF (513180)",
        )
        self.assertIn("LINT-05", lint_research_brief(fw_brief, md_bad_tldr).failed_rule_ids)

        md_hollow_tk = base_md.replace(
            "拉长至22年全周期，跨市场+5%黄金反超极简中美——胆小鬼年化+8.96%跑赢中美等权+8.45%；**决策含义**：单靠国内股债配不出稳健底仓，跨市场分散是必需品。",
            "待补充",
        )
        self.assertIn("LINT-05", lint_research_brief(fw_brief, md_hollow_tk).failed_rule_ids)

        md_number_dump_tk = base_md.replace(
            "拉长至22年全周期，跨市场+5%黄金反超极简中美——胆小鬼年化+8.96%跑赢中美等权+8.45%；**决策含义**：单靠国内股债配不出稳健底仓，跨市场分散是必需品。",
            "20年全收益指数层同窗2004-12~2026-12，胆小鬼年化+8.96% / MDD -30.81%，中美等权年化+8.45% / MDD -30.30%。",
        )
        self.assertIn("LINT-05", lint_research_brief(fw_brief, md_number_dump_tk).failed_rule_ids)

    def test_bond_duration_routing_metrics_4panel_chart_and_9_gates(self) -> None:
        """离线单测：bond_duration 自动路由、久期/凸性/回本/曲线4形态、45/55固收替换、美债QDII、4联图与 9/9 LINT。"""
        import numpy as np
        import pandas as pd

        from data_access.contracts import DataResult
        from data_access.market.settlement_series import slice_series_as_of, slice_window_as_of
        from research_loop.brief_charts import _detect_chart_mode, run_counterfactual_backtest_and_chart
        from research_loop.brief_linter import lint_research_brief
        from research_loop.stage1_triage import ThesisCard
        from research_loop.stage2_verify import ResearchBrief, SpecProbeResult, render_research_brief_markdown

        rng = np.random.default_rng(20270101)

        def _make_daily(start: str, end: str, drift: float, vol: float, start_val: float = 100.0) -> pd.DataFrame:
            dates = pd.bdate_range(start, end)
            r = rng.normal(drift / 252.0, vol / np.sqrt(252.0), size=len(dates))
            vals = start_val * np.cumprod(1.0 + r)
            return pd.DataFrame({"date": dates, "value": vals})

        dates_24y = pd.bdate_range("2002-12-31", "2026-12-31")
        cn10y_vals = np.linspace(4.2, 1.5641, len(dates_24y))
        us10y_vals = np.linspace(4.0, 5.2100, len(dates_24y))
        fx_dates = pd.bdate_range("2004-11-01", "2026-12-31")
        fx_vals = 7.0 + 0.4 * np.sin(np.linspace(0, 6.0 * np.pi, len(fx_dates)))

        series_map = {
            "macro:CN10Y": (pd.DataFrame({"date": dates_24y, "value": cn10y_vals}), "PCT", "mock_macro"),
            "macro:US10Y": (pd.DataFrame({"date": dates_24y, "value": us10y_vals}), "PCT", "mock_macro"),
            "idxtr:cn_bond": (_make_daily("2002-12-31", "2026-12-31", 0.042, 0.025), "CNY", "mock_h11001"),
            "idxtr:cn_gov_bond": (_make_daily("2002-12-31", "2026-12-31", 0.040, 0.030), "CNY", "mock_h11006"),
            "idxtr:us_short_bond": (_make_daily("2004-11-01", "2026-12-31", 0.020, 0.015), "USD", "mock_shy"),
            "idxtr:us_mid_bond": (_make_daily("2004-11-01", "2026-12-31", 0.030, 0.065), "USD", "mock_ief"),
            "idxtr:us_long_bond": (_make_daily("2004-11-01", "2026-12-31", 0.025, 0.135), "USD", "mock_tlt"),
            "fx:usdcny": (pd.DataFrame({"date": fx_dates, "value": fx_vals}), "CNY_PER_USD", "mock_fx"),
            "etf:511360": (_make_daily("2020-09-25", "2026-12-31", 0.021, 0.003), "CNY", "mock_etf"),
            "etf:511010": (_make_daily("2013-03-25", "2026-12-31", 0.030, 0.022), "CNY", "mock_etf"),
            "etf:511260": (_make_daily("2017-08-24", "2026-12-31", 0.038, 0.026), "CNY", "mock_etf"),
            "etf:511090": (_make_daily("2023-06-13", "2026-12-31", 0.075, 0.065), "CNY", "mock_etf"),
            "etf:510300": (_make_daily("2012-05-28", "2026-12-31", 0.055, 0.180), "CNY", "mock_etf"),
            "etf:512890": (_make_daily("2019-01-18", "2026-12-31", 0.085, 0.140), "CNY", "mock_etf"),
            "etf:513500": (_make_daily("2014-01-15", "2026-12-31", 0.105, 0.160), "CNY", "mock_etf"),
            "etf:513030": (_make_daily("2014-09-05", "2026-12-31", 0.075, 0.175), "CNY", "mock_etf"),
            "etf:513520": (_make_daily("2019-06-25", "2026-12-31", 0.090, 0.170), "CNY", "mock_etf"),
            "etf:518880": (_make_daily("2013-07-29", "2026-12-31", 0.080, 0.130), "CNY", "mock_etf"),
        }

        class _OfflineBondProvider:
            def __init__(self, smap: dict):
                self._smap = smap

            def load_series(self, series_id: str, adjust: str = "hfq") -> DataResult:
                hit = self._smap.get(series_id)
                if hit is None:
                    return DataResult.failed("DATA_UNAVAILABLE", source="mock")
                df, ccy, src = hit
                return DataResult.ok(
                    {"df": df, "currency": ccy, "source_tier": "auto", "metadata": {"launch_date": "2007-12-17"}},
                    source=src,
                    data_date=str(df["date"].iloc[-1].date()),
                )

            def get_point_as_of(self, series_id: str, as_of: str, adjust: str = "hfq", max_staleness_days=None):
                res = self.load_series(series_id, adjust=adjust)
                return slice_series_as_of(res["df"], as_of, 15, currency=res["currency"], source=res.source, source_tier="auto")

            def get_window_as_of(self, series_id: str, start_date: str, as_of: str, adjust: str = "hfq", max_staleness_days=None):
                res = self.load_series(series_id, adjust=adjust)
                return slice_window_as_of(res["df"], start_date, as_of, 15, currency=res["currency"], source=res.source, source_tier="auto")

        bond_brief = ResearchBrief(
            brief_id="br_bond_dur_unit",
            article_id="art_bond_dur_unit",
            thesis_id="th_bond_dur_unit",
            as_of="2027-01-01",
            title="《债券市场：分析与策略》拆解：修正久期/凸性与哑铃阶梯资产配置再平衡策略",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:511360",
            verdict="WARN",
            llm_redteam_status="AGENT_NATIVE_REDTEAM",
            redteam_review={
                "steelman_bear_case": "低利率起点票息垫偏薄，历史债牛复利不可外推。",
                "base_rate_check": "24年中证全债滚动5Y胜率100%，但6轮债熊仍现回调。",
                "blind_spots": ["短样本75月牛市偏差"],
                "spot_check_targets": ["抽检 H11001 与 SHY/TLT 数据"],
                "confidence_grade": "高",
                "summary": "在 CN10Y=1.56% 下坚守短端主导低息阶梯或偏防哑铃，严禁 30Y 或美债 QDII 冒充真固收。",
                "model_source": "AGENT_NATIVE_REDTEAM",
                "blind_author": True,
            },
            executable_rules=[
                "【原书核心策略规则】配置债券前须按修正久期与凸性公式测算 +100bp 回本年数并按曲线形态选择子弹/哑铃/阶梯。",
                "【中国本土化移植约束】CN10Y=1.56% 下 45% 真固收内部以短融 511360 主导控久期 <=2.6 年，严禁 30Y 国债 511090 充当真固收。",
            ],
            spec_probe=SpecProbeResult(applicable=False),
        )
        # 即使标题含“资产配置/再平衡”，债券主题必须优先路由到 bond_duration 而非 rebalance_portfolio
        self.assertEqual("bond_duration", _detect_chart_mode(bond_brief, "修正久期与凸性", topic="债券"))

        out_dir = self.tmp_dir / "bond_dur_briefs"
        study = run_counterfactual_backtest_and_chart(
            bond_brief,
            _OfflineBondProvider(series_map),
            as_of="2027-01-01",
            output_dir=out_dir,
            chart_mode="auto",
            generate_chart=True,
            thesis_summary="债券修正久期与凸性及子弹哑铃阶梯",
            topic="债券",
        )
        self.assertEqual("OK", study["status"])
        self.assertEqual("bond_duration", study["mode"])
        self.assertEqual(7, len(study["duration_convexity_rows"]))
        self.assertEqual(4, len(study["yield_curve_scenarios"]))
        # 5 组纯权益 45/55 替换 + 1 行显式独立 5% 黄金商品分桶对照 = 6 行
        self.assertEqual(6, len(study["bond_swap_portfolio_rows"]))
        self.assertEqual(3, len(study["bond_swap_30y_short_rows"]))
        self.assertEqual(4, len(study["us_bond_comparison_rows"]))
        self.assertEqual("OK", study["fx_usdcny_stats"]["status"])
        self.assertTrue(study["bond_swap_equity_base"]["is_full_5_market"])
        self.assertTrue(study["bond_swap_equity_base"]["gold_control_included"])

        # 验证曲线形态胜负翻转：平坦化哑铃胜子弹，熊陡哑铃输子弹且低息阶梯最稳
        sc_by_id = {sc["scenario_id"]: sc for sc in study["yield_curve_scenarios"]}
        self.assertGreater(sc_by_id["flattening"]["barbell_eq_pct"], sc_by_id["flattening"]["bullet_5y_pct"])
        self.assertLess(sc_by_id["bear_steepening"]["barbell_eq_pct"], sc_by_id["bear_steepening"]["bullet_5y_pct"])
        self.assertGreater(sc_by_id["bear_steepening"]["ladder_low_pct"], sc_by_id["bear_steepening"]["bullet_5y_pct"])

        # 验证前 5 组锁定 5 大跨市场纯权益各 11%（45/55/0），第 6 行锁定 5% 黄金独立分桶（45/50/5）
        pure_rows = [r for r in study["bond_swap_portfolio_rows"] if not r.get("is_gold_control")]
        gold_rows = [r for r in study["bond_swap_portfolio_rows"] if r.get("is_gold_control")]
        self.assertEqual(5, len(pure_rows))
        self.assertEqual(1, len(gold_rows))
        for sr in pure_rows:
            ac = sr["asset_class_breakdown"]
            self.assertEqual(45.0, ac["bond_pct"])
            self.assertEqual(55.0, ac["equity_pct"])
            self.assertEqual(0.0, ac["commodity_pct"])
            self.assertGreaterEqual(sr["months"], 72)
            eq_legs = [h for h in sr["holdings_breakdown"] if h["asset_class"] == "equity"]
            self.assertEqual(5, len(eq_legs))
            self.assertTrue(all(abs(h["weight_pct"] - 11.0) < 0.05 for h in eq_legs))

        g_row = gold_rows[0]
        self.assertEqual("swap_ladder_low_gold5", g_row["portfolio_id"])
        self.assertEqual(45.0, g_row["asset_class_breakdown"]["bond_pct"])
        self.assertEqual(50.0, g_row["asset_class_breakdown"]["equity_pct"])
        self.assertEqual(5.0, g_row["asset_class_breakdown"]["commodity_pct"])
        self.assertTrue(g_row["contains_commodity"])
        g_eq_legs = [h for h in g_row["holdings_breakdown"] if h["asset_class"] == "equity"]
        self.assertEqual(5, len(g_eq_legs))
        self.assertTrue(all(abs(h["weight_pct"] - 10.0) < 0.05 for h in g_eq_legs))

        # 验证 42M 隔离窗同步锁定 5 大跨市场纯权益各 11%
        for s30 in study["bond_swap_30y_short_rows"]:
            eq30 = [h for h in s30["holdings_breakdown"] if h["asset_class"] == "equity"]
            self.assertEqual(5, len(eq30))
            self.assertTrue(all(abs(h["weight_pct"] - 11.0) < 0.05 for h in eq30))

        # 验证 4 联图真实落盘非空
        png_path = Path(study["chart_abs_path"])
        self.assertTrue(png_path.is_file())
        self.assertGreater(png_path.stat().st_size, 30_000)

        # 离线部分 ETF 缺失时（例如仅 mock 510300+513500、缺 512890/513030/513520/518880）须优雅回退并保持纯权益合计 55%
        partial_map = {
            k: v
            for k, v in series_map.items()
            if k not in ("etf:512890", "etf:513030", "etf:513520", "etf:518880")
        }
        study_fb = run_counterfactual_backtest_and_chart(
            bond_brief,
            _OfflineBondProvider(partial_map),
            as_of="2027-01-01",
            output_dir=out_dir / "fallback",
            chart_mode="bond_duration",
            generate_chart=False,
            topic="债券",
        )
        self.assertEqual("OK", study_fb["status"])
        self.assertFalse(study_fb["bond_swap_equity_base"]["is_full_5_market"])
        self.assertFalse(study_fb["bond_swap_equity_base"]["gold_control_included"])
        self.assertEqual(2, study_fb["bond_swap_equity_base"]["count"])
        self.assertEqual(5, len(study_fb["bond_swap_portfolio_rows"]))
        for sr in study_fb["bond_swap_portfolio_rows"]:
            self.assertEqual(45.0, sr["asset_class_breakdown"]["bond_pct"])
            self.assertEqual(55.0, sr["asset_class_breakdown"]["equity_pct"])
            self.assertEqual(0.0, sr["asset_class_breakdown"]["commodity_pct"])

        # 渲染并过 9/9 LINT（零 ASCII ~，零伯恩斯坦纯股票前沿串台）
        bond_brief.counterfactual_study = study
        thesis = ThesisCard(
            thesis_id="th_bond_dur_unit",
            article_id="art_bond_dur_unit",
            source_key="classic_book_study",
            source_tier="A",
            author_name="法博齐",
            title=bond_brief.title,
            published_at="2027-01-01",
            canonical_url="",
            topic="债券",
            assets=["etf:511360", "etf:511010", "etf:511260", "etf:511090", "macro:CN10Y", "macro:US10Y"],
            primary_asset="etf:511360",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            core_summary="债券修正久期与凸性框架。",
        )
        md = render_research_brief_markdown(bond_brief, thesis)
        self.assertEqual(0, md.count("~"))
        self.assertNotIn("纯股票 5 市场", md)
        self.assertNotIn("原书「胆小鬼组合」", md)
        self.assertIn("### 4.1 修正久期、凸性、回本年数与收益率曲线 4 种形态模拟", md)
        self.assertIn("5大跨市场核心权益", md)
        self.assertIn("对照：低息阶梯 + 5%黄金独立分桶", md)
        self.assertIn("### 4.4 中债 vs 美债 QDII 四重现实约束实证", md)
        self.assertIn("### ④ 体系合流决策卡（跨书闭环落点）", md)
        rep = lint_research_brief(bond_brief, md, require_native_redteam=True, require_chart=True)
        self.assertTrue(rep.passed, msg=rep.to_dict())
        self.assertEqual(10, rep.passed_count)
        self.assertEqual(10, rep.total_count)

    def test_bond_topic_isolated_from_equity_qdii_r002_veto(self) -> None:
        """离线单测：债券主题文章不被 513500/513100 高溢价误触发 R-002 VETO，权益追买仍正常拦截。"""
        from research_loop.stage1_triage import ThesisCard
        from research_loop.stage2_verify import _check_qdii_r002, evaluate_guardrails

        shadow_csv = self.tmp_dir / "qdii_shadow_bond_iso.csv"
        shadow_csv.write_text(
            "run_date,code,index,price,nav_ref_date,nav_ref,fut_ret,fx_ret,iopv_est,static_premium,iopv_premium,actual_nav_date,actual_nav,iopv_error_pct,static_error_pct\n"
            "2026-12-30,513500,SPX,2.54,2026-12-29,2.31,0.0,0.0,2.31,9.98,9.98,2026-12-30,2.31,0.0,0.0\n"
            "2026-12-30,513100,NDX,2.30,2026-12-29,1.94,0.0,0.0,1.94,18.67,18.67,2026-12-30,1.94,0.0,0.0\n",
            encoding="utf-8",
        )

        # (1) 债券文章仅在控制变量/禁止声明中提及 513500/513100 -> 必须隔离，不触发 R-002 VETO
        bond_thesis = ThesisCard(
            thesis_id="th_bond_iso",
            article_id="art_bond_iso",
            source_key="classic_book_study",
            source_tier="A",
            author_name="法博齐",
            title="《债券市场：分析与策略》久期与阶梯配置",
            published_at="2027-01-01",
            canonical_url="",
            topic="债券",
            assets=["etf:511360", "etf:511010", "etf:513500", "etf:513100", "macro:CN10Y"],
            primary_asset="etf:511360",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            core_summary="在 CN10Y 低息期用短融和国债阶梯控制久期，严禁高溢价买入标普500(513500)。",
        )
        qdii_chk, qdii_ev = _check_qdii_r002(
            bond_thesis,
            "严禁高溢价买入 513500 与 513100，本文仅聚焦 45% 人民币真固收久期管理。",
            as_of="2027-01-01",
            shadow_path=shadow_csv,
            cache_search_dirs=(),
        )
        self.assertFalse(qdii_chk["triggered"])
        self.assertEqual("NOT_APPLICABLE", qdii_chk["status"])
        self.assertEqual([], qdii_ev)
        guards = evaluate_guardrails(
            bond_thesis,
            "严禁高溢价买入 513500。",
            position_config={},
            qdii_check=qdii_chk,
            evidence=[],
        )
        r002 = next(g for g in guards if g.rule_id == "R-002")
        self.assertEqual("PASS", r002.verdict)

        # (2) 权益 QDII 看多文章仍必须触发 R-002 VETO
        eq_thesis = ThesisCard(
            thesis_id="th_eq_qdii",
            article_id="art_eq_qdii",
            source_key="web_research",
            source_tier="B",
            author_name="test",
            title="建议买入标普500(513500)",
            published_at="2027-01-01",
            canonical_url="",
            topic="海外投资",
            assets=["etf:513500"],
            primary_asset="etf:513500",
            direction="BULLISH",
            horizon="LONG",
            core_summary="继续定投标普500(513500)。",
        )
        qdii_eq, _ = _check_qdii_r002(
            eq_thesis,
            "建议买入标普500(513500)。",
            as_of="2027-01-01",
            shadow_path=shadow_csv,
            cache_search_dirs=(),
        )
        self.assertTrue(qdii_eq["triggered"])
        self.assertEqual("VETO", qdii_eq["status"])

    def test_lint_09_strikethrough_and_bond_topic_contamination(self) -> None:
        """离线单测：LINT-09 拦截同段落成对 `~` 删除线、债券简报权益串台词与权益 R-002 VETO 误伤。"""
        from research_loop.brief_linter import lint_research_brief
        from research_loop.stage2_verify import GuardrailCheck, ResearchBrief, SpecProbeResult

        base_brief = ResearchBrief(
            brief_id="br_l09",
            article_id="art_l09",
            thesis_id="th_l09",
            as_of="2027-01-01",
            title="债券久期与凸性测试",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:511360",
            verdict="WARN",
            guardrails=[GuardrailCheck("R-002", "份额费率与QDII溢价铁律", "PASS", "已隔离")],
            counterfactual_study={"status": "OK", "mode": "bond_duration"},
            spec_probe=SpecProbeResult(applicable=False),
        )
        clean_md = (
            "# 投研核验简报：债券久期测试\n\n"
            "> **TL;DR 决策卡**\n"
            "> - **信源与定位**：主题：`债券`\n\n"
            "正文区间采用 60%–70% 短融与 2026-12-27 至 2027-01-31 观察期。\n\n"
            "行内代码 `2020~2026` 与 `60%~70%` 不触发删除线。\n\n"
            "```text\n2020~2026 围栏代码块内 60%~70% 也不误报\n```\n"
        )
        self.assertNotIn("LINT-09", lint_research_brief(base_brief, clean_md).failed_rule_ids)

        # (a) 同段落 >=2 个 ASCII `~` -> FAIL
        bad_tilde_md = clean_md + "\n45% 固收应以 60%~70% 短融为主，观察期 2026-12-27~2027-01-31 不动仓位。\n"
        rep_tilde = lint_research_brief(base_brief, bad_tilde_md)
        self.assertIn("LINT-09", rep_tilde.failed_rule_ids)

        # (b) 债券简报混入“纯股票 5 市场”或“原书胆小鬼” -> FAIL
        bad_mix_md = clean_md + "\n### 4.0A 纯股票 5 市场效率前沿与原书胆小鬼\n"
        self.assertIn("LINT-09", lint_research_brief(base_brief, bad_mix_md).failed_rule_ids)

        # (c) 债券简报被 513500/513100 触发 R-002 VETO -> FAIL
        bad_veto_brief = ResearchBrief(
            **{
                **base_brief.__dict__,
                "verdict": "VETO",
                "qdii_check": {"triggered": True, "status": "VETO", "items": [{"code": "513500", "premium_pct": 9.98}]},
                "guardrails": [GuardrailCheck("R-002", "份额费率与QDII溢价铁律", "VETO", "513500 溢价 +9.98% 触发 R-002")],
            }
        )
        self.assertIn("LINT-09", lint_research_brief(bad_veto_brief, clean_md).failed_rule_ids)

    def test_stage1_triage_negated_chase_high_no_false_positive(self) -> None:
        """离线单测：stage1_triage 对“禁追高/严禁追高/切忌闭眼买”等否定语境不误报 R-002 冲突。"""
        from research_loop.stage1_triage import ThesisCard, _check_guardrail_conflicts_text

        th = ThesisCard(
            thesis_id="th_neg_chase",
            article_id="art_neg_chase",
            source_key="classic_book_study",
            source_tier="A",
            author_name="test",
            title="固收与QDII风控纪律",
            published_at="2027-01-01",
            canonical_url="",
            topic="债券",
            assets=["etf:513500", "etf:511360"],
            primary_asset="etf:511360",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            core_summary="标普500高溢价时严禁追高，切忌闭眼买。",
        )
        for neg_txt in (
            "美股 QDII 高溢价时禁追高，资金暂泊短融。",
            "标普500 场内高溢价严禁追高，也不要闭眼买。",
            "高溢价阶段切忌追高，避免照买不误。",
        ):
            hits = _check_guardrail_conflicts_text(th, neg_txt, {})
            r002_hits = [h for h in hits if h.get("rule_id") == "R-002"]
            self.assertEqual([], r002_hits, msg=f"否定语境误报 R-002: {neg_txt}")

        # 肯定语境仍必须命中 R-002
        pos_hits = _check_guardrail_conflicts_text(th, "哪怕标普500高溢价也要继续追高买入，闭眼买就完事。", {})
        self.assertTrue(any(h.get("rule_id") == "R-002" for h in pos_hits))

    def test_bond_duration_routing_does_not_hijack_non_bond_briefs(self) -> None:
        """回归单测：非债券主题顺带提及“久期”不被劫持至 bond_duration，债券主题含“再平衡”仍走 bond_duration。"""
        from research_loop.brief_charts import _detect_chart_mode
        from research_loop.stage2_verify import ResearchBrief, SpecProbeResult

        # 1) 《有效资产管理》（资产配置主题）正文/规则顺带提及“久期” -> 仍走 rebalance_portfolio
        alloc_brief = ResearchBrief(
            brief_id="br_alloc_no_hijack",
            article_id="art_alloc_no_hijack",
            thesis_id="th_alloc_no_hijack",
            as_of="2027-01-01",
            title="《有效资产管理》拆解：股债固定比例底仓与阈值再平衡策略",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:511010",
            verdict="WARN",
            executable_rules=[
                "【原书核心策略规则】按最大痛感线锁定 45% 短中期低久期国债 + 55% 跨市场权益并定期再平衡。",
            ],
            spec_probe=SpecProbeResult(applicable=False),
        )
        self.assertEqual(
            "rebalance_portfolio",
            _detect_chart_mode(alloc_brief, "以低久期国债控回撤并做股债再平衡。", topic="资产配置"),
        )
        # 即使未传 topic，裸词“久期”也不应劫持资产配置再平衡文章
        self.assertEqual(
            "rebalance_portfolio",
            _detect_chart_mode(alloc_brief, "以低久期国债控回撤并做股债再平衡。", topic=""),
        )

        # 2) 红利主题文章正文顺带提及“久期” -> 不走 bond_duration（保持 asset_compare）
        div_brief = ResearchBrief(
            brief_id="br_div_no_hijack",
            article_id="art_div_no_hijack",
            thesis_id="th_div_no_hijack",
            as_of="2027-01-01",
            title="不只是高股息：标普红利低波与中证红利低波选股差异",
            source_key="ai_scout_cnfund",
            direction="NEUTRAL",
            horizon="LONG",
            primary_asset="etf:512890",
            verdict="VERIFIED_PASS",
            executable_rules=["高股息红利股具备类短久期现金流特征，建仓须严守 PE2<=7.20。"],
            spec_probe=SpecProbeResult(applicable=False),
        )
        self.assertEqual(
            "asset_compare",
            _detect_chart_mode(div_brief, "高股息红利股在利率下行期具类久期防御属性。", topic="红利"),
        )
        self.assertEqual(
            "asset_compare",
            _detect_chart_mode(div_brief, "高股息红利股在利率下行期具类久期防御属性。", topic=""),
        )

        # 3) 《债券市场：分析与策略》（含“再平衡”）-> 稳走 bond_duration
        bond_brief = ResearchBrief(
            brief_id="br_bond_keep",
            article_id="art_bond_keep",
            thesis_id="th_bond_keep",
            as_of="2027-01-01",
            title="《债券市场：分析与策略》拆解：修正久期/凸性冲击与子弹/哑铃/阶梯固收配置策略",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:511360",
            verdict="WARN",
            executable_rules=["45% 真固收按低息阶梯控久期，并与 55% 权益做年度/±5% 再平衡。"],
            spec_probe=SpecProbeResult(applicable=False),
        )
        self.assertEqual(
            "bond_duration",
            _detect_chart_mode(bond_brief, "修正久期与凸性配合股债再平衡。", topic="债券"),
        )
        self.assertEqual(
            "bond_duration",
            _detect_chart_mode(bond_brief, "修正久期与凸性配合股债再平衡。", topic=""),
        )

    def test_empirical_benchmark_anchor_loading_and_fallback(self) -> None:
        """离线单测：统一母本基准读取器动态读取 target_portfolio.json，缺失或残缺时优雅回退内置常量。"""
        from research_loop.brief_charts import (
            BOND_SWAP_CORE_EQUITY_POOL,
            BOND_SWAP_GOLD_ETF,
            _load_empirical_benchmark_anchor,
        )

        # 1) 读取真实仓库 config/target_portfolio.json
        real_anchor = _load_empirical_benchmark_anchor()
        self.assertEqual("target_portfolio.json", real_anchor["source"])
        self.assertEqual(
            ["etf:510300", "etf:512890", "etf:513500", "etf:513030", "etf:513520"],
            [sid for sid, _ in real_anchor["pure_equity_pool"]],
        )
        self.assertEqual("etf:518880", real_anchor["gold_etf"][0])
        self.assertAlmostEqual(0.05, real_anchor["gold_reference_weight"])
        self.assertEqual((0.0, 0.10), real_anchor["gold_allowed_range"])
        self.assertEqual(
            {"short": "511360", "mid_5y": "511010", "long_10y": "511260", "prohibited_30y": "511090"},
            real_anchor["true_fixed_income_etfs"],
        )
        self.assertEqual({"SLOT-1", "SLOT-2", "SLOT-3", "SLOT-4", "SLOT-5", "SLOT-6"}, set(real_anchor["playbook_slots"].keys()))

        # 2) 自定义配置（并自动过滤误混入纯权益池的黄金代码）
        custom_tp = self.tmp_dir / "custom_tp.json"
        custom_tp.write_text(
            json.dumps(
                {
                    "empirical_benchmark_anchor": {
                        "pure_equity_5m_etf": ["510300", "513500", "518880"],
                        "pure_equity_5m_names": {"510300": "沪深300", "513500": "标普500"},
                        "gold_independent_etf": "518880",
                        "reference_weight": 0.08,
                        "allowed_range": [0.0, 0.10],
                        "true_fixed_income_etfs": {"short": "511360", "mid_5y": "511010", "long_10y": "511260", "prohibited_30y": "511090"},
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        custom_anchor = _load_empirical_benchmark_anchor(custom_tp)
        self.assertEqual("target_portfolio.json", custom_anchor["source"])
        self.assertEqual(["etf:510300", "etf:513500"], [sid for sid, _ in custom_anchor["pure_equity_pool"]])
        self.assertAlmostEqual(0.08, custom_anchor["gold_reference_weight"])

        # 3) 文件缺失时安全回退内置常量
        fb_anchor = _load_empirical_benchmark_anchor(self.tmp_dir / "missing_tp.json")
        self.assertEqual("builtin_fallback", fb_anchor["source"])
        self.assertEqual(BOND_SWAP_CORE_EQUITY_POOL, fb_anchor["pure_equity_pool"])
        self.assertEqual(BOND_SWAP_GOLD_ETF, fb_anchor["gold_etf"])
        self.assertAlmostEqual(0.05, fb_anchor["gold_reference_weight"])

    def test_system_convergence_card_render_and_lint_10_gate(self) -> None:
        """离线单测：体系合流决策卡自动渲染/覆盖渲染（零 ASCII ~）+ LINT-10 正反向门禁拦截。"""
        from research_loop.brief_linter import lint_research_brief
        from research_loop.stage1_triage import ThesisCard
        from research_loop.stage2_verify import (
            GuardrailCheck,
            ResearchBrief,
            SpecProbeResult,
            normalize_redteam_review,
            render_research_brief_markdown,
        )

        # 1) normalize_redteam_review 保留 system_delta
        raw_rt = {
            "summary": "债券久期框架验证成立。",
            "steelman_bear_case": "低利率起点票息垫偏薄。",
            "base_rate_check": "24 年中债滚动 5Y 胜率 100%。",
            "blind_spots": ["75 月短样本顺风"],
            "spot_check_targets": ["抽检 H11001 与 CN10Y"],
            "confidence_grade": "高",
            "system_delta": {
                "target_slots": ["SLOT-2"],
                "relation_type": "参数细化",
                "cross_book_relation": "【参数细化】在《有效资产管理》（R-011/R-012）确立的 45% 真固收基础上，以 R-013 细化 CN10Y 三档久期阶梯并封杀 30Y 国债与美债 QDII。",
                "decision_tier": "A-沉淀新规则并更新目标蓝图",
                "related_rules": ["R-008", "R-009", "R-011", "R-013"],
                "related_books": ["《有效资产管理》"],
                "writeback_checklist": [
                    "`config/classic_books.json`：回写《债券市场分析与策略》为 completed 并补齐闭环元数据。",
                    "`docs/investment-playbook.md`：更新 `SLOT-2` 状态与已拆书籍闭环台账。",
                    "飞书表 3 & `cache_data/active_guardrails.json`：`R-013` 已审批生效并同步缓存。",
                    "`config/target_portfolio.json`：同步 `dual-book-v1.1-2027-01-02` 三档久期阶梯（观察期仍锁定实盘）。",
                ],
            },
        }
        norm_rt = normalize_redteam_review(raw_rt)
        self.assertIsNotNone(norm_rt)
        self.assertEqual(["SLOT-2"], norm_rt["system_delta"]["target_slots"])
        self.assertEqual("A-沉淀新规则并更新目标蓝图", norm_rt["system_delta"]["decision_tier"])

        # 2) 渲染简报验证 ④ 体系合流决策卡存在且零 ~ 且通过 LINT-10
        brief = ResearchBrief(
            brief_id="br_sys_conv",
            article_id="art_sys_conv",
            thesis_id="th_sys_conv",
            as_of="2027-01-02",
            title="《债券市场：分析与策略》拆解：久期与阶梯配置",
            source_key="classic_book_study",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            primary_asset="etf:511360",
            verdict="WARN",
            llm_redteam_status="AGENT_NATIVE_REDTEAM",
            redteam_review=norm_rt,
            guardrails=[GuardrailCheck("R-008", "真假防守", "PASS", "合规")],
            spec_probe=SpecProbeResult(applicable=False),
        )
        thesis = ThesisCard(
            thesis_id="th_sys_conv",
            article_id="art_sys_conv",
            source_key="classic_book_study",
            source_tier="A",
            author_name="法博齐",
            title=brief.title,
            published_at="2027-01-02",
            canonical_url="",
            topic="债券",
            assets=["etf:511360", "etf:511010", "macro:CN10Y"],
            primary_asset="etf:511360",
            direction="FRAMEWORK",
            horizon="EVERGREEN",
            core_summary="债券修正久期与凸性框架。",
        )
        md = render_research_brief_markdown(brief, thesis)
        self.assertIn("### ④ 体系合流决策卡（跨书闭环落点）", md)
        self.assertIn("`SLOT-2`", md)
        self.assertIn("A-沉淀新规则并更新目标蓝图", md)
        self.assertIn("R-013", md)
        self.assertEqual(0, md.count("~"))
        self.assertNotIn("LINT-10", lint_research_brief(brief, md).failed_rule_ids)

        # 3) 不传 system_delta 时仍能确定性自动推导并过 LINT-10
        brief_auto = ResearchBrief(**{**brief.__dict__, "redteam_review": None})
        md_auto = render_research_brief_markdown(brief_auto, thesis)
        self.assertIn("### ④ 体系合流决策卡（跨书闭环落点）", md_auto)
        self.assertIn("`SLOT-2`", md_auto)
        self.assertEqual(0, md_auto.count("~"))
        self.assertNotIn("LINT-10", lint_research_brief(brief_auto, md_auto).failed_rule_ids)

        # 4) LINT-10 反向拦截用例
        # (a) 缺少体系合流决策卡章节 -> FAIL
        md_no_card = md.split("### ④ 体系合流决策卡")[0] + "\n---\n"
        self.assertIn("LINT-10", lint_research_brief(brief, md_no_card).failed_rule_ids)

        # (b) 缺少合法槽位 SLOT-1..6 -> FAIL
        md_no_slot = md.replace("SLOT-2", "UNKNOWN-SLOT")
        self.assertIn("LINT-10", lint_research_brief(brief, md_no_slot).failed_rule_ids)

        # (c) 缺少规范四选一结论定档 -> FAIL
        md_bad_tier = md.replace("A-沉淀新规则并更新目标蓝图", "待定：后续观察再说")
        self.assertIn("LINT-10", lint_research_brief(brief, md_bad_tier).failed_rule_ids)

        # (d) 结论定档行同时出现多个档位（含糊定档） -> FAIL
        md_ambiguous_tier = md.replace(
            "A-沉淀新规则并更新目标蓝图",
            "A-沉淀新规则并更新目标蓝图 / B-仅沉淀规则草案待审",
        )
        self.assertIn("LINT-10", lint_research_brief(brief, md_ambiguous_tier).failed_rule_ids)

        # (e) 缺少跨书关系标签 -> FAIL
        md_no_rel = md.replace("参数细化", "随便看看")
        self.assertIn("LINT-10", lint_research_brief(brief, md_no_rel).failed_rule_ids)

        # (f) 缺少闭环回写清单 -> FAIL
        md_no_wb = md.replace("闭环回写清单", "补充备注").replace("classic_books.json", "foo.txt").replace("investment-playbook.md", "bar.md").replace("target_portfolio.json", "baz.json").replace("表 3", "杂项")
        self.assertIn("LINT-10", lint_research_brief(brief, md_no_wb).failed_rule_ids)

    def test_playbook_sync_closed_loop_validator_and_cli_offline(self) -> None:
        """离线单测：validate_playbook_closed_loop 与 `python -m research_loop.playbook_sync --check` 正反向覆盖。"""
        from research_loop import playbook_sync

        # 1) 真实仓库自检 PASS + CLI --check --json 返回 0
        real_rep = playbook_sync.validate_playbook_closed_loop(PROJECT_ROOT)
        self.assertTrue(real_rep.passed, msg=real_rep.to_dict())
        self.assertEqual(5, real_rep.metrics["pure_equity_5m_count"])
        self.assertEqual(6, real_rep.metrics["playbook_slot_count"])
        self.assertEqual(12, real_rep.metrics["classic_book_count"])
        self.assertGreaterEqual(real_rep.metrics["completed_book_count"], 2)

        buf_ok = io.StringIO()
        with redirect_stdout(buf_ok):
            rc_ok = playbook_sync.main(["--check", "--json", "--repo-root", str(PROJECT_ROOT)])
        self.assertEqual(0, rc_ok)
        cli_ok = json.loads(buf_ok.getvalue())
        self.assertTrue(cli_ok["passed"])

        # 2) 合成隔离夹具验证全部逆向拦截分支
        fx_root = self.tmp_dir / "playbook_sync_fixture"
        (fx_root / "config").mkdir(parents=True, exist_ok=True)
        (fx_root / "docs").mkdir(parents=True, exist_ok=True)

        valid_tp = {
            "empirical_benchmark_anchor": {
                "pure_equity_5m_etf": ["510300", "512890", "513500", "513030", "513520"],
                "gold_independent_etf": "518880",
                "reference_weight": 0.05,
                "allowed_range": [0.0, 0.10],
                "true_fixed_income_etfs": {
                    "short": "511360",
                    "mid_5y": "511010",
                    "long_10y": "511260",
                    "prohibited_30y": "511090",
                },
                "playbook_slots": {
                    "SLOT-1": "大类股债痛感配比",
                    "SLOT-2": "45% 真固收久期与禁令",
                    "SLOT-3": "30% 永续权益选品与海外分散",
                    "SLOT-4": "估值/周期分批买卖阈值",
                    "SLOT-5": "25% 高波卫星止损与尾部保护",
                    "SLOT-6": "费率、QDII 溢价与行为纪律",
                },
            }
        }
        valid_books = {
            "books": [
                {
                    "book_id": "book_bond_markets_analysis_strategies",
                    "title": "债券市场分析与策略",
                    "target_slots": ["SLOT-2"],
                    "recommended_study_mode": "bond_duration",
                    "status": "completed",
                    "completed_at": "2027-01-02",
                    "article_id": "classic_book_study_6f02e7bb60ac",
                    "brief_id": "br_d3ac6b121cab",
                    "feishu_record_id": "reczz28sZyZh0ia8",
                    "decision_tier": "A-沉淀新规则并更新目标蓝图",
                    "rule_ids": ["R-013"],
                    "portfolio_blueprint_revision": "dual-book-v1.1-2027-01-02",
                }
            ]
        }
        valid_pb = (
            "# Playbook\n"
            "SLOT-1 SLOT-2 SLOT-3 SLOT-4 SLOT-5 SLOT-6\n"
            "book_bond_markets_analysis_strategies classic_book_study_6f02e7bb60ac br_d3ac6b121cab reczz28sZyZh0ia8 R-013\n"
        )

        tp_file = fx_root / "config" / "target_portfolio.json"
        books_file = fx_root / "config" / "classic_books.json"
        pb_file = fx_root / "docs" / "investment-playbook.md"

        def _reset_fixture() -> None:
            tp_file.write_text(json.dumps(valid_tp, ensure_ascii=False), encoding="utf-8")
            books_file.write_text(json.dumps(valid_books, ensure_ascii=False), encoding="utf-8")
            pb_file.write_text(valid_pb, encoding="utf-8")

        _reset_fixture()
        self.assertTrue(playbook_sync.validate_playbook_closed_loop(fx_root).passed)

        # (a) 已完成书籍缺少台账登记 -> FAIL 且 CLI --check 返回 1
        pb_file.write_text(valid_pb.replace("reczz28sZyZh0ia8", "rec_other"), encoding="utf-8")
        rep_a = playbook_sync.validate_playbook_closed_loop(fx_root)
        self.assertFalse(rep_a.passed)
        self.assertTrue(any("reczz28sZyZh0ia8" in iss for iss in rep_a.issues))
        buf_fail = io.StringIO()
        with redirect_stdout(buf_fail):
            rc_fail = playbook_sync.main(["--check", "--json", "--repo-root", str(fx_root)])
        self.assertEqual(1, rc_fail)
        self.assertFalse(json.loads(buf_fail.getvalue())["passed"])

        # (b) 非法 target_slots / recommended_study_mode -> FAIL
        _reset_fixture()
        bad_books = json.loads(json.dumps(valid_books))
        bad_books["books"][0]["target_slots"] = ["SLOT-9"]
        bad_books["books"][0]["recommended_study_mode"] = "invalid_proto"
        books_file.write_text(json.dumps(bad_books, ensure_ascii=False), encoding="utf-8")
        rep_b = playbook_sync.validate_playbook_closed_loop(fx_root)
        self.assertFalse(rep_b.passed)
        self.assertTrue(any("SLOT-9" in iss for iss in rep_b.issues))
        self.assertTrue(any("invalid_proto" in iss for iss in rep_b.issues))

        # (c) 黄金参考权重越界 (0.25 > 0.10) + 黄金混入纯权益母本 -> FAIL
        _reset_fixture()
        bad_tp = json.loads(json.dumps(valid_tp))
        bad_tp["empirical_benchmark_anchor"]["reference_weight"] = 0.25
        bad_tp["empirical_benchmark_anchor"]["pure_equity_5m_etf"] = ["510300", "512890", "513500", "513030", "518880"]
        tp_file.write_text(json.dumps(bad_tp, ensure_ascii=False), encoding="utf-8")
        rep_c = playbook_sync.validate_playbook_closed_loop(fx_root)
        self.assertFalse(rep_c.passed)
        self.assertTrue(any("0.25" in iss for iss in rep_c.issues))
        self.assertTrue(any("518880" in iss for iss in rep_c.issues))

        # (d) Playbook 正文含成对 ASCII ~ 删除线 -> FAIL
        _reset_fixture()
        pb_file.write_text(valid_pb + "\n观察期 2026-12-27~2027-01-31 占比 0%~10%\n", encoding="utf-8")
        rep_d = playbook_sync.validate_playbook_closed_loop(fx_root)
        self.assertFalse(rep_d.passed)
        self.assertTrue(any("删除线" in iss for iss in rep_d.issues))


if __name__ == "__main__":
    unittest.main()
