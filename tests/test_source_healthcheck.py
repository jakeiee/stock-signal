"""数据源健康检查脚本测试。

健康检查本身需要联网探测，此处只测试不依赖网络的逻辑：
注册表一致性判定、离线报告、参数解析与退出码。
探测函数通过 mock 注入，避免单元测试访问网络。
"""

import unittest
from unittest import mock

from data_access.source_registry import (
    UNAVAILABLE_METRICS,
    get_sources_for,
    validate,
)
from tools import source_healthcheck as hc


class ProbeRegistrationTest(unittest.TestCase):
    def test_all_registered_metrics_have_probe_or_are_documented(self):
        """每个指标要么有探测实现，要么属于已知无源/非数据层能力。"""
        from data_access.source_registry import all_metrics

        no_probe = [m for m in all_metrics() if m not in hc.PROBES]
        # 允许未实现探测的指标必须在注册表中有明确说明
        for metric in no_probe:
            with self.subTest(metric=metric):
                sources = get_sources_for(metric)
                self.assertTrue(
                    sources,
                    f"{metric} 既无探测也无数据源登记",
                )

    def test_probe_keys_are_registered_metrics(self):
        """探测表中的 key 必须在注册表登记，防止探测已删除的指标。"""
        from data_access.source_registry import all_metrics

        registered = set(all_metrics())
        for key in hc.PROBES:
            with self.subTest(key=key):
                self.assertIn(key, registered, f"探测了未登记的指标 {key}")


class ConsistencyJudgmentTest(unittest.TestCase):
    """一致性判定：注册表预期 vs 实测结果。"""

    def _check(self, metric, ok, detail="x"):
        probe = mock.Mock(return_value=(ok, detail))
        with mock.patch.dict(hc.PROBES, {metric: probe}, clear=False):
            return hc.check_metric(metric)

    def test_active_source_probed_ok_is_consistent(self):
        r = self._check("index_daily", True)
        self.assertTrue(r["consistent"])
        self.assertTrue(r["ok"])

    def test_active_source_probed_fail_is_inconsistent(self):
        """注册表标 active 但实测失败 → 必须报不一致。"""
        r = self._check("index_daily", False)
        self.assertFalse(r["consistent"])

    def test_known_unavailable_probed_fail_is_consistent(self):
        """已登记无源的指标实测失败属于预期内。"""
        r = self._check("social_finance", False)
        self.assertTrue(r["consistent"])
        self.assertTrue(r["known_unavailable"])

    def test_known_unavailable_probed_ok_is_inconsistent(self):
        """已登记无源却突然可用 → 需更新注册表。"""
        r = self._check("social_finance", True)
        self.assertFalse(r["consistent"])

    def test_probe_exception_is_captured_as_failure(self):
        def boom():
            raise RuntimeError("接口炸了")

        with mock.patch.dict(hc.PROBES, {"index_daily": boom}, clear=False):
            r = hc.check_metric("index_daily")
        self.assertFalse(r["ok"])
        self.assertIn("接口炸了", r["detail"])

    def test_missing_probe_is_not_judged_inconsistent(self):
        r = hc.check_metric("northbound_flow")
        self.assertFalse(r["probed"])
        self.assertTrue(r["consistent"])


class ExitCodeTest(unittest.TestCase):
    def test_all_ok_returns_zero(self):
        results = [
            {"metric": "a", "probed": True, "ok": True, "detail": "",
             "consistent": True, "known_unavailable": False},
        ]
        with mock.patch.object(hc, "run_check", return_value=results), \
             mock.patch.object(hc, "_print_report"):
            self.assertEqual(hc.main([]), 0)

    def test_inconsistent_returns_one(self):
        results = [
            {"metric": "a", "probed": True, "ok": False, "detail": "",
             "consistent": False, "known_unavailable": False,
             "expected_usable": True, "sources": []},
        ]
        with mock.patch.object(hc, "run_check", return_value=results), \
             mock.patch.object(hc, "_print_report"):
            self.assertEqual(hc.main([]), 1)

    def test_only_known_unavailable_returns_two(self):
        results = [
            {"metric": "a", "probed": True, "ok": False, "detail": "",
             "consistent": True, "known_unavailable": True},
        ]
        with mock.patch.object(hc, "run_check", return_value=results), \
             mock.patch.object(hc, "_print_report"):
            self.assertEqual(hc.main([]), 2)

    def test_offline_mode_returns_zero(self):
        with mock.patch.object(hc, "_print_offline"):
            self.assertEqual(hc.main(["--offline"]), 0)


class RegistryStillValidTest(unittest.TestCase):
    def test_registry_validation_passes(self):
        """健康检查依赖注册表自洽，注册表自身必须通过校验。"""
        self.assertEqual(validate(), [])

    def test_unavailable_metrics_have_reasons(self):
        for metric, reason in UNAVAILABLE_METRICS.items():
            with self.subTest(metric=metric):
                self.assertTrue(reason.strip(), f"{metric} 缺少无源原因说明")


if __name__ == "__main__":
    unittest.main()
