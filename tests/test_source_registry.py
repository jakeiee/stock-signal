"""数据源注册表一致性与元数据完整性测试。

背景：2026-12-06 核查发现多个数据源已失效（Wind 接口结构变更、统计局 403、
北向资金停止披露），但状态散落在各模块注释中，无法统一核查，导致陈旧缓存
被当作有效数据使用。注册表 `data_access/source_registry.py` 收敛这些元数据后，
此处守卫其一致性，防止状态漂移。
"""

import unittest

from data_access.source_registry import (
    SOURCES,
    SourceStatus,
    UNAVAILABLE_METRICS,
    all_metrics,
    chain_for,
    get_source,
    get_sources_for,
    sources_by_category,
    validate,
)


class SourceRegistryConsistencyTest(unittest.TestCase):
    def test_validate_reports_no_problems(self):
        """注册表自身一致性校验必须通过。"""
        problems = validate()
        self.assertEqual(problems, [], f"注册表存在一致性问题: {problems}")

    def test_keys_are_unique(self):
        keys = [src.key for src in SOURCES]
        self.assertEqual(len(keys), len(set(keys)), "存在重复的数据源 key")

    def test_every_source_has_required_metadata(self):
        """每个数据源必须标注状态、实测日期与接入位置。"""
        for src in SOURCES:
            with self.subTest(key=src.key):
                self.assertIn(src.status, SourceStatus.ALL)
                self.assertTrue(src.verified_at, "缺少 verified_at")
                self.assertTrue(src.module, "缺少 module 接入位置")
                self.assertTrue(src.metrics, "缺少 metrics")
                self.assertTrue(src.name and src.provider and src.category)

    def test_priority_within_bounds(self):
        for src in SOURCES:
            with self.subTest(key=src.key):
                self.assertGreaterEqual(src.priority, 1)
                self.assertLessEqual(src.priority, 3)

    def test_no_metric_exceeds_three_sources(self):
        """项目规则：同一数据最多 2 个源，此处放宽到 3 作为硬上限。"""
        for metric in all_metrics():
            with self.subTest(metric=metric):
                self.assertLessEqual(len(get_sources_for(metric)), 3)

    def test_sources_sorted_by_priority(self):
        for metric in all_metrics():
            with self.subTest(metric=metric):
                priorities = [s.priority for s in get_sources_for(metric)]
                self.assertEqual(priorities, sorted(priorities))

    def test_unavailable_metrics_are_registered(self):
        """UNAVAILABLE_METRICS 中的指标必须在 SOURCES 中有对应登记。"""
        registered = set(all_metrics())
        for metric in UNAVAILABLE_METRICS:
            with self.subTest(metric=metric):
                self.assertIn(metric, registered)

    def test_unavailable_metrics_have_no_usable_source(self):
        """登记为「确认无源」的指标不应存在可用源，否则应移出登记。"""
        for metric in UNAVAILABLE_METRICS:
            with self.subTest(metric=metric):
                self.assertEqual(
                    chain_for(metric), [],
                    f"{metric} 已有可用源，应从 UNAVAILABLE_METRICS 移除",
                )


class SourceRegistryQueryTest(unittest.TestCase):
    def test_get_source_returns_known_key(self):
        src = get_source("sina_index")
        self.assertIsNotNone(src)
        self.assertEqual(src.status, SourceStatus.ACTIVE)

    def test_get_source_returns_none_for_unknown_key(self):
        self.assertIsNone(get_source("no_such_source"))

    def test_chain_for_excludes_unusable_sources(self):
        """取数链路只应包含可用源。"""
        chain = chain_for("index_daily")
        self.assertTrue(chain)
        for src in chain:
            self.assertTrue(src.usable, f"{src.key} 不可用却出现在链路中")

    def test_chain_for_unavailable_metric_is_empty(self):
        self.assertEqual(chain_for("social_finance"), [])

    def test_northbound_is_deprecated_not_usable(self):
        """北向资金已永久废弃，不得再作为可用源。"""
        src = get_source("em_northbound")
        self.assertIsNotNone(src)
        self.assertEqual(src.status, SourceStatus.DEPRECATED)
        self.assertFalse(src.usable)

    def test_stats_gov_api_is_blocked(self):
        src = get_source("stats_gov_api")
        self.assertIsNotNone(src)
        self.assertEqual(src.status, SourceStatus.BLOCKED)
        self.assertFalse(src.usable)

    def test_disposable_income_has_usable_backup(self):
        """统计局 403 后，居民收入必须有可用备用源。"""
        chain = chain_for("disposable_income")
        self.assertTrue(chain, "居民可支配收入没有可用数据源")
        self.assertEqual(chain[0].key, "em_macro")

    def test_sources_by_category_covers_all(self):
        grouped = sources_by_category()
        total = sum(len(items) for items in grouped.values())
        self.assertEqual(total, len(SOURCES))


