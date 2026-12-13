"""数据源调度器测试。

背景：取数代码曾在各模块手写 try/except 降级链（20 余处），链路顺序与
注册表脱节。调度器 `data_access/source_scheduler.py` 按注册表 priority
统一选择与降级，此处守卫其行为。
"""

import unittest

from data_access.source_scheduler import (
    describe_metric,
    resolve,
    usable_chain,
)


class ResolveSuccessTest(unittest.TestCase):
    """使用真实拥有双可用源的指标（etf_realtime / cn_10y）验证调度行为。"""

    def test_uses_highest_priority_source(self):
        calls = []

        def primary():
            calls.append("primary")
            return {"v": 1}

        def backup():
            calls.append("backup")
            return {"v": 2}

        res = resolve("etf_realtime", {"em_etf_realtime": primary, "sina_realtime": backup})
        self.assertTrue(res.ok)
        self.assertEqual(res.source_key, "em_etf_realtime")
        self.assertEqual(res.value, {"v": 1})
        self.assertEqual(calls, ["primary"], "主源成功时不应调用备用源")

    def test_falls_back_when_primary_raises(self):
        def primary():
            raise RuntimeError("boom")

        def backup():
            return {"v": 2}

        res = resolve("etf_realtime", {"em_etf_realtime": primary, "sina_realtime": backup})
        self.assertTrue(res.ok)
        self.assertEqual(res.source_key, "sina_realtime")
        self.assertEqual(len(res.attempts), 2)
        self.assertFalse(res.attempts[0].ok)
        self.assertTrue(res.attempts[1].ok)

    def test_treats_none_as_failure(self):
        def primary():
            return None

        def backup():
            return {"v": 2}

        res = resolve("etf_realtime", {"em_etf_realtime": primary, "sina_realtime": backup})
        self.assertTrue(res.ok)
        self.assertEqual(res.source_key, "sina_realtime")

    def test_skips_sources_marked_unusable_in_registry(self):
        """注册表标记为 blocked/deprecated 的源不应被调用。"""
        called = []

        def tracker():
            called.append("called")
            return {"v": 1}

        # northbound 已废弃，即使提供函数也不应调用
        res = resolve("northbound_flow", {"em_northbound": tracker})
        self.assertFalse(res.ok)
        self.assertEqual(called, [], "已废弃的数据源不应被调用")

    def test_blocked_backup_is_skipped_and_recorded(self):
        """被阻断的备用源不应被调用；主源成功时短路，不记录后续尝试。"""
        called = []

        def blocked():
            called.append("blocked")
            return {"v": 1}

        res = resolve("index_daily", {"sina_index": lambda: {"v": 2}, "em_index_daily": blocked})
        self.assertTrue(res.ok)
        self.assertEqual(res.source_key, "sina_index")
        self.assertEqual(called, [], "被阻断的源不应被调用")

    def test_blocked_source_is_recorded_when_it_is_only_candidate(self):
        """被阻断的源作为唯一候选时，应记录跳过原因而非调用。"""
        called = []

        def blocked():
            called.append("blocked")
            return {"v": 1}

        res = resolve("index_daily", {"em_index_daily": blocked})
        self.assertFalse(res.ok)
        self.assertEqual(called, [], "被阻断的源不应被调用")
        self.assertEqual(len(res.attempts), 1)
        self.assertIn("blocked", res.attempts[0].error)


class ResolveFailureTest(unittest.TestCase):
    def test_all_sources_fail_returns_error(self):
        def fail():
            raise ValueError("nope")

        res = resolve("etf_realtime", {"em_etf_realtime": fail, "sina_realtime": fail})
        self.assertFalse(res.ok)
        self.assertIsNone(res.value)
        self.assertIsNotNone(res.error)
        self.assertIn("em_etf_realtime", res.error)

    def test_unavailable_metric_includes_known_reason(self):
        res = resolve("social_finance", {"stats_gov_api": lambda: (_ for _ in ()).throw(ValueError("403"))})
        self.assertFalse(res.ok)
        self.assertIn("已知无源原因", res.error)

    def test_unregistered_metric_raises_in_strict_mode(self):
        with self.assertRaises(KeyError):
            resolve("no_such_metric", {"x": lambda: 1})

    def test_strict_mode_does_not_execute_unregistered_provider(self):
        called = []
        res = resolve(
            "etf_realtime",
            {"unregistered": lambda: called.append(True) or {"v": 1}},
        )
        self.assertFalse(res.ok)
        self.assertEqual(called, [])

    def test_unregistered_metric_allowed_in_loose_mode(self):
        res = resolve("no_such_metric", {"x": lambda: 1}, strict_registry=False)
        self.assertTrue(res.ok)
        self.assertEqual(res.source_key, "x")

    def test_empty_providers_returns_error(self):
        res = resolve("index_daily", {})
        self.assertFalse(res.ok)
        self.assertIsNotNone(res.error)


class ResolutionTraceTest(unittest.TestCase):
    def test_trace_shows_attempts_and_choice(self):
        res = resolve("index_daily", {"sina_index": lambda: {"v": 1}})
        trace = res.trace()
        self.assertIn("index_daily", trace)
        self.assertIn("sina_index", trace)
        self.assertIn("采用", trace)

    def test_trace_shows_failure_reason(self):
        def fail():
            raise RuntimeError("接口超时")

        res = resolve("index_daily", {"sina_index": fail})
        trace = res.trace()
        self.assertIn("全部失败", trace)
        self.assertIn("接口超时", trace)


class ChainDescriptionTest(unittest.TestCase):
    def test_usable_chain_excludes_unusable(self):
        chain = usable_chain("index_daily")
        self.assertIn("sina_index", chain)
        self.assertNotIn("em_index_daily", chain)

    def test_usable_chain_empty_for_unavailable_metric(self):
        self.assertEqual(usable_chain("social_finance"), [])

    def test_describe_metric_lists_sources(self):
        text = describe_metric("disposable_income")
        self.assertIn("em_macro", text)
        self.assertIn("stats_gov_api", text)

    def test_describe_metric_handles_unregistered(self):
        self.assertIn("未登记", describe_metric("no_such_metric"))


if __name__ == "__main__":
    unittest.main()
