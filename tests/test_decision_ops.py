"""decision_ops 与 settlement_series 全量单元测试。

覆盖：
  - Spec v1 7 类算子 + ALL/ANY 组合与语法拦截
  - 严格 as_of 切片防未来函数、DATA_UNAVAILABLE / DATA_STALE（auto vs manual 新鲜度分层）
  - 跨币种裸减拦截（CNY vs USD -> DATA_UNAVAILABLE）
  - paper_portfolios 缺失或起点 <= 2026-12-12 优雅降级与正常 Alpha 计算
  - Brier 分计算、双轨月度 KPI、N<20 小样本提示、Canary 抽样与季度核心 ETF 池 FNR 扫描
  - 两级写权限防火墙（独占列 vs 空值协管列 vs 人类列硬拦截）与闭环锁定保护
  - 字段级 diff 幂等、状态跃迁告警去重与 --dry-run 零副作用
  - LarkCliAdapter 命令合规性（仅 +field-list/+record-list/+record-upsert，limit<=200，独立 tmpdir）
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional
from unittest.mock import patch

import pandas as pd

from data_access.market.settlement_series import (
    PointObservation,
    SettlementSeriesProvider,
    WindowObservation,
    slice_series_as_of,
    slice_window_as_of,
)
from decision_ops.evaluator import (
    compute_brier_score,
    compute_monthly_kpi,
    compute_paper_alpha,
    evaluate_spec,
    scan_quarterly_fnr,
)
from decision_ops.feishu_bitable import (
    BitableError,
    LarkCliAdapter,
    OpenApiAdapter,
    create_bitable_adapter,
    extract_link_record_ids,
    normalize_link_field_value,
    normalize_url_field_value,
)
from decision_ops.spec_schema import SUPPORTED_VERSIONS, validate_spec_json
from decision_ops.sync_service import (
    DEFAULT_CONFIG_PATH,
    DecisionSyncService,
    SyncAuditLedger,
    WriteFirewallViolation,
    filter_writable_patch,
    load_sync_config,
)


class FakeSeriesProvider:
    """内存可控的行情/估值/利率/纸面组合序列供给器（纯离线确定性测试）。"""

    def __init__(self, series_map: Dict[str, Dict[str, Any]], paper_frozen_at: str = "2026-12-12"):
        self.series_map = series_map
        self.paper_frozen_at = paper_frozen_at
        self.paper_db_path = Path("/nonexistent/paper_portfolios.db")

    def _entry(self, series_id: str) -> Optional[Dict[str, Any]]:
        return self.series_map.get(series_id)

    def get_point_as_of(
        self,
        series_id: str,
        as_of: str,
        adjust: str = "hfq",
        max_staleness_days: Optional[int] = None,
    ) -> PointObservation:
        meta = self._entry(series_id)
        if meta is None:
            return PointObservation(
                available=False,
                status="DATA_UNAVAILABLE",
                currency="UNKNOWN",
                source="fake",
                reason=f"DATA_UNAVAILABLE: missing {series_id}",
            )
        limit = max_staleness_days if max_staleness_days is not None else int(meta.get("max_staleness_days", 10))
        return slice_series_as_of(
            meta["df"],
            as_of=as_of,
            max_staleness_days=limit,
            currency=meta.get("currency", "CNY"),
            source=meta.get("source", f"fake:{series_id}"),
            source_tier=meta.get("source_tier", "auto"),
        )

    def get_window_as_of(
        self,
        series_id: str,
        start_date: str,
        as_of: str,
        adjust: str = "hfq",
        max_staleness_days: Optional[int] = None,
    ) -> WindowObservation:
        if series_id.startswith("paper:") and start_date <= self.paper_frozen_at:
            return WindowObservation(
                available=False,
                status="DATA_UNAVAILABLE",
                currency="CNY",
                source="paper_ledger",
                reason=f"DATA_UNAVAILABLE: 起点 {start_date} 不晚于冻结日 {self.paper_frozen_at}",
            )
        meta = self._entry(series_id)
        if meta is None:
            return WindowObservation(
                available=False,
                status="DATA_UNAVAILABLE",
                currency="UNKNOWN",
                source="fake",
                reason=f"DATA_UNAVAILABLE: missing {series_id}",
            )
        limit = max_staleness_days if max_staleness_days is not None else int(meta.get("max_staleness_days", 10))
        return slice_window_as_of(
            meta["df"],
            start_date=start_date,
            as_of=as_of,
            max_staleness_days=limit,
            currency=meta.get("currency", "CNY"),
            source=meta.get("source", f"fake:{series_id}"),
            source_tier=meta.get("source_tier", "auto"),
        )


class FakeBitableAdapter:
    adapter_name = "fake-bitable"

    def __init__(self, fields_by_table: Dict[str, List[Dict[str, Any]]], records_by_table: Dict[str, List[Dict[str, Any]]]):
        self.fields_by_table = fields_by_table
        self.records_by_table = records_by_table
        self.writes: List[Dict[str, Any]] = []

    def list_fields(self, base_token: str, table_id: str) -> List[Dict[str, Any]]:
        return list(self.fields_by_table.get(table_id, []))

    def list_records(self, base_token: str, table_id: str, *, view_id=None, limit=200) -> List[Dict[str, Any]]:
        return [
            {"record_id": r["record_id"], "fields": dict(r["fields"])}
            for r in self.records_by_table.get(table_id, [])
        ]

    def upsert_record(self, base_token: str, table_id: str, fields: Mapping[str, Any], *, record_id=None) -> Dict[str, Any]:
        self.writes.append({"table_id": table_id, "record_id": record_id, "fields": dict(fields)})
        for r in self.records_by_table.get(table_id, []):
            if r["record_id"] == record_id:
                r["fields"].update(fields)
                break
        return {"ok": True, "updated": True}


def _df(pairs: List[tuple]) -> pd.DataFrame:
    return pd.DataFrame([{"date": pd.Timestamp(d), "value": float(v)} for d, v in pairs])


class SpecSchemaTest(unittest.TestCase):
    def test_valid_and_invalid_specs(self):
        good = json.dumps(
            {
                "version": "1.0",
                "logic": "ANY",
                "rules": [
                    {"metric": "drawdown", "symbol": "etf:510880", "mode": "from_entry", "op": "<=", "threshold": -0.15},
                    {"metric": "dividend_yield", "series": "dy:csindex:000922:spread_cn10y", "op": "<", "threshold": 2.0},
                ],
            }
        )
        res = validate_spec_json(good)
        self.assertTrue(res.valid)
        self.assertEqual("VALID", res.status)
        self.assertEqual(2, len(res.spec.rules))

        self.assertEqual("EMPTY", validate_spec_json("   ").status)
        bad_op = validate_spec_json(
            {"version": "1.0", "logic": "ALL", "rules": [{"metric": "unknown", "op": ">", "threshold": 1}]}
        )
        self.assertEqual("SPEC_ERROR", bad_op.status)

        bad_nan = validate_spec_json(
            {"version": "1.0", "logic": "ALL", "rules": [{"metric": "price_level", "symbol": "etf:510880", "op": ">", "threshold": float("nan")}]}
        )
        self.assertEqual("SPEC_ERROR", bad_nan.status)

        missing_bench = validate_spec_json(
            {"version": "1.0", "logic": "ALL", "rules": [{"metric": "excess_return_pct", "symbol": "etf:510880", "op": ">", "threshold": 0.05}]}
        )
        self.assertEqual("SPEC_ERROR", missing_bench.status)


class EvaluatorSevenOperatorsAndGuardsTest(unittest.TestCase):
    def setUp(self):
        self.provider = FakeSeriesProvider(
            {
                "etf:510880": {
                    "df": _df([("2026-12-15", 1.00), ("2026-12-20", 1.15), ("2026-12-25", 0.90), ("2026-12-26", 0.92), ("2026-12-30", 1.40)]),
                    "currency": "CNY",
                },
                "etf:510300": {
                    "df": _df([("2026-12-15", 4.00), ("2026-12-25", 4.00), ("2026-12-26", 4.04)]),
                    "currency": "CNY",
                },
                "etf:518880": {
                    "df": _df([("2026-12-15", 6.00), ("2026-12-26", 6.60)]),
                    "currency": "CNY",
                },
                "gold:comex": {
                    "df": _df([("2026-12-15", 2600.0), ("2026-12-26", 2860.0)]),
                    "currency": "USD",
                },
                "macro:US10Y": {
                    "df": _df([("2026-12-15", 4.40), ("2026-12-25", 3.90)]),
                    "currency": "PCT",
                },
                "dy:csindex:000922:spread_cn10y": {
                    "df": _df([("2026-12-15", 3.20), ("2026-12-26", 1.85)]),
                    "currency": "PCT",
                },
                "val:wind_a:pe_pct": {
                    "df": _df([("2026-12-01", 28.5)]),
                    "currency": "PCT",
                    "source_tier": "manual",
                    "max_staleness_days": 45,
                },
                "paper:mechanical_50_50": {
                    "df": _df([("2026-12-15", 1.00), ("2026-12-26", 1.02)]),
                    "currency": "CNY",
                },
            }
        )

    def test_all_seven_operators_and_strict_as_of_no_lookahead(self):
        # 1. return_pct + 防未来函数（2026-12-30 的 1.40 在 as_of=2026-12-26 时绝对不可见）
        s_ret = validate_spec_json(
            {"version": "1.0", "logic": "ALL", "rules": [{"metric": "return_pct", "symbol": "etf:510880", "op": ">", "threshold": 0.0}]}
        ).spec
        out = evaluate_spec(s_ret, entry_date="2026-12-15", as_of="2026-12-26", provider=self.provider, mode="settle")
        self.assertEqual("MISS", out.status)
        self.assertAlmostEqual(-8.0, out.return_pct, places=2)

        # 2. excess_return_pct（同币种 CNY）
        s_ex = validate_spec_json(
            {
                "version": "1.0",
                "logic": "ALL",
                "rules": [
                    {"metric": "excess_return_pct", "symbol": "etf:518880", "benchmark": "etf:510300", "op": ">", "threshold": 0.05}
                ],
            }
        ).spec
        out_ex = evaluate_spec(s_ex, entry_date="2026-12-15", as_of="2026-12-26", provider=self.provider, mode="settle")
        self.assertEqual("HIT", out_ex.status)
        self.assertAlmostEqual(9.0, out_ex.excess_pct, places=2)

        # 3. drawdown (from_entry vs from_peak)
        s_dd_peak = validate_spec_json(
            {"version": "1.0", "logic": "ALL", "rules": [{"metric": "drawdown", "symbol": "etf:510880", "mode": "from_peak", "op": "<=", "threshold": -0.20}]}
        ).spec
        # peak=1.15, trough=0.90 -> -21.74% <= -20% -> TRIGGERED
        out_dd = evaluate_spec(s_dd_peak, entry_date="2026-12-15", as_of="2026-12-26", provider=self.provider, mode="kill")
        self.assertEqual("TRIGGERED", out_dd.status)

        # 4. macro_rate + 5. dividend_yield + 6. valuation_pct(manual 45天不误报) + 7. price_level
        s_multi = validate_spec_json(
            {
                "version": "1.0",
                "logic": "ALL",
                "rules": [
                    {"metric": "macro_rate", "series": "US10Y", "op": "<=", "threshold": 4.0},
                    {"metric": "dividend_yield", "series": "dy:csindex:000922:spread_cn10y", "op": "<", "threshold": 2.0},
                    {"metric": "valuation_pct", "series": "wind_a_pe_pct", "op": "<", "threshold": 30.0},
                    {"metric": "price_level", "symbol": "etf:518880", "op": ">=", "threshold": 6.5},
                ],
            }
        ).spec
        out_m = evaluate_spec(s_multi, entry_date="2026-12-15", as_of="2026-12-26", provider=self.provider, mode="settle")
        self.assertEqual("HIT", out_m.status)

    def test_cross_currency_naked_subtraction_forbidden(self):
        s_cross = validate_spec_json(
            {
                "version": "1.0",
                "logic": "ALL",
                "rules": [
                    {"metric": "excess_return_pct", "symbol": "etf:518880", "benchmark": "gold:comex", "op": ">", "threshold": 0.0}
                ],
            }
        ).spec
        out = evaluate_spec(s_cross, entry_date="2026-12-15", as_of="2026-12-26", provider=self.provider, mode="settle")
        self.assertEqual("DATA_UNAVAILABLE", out.status)
        self.assertIn("跨币种", out.reason)

    def test_stale_auto_source_fails_closed(self):
        # auto 序列超过 5 天即 DATA_STALE -> DATA_UNAVAILABLE
        s_price = validate_spec_json(
            {"version": "1.0", "logic": "ALL", "rules": [{"metric": "price_level", "symbol": "etf:518880", "op": ">", "threshold": 5.0}]}
        ).spec
        out = evaluate_spec(s_price, entry_date="2026-12-15", as_of="2027-01-10", provider=self.provider, mode="settle")
        self.assertEqual("DATA_UNAVAILABLE", out.status)
        self.assertIn("过期", out.reason)

    def test_paper_portfolio_alpha_and_graceful_degradation(self):
        # 1. 起点晚于冻结日且有净值 -> 正常算 Alpha
        alpha, note = compute_paper_alpha(
            10.0, "mechanical_50_50", entry_date="2026-12-15", as_of="2026-12-26", provider=self.provider
        )
        self.assertAlmostEqual(8.0, alpha, places=2)
        self.assertIn("OK", note)

        # 2. 起点 <= 2026-12-12 -> 优雅降级 DATA_UNAVAILABLE，不抛异常
        alpha_pre, note_pre = compute_paper_alpha(
            10.0, "mechanical_50_50", entry_date="2026-12-10", as_of="2026-12-26", provider=self.provider
        )
        self.assertIsNone(alpha_pre)
        self.assertIn("DATA_UNAVAILABLE", note_pre)

        # 3. 真实 SettlementSeriesProvider 面对缺失 DB 时优雅降级
        with tempfile.TemporaryDirectory() as tmp:
            real_provider = SettlementSeriesProvider(
                cache_dir=Path(tmp) / "cache",
                paper_db_path=Path(tmp) / "missing.db",
            )
            a_miss, n_miss = compute_paper_alpha(
                5.0, "research_20", entry_date="2026-12-15", as_of="2026-12-26", provider=real_provider
            )
            self.assertIsNone(a_miss)
            self.assertIn("DATA_UNAVAILABLE", n_miss)

    def test_brier_score_computation(self):
        self.assertAlmostEqual(0.09, compute_brier_score("70%", "HIT(1)"), places=4)
        self.assertAlmostEqual(0.64, compute_brier_score("80%", "MISS(0)"), places=4)
        self.assertIsNone(compute_brier_score("70%", "DATA_UNAVAILABLE"))
        self.assertIsNone(compute_brier_score("", "HIT(1)"))


class FirewallIdempotencyAndSyncServiceTest(unittest.TestCase):
    def setUp(self):
        self.config = load_sync_config(DEFAULT_CONFIG_PATH)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.ledger = SyncAuditLedger(self.tmp_path / "decision_sync.db")

        self.provider = FakeSeriesProvider(
            {
                "etf:510880": {
                    "df": _df([("2026-12-15", 1.00), ("2026-12-20", 0.80), ("2026-12-26", 0.82)]),
                    "currency": "CNY",
                },
                "etf:510300": {
                    "df": _df([("2026-12-15", 4.00), ("2026-12-26", 4.20)]),
                    "currency": "CNY",
                },
                "etf:518880": {
                    "df": _df([("2026-09-25", 5.00), ("2026-12-26", 6.25)]),
                    "currency": "CNY",
                },
                "etf:513500": {
                    "df": _df([("2026-09-25", 1.50), ("2026-12-26", 1.65)]),
                    "currency": "CNY",
                },
                "paper:research_20": {
                    "df": _df([("2026-12-15", 1.00), ("2026-12-26", 1.01)]),
                    "currency": "CNY",
                },
            }
        )

        # 构造表字段定义供 --check 校验
        fields_by_table = {}
        for tkey, tmeta in self.config["tables"].items():
            tid = tmeta["table_id"]
            if tid.startswith("TBD"):
                continue
            fields_by_table[tid] = [
                {"field_id": v.get("field_id") or f"fld_{k}", "field_name": v["name"], "type": "text"}
                for k, v in self.config["field_map"][tkey].items()
            ]
        self.fields_by_table = fields_by_table

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_two_tier_write_firewall_blocks_human_and_nonempty_canary(self):
        existing = {
            "人类三行原件": "我的原始逻辑",
            "Canary抽检状态": "已抽检-无误",
            "失效监控状态": "WATCHING",
        }
        # 1. 企图写人类列 -> 必须硬抛出 WriteFirewallViolation
        with self.assertRaises(WriteFirewallViolation):
            filter_writable_patch({"human_3line_thesis": "篡改"}, existing, self.config, strict=True)

        # 2. 企图写 AI Spec 列 -> 必须硬抛出 WriteFirewallViolation
        with self.assertRaises(WriteFirewallViolation):
            filter_writable_patch({"kill_spec_json": "{}"}, existing, self.config, strict=True)

        # 3. 协管列 Canary 非空时拒绝覆写，独占列允许更新
        patch, notes = filter_writable_patch(
            {"canary_audit_status": "本月待盲抽", "auto_kill_status": "TRIGGERED"},
            existing,
            self.config,
            strict=True,
        )
        self.assertEqual({"失效监控状态": "TRIGGERED"}, patch)
        self.assertTrue(any("保护非空协管列" in n for n in notes))

        # 4. 协管列 Canary 为空时允许写一次
        patch2, _ = filter_writable_patch(
            {"canary_audit_status": "本月待盲抽"},
            {"Canary抽检状态": ""},
            self.config,
            strict=True,
        )
        self.assertEqual({"Canary抽检状态": "本月待盲抽"}, patch2)

    def test_three_table_write_firewall_articles_decisions_rules(self):
        # ── 表 1 (articles)：AI 独占列可更新、空白元数据可补填、7 个人类列硬拦截 ──
        art_create_patch, _ = filter_writable_patch(
            {
                "article_id": "art_20261227_001",
                "title": "债市久期策略复盘",
                "author": "葫芦军师",
                "published_at": "2026-12-27",
                "external_url": "https://example.com/a1",
                "topic": "债券",
                "source_tier_label": "Tier A · 葫芦军师",
                "related_etf_sectors": "511010,511020",
                "ai_gate_status": "PASS",
                "ai_gate_score": 86.5,
                "ai_thesis_conflict_summary": "主论点：中短债占优；冲突：久期暴露需控风险",
            },
            {},
            self.config,
            table_key="articles",
            is_create=True,
            strict=True,
        )
        self.assertEqual("art_20261227_001", art_create_patch["article_id"])
        self.assertEqual("债市久期策略复盘", art_create_patch["文章标题"])
        self.assertEqual(86.5, art_create_patch["AI门控评分"])
        self.assertEqual("Tier A · 葫芦军师", art_create_patch["信源与等级"])

        # 新增 5 个表 1 收件箱可见字段映射与 script_fill_if_empty 防火墙校验
        expected_visible_map = {
            "core_thesis": ("核心主张", "fldgC6xMZb"),
            "retained_evidence": ("可保留的证据", "fldMwBF0CO"),
            "counterexamples_limits": ("反例与局限", "fldoxqGRO4"),
            "falsification_condition": ("改判条件", "fld1pG0KOV"),
            "next_check": ("下一步核查", "fld7qRlzWM"),
        }
        for lk, (cname, fid) in expected_visible_map.items():
            self.assertEqual(cname, self.config["field_map"]["articles"][lk]["name"])
            self.assertEqual(fid, self.config["field_map"]["articles"][lk]["field_id"])
            self.assertIn(lk, self.config["table_write_policies"]["articles"]["script_fill_if_empty_fields"])

        vis_create_patch, _ = filter_writable_patch(
            {
                "core_thesis": "[BULLISH/LONG] 核心主张",
                "retained_evidence": "硬数字 + 原文链接: https://example.com/a1",
                "counterexamples_limits": "单源未复核勿直采",
                "falsification_condition": "跌破10M均线",
                "next_check": "查阅简报",
            },
            {},
            self.config,
            table_key="articles",
            is_create=True,
            strict=True,
        )
        self.assertEqual(5, len(vis_create_patch))

        vis_update_patch, vis_notes = filter_writable_patch(
            {
                "core_thesis": "AI拟覆盖核心主张",
                "retained_evidence": "AI拟覆盖证据",
                "counterexamples_limits": "AI补填局限",
                "falsification_condition": "AI补填改判",
                "next_check": "AI补填核查",
            },
            {
                "核心主张": "人类手写核心主张",
                "可保留的证据": "人类手写证据",
            },
            self.config,
            table_key="articles",
            is_create=False,
            strict=True,
        )
        self.assertNotIn("核心主张", vis_update_patch)
        self.assertNotIn("可保留的证据", vis_update_patch)
        self.assertEqual("AI补填局限", vis_update_patch["反例与局限"])
        self.assertEqual("AI补填改判", vis_update_patch["改判条件"])
        self.assertEqual("AI补填核查", vis_update_patch["下一步核查"])
        self.assertTrue(any("保护非空协管列 核心主张" in n for n in vis_notes))
        self.assertTrue(any("保护非空协管列 可保留的证据" in n for n in vis_notes))

        # 更新已有收件箱行：已有标题/链接不被覆写，空白作者可补填，AI 独占列允许更新
        art_existing = {
            "文章标题": "人类手写标题",
            "外部原文": "https://example.com/inbox",
            "AI门控评分": 70.0,
        }
        art_update_patch, art_notes = filter_writable_patch(
            {
                "title": "AI改写标题",
                "author": "Vanguard",
                "ai_gate_score": 88.0,
                "ai_gate_status": "PASS",
            },
            art_existing,
            self.config,
            table_key="articles",
            is_create=False,
            strict=True,
        )
        self.assertNotIn("文章标题", art_update_patch)
        self.assertEqual("Vanguard", art_update_patch["作者"])
        self.assertEqual(88.0, art_update_patch["AI门控评分"])
        self.assertEqual("PASS", art_update_patch["AI门禁状态"])
        self.assertTrue(any("保护非空协管列 文章标题" in n for n in art_notes))

        # 表 1 全部 7 个人类不可写列无论建行还是更新均必须物理拦截
        for immutable_key in (
            "r0_triage_action",
            "triage_done",
            "eval_progress",
            "eval_date",
            "my_initial_view",
            "my_conclusion",
            "ai_reference",
        ):
            for flag_create in (True, False):
                with self.assertRaises(WriteFirewallViolation, msg=f"articles.{immutable_key} is_create={flag_create}"):
                    filter_writable_patch(
                        {immutable_key: "非法写入"},
                        {},
                        self.config,
                        table_key="articles",
                        is_create=flag_create,
                        strict=True,
                    )

        # DecisionSyncService.upsert_article_record 便捷写入接口与 dry_run
        bitable = FakeBitableAdapter(self.fields_by_table, {self.config["tables"]["articles"]["table_id"]: []})
        svc = DecisionSyncService(
            config=self.config,
            bitable=bitable,
            series_provider=self.provider,
            audit_ledger=self.ledger,
        )
        dry_res = svc.upsert_article_record(
            {"article_id": "art_01", "title": "测试文章", "ai_gate_score": 82.0},
            dry_run=True,
        )
        self.assertFalse(dry_res["written"])
        self.assertEqual(0, len(bitable.writes))
        real_res = svc.upsert_article_record(
            {"article_id": "art_01", "title": "测试文章", "ai_gate_score": 82.0},
            dry_run=False,
        )
        self.assertTrue(real_res["written"])
        self.assertEqual(1, len(bitable.writes))
        self.assertEqual("art_01", bitable.writes[0]["fields"]["article_id"])

        # ── 表 2 (decisions)：建草稿行允许 Spec/来源文章，但 6 个人类核心列与闭环锁定硬拦截 ──
        dec_create_patch, _ = filter_writable_patch(
            {
                "title": "红利低波相对沪深300超额",
                "source_article": ["recArt001"],
                "entry_date": "2026-12-27",
                "due_date": "2027-06-27",
                "risk_tier": "R1纯预测",
                "eval_spec_json": "{\"version\":\"1.0\"}",
                "kill_spec_json": "{\"version\":\"1.0\"}",
                "ai_redteam_summary": "反例1 + 抽检靶点1",
                "auto_spec_status": "VALID",
            },
            {},
            self.config,
            table_key="decisions",
            is_create=True,
            strict=True,
        )
        self.assertEqual(["recArt001"], dec_create_patch["来源文章"])
        self.assertEqual("VALID", dec_create_patch["Spec校验状态"])

        # 即使 is_create=True，表 2 的 6 个人类核心列也绝不允许写入
        for human_key in (
            "human_3line_thesis",
            "prob_bucket",
            "spot_check_dissent",
            "spot_check_note",
            "discipline_status",
            "human_reasoning_grade",
        ):
            with self.assertRaises(WriteFirewallViolation, msg=f"decisions.{human_key} is_create=True"):
                filter_writable_patch(
                    {human_key: "禁止代写"},
                    {},
                    self.config,
                    table_key="decisions",
                    is_create=True,
                    strict=True,
                )

        # 闭环锁定记录在防火墙层直接硬拦截（除非 allow_locked=True）
        locked_existing = {"纪律执行状态": "闭环锁定", "失效监控状态": "WATCHING"}
        with self.assertRaises(WriteFirewallViolation):
            filter_writable_patch(
                {"auto_kill_status": "TRIGGERED"},
                locked_existing,
                self.config,
                table_key="decisions",
                is_create=False,
                strict=True,
            )
        forced_patch, _ = filter_writable_patch(
            {"auto_kill_status": "TRIGGERED"},
            locked_existing,
            self.config,
            table_key="decisions",
            is_create=False,
            strict=True,
            allow_locked=True,
        )
        self.assertEqual({"失效监控状态": "TRIGGERED"}, forced_patch)

        # ── 表 3 (rules)：仅允许建行且 lifecycle_status 强制限定「草案待审」 ──
        rule_patch, _ = filter_writable_patch(
            {
                "rule_id_name": "R-010 债基久期口径校验",
                "root_cause": "AI口径或事实错",
                "linked_cases": ["recDec001"],
                "feedback_target": ["Prompt2-事实"],
                "patch_text": "引用债基久期必须核对最新季报组合久期",
                "lifecycle_status": "草案待审",
            },
            {},
            self.config,
            table_key="rules",
            is_create=True,
            strict=True,
        )
        self.assertEqual("草案待审", rule_patch["审批与生命周期"])
        self.assertEqual(["recDec001"], rule_patch["关联复盘案例"])

        # 表 3 严禁写「已注入生效」或「升维为代码校验」或「已淘汰归档」
        for forbidden_status in ("已注入生效", "升维为代码校验", "已淘汰归档", ""):
            with self.assertRaises(WriteFirewallViolation, msg=f"rules.lifecycle_status={forbidden_status!r}"):
                filter_writable_patch(
                    {"rule_id_name": "R-011", "lifecycle_status": forbidden_status},
                    {},
                    self.config,
                    table_key="rules",
                    is_create=True,
                    strict=True,
                )

        # 表 3 严禁写生效版本，且严禁任何 is_create=False 更新操作
        with self.assertRaises(WriteFirewallViolation):
            filter_writable_patch(
                {"effective_version": "Prompt v2.0"},
                {},
                self.config,
                table_key="rules",
                is_create=True,
                strict=True,
            )
        with self.assertRaises(WriteFirewallViolation):
            filter_writable_patch(
                {"lifecycle_status": "草案待审"},
                {"审批与生命周期": "草案待审"},
                self.config,
                table_key="rules",
                is_create=False,
                strict=True,
            )

    def test_daily_monitor_idempotent_dedup_dry_run_and_lock(self):
        kill_spec = json.dumps(
            {"version": "1.0", "logic": "ANY", "rules": [{"metric": "drawdown", "symbol": "etf:510880", "mode": "from_entry", "op": "<=", "threshold": -0.15}]}
        )
        records = [
            {
                "record_id": "rec_active",
                "fields": {
                    "预测命题": "红利ETF持仓",
                    "风险档位": "R2实盘决策",
                    "观察起点": "2026-12-15",
                    "复盘日期": "2027-03-15",
                    "失效监控Spec": kill_spec,
                    "纪律执行状态": "未触发失效",
                },
            },
            {
                "record_id": "rec_locked",
                "fields": {
                    "预测命题": "已闭环旧单",
                    "风险档位": "R2实盘决策",
                    "观察起点": "2026-12-15",
                    "复盘日期": "2027-03-15",
                    "失效监控Spec": kill_spec,
                    "纪律执行状态": "闭环锁定",
                },
            },
        ]
        bitable = FakeBitableAdapter(self.fields_by_table, {self.config["tables"]["decisions"]["table_id"]: records})
        svc = DecisionSyncService(
            config=self.config,
            bitable=bitable,
            series_provider=self.provider,
            audit_ledger=self.ledger,
            outputs_dir=self.tmp_path / "outputs",
            webhook_url="https://example.invalid/webhook",
        )

        # 1. --dry-run 严格零写飞书、零发告警、零落盘状态机
        with patch("decision_ops.sync_service.send_webhook_card", wraps=lambda card, **kw: {"sent": False, "dry_run": kw.get("dry_run")}) as mock_send:
            res_dry = svc.run_daily_monitor(as_of="2026-12-26", dry_run=True)
            self.assertEqual(0, len(bitable.writes))
            self.assertEqual(1, res_dry["skipped_locked"])
            self.assertEqual(1, res_dry["newly_triggered_count"])
            self.assertEqual(0, res_dry["alerts_sent"])
            self.assertIsNone(self.ledger.get_record_state("rec_active"))
            mock_send.assert_called_once()

        # 2. 首次正式跑：写入 1 条 + 状态跃迁触发 1 次告警 + 跳过闭环锁定记录
        with patch("decision_ops.sync_service.send_webhook_card", return_value={"sent": True}) as mock_send:
            res1 = svc.run_daily_monitor(as_of="2026-12-26", dry_run=False)
            self.assertEqual(1, len(bitable.writes))
            self.assertEqual("rec_active", bitable.writes[0]["record_id"])
            self.assertEqual("TRIGGERED", bitable.writes[0]["fields"]["失效监控状态"])
            self.assertEqual(1, res1["alerts_sent"])
            mock_send.assert_called_once()

        # 3. 再次以相同数据重跑：幂等 0 写入、0 重复告警！
        with patch("decision_ops.sync_service.send_webhook_card", return_value={"sent": True}) as mock_send:
            res2 = svc.run_daily_monitor(as_of="2026-12-26", dry_run=False)
            self.assertEqual(1, len(bitable.writes))  # 仍为之前的 1 次
            self.assertEqual(0, res2["records_updated"])
            self.assertEqual(0, res2["newly_triggered_count"])
            self.assertEqual(0, res2["alerts_sent"])
            mock_send.assert_not_called()

    def test_settle_brier_alpha_and_monthly_kpi_with_canary_and_fnr(self):
        eval_spec = json.dumps(
            {
                "version": "1.0",
                "logic": "ALL",
                "rules": [
                    {"metric": "return_pct", "symbol": "etf:510300", "op": ">", "threshold": 0.02}
                ],
            }
        )
        records = [
            {
                "record_id": "rec_r2",
                "fields": {
                    "预测命题": "沪深300反弹",
                    "风险档位": "R2实盘决策",
                    "人类三行原件": "1.买300 2.1年/10% 3.跌10%认错",
                    "失效条件": "跌10%",
                    "事前把握度": "70%",
                    "观察起点": "2026-12-15",
                    "复盘日期": "2026-12-26",
                    "对照纸面组合档位": "research_20",
                    "判定规则Spec": eval_spec,
                    "抽检与异议": "已抽检-修正或反驳AI",
                    "纪律执行状态": "已按约执行",
                    "推理质量": "有充分支持",
                },
            }
        ]
        bitable = FakeBitableAdapter(self.fields_by_table, {self.config["tables"]["decisions"]["table_id"]: records})
        holdings_file = self.tmp_path / "holdings.json"
        holdings_file.write_text(json.dumps({"holdings": [{"code": "513500", "name": "标普500ETF"}]}), encoding="utf-8")

        svc = DecisionSyncService(
            config=self.config,
            bitable=bitable,
            series_provider=self.provider,
            audit_ledger=self.ledger,
            holdings_path=holdings_file,
            outputs_dir=self.tmp_path / "outputs",
        )

        # 1. 到期自动结算（R2 扣 30bps：5.00% - 0.30% = 4.70%；paper ret=1.00% -> Alpha=+3.70%；Brier=(0.7-1)^2=0.09）
        with patch("decision_ops.sync_service.send_webhook_card", return_value={"sent": True}):
            res = svc.run_settle(as_of="2026-12-27", dry_run=False)
        self.assertEqual(1, res["newly_settled_count"])
        written = bitable.writes[0]["fields"]
        self.assertEqual("HIT(1)", written["客观结算结果"])
        self.assertAlmostEqual(4.7, written["含息实际收益(%)"], places=2)
        self.assertAlmostEqual(3.7, written["相对纸面组合Alpha(%)"], places=2)
        self.assertAlmostEqual(0.09, written["单条Brier分"], places=4)
        self.assertRegex(written["自动结算时间"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        # 2. 月度 KPI 聚合 + Canary 空值写入 + 季度 FNR 扫描（自动过滤 holdings 里的 513500，保留 518880）
        with patch("decision_ops.sync_service.send_webhook_card", return_value={"sent": True}):
            kpi = svc.run_kpi_rollup(as_of="2026-12-31", dry_run=False, include_fnr=True)
        self.assertEqual("rec_r2", kpi["canary_target"]["record_id"])
        self.assertEqual("本月待盲抽", records[0]["fields"]["Canary抽检状态"])
        self.assertTrue(kpi["kpi_summary"]["R2"]["small_sample_notice"])
        self.assertEqual(1, len(kpi["fnr_candidates"]))
        self.assertEqual("518880", kpi["fnr_candidates"][0]["code"])
        self.assertTrue((self.tmp_path / "outputs" / "kpi_scorecard_2026-12.md").is_file())

    def test_check_health_detects_missing_column(self):
        broken_fields = {
            self.config["tables"]["articles"]["table_id"]: self.fields_by_table[self.config["tables"]["articles"]["table_id"]],
            self.config["tables"]["rules"]["table_id"]: self.fields_by_table[self.config["tables"]["rules"]["table_id"]],
            self.config["tables"]["decisions"]["table_id"]: [
                f for f in self.fields_by_table[self.config["tables"]["decisions"]["table_id"]]
                if f["field_name"] != "客观结算结果"
            ],
        }
        bitable = FakeBitableAdapter(broken_fields, {})
        svc = DecisionSyncService(
            config=self.config,
            bitable=bitable,
            series_provider=self.provider,
            audit_ledger=self.ledger,
        )
        health = svc.check_health()
        self.assertFalse(health["ok"])
        self.assertTrue(any("客观结算结果" in err for err in health["errors"]))

        # 验证 field_id 漂移检测
        drifted_fields = {
            **self.fields_by_table,
            self.config["tables"]["decisions"]["table_id"]: [
                ({**f, "field_id": "fld_WRONG"} if f["field_name"] == "客观结算结果" else f)
                for f in self.fields_by_table[self.config["tables"]["decisions"]["table_id"]]
            ],
        }
        svc_drift = DecisionSyncService(
            config=self.config,
            bitable=FakeBitableAdapter(drifted_fields, {}),
            series_provider=self.provider,
            audit_ledger=self.ledger,
        )
        drift_health = svc_drift.check_health()
        self.assertFalse(drift_health["ok"])
        self.assertTrue(any("field_id 漂移" in err for err in drift_health["errors"]))


class LarkCliAdapterComplianceTest(unittest.TestCase):
    def test_only_uses_allowed_base_shortcuts_and_isolated_tmpdir(self):
        captured: List[Dict[str, Any]] = []

        def fake_run(cmd, cwd=None, capture_output=True, text=True, timeout=120, env=None):
            captured.append({"cmd": list(cmd), "cwd": cwd})
            if "+field-list" in cmd:
                out = json.dumps({"ok": True, "data": {"fields": [{"field_id": "fld1", "field_name": "预测命题"}], "has_more": False}})
            elif "+record-list" in cmd:
                out = json.dumps({"ok": True, "data": {"records": [{"record_id": "rec1", "fields": {"预测命题": "demo"}}], "has_more": False}})
            else:
                out = json.dumps({"ok": True, "updated": True})
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

        with tempfile.TemporaryDirectory() as fake_bin_dir:
            fake_cli = Path(fake_bin_dir) / "lark-cli"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            adapter = LarkCliAdapter(lark_cli_bin=str(fake_cli), runner=fake_run)

            fields = adapter.list_fields("app_x", "tbl_y")
            records = adapter.list_records("app_x", "tbl_y", limit=500)  # 应被钳制为 200
            adapter.upsert_record("app_x", "tbl_y", {"失效监控状态": "WATCHING"}, record_id="rec1")

        self.assertEqual(1, len(fields))
        self.assertEqual(1, len(records))
        self.assertEqual(3, len(captured))
        for call in captured:
            cmd = call["cmd"]
            self.assertIn("base", cmd)
            self.assertIn("--as", cmd)
            self.assertIn("user", cmd)
            self.assertNotIn("/open-apis/bitable/v1/", " ".join(cmd))
            # 确认每次都在独立临时目录运行，不在仓库根目录
            self.assertNotEqual(str(Path.cwd()), str(call["cwd"]))
        # 验证 limit 被严格钳制在 <= 200
        rec_cmd = captured[1]["cmd"]
        lim_idx = rec_cmd.index("--limit")
        self.assertEqual("200", rec_cmd[lim_idx + 1])

    def test_lark_cli_reads_real_record_file_ndjson_manifest(self):
        """回归测试：真实 lark-cli +record-list stdout 使用 record_file 指向扁平 NDJSON。"""
        ndjson_paths: List[Path] = []

        def fake_run(cmd, cwd=None, capture_output=True, text=True, timeout=120, env=None):
            assert cwd is not None
            ndjson_path = Path(cwd) / "tblsD5rTddnyuojJ_export.ndjson"
            rows = [
                {
                    "record_id": "reczz28nNdbUotIK",
                    "预测命题": "10Y美债收益率一年内跌破4%",
                    "观察起点": "2024-08-20T12:00:00.000+08:00",
                    "复盘日期": "2025-08-20T12:00:00.000+08:00",
                    "预测结果": ["不符合"],
                    "推理质量": ["推理有误"],
                    "Spec校验状态": ["EMPTY"],
                    "Canary抽检状态": [],
                },
                {
                    "record_id": "reczz28nNdbUlbvr",
                    "预测命题": "红利低波相对宽基超额",
                    "观察起点": "2026-12-15T00:00:00.000+08:00",
                    "风险档位": ["R2实盘决策"],
                    "事前把握度": ["70%"],
                    "推理质量": ["有充分支持"],
                    "客观结算结果": ["HIT(1)"],
                    "自动结算时间": "2026-12-27T18:00:00.000+08:00",
                    "Canary抽检状态": [],
                },
            ]
            ndjson_path.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8",
            )
            ndjson_paths.append(ndjson_path)
            manifest = {
                "records_count": 2,
                "has_more": False,
                "record_file": str(ndjson_path),
                "manifest_file": str(Path(cwd) / "manifest.json"),
            }
            return SimpleNamespace(returncode=0, stdout=json.dumps(manifest), stderr="")

        with tempfile.TemporaryDirectory() as fake_bin_dir:
            fake_cli = Path(fake_bin_dir) / "lark-cli"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            adapter = LarkCliAdapter(lark_cli_bin=str(fake_cli), runner=fake_run)
            records = adapter.list_records("FI9kbXZO2aGXnOs3b0ccdkfYnmg", "tblsD5rTddnyuojJ")

        self.assertEqual(2, len(records))
        self.assertEqual("reczz28nNdbUotIK", records[0]["record_id"])
        self.assertEqual(["不符合"], records[0]["fields"]["预测结果"])
        # 确认临时 NDJSON 随 TemporaryDirectory 自动销毁，零残留
        self.assertFalse(ndjson_paths[0].exists())

        # 验证数组型单选与 ISO-8601 datetime 在写防火墙中完全幂等（0 写入）
        config = load_sync_config(DEFAULT_CONFIG_PATH)
        patch_empty, _ = filter_writable_patch(
            {"auto_spec_status": "EMPTY"},
            records[0]["fields"],
            config,
            strict=True,
        )
        self.assertEqual({}, patch_empty)

        patch_dt, _ = filter_writable_patch(
            {"auto_settled_at": "2026-12-27 18:00:00"},
            records[1]["fields"],
            config,
            strict=True,
        )
        self.assertEqual({}, patch_dt)

        # 验证数组型单选字段在月度 KPI 与 Canary 抽样中同样正确解析
        fnames = {k: v["name"] for k, v in config["field_map"]["decisions"].items()}
        kpi, _ = compute_monthly_kpi(records, month_key="2026-12", field_names=fnames)
        self.assertEqual(1, kpi["R2"]["total_count"])
        self.assertEqual(1, kpi["R2"]["settled_count"])
        self.assertEqual(1, kpi["R2"]["quadrants"]["Q1"])

    def test_dual_mode_bidirectional_link_field_conversion(self):
        # 1. 纯辅助函数兼容多种输入格式并去重保序
        self.assertEqual(["recA"], extract_link_record_ids("recA"))
        self.assertEqual(["recA", "recB"], extract_link_record_ids(["recA", {"id": "recB"}, "recA"]))
        self.assertEqual(["recX"], extract_link_record_ids({"link_record_ids": ["recX"]}))
        self.assertEqual([{"id": "recA"}, {"id": "recB"}], normalize_link_field_value(["recA", "recB"], mode="lark-cli"))
        self.assertEqual(["recA", "recB"], normalize_link_field_value([{"id": "recA"}, {"id": "recB"}], mode="openapi"))

        # 2. LarkCliAdapter 自动将双向关联列转为 [{"id": "recXXX"}]（含已知列与 Schema 动态发现列）
        captured_cmds: List[List[str]] = []

        def fake_run(cmd, cwd=None, capture_output=True, text=True, timeout=120, env=None):
            captured_cmds.append(list(cmd))
            if "+field-list" in cmd:
                out = json.dumps(
                    {
                        "ok": True,
                        "data": {
                            "fields": [
                                {"id": "fldCustomLink", "name": "自定义关联", "type": "link", "bidirectional": True},
                            ],
                            "has_more": False,
                        },
                    }
                )
            else:
                out = json.dumps({"ok": True, "data": {"record": {"id": "recNew"}}})
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

        with tempfile.TemporaryDirectory() as fake_bin_dir:
            fake_cli = Path(fake_bin_dir) / "lark-cli"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            cli_adapter = LarkCliAdapter(lark_cli_bin=str(fake_cli), runner=fake_run)
            cli_adapter.list_fields("app_x", "tbl_custom")
            cli_adapter.upsert_record(
                "app_x",
                "tbl_custom",
                {
                    "来源文章": ["recArt1", "recArt2"],
                    "关联复盘案例": "recDec1",
                    "fldWCqT5yR": [{"id": "recArt3"}],
                    "fldA6eH4qO": ["recDec2"],
                    "自定义关联": ["recDyn1"],
                    "预测命题": "保留普通文本",
                },
            )

        upsert_cmd = captured_cmds[-1]
        payload = json.loads(upsert_cmd[upsert_cmd.index("--json") + 1])
        self.assertEqual([{"id": "recArt1"}, {"id": "recArt2"}], payload["来源文章"])
        self.assertEqual([{"id": "recDec1"}], payload["关联复盘案例"])
        self.assertEqual([{"id": "recArt3"}], payload["fldWCqT5yR"])
        self.assertEqual([{"id": "recDec2"}], payload["fldA6eH4qO"])
        self.assertEqual([{"id": "recDyn1"}], payload["自定义关联"])
        self.assertEqual("保留普通文本", payload["预测命题"])

        # 3. OpenApiAdapter 自动将双向关联列转为 ["recXXX"]（含 type=21 DuplexLink / type=18 SingleLink / 默认列）
        openapi_bodies: List[Dict[str, Any]] = []

        def fake_openapi_req(method, url, headers=None, params=None, json=None, timeout=30):
            class _Resp:
                def __init__(self, code: int, body: Dict[str, Any]):
                    self.status_code = code
                    self._body = body
                    self.text = str(body)

                def json(self):
                    return self._body

            if url.endswith("/tenant_access_token/internal"):
                return _Resp(200, {"code": 0, "tenant_access_token": "t-link"})
            if "/fields" in url:
                return _Resp(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {"field_id": "fldWCqT5yR", "field_name": "来源文章", "type": 21, "ui_type": "DuplexLink"},
                                {"field_id": "fldA6eH4qO", "field_name": "关联复盘案例", "type": 21, "ui_type": "DuplexLink"},
                                {"field_id": "fldSingle", "field_name": "单向关联列", "type": 18, "ui_type": "SingleLink"},
                                {"field_id": "fldTitle", "field_name": "预测命题", "type": 1, "ui_type": "Text"},
                            ],
                            "has_more": False,
                        },
                    },
                )
            if "/records" in url and method == "POST":
                openapi_bodies.append(dict(json or {}))
                return _Resp(200, {"code": 0, "data": {"record": {"record_id": "recCreated"}}})
            raise AssertionError(f"Unexpected OpenAPI request: {method} {url}")

        api_adapter = OpenApiAdapter(app_id="cli_demo", app_secret="sec_demo")
        with patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_openapi_req):
            api_adapter.upsert_record(
                "app_x",
                "tbl_dec",
                {
                    "来源文章": [{"id": "recArt1"}, {"id": "recArt2"}],
                    "fldA6eH4qO": [{"id": "recDec9"}],
                    "单向关联列": "recSingle1",
                    "预测命题": "普通字符串",
                },
            )

        self.assertEqual(1, len(openapi_bodies))
        sent = openapi_bodies[0]["fields"]
        self.assertEqual(["recArt1", "recArt2"], sent["来源文章"])
        self.assertEqual(["recDec9"], sent["fldA6eH4qO"])
        self.assertEqual(["recSingle1"], sent["单向关联列"])
        self.assertEqual("普通字符串", sent["预测命题"])


class OpenApiAdapterAndWorkflowTest(unittest.TestCase):
    def test_openapi_auth_pagination_datetime_ms_and_roundtrip_idempotency(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        calls: List[Dict[str, Any]] = []
        expected_ms = int(datetime(2026, 12, 27, 18, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)

        def fake_request(method, url, headers=None, params=None, json=None, timeout=30):
            calls.append({"method": method, "url": url, "params": params, "json": json})

            class _Resp:
                def __init__(self, status_code: int, payload: Dict[str, Any]):
                    self.status_code = status_code
                    self._payload = payload
                    self.text = str(payload)

                def json(self):
                    return self._payload

            if url.endswith("/tenant_access_token/internal"):
                return _Resp(200, {"code": 0, "tenant_access_token": "t-demo-token"})
            if "/fields" in url:
                if (params or {}).get("page_token") == "fp2":
                    return _Resp(
                        200,
                        {
                            "code": 0,
                            "data": {
                                "items": [
                                    {"field_id": "fldRShHoIT", "field_name": "自动结算时间", "type": 5, "ui_type": "DateTime"},
                                ],
                                "has_more": False,
                            },
                        },
                    )
                return _Resp(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {"field_id": "fldskaTh8f", "field_name": "客观结算结果", "type": 3, "ui_type": "SingleSelect"},
                            ],
                            "has_more": True,
                            "page_token": "fp2",
                        },
                    },
                )
            if "/records" in url and method == "GET":
                if (params or {}).get("page_token") == "rp2":
                    return _Resp(
                        200,
                        {
                            "code": 0,
                            "data": {
                                "items": [{"record_id": "rec2", "fields": {"客观结算结果": "MISS(0)"}}],
                                "has_more": False,
                            },
                        },
                    )
                return _Resp(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "items": [{"record_id": "rec1", "fields": {"客观结算结果": "HIT(1)", "自动结算时间": expected_ms}}],
                            "has_more": True,
                            "page_token": "rp2",
                        },
                    },
                )
            if "/records/rec1" in url and method == "PUT":
                return _Resp(200, {"code": 0, "data": {"record": {"record_id": "rec1"}}})
            raise AssertionError(f"Unexpected call: {method} {url}")

        adapter = OpenApiAdapter(app_id="cli_demo", app_secret="sec_demo")
        with patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_request):
            fields = adapter.list_fields("app_x", "tbl_y")
            records = adapter.list_records("app_x", "tbl_y", limit=800)  # 钳制到 500
            adapter.upsert_record(
                "app_x",
                "tbl_y",
                {"客观结算结果": "HIT(1)", "自动结算时间": "2026-12-27 18:00:00"},
                record_id="rec1",
            )

        self.assertEqual(2, len(fields))
        self.assertEqual(2, len(records))
        # 验证 list_records page_size <= 500
        rec_get_calls = [c for c in calls if c["method"] == "GET" and "/records" in c["url"]]
        self.assertEqual(500, rec_get_calls[0]["params"]["page_size"])

        # 验证 PUT 写入时自动结算时间已被转为 Asia/Shanghai Unix 毫秒整型（防 1254064）
        put_calls = [c for c in calls if c["method"] == "PUT"]
        self.assertEqual(1, len(put_calls))
        sent_fields = put_calls[0]["json"]["fields"]
        self.assertIsInstance(sent_fields["自动结算时间"], int)
        self.assertEqual(expected_ms, sent_fields["自动结算时间"])
        self.assertEqual("HIT(1)", sent_fields["客观结算结果"])

        # 验证 OpenAPI 读回的毫秒时间戳与单选字符串经写防火墙比对后严格幂等（0 写入）
        config = load_sync_config(DEFAULT_CONFIG_PATH)
        patch_out, _ = filter_writable_patch(
            {"auto_actual_outcome": "HIT(1)", "auto_settled_at": "2026-12-27 18:00:00"},
            records[0]["fields"],
            config,
            strict=True,
        )
        self.assertEqual({}, patch_out)

    def test_openapi_url_field_conversion_prevents_1254068_and_roundtrip_idempotency(self):
        """回归测试：OpenAPI v1 type=15 (Url) 必须转为 {link, text} 对象防 1254068 URLFieldConvFail。"""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        # 1. 纯辅助函数双模归一化验证
        self.assertEqual(
            {"link": "https://example.com/a1", "text": "https://example.com/a1"},
            normalize_url_field_value("https://example.com/a1", mode="openapi"),
        )
        self.assertEqual(
            {"link": "https://mp.weixin.qq.com/s/abc", "text": "公众号"},
            normalize_url_field_value("[公众号](https://mp.weixin.qq.com/s/abc)", mode="openapi"),
        )
        self.assertEqual(
            {"link": "https://example.com/a1", "text": "原文"},
            normalize_url_field_value({"link": "https://example.com/a1", "text": "原文"}, mode="openapi"),
        )
        self.assertEqual("https://example.com/a1", normalize_url_field_value({"link": "https://example.com/a1", "text": "原文"}, mode="lark-cli"))
        self.assertEqual("https://mp.weixin.qq.com/s/abc", normalize_url_field_value("[公众号](https://mp.weixin.qq.com/s/abc)", mode="lark-cli"))
        self.assertIsNone(normalize_url_field_value("   ", mode="openapi"))
        with self.assertRaises(BitableError):
            normalize_url_field_value("file:///tmp/local.pdf", mode="openapi")

        # 2. extract_link_record_ids 兼容 OpenAPI v1 实表读回格式 [{'record_ids': ['recX'], ...}] 与空包装
        self.assertEqual(
            ["recArt001"],
            extract_link_record_ids(
                [{"record_ids": ["recArt001"], "table_id": "tblpqvJgbNn6OHYD", "text": "标题", "text_arr": ["标题"], "type": "text"}]
            ),
        )
        self.assertEqual(
            [],
            extract_link_record_ids([{"table_id": "tblsD5rTddnyuojJ", "text_arr": [], "type": "text"}]),
        )

        # 3. OpenApiAdapter 写入表 1 (articles)：外部原文(type=15 Url) + 发布日期(type=5 DateTime) + AI门控评分(type=2 Number)
        posted: List[Dict[str, Any]] = []
        pub_ms = int(datetime(2026, 12, 27, 0, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)

        class _Resp:
            def __init__(self, status_code: int, payload: Dict[str, Any]):
                self.status_code = status_code
                self._payload = payload
                self.text = str(payload)

            def json(self):
                return self._payload

        def fake_req(method, url, headers=None, params=None, json=None, timeout=30):
            if url.endswith("/tenant_access_token/internal"):
                return _Resp(200, {"code": 0, "tenant_access_token": "t-url"})
            if "/fields" in url:
                return _Resp(
                    200,
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {"field_id": "fld0ikps2T", "field_name": "文章标题", "type": 1, "ui_type": "Text"},
                                {"field_id": "fldgyTNYuD", "field_name": "发布日期", "type": 5, "ui_type": "DateTime"},
                                {"field_id": "fld0jOdiIy", "field_name": "外部原文", "type": 15, "ui_type": "Url"},
                                {"field_id": "fldguZAdbW", "field_name": "飞书原文", "type": 15, "ui_type": "Url"},
                                {"field_id": "fldAHRX7jH", "field_name": "AI门控评分", "type": 2, "ui_type": "Number"},
                            ],
                            "has_more": False,
                        },
                    },
                )
            if "/records" in url and method == "POST":
                # 严格模拟飞书 OpenAPI v1 校验：type=15 Url 字段非 dict 时返回 1254068 URLFieldConvFail
                fields_payload = (json or {}).get("fields") or {}
                for url_col in ("外部原文", "飞书原文"):
                    if url_col in fields_payload and fields_payload[url_col] is not None:
                        val = fields_payload[url_col]
                        if not isinstance(val, dict) or not str(val.get("link") or "").startswith(("http://", "https://")):
                            return _Resp(200, {"code": 1254068, "msg": "URLFieldConvFail"})
                posted.append(dict(fields_payload))
                return _Resp(200, {"code": 0, "data": {"record": {"record_id": "recArtNew1"}}})
            raise AssertionError(f"Unexpected call: {method} {url}")

        api_adapter = OpenApiAdapter(app_id="cli_demo", app_secret="sec_demo")
        with patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_req):
            resp = api_adapter.upsert_record(
                "FI9kbXZO2aGXnOs3b0ccdkfYnmg",
                "tblpqvJgbNn6OHYD",
                {
                    "文章标题": "美债久期分析",
                    "发布日期": "2026-12-27",
                    "外部原文": "https://bondvigilantes.com/blog/2026/12/test/",
                    "飞书原文": "[读原文](https://my.feishu.cn/wiki/demo123)",
                    "AI门控评分": 4.25,
                },
            )
        self.assertEqual("recArtNew1", resp["data"]["record"]["record_id"])
        self.assertEqual(1, len(posted))
        self.assertEqual(
            {"link": "https://bondvigilantes.com/blog/2026/12/test/", "text": "https://bondvigilantes.com/blog/2026/12/test/"},
            posted[0]["外部原文"],
        )
        self.assertEqual(
            {"link": "https://my.feishu.cn/wiki/demo123", "text": "读原文"},
            posted[0]["飞书原文"],
        )
        self.assertEqual(pub_ms, posted[0]["发布日期"])
        self.assertEqual(4.25, posted[0]["AI门控评分"])

        # 4. OpenAPI 读回 URL dict + ms 时间戳经写防火墙比对严格幂等且不覆盖非空人工列
        config = load_sync_config(DEFAULT_CONFIG_PATH)
        existing_openapi = {
            "文章标题": "美债久期分析",
            "发布日期": pub_ms,
            "外部原文": {"link": "https://bondvigilantes.com/blog/2026/12/test/", "text": "公众号"},
            "AI门控评分": 4.25,
            "AI门禁状态": "PASS",
        }
        patch_idemp, _ = filter_writable_patch(
            {
                "title": "美债久期分析",
                "published_at": "2026-12-27",
                "external_url": "https://bondvigilantes.com/blog/2026/12/test/",
                "ai_gate_score": 4.25,
                "ai_gate_status": "PASS",
            },
            existing_openapi,
            config,
            table_key="articles",
            is_create=False,
            strict=True,
        )
        self.assertEqual({}, patch_idemp)

        # 5. LarkCliAdapter 自动将 dict/Markdown URL 归一化为纯 URL 字符串
        cli_cmds: List[List[str]] = []

        def fake_cli_run(cmd, cwd=None, capture_output=True, text=True, timeout=120, env=None):
            cli_cmds.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "data": {"record": {"id": "rec1"}}}), stderr="")

        with tempfile.TemporaryDirectory() as fake_bin_dir:
            fake_cli = Path(fake_bin_dir) / "lark-cli"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            cli_ad = LarkCliAdapter(lark_cli_bin=str(fake_cli), runner=fake_cli_run)
            cli_ad.upsert_record(
                "app_x",
                "tblpqvJgbNn6OHYD",
                {"外部原文": {"link": "https://example.com/a", "text": "原文"}, "飞书原文": "[读原文](https://my.feishu.cn/wiki/x)"},
            )
        cli_payload = json.loads(cli_cmds[-1][cli_cmds[-1].index("--json") + 1])
        self.assertEqual("https://example.com/a", cli_payload["外部原文"])
        self.assertEqual("https://my.feishu.cn/wiki/x", cli_payload["飞书原文"])

    def test_openapi_permission_error_gives_actionable_hint(self):
        class _Resp:
            def __init__(self, status_code: int, payload: Dict[str, Any]):
                self.status_code = status_code
                self._payload = payload
                self.text = str(payload)

            def json(self):
                return self._payload

        def fake_req(method, url, **kwargs):
            if url.endswith("/tenant_access_token/internal"):
                return _Resp(200, {"code": 0, "tenant_access_token": "t-ok"})
            return _Resp(403, {"code": 91403, "msg": "Forbidden"})

        adapter = OpenApiAdapter(app_id="cli_demo", app_secret="sec_demo")
        with patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_req):
            with self.assertRaises(BitableError) as ctx:
                adapter.list_fields("app_x", "tbl_y")
        self.assertIn("bitable:app", str(ctx.exception))
        self.assertIn("协作者", str(ctx.exception))

        # 同时验证 99991672（缺 API 权限 scope）
        def fake_req_scope(method, url, **kwargs):
            if url.endswith("/tenant_access_token/internal"):
                return _Resp(200, {"code": 0, "tenant_access_token": "t-ok"})
            return _Resp(400, {"code": 99991672, "msg": "Access denied. One of the following scopes is required"})

        adapter2 = OpenApiAdapter(app_id="cli_demo", app_secret="sec_demo")
        with patch("decision_ops.feishu_bitable.requests.request", side_effect=fake_req_scope):
            with self.assertRaises(BitableError) as ctx2:
                adapter2.list_records("app_x", "tbl_y")
        self.assertIn("bitable:app", str(ctx2.exception))
        self.assertIn("99991672", str(ctx2.exception))

    def test_create_bitable_adapter_auto_and_override(self):
        with patch.dict("os.environ", {"FEISHU_APP_ID": "cli_x", "FEISHU_APP_SECRET": "sec_y"}, clear=False):
            self.assertEqual("openapi", create_bitable_adapter("auto").adapter_name)
            self.assertEqual("lark-cli", create_bitable_adapter("lark-cli").adapter_name)
        with patch.dict("os.environ", {"FEISHU_APP_ID": "", "FEISHU_APP_SECRET": ""}, clear=False):
            self.assertEqual("lark-cli", create_bitable_adapter("auto").adapter_name)

    def test_github_workflow_decision_sync_yaml_and_crons(self):
        wf_path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "decision-sync.yml"
        self.assertTrue(wf_path.is_file(), "缺少 .github/workflows/decision-sync.yml")
        content = wf_path.read_text(encoding="utf-8")

        # 校验 4 条精确 UTC Cron（对应 CST = UTC+8）
        for cron in ("40 8 * * 1-5", "30 0 * * 2-6", "0 10 * * 0", "0 11 28 * *"):
            self.assertIn(cron, content)

        # 校验 workflow_dispatch、环境、时区、持久化与产物配置
        for token in (
            "workflow_dispatch:",
            "default: true",
            "environment: LARK_APP",
            "TZ: Asia/Shanghai",
            "python-version: '3.13'",
            "requirements/runtime.txt",
            "var/paper_portfolios.db",
            "var/decision_sync.db",
            "actions/cache/restore@v4",
            "actions/cache/save@v4",
            "actions/upload-artifact@v4",
            "--adapter openapi",
        ):
            self.assertIn(token, content)

        # 若环境有 PyYAML，执行完整 YAML 解析校验结构
        try:
            import yaml

            parsed = yaml.safe_load(content)
            on_block = parsed.get("on") or parsed.get(True)
            crons = [item["cron"] for item in on_block["schedule"]]
            self.assertEqual(["40 8 * * 1-5", "30 0 * * 2-6", "0 10 * * 0", "0 11 28 * *"], crons)
            inputs = on_block["workflow_dispatch"]["inputs"]
            self.assertTrue(inputs["dry_run"]["default"])
            self.assertEqual(
                ["check", "validate-spec", "daily-monitor", "settle", "kpi-rollup"],
                inputs["mode"]["options"],
            )
        except ImportError:
            pass


class SpecV11OperatorsTest(unittest.TestCase):
    """Spec v1.1 升级、qdii_premium 与 ma_ratio 算子的全离线单元测试。"""

    def test_spec_v11_schema_validation_and_v10_coexistence(self):
        self.assertEqual(frozenset({"1.0", "1.1"}), SUPPORTED_VERSIONS)

        # 1. v1.0 与 v1.1 共存：v1.0 经典规则零回归，v1.1 可同时混用 v1.0 与 v1.1 算子
        v10_res = validate_spec_json(
            {
                "version": "1.0",
                "logic": "ALL",
                "rules": [
                    {"metric": "price_level", "symbol": "etf:510880", "op": ">=", "threshold": 1.0},
                ],
            }
        )
        self.assertTrue(v10_res.valid)
        self.assertEqual("1.0", v10_res.spec.version)
        self.assertNotIn("window_months", v10_res.spec.rules[0].to_dict())
        self.assertNotIn("premium_type", v10_res.spec.rules[0].to_dict())

        v11_res = validate_spec_json(
            {
                "version": "1.1",
                "logic": "ANY",
                "rules": [
                    {"metric": "qdii_premium", "series": "qdii:513500", "op": ">=", "threshold": 5.0},
                    {"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": 1.0},
                    {"metric": "drawdown", "symbol": "etf:562500", "mode": "from_entry", "op": "<=", "threshold": -0.15},
                ],
            }
        )
        self.assertTrue(v11_res.valid)
        self.assertEqual("1.1", v11_res.spec.version)
        self.assertEqual(3, len(v11_res.spec.rules))
        # ma_ratio 未显式指定 window 时默认 window_months=10
        self.assertEqual(10, v11_res.spec.rules[1].window_months)
        self.assertIsNone(v11_res.spec.rules[1].window_days)

        # 2. ma_ratio 支持显式 window_days 与 series 别名；qdii_premium 支持 premium_type 与 symbol
        v11_custom = validate_spec_json(
            {
                "version": "1.1",
                "logic": "ALL",
                "rules": [
                    {
                        "metric": "qdii_premium",
                        "symbol": "etf:513500",
                        "op": "<=",
                        "threshold": 2.0,
                        "premium_type": "static",
                        "max_staleness_days": 5,
                    },
                    {
                        "metric": "ma_ratio",
                        "series": "etf:560860",
                        "op": ">=",
                        "threshold": 1.0,
                        "window_days": 20,
                        "adjust": "none",
                    },
                ],
            }
        )
        self.assertTrue(v11_custom.valid)
        self.assertEqual("static", v11_custom.spec.rules[0].premium_type)
        self.assertEqual(20, v11_custom.spec.rules[1].window_days)
        self.assertIsNone(v11_custom.spec.rules[1].window_months)
        self.assertEqual("none", v11_custom.spec.rules[1].adjust)

        # 3. 在 version=1.0 中使用 v1.1 算子 -> 明确提示升级 version='1.1'
        for v11_rule in (
            {"metric": "qdii_premium", "series": "qdii:513500", "op": ">=", "threshold": 5.0},
            {"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": 1.0},
        ):
            err_res = validate_spec_json({"version": "1.0", "logic": "ALL", "rules": [v11_rule]})
            self.assertEqual("SPEC_ERROR", err_res.status)
            self.assertTrue(any("1.1" in e for e in err_res.errors), err_res.errors)

        # 4. 非法版本号、缺标识、非法窗口/阈值/premium_type 全部拦截
        invalid_cases = [
            {"version": "2.0", "logic": "ALL", "rules": [{"metric": "price_level", "symbol": "etf:510300", "op": ">", "threshold": 3.0}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "qdii_premium", "op": ">=", "threshold": 5.0}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "qdii_premium", "series": "qdii:513500", "op": ">=", "threshold": 5.0, "premium_type": "invalid"}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "op": "<", "threshold": 1.0}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": 0.0}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": -0.05}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": 1.0, "window_months": 1}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": 1.0, "window_months": 10, "window_days": 200}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "price_level", "symbol": "etf:562500", "op": "<", "threshold": 1.0, "window_months": 10}]},
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "price_level", "symbol": "etf:562500", "op": "<", "threshold": 1.0, "premium_type": "static"}]},
        ]
        for payload in invalid_cases:
            res = validate_spec_json(payload)
            self.assertEqual("SPEC_ERROR", res.status, f"Expected SPEC_ERROR for {payload}")

    def test_qdii_premium_provider_hit_miss_stale_and_no_lookahead(self):
        provider = FakeSeriesProvider(
            {
                # 故意同时放 etf:513500（价格=2.50）与 qdii:513500（溢价），验证绝不串用 ETF 价格
                "etf:513500": {
                    "df": _df([("2026-12-15", 2.50), ("2026-12-26", 2.55)]),
                    "currency": "CNY",
                },
                "qdii:513500": {
                    "df": _df([("2026-12-15", 3.10), ("2026-12-25", 6.20), ("2026-12-30", 1.10)]),
                    "currency": "PCT",
                },
                "qdii:513100": {
                    "df": _df([("2026-12-15", 1.50), ("2026-12-25", 1.80), ("2026-12-30", 9.90)]),
                    "currency": "PCT",
                },
            }
        )

        # 1. 命中 R-002 溢价红线（6.20% >= 5.0% -> TRIGGERED；2026-12-30 的 1.10% 未来数据不可见）
        spec_hit = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "qdii_premium", "series": "qdii:513500", "op": ">=", "threshold": 5.0}]}
        ).spec
        out_hit = evaluate_spec(spec_hit, entry_date="2026-12-15", as_of="2026-12-26", provider=provider, mode="kill")
        self.assertEqual("TRIGGERED", out_hit.status)
        self.assertTrue(out_hit.triggered)
        self.assertAlmostEqual(6.20, out_hit.rule_details[0].actual_value, places=4)
        self.assertEqual("513500", out_hit.rule_details[0].metadata["code"])
        self.assertEqual("2026-12-25", out_hit.rule_details[0].metadata["as_of_date"])

        # 2. 即使写 symbol="etf:513500" 也自动归一化到 qdii:513500，绝不误读 2.55 股价
        spec_etf_alias = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "qdii_premium", "symbol": "etf:513500", "op": ">=", "threshold": 5.0}]}
        ).spec
        out_alias = evaluate_spec(spec_etf_alias, entry_date="2026-12-15", as_of="2026-12-26", provider=provider, mode="kill")
        self.assertEqual("TRIGGERED", out_alias.status)
        self.assertAlmostEqual(6.20, out_alias.rule_details[0].actual_value, places=4)

        # 3. 未命中（1.80% >= 5.0% 为 False -> WATCHING；2026-12-30 的 9.90% 未来数据不可见）
        spec_miss = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "qdii_premium", "series": "qdii:513100", "op": ">=", "threshold": 5.0}]}
        ).spec
        out_miss = evaluate_spec(spec_miss, entry_date="2026-12-15", as_of="2026-12-26", provider=provider, mode="kill")
        self.assertEqual("WATCHING", out_miss.status)
        self.assertFalse(out_miss.triggered)
        self.assertAlmostEqual(1.80, out_miss.rule_details[0].actual_value, places=4)

        # 4. 陈旧数据 -> fail-closed 返回 DATA_UNAVAILABLE
        out_stale = evaluate_spec(spec_hit, entry_date="2026-12-15", as_of="2027-01-20", provider=provider, mode="kill")
        self.assertEqual("DATA_UNAVAILABLE", out_stale.status)
        self.assertIsNone(out_stale.triggered)
        self.assertIn("过期", out_stale.reason)

        # 5. 缺数 -> 严格返回 DATA_UNAVAILABLE（绝不填 0，也不泄漏仓库磁盘 CSV）
        empty_provider = FakeSeriesProvider({})
        out_missing = evaluate_spec(spec_hit, entry_date="2026-12-15", as_of="2026-12-26", provider=empty_provider, mode="kill")
        self.assertEqual("DATA_UNAVAILABLE", out_missing.status)
        self.assertIsNone(out_missing.triggered)

    def test_qdii_premium_local_shadow_csv_cache_json_and_fetcher_injection(self):
        spec_auto = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "qdii_premium", "series": "qdii:513500", "op": ">=", "threshold": 5.0, "max_staleness_days": 5}]}
        ).spec
        spec_static = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "qdii_premium", "series": "qdii:513500", "op": ">=", "threshold": 5.0, "premium_type": "static", "max_staleness_days": 5}]}
        ).spec

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            real_provider = SettlementSeriesProvider(cache_dir=tmp_dir / "cache", paper_db_path=tmp_dir / "missing.db")

            # 1. 本地影子日志 CSV：iopv=4.60, static=5.40；且放一条 2026-12-28 未来记录验证防前视
            shadow_csv = tmp_dir / "qdii_iopv_shadow.csv"
            shadow_csv.write_text(
                "\n".join(
                    [
                        "run_date,code,index,price,nav_ref_date,nav_ref,fut_ret,fx_ret,iopv_est,static_premium,iopv_premium,actual_nav_date,actual_nav,iopv_error_pct,static_error_pct",
                        "2026-12-22,513500,SPX,2.50,2026-12-21,2.3719,0.005,0.0,2.390,5.40,4.60,,,,",
                        "2026-12-28,513500,SPX,2.90,2026-12-25,2.4000,0.001,0.0,2.402,20.83,20.73,,,,",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            # auto 优先取 iopv_premium=4.60 (< 5.0 -> WATCHING)
            out_auto = evaluate_spec(
                spec_auto,
                entry_date="2026-12-15",
                as_of="2026-12-26",
                provider=real_provider,
                mode="kill",
                qdii_shadow_path=shadow_csv,
                qdii_cache_dirs=(),
            )
            self.assertEqual("WATCHING", out_auto.status)
            self.assertAlmostEqual(4.60, out_auto.rule_details[0].actual_value, places=4)
            self.assertEqual("iopv", out_auto.rule_details[0].metadata["premium_type"])

            # static 口径取 static_premium=5.40 (>= 5.0 -> TRIGGERED)
            out_static = evaluate_spec(
                spec_static,
                entry_date="2026-12-15",
                as_of="2026-12-26",
                provider=real_provider,
                mode="kill",
                qdii_shadow_path=shadow_csv,
                qdii_cache_dirs=(),
            )
            self.assertEqual("TRIGGERED", out_static.status)
            self.assertAlmostEqual(5.40, out_static.rule_details[0].actual_value, places=4)
            self.assertEqual("static", out_static.rule_details[0].metadata["premium_type"])

            # 超过 max_staleness_days=5 -> DATA_UNAVAILABLE
            out_stale = evaluate_spec(
                spec_auto,
                entry_date="2026-12-15",
                as_of="2026-12-29",
                provider=real_provider,
                mode="kill",
                qdii_shadow_path=shadow_csv,
                qdii_cache_dirs=(),
            )
            # 2026-12-28 在 as_of=2026-12-29 才可见 -> 此时命中 20.73%
            self.assertEqual("TRIGGERED", out_stale.status)
            self.assertAlmostEqual(20.73, out_stale.rule_details[0].actual_value, places=4)

            out_expired = evaluate_spec(
                spec_auto,
                entry_date="2026-12-15",
                as_of="2027-01-10",
                provider=real_provider,
                mode="kill",
                qdii_shadow_path=shadow_csv,
                qdii_cache_dirs=(),
            )
            self.assertEqual("DATA_UNAVAILABLE", out_expired.status)
            self.assertIn("过期", out_expired.reason)

            # 2. 本地 *qdii*.json 缓存回退
            cache_dir = tmp_dir / "qdii_json"
            cache_dir.mkdir()
            (cache_dir / "qdii_snapshot.json").write_text(
                json.dumps(
                    {
                        "as_of": "2026-12-25",
                        "onshore": [{"code": "513500", "static_premium_pct": 7.25, "iopv_premium_pct": 6.80}],
                    }
                ),
                encoding="utf-8",
            )
            out_json = evaluate_spec(
                spec_auto,
                entry_date="2026-12-15",
                as_of="2026-12-26",
                provider=real_provider,
                mode="kill",
                qdii_shadow_path=tmp_dir / "nonexistent.csv",
                qdii_cache_dirs=(cache_dir,),
            )
            self.assertEqual("TRIGGERED", out_json.status)
            self.assertAlmostEqual(6.80, out_json.rule_details[0].actual_value, places=4)
            self.assertIn("qdii_snapshot.json", out_json.rule_details[0].source)

            # 3. 注入 qdii_fetcher mock（正常命中 + 未来日期拦截 + 缺数返回 None）
            out_inj = evaluate_spec(
                spec_auto,
                entry_date="2026-12-15",
                as_of="2026-12-26",
                provider=real_provider,
                mode="kill",
                qdii_fetcher=lambda code, dt: {"value": 8.5, "data_date": "2026-12-25", "source": "mock_qdii"},
            )
            self.assertEqual("TRIGGERED", out_inj.status)
            self.assertAlmostEqual(8.5, out_inj.rule_details[0].actual_value, places=4)

            out_future = evaluate_spec(
                spec_auto,
                entry_date="2026-12-15",
                as_of="2026-12-26",
                provider=real_provider,
                mode="kill",
                qdii_fetcher=lambda code, dt: {"value": 8.5, "data_date": "2026-12-27", "source": "mock_qdii"},
            )
            self.assertEqual("DATA_UNAVAILABLE", out_future.status)
            self.assertIn("未来", out_future.reason)

            out_none = evaluate_spec(
                spec_auto,
                entry_date="2026-12-15",
                as_of="2026-12-26",
                provider=real_provider,
                mode="kill",
                qdii_fetcher=lambda code, dt: None,
            )
            self.assertEqual("DATA_UNAVAILABLE", out_none.status)

    def test_ma_ratio_10m_kill_safe_insufficient_and_no_lookahead(self):
        # 构造 10 个月（2026-03 ~ 2026-12）月末收盘序列 + 1 条未来高价（2027-01-15）
        # 562500: 前 9 月均为 1.00，第 10 月 (2026-12-25) 跌至 0.90 -> 10M MA = 0.99, ratio = 0.90 / 0.99 = 0.90909 < 1.0
        below_pairs = [
            ("2026-03-31", 1.00),
            ("2026-04-30", 1.00),
            ("2026-05-29", 1.00),
            ("2026-06-30", 1.00),
            ("2026-07-31", 1.00),
            ("2026-08-31", 1.00),
            ("2026-09-30", 1.00),
            ("2026-10-30", 1.00),
            ("2026-11-30", 1.00),
            ("2026-12-10", 1.05),  # 月中波动，应以月末最新 0.90 为 12 月代表
            ("2026-12-25", 0.90),
            ("2027-01-15", 2.50),  # 未来数据，as_of=2026-12-26 绝对不可见
        ]
        # 560860: 前 9 月均为 1.00，第 10 月涨至 1.20 -> 10M MA = 1.02, ratio = 1.20 / 1.02 = 1.17647 >= 1.0
        above_pairs = [
            ("2026-03-31", 1.00),
            ("2026-04-30", 1.00),
            ("2026-05-29", 1.00),
            ("2026-06-30", 1.00),
            ("2026-07-31", 1.00),
            ("2026-08-31", 1.00),
            ("2026-09-30", 1.00),
            ("2026-10-30", 1.00),
            ("2026-11-30", 1.00),
            ("2026-12-25", 1.20),
            ("2027-01-15", 0.30),  # 未来暴跌，as_of=2026-12-26 绝对不可见
        ]
        # 159217: 仅 9 个月（不足 10M），即使后面还有 2027-01/02 未来数据也不得补足！
        short_pairs = [
            ("2026-04-30", 1.00),
            ("2026-05-29", 1.00),
            ("2026-06-30", 1.00),
            ("2026-07-31", 1.00),
            ("2026-08-31", 1.00),
            ("2026-09-30", 1.00),
            ("2026-10-30", 1.00),
            ("2026-11-30", 1.00),
            ("2026-12-25", 1.10),
            ("2027-01-29", 1.15),
            ("2027-02-26", 1.20),
        ]
        provider = FakeSeriesProvider(
            {
                "etf:562500": {"df": _df(below_pairs), "currency": "CNY", "source": "fake:562500"},
                "etf:560860": {"df": _df(above_pairs), "currency": "CNY", "source": "fake:560860"},
                "etf:159217": {"df": _df(short_pairs), "currency": "CNY", "source": "fake:159217"},
            }
        )

        # 1. 跌破 10M 均线 -> 触发 KILL (TRIGGERED)
        spec_kill = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": 1.0, "window_months": 10}]}
        ).spec
        out_kill = evaluate_spec(spec_kill, entry_date="2026-12-01", as_of="2026-12-26", provider=provider, mode="kill")
        self.assertEqual("TRIGGERED", out_kill.status)
        detail = out_kill.rule_details[0]
        self.assertAlmostEqual(0.90 / 0.99, detail.actual_value, places=5)
        self.assertAlmostEqual(0.90, detail.metadata["close"], places=4)
        self.assertAlmostEqual(0.99, detail.metadata["ma"], places=4)
        self.assertAlmostEqual(0.90 / 0.99, detail.metadata["ratio"], places=5)
        self.assertEqual(10, detail.metadata["window_months"])
        self.assertEqual("2026-12-25", detail.metadata["as_of_date"])
        self.assertEqual("fake:562500", detail.metadata["source"])

        # 2. 站上 10M 均线 -> 安全 (WATCHING)，且 settle 判定 >= 1.0 为 HIT
        spec_safe_kill = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:560860", "op": "<", "threshold": 1.0}]}
        ).spec
        out_safe = evaluate_spec(spec_safe_kill, entry_date="2026-12-01", as_of="2026-12-26", provider=provider, mode="kill")
        self.assertEqual("WATCHING", out_safe.status)
        self.assertAlmostEqual(1.20 / 1.02, out_safe.rule_details[0].actual_value, places=5)

        spec_settle_above = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:560860", "op": ">=", "threshold": 1.0}]}
        ).spec
        out_settle = evaluate_spec(spec_settle_above, entry_date="2026-12-01", as_of="2026-12-26", provider=provider, mode="settle")
        self.assertEqual("HIT", out_settle.status)

        # 3. 样本不足（仅 9 个月）-> 严格 fail-closed 返回 DATA_UNAVAILABLE
        spec_short = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:159217", "op": "<", "threshold": 1.0, "window_months": 10}]}
        ).spec
        out_short = evaluate_spec(spec_short, entry_date="2026-12-01", as_of="2026-12-26", provider=provider, mode="kill")
        self.assertEqual("DATA_UNAVAILABLE", out_short.status)
        self.assertIsNone(out_short.triggered)
        self.assertIn("样本不足", out_short.reason)

        # 4. 滚动交易日均线 window_days（足够 vs 不足）
        spec_days_ok = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": 1.0, "window_days": 5}]}
        ).spec
        out_days = evaluate_spec(spec_days_ok, entry_date="2026-12-01", as_of="2026-12-26", provider=provider, mode="kill")
        # 最后 5 个交易日：1.00, 1.00, 1.00, 1.05, 0.90 -> ma=0.99, close=0.90, ratio=0.90/0.99 < 1.0
        self.assertEqual("TRIGGERED", out_days.status)
        self.assertEqual(5, out_days.rule_details[0].metadata["window_days"])
        self.assertAlmostEqual(0.99, out_days.rule_details[0].metadata["ma"], places=4)

        spec_days_short = validate_spec_json(
            {"version": "1.1", "logic": "ALL", "rules": [{"metric": "ma_ratio", "symbol": "etf:562500", "op": "<", "threshold": 1.0, "window_days": 50}]}
        ).spec
        out_days_short = evaluate_spec(spec_days_short, entry_date="2026-12-01", as_of="2026-12-26", provider=provider, mode="kill")
        self.assertEqual("DATA_UNAVAILABLE", out_days_short.status)

        # 5. 仅实现 SeriesProviderProtocol（无 load_series / series_map）的纯协议 mock 也可正常求值
        class _ProtocolOnlyProvider:
            def __init__(self, inner: FakeSeriesProvider):
                self._inner = inner

            def get_point_as_of(self, series_id, as_of, adjust="hfq", max_staleness_days=None):
                return self._inner.get_point_as_of(series_id, as_of, adjust=adjust, max_staleness_days=max_staleness_days)

            def get_window_as_of(self, series_id, start_date, as_of, adjust="hfq", max_staleness_days=None):
                return self._inner.get_window_as_of(series_id, start_date, as_of, adjust=adjust, max_staleness_days=max_staleness_days)

        proto_provider = _ProtocolOnlyProvider(provider)
        out_proto = evaluate_spec(spec_kill, entry_date="2026-12-01", as_of="2026-12-26", provider=proto_provider, mode="kill")
        self.assertEqual("TRIGGERED", out_proto.status)
        self.assertAlmostEqual(0.90 / 0.99, out_proto.rule_details[0].actual_value, places=5)

        out_proto_short = evaluate_spec(spec_short, entry_date="2026-12-01", as_of="2026-12-26", provider=proto_provider, mode="kill")
        self.assertEqual("DATA_UNAVAILABLE", out_proto_short.status)


class LongHorizonIndicesAndSettlementTest(unittest.TestCase):
    """离线测试 `idxtr:*` 20 年+ 全收益指数数据层与 SettlementSeriesProvider 接入。"""

    def test_registry_specs_cover_core_twelve_and_r001_r003_fields(self):
        from data_access.market.long_horizon_indices import (
            LONG_HORIZON_INDEX_SPECS,
            VALID_RETURN_BASES,
            list_long_horizon_index_specs,
        )

        specs = list_long_horizon_index_specs()
        ids = {item["series_id"] for item in specs}
        required_core = {
            "idxtr:cn_bond",
            "idxtr:hs300",
            "idxtr:csi500",
            "idxtr:div_lowvol",
            "idxtr:csi1000",
            "idxtr:chinext",
            "idxtr:hsi",
            "idxtr:sp500",
            "idxtr:ndx100",
            "idxtr:dax",
            "idxtr:japan",
            "idxtr:gold",
        }
        self.assertTrue(required_core.issubset(ids))
        for item in specs:
            self.assertIn(item["return_basis"], VALID_RETURN_BASES)
            self.assertIn(item["currency"], {"CNY", "USD", "HKD", "EUR"})
            self.assertIn(item["asset_class"], {"bond", "equity", "commodity"})
            self.assertRegex(item["launch_date"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertTrue(item["notes"])

        # R-003 关键发布日硬核验
        self.assertEqual("2013-12-19", LONG_HORIZON_INDEX_SPECS["idxtr:div_lowvol"]["launch_date"])
        self.assertEqual("2014-10-17", LONG_HORIZON_INDEX_SPECS["idxtr:csi1000"]["launch_date"])
        self.assertEqual("PRICE_ONLY_UNDERSTATED", LONG_HORIZON_INDEX_SPECS["idxtr:hsi_price"]["return_basis"])

    def test_fetch_long_horizon_index_cache_cleaning_and_fail_closed(self):
        from data_access.market.long_horizon_indices import fetch_long_horizon_index

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "lh_cache"

            # 1. 含 CSIndex 合成占位首行 (2002-01-01 == 2005-12-30) 时必须自动剥离
            raw_df = pd.DataFrame(
                [
                    {"date": "2002-01-01", "close": 1000.0},
                    {"date": "2005-12-30", "close": 1000.0},
                    {"date": "2006-01-04", "close": 1009.34},
                    {"date": "2008-10-28", "close": 1120.50},
                ]
            )
            calls = {"n": 0}

            def _fake_fetcher(spec):
                calls["n"] += 1
                return raw_df, f"unit_csindex:{spec['series_id']}"

            r1 = fetch_long_horizon_index("idxtr:div_lowvol", cache_dir=cache_dir, fetcher=_fake_fetcher)
            self.assertTrue(r1.available)
            self.assertFalse(r1.from_cache)
            self.assertEqual("2005-12-30", r1["start_date"])
            self.assertEqual("2008-10-28", r1["end_date"])
            self.assertEqual(3, r1["rows"])
            self.assertEqual("TOTAL_RETURN", r1["return_basis"])
            self.assertEqual("2013-12-19", r1["launch_date"])
            self.assertEqual("CNY", r1["currency"])
            self.assertEqual("unit_csindex:idxtr:div_lowvol", r1.source)
            self.assertEqual("TOTAL_RETURN", r1["metadata"]["return_basis"])

            # 2. 二次调用命中新鲜缓存并保留真实 source
            r2 = fetch_long_horizon_index("div_lowvol", cache_dir=cache_dir, fetcher=_fake_fetcher)
            self.assertTrue(r2.available)
            self.assertTrue(r2.from_cache)
            self.assertFalse(r2.stale_cache)
            self.assertEqual(1, calls["n"])
            self.assertEqual("unit_csindex:idxtr:div_lowvol", r2.source)

            # 3. 强制刷新遇上游异常 -> 回退陈旧缓存且显式标记 stale_cache=True
            def _boom(_spec):
                raise ConnectionError("network down")

            r3 = fetch_long_horizon_index(
                "idxtr:div_lowvol", force_refresh=True, cache_dir=cache_dir, fetcher=_boom
            )
            self.assertTrue(r3.available)
            self.assertTrue(r3.from_cache)
            self.assertTrue(r3.stale_cache)
            self.assertTrue(r3.is_stale)

            # 4. 无缓存且上游失败 -> 严格 fail-closed
            r_fail = fetch_long_horizon_index("idxtr:sp500", cache_dir=cache_dir, fetcher=_boom)
            self.assertFalse(r_fail.available)
            self.assertIn("DATA_UNAVAILABLE", r_fail.error)
            self.assertEqual("USD", r_fail["currency"])
            self.assertEqual("TOTAL_RETURN", r_fail["return_basis"])

            # 5. 未登记序列 -> 严格 fail-closed
            r_unknown = fetch_long_horizon_index("idxtr:not_registered", cache_dir=cache_dir)
            self.assertFalse(r_unknown.available)
            self.assertIn("未登记", r_unknown.error)

    def test_yahoo_adjclose_missing_fails_closed_no_price_masquerade(self):
        from data_access.market.long_horizon_indices import _fetch_from_yahoo_chart

        fake_resp = SimpleNamespace(
            json=lambda: {
                "chart": {
                    "result": [
                        {
                            "meta": {"exchangeTimezoneName": "America/New_York"},
                            "timestamp": [1704153600, 1704240000],
                            "indicators": {
                                "quote": [{"close": [400.0, 405.0]}],
                                "adjclose": [{}],
                            },
                        }
                    ]
                }
            }
        )
        with patch("data_access.market.long_horizon_indices._http_get_resilient", return_value=fake_resp):
            with self.assertRaises(ValueError):
                _fetch_from_yahoo_chart("QQQ", use_adjclose=True, base_date="2024-01-01")

    def test_settlement_series_provider_idxtr_as_of_window_metadata_and_fail_closed(self):
        from data_access.contracts import DataResult

        sample_df = pd.DataFrame(
            [
                {"date": pd.Timestamp("2007-10-16"), "close": 4000.0},
                {"date": pd.Timestamp("2008-05-15"), "close": 3000.0},
                {"date": pd.Timestamp("2008-10-28"), "close": 1600.0},
                {"date": pd.Timestamp("2008-11-10"), "close": 5000.0},  # 未来数据，as_of=2008-10-28 不可见
            ]
        )
        mock_meta = {
            "series_id": "idxtr:div_lowvol",
            "name": "中证红利低波动全收益指数",
            "market": "CN",
            "asset_class": "equity",
            "return_basis": "TOTAL_RETURN",
            "currency": "CNY",
            "launch_date": "2013-12-19",
            "base_date": "2005-12-30",
            "start_date": "2007-10-16",
            "end_date": "2008-11-10",
            "source": "csindex_official:H20269",
        }
        mock_ok = DataResult.ok(
            {
                "df": sample_df,
                **mock_meta,
                "rows": len(sample_df),
                "metadata": mock_meta,
            },
            source="csindex_official:H20269",
            data_date="2008-11-10",
        )
        mock_fail = DataResult.failed(
            "DATA_UNAVAILABLE: 未登记的长历史指数序列 'idxtr:does_not_exist'",
            source="long_horizon_indices",
            payload={"currency": "UNKNOWN", "metadata": {}},
        )

        def _dispatch(sid, **_kwargs):
            return mock_ok if sid == "idxtr:div_lowvol" else mock_fail

        with tempfile.TemporaryDirectory() as tmp:
            provider = SettlementSeriesProvider(cache_dir=Path(tmp) / "cache")
            with patch("data_access.market.long_horizon_indices.fetch_long_horizon_index", side_effect=_dispatch):
                # 1. load_series 忠实透传 currency/source/return_basis/launch_date/metadata
                loaded = provider.load_series("idxtr:div_lowvol")
                self.assertTrue(loaded.available)
                self.assertEqual("CNY", loaded["currency"])
                self.assertEqual("csindex_official:H20269", loaded.source)
                self.assertEqual("TOTAL_RETURN", loaded["return_basis"])
                self.assertEqual("2013-12-19", loaded["launch_date"])
                self.assertEqual("TOTAL_RETURN", loaded["metadata"]["return_basis"])

                # 2. get_point_as_of 严格 date <= as_of（2008-11-10 的 5000 绝不泄露）
                pt = provider.get_point_as_of("idxtr:div_lowvol", as_of="2008-10-30")
                self.assertTrue(pt.available)
                self.assertEqual("OK", pt.status)
                self.assertAlmostEqual(1600.0, pt.value, places=4)
                self.assertEqual("2008-10-28", pt.data_date)
                self.assertEqual("CNY", pt.currency)
                self.assertEqual("csindex_official:H20269", pt.source)
                self.assertEqual("TOTAL_RETURN", pt.metadata["return_basis"])
                self.assertEqual("2013-12-19", pt.metadata["launch_date"])

                # 3. get_window_as_of 精确算回撤且透传 metadata
                win = provider.get_window_as_of("idxtr:div_lowvol", start_date="2007-10-16", as_of="2008-10-28")
                self.assertTrue(win.available)
                self.assertEqual("OK", win.status)
                self.assertAlmostEqual(4000.0, win.start_value, places=4)
                self.assertAlmostEqual(1600.0, win.end_value, places=4)
                self.assertAlmostEqual(-0.60, win.max_drawdown_from_peak, places=4)
                self.assertEqual("CNY", win.currency)
                self.assertEqual("csindex_official:H20269", win.source)
                self.assertEqual("TOTAL_RETURN", win.metadata["return_basis"])
                self.assertEqual("2013-12-19", win.metadata["launch_date"])

                # 4. 超出新鲜度 -> fail-closed DATA_STALE 且仍透传 metadata
                stale_pt = provider.get_point_as_of("idxtr:div_lowvol", as_of="2008-12-15")
                self.assertFalse(stale_pt.available)
                self.assertEqual("DATA_STALE", stale_pt.status)
                self.assertEqual("CNY", stale_pt.currency)
                self.assertEqual("TOTAL_RETURN", stale_pt.metadata["return_basis"])

                # 5. 未知序列 -> fail-closed DATA_UNAVAILABLE
                miss_pt = provider.get_point_as_of("idxtr:does_not_exist", as_of="2008-10-28")
                self.assertFalse(miss_pt.available)
                self.assertEqual("DATA_UNAVAILABLE", miss_pt.status)
                miss_win = provider.get_window_as_of(
                    "idxtr:does_not_exist", start_date="2007-10-16", as_of="2008-10-28"
                )
                self.assertFalse(miss_win.available)
                self.assertEqual("DATA_UNAVAILABLE", miss_win.status)


class MonthlyScorecardAndHoldingsEnvTest(unittest.TestCase):
    def test_load_holdings_codes_falls_back_to_env_secret(self):
        import os

        config = load_sync_config(DEFAULT_CONFIG_PATH)
        with tempfile.TemporaryDirectory() as td:
            svc = DecisionSyncService(
                bitable=SimpleNamespace(),
                config=config,
                series_provider=FakeSeriesProvider({}),
                audit_ledger=SyncAuditLedger(Path(td) / "audit.db"),
                holdings_path=Path(td) / "missing_holdings.json",
                outputs_dir=Path(td) / "outputs",
            )
            payload = json.dumps({"holdings": [{"code": "562500"}, {"code": "513180"}]})
            with patch.dict(os.environ, {"HOLDINGS_JSON": payload}):
                codes = svc._load_holdings_codes()
            self.assertEqual(["562500", "513180"], codes)

        wf = (Path(__file__).parents[1] / ".github" / "workflows" / "decision-sync.yml").read_text(encoding="utf-8")
        self.assertIn("HOLDINGS_JSON: ${{ secrets.HOLDINGS_JSON }}", wf)

    def test_monthly_kpi_card_shows_in_flight_metrics_instead_of_na_wall(self):
        from decision_ops.alert_card import build_monthly_kpi_card

        config = load_sync_config(DEFAULT_CONFIG_PATH)
        fnames = {k: v["name"] for k, v in config["field_map"]["decisions"].items()}
        records = [
            {
                "record_id": "recR1_1",
                "fields": {
                    fnames["risk_tier"]: "R1-预测验证",
                    fnames["kill_condition_text"]: "价格破位",
                    fnames["prob_bucket"]: "70%",
                    fnames["auto_kill_status"]: "WATCHING",
                    fnames["due_date"]: "2027-06-26",
                },
            },
            {
                "record_id": "recR1_2",
                "fields": {
                    fnames["risk_tier"]: "R1-预测验证",
                    fnames["kill_condition_text"]: "估值触发",
                    fnames["prob_bucket"]: "60%",
                    fnames["auto_kill_status"]: "WATCHING",
                    fnames["due_date"]: "2027-01-31",
                },
            },
            {
                "record_id": "recEmpty",
                "fields": {},
            },
        ]
        summary, md = compute_monthly_kpi(records, month_key="2026-12", field_names=fnames)
        self.assertEqual(1, summary["unclassified_count"])
        self.assertEqual(2, summary["R1"]["total_count"])
        self.assertEqual(2, summary["R1"]["pending_count"])
        self.assertEqual(2, summary["R1"]["watching_count"])
        self.assertEqual("2027-01-31", summary["R1"]["nearest_due_date"])
        self.assertEqual("100.0%", summary["R1"]["hygiene_rate"])
        self.assertIn("2027-01-31", md)

        card = build_monthly_kpi_card(
            month_key="2026-12",
            summary=summary,
            fnr_candidates=[
                {
                    "code": "512890",
                    "name": "红利低波ETF",
                    "category": "A股红利",
                    "return_pct": 5.27,
                    "data_date": "2026-12-29",
                }
            ],
            fnr_meta={"fetched_count": 14, "eligible_count": 14, "excluded_held": 4},
        )
        elements = card["card"]["elements"]
        tables = [el for el in elements if el.get("tag") == "table"]
        self.assertEqual(2, len(tables))  # 双轨总览表 + 季度 FNR 踏空审计表
        for tbl in tables:
            self.assertEqual("middle", tbl.get("row_height"))
        fnr_cols = {c["name"]: c["width"] for c in tables[1]["columns"]}
        self.assertEqual("auto", fnr_cols["asset"])
        self.assertTrue(fnr_cols["category"].endswith("px"))
        serialized = json.dumps(card, ensure_ascii=False)
        self.assertIn("观察期暂无实盘", serialized)
        self.assertIn("2 / 2 / 0", serialized)
        self.assertIn("卫生100.0%", serialized)
        self.assertIn("2027-01-31", serialized)
        self.assertIn("覆盖 14/14 只，已剔除 4 只持仓", serialized)
        self.assertIn("+5.27%", serialized)
        self.assertNotIn("平均 Brier：N/A", serialized)


if __name__ == "__main__":
    unittest.main()