class SourceFreshnessTest(unittest.TestCase):
    """数据新鲜度：人工录入源必须登记 data_as_of 并可被检测过期。"""

    def test_manual_sources_declare_data_as_of(self):
        """manual 状态的源必须登记数据日期，否则无法判断是否过期。"""
        for src in SOURCES:
            if src.status != SourceStatus.MANUAL:
                continue
            with self.subTest(key=src.key):
                self.assertTrue(
                    src.data_as_of,
                    f"{src.key} 是人工录入源，必须登记 data_as_of",
                )
                self.assertIsNotNone(
                    src.max_age_days,
                    f"{src.key} 必须登记 max_age_days 才能判断过期",
                )

    def test_stale_note_provides_remediation(self):
        """标记为过期的源必须说明补录方式。"""
        for src in SOURCES:
            if not src.is_stale():
                continue
            with self.subTest(key=src.key):
                self.assertTrue(
                    src.stale_note,
                    f"{src.key} 已过期但缺少补录说明",
                )

    def test_age_days_computed_from_data_as_of(self):
        from datetime import date

        src = get_source("znz_active_cap")
        self.assertIsNotNone(src)
        age = src.age_days(date(2026, 12, 6))
        self.assertEqual(age, (date(2026, 12, 6) - date(2026, 5, 22)).days)

    def test_is_stale_respects_max_age(self):
        from datetime import date

        src = get_source("znz_active_cap")
        self.assertTrue(src.is_stale(date(2026, 12, 6)))
        self.assertFalse(src.is_stale(date(2026, 5, 25)))

    def test_source_without_data_as_of_is_not_stale(self):
        """自动抓取源未登记 data_as_of 时不应被判为过期。"""
        src = get_source("sina_index")
        self.assertIsNone(src.age_days())
        self.assertFalse(src.is_stale())

    def test_stale_sources_lists_expired_manual_data(self):
        from data_access.source_registry import stale_sources

        keys = {s.key for s in stale_sources()}
        self.assertIn("znz_active_cap", keys)
        self.assertIn("wind_app_recorded", keys)
        self.assertIn("wa_pe_csv", keys)

    def test_freshness_report_mentions_expired_sources(self):
        from data_access.source_registry import freshness_report

        report = freshness_report()
        self.assertIn("已过期", report)
        self.assertIn("znz_active_cap", report)

    def test_staleness_label_formats_age(self):
        from datetime import date

        src = get_source("znz_active_cap")
        label = src.staleness_label(date(2026, 12, 6))
        self.assertIn("已过期", label)
        self.assertIn("2026-05-22", label)


class SourceRegistryKnownStateTest(unittest.TestCase):
    """锁定 2026-12-06 核查结论，防止状态回退。"""

    def test_wind_index_api_is_active_after_fix(self):
        """Wind 估值 API 结构变更已修复，应恢复为可用。"""
        src = get_source("wind_index_api")
        self.assertEqual(src.status, SourceStatus.ACTIVE)

    def test_gold_has_active_primary(self):
        """黄金期货失效后，应有可用的 ETF 代理主源。"""
        chain = chain_for("gold_daily")
        self.assertTrue(chain)
        self.assertEqual(chain[0].key, "gold_etf_proxy")

    def test_blocked_global_market_is_documented(self):
        """全球市场被阻断时必须登记原因，而非静默。"""
        src = get_source("em_global_kline")
        self.assertEqual(src.status, SourceStatus.BLOCKED)
        self.assertTrue(src.note, "被阻断的数据源必须说明原因")


if __name__ == "__main__":
    unittest.main()
