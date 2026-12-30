import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd
import requests

from data_access.market.etf_history import EtfHistoryResult, PublicEtfHistory, PublicFundTotalValue
from data_access.market.settlement_series import SettlementSeriesProvider


class PublicEtfHistoryTest(unittest.TestCase):
    def test_validate_normalizes_and_sorts_rows(self):
        frame = pd.DataFrame(
            {
                "date": ["2024-01-03", "2024-01-02", "2024-01-03"],
                "close": [1.2, 1.0, 1.3],
                "ignored": [1, 2, 3],
            }
        )

        result = PublicEtfHistory._validate(frame)

        self.assertEqual(result["date"].dt.strftime("%Y-%m-%d").tolist(), ["2024-01-02", "2024-01-03"])
        self.assertEqual(result["close"].tolist(), [1.0, 1.3])

    def test_cumulative_nav_payload_is_parsed_without_eval(self):
        payload = "var Data_ACWorthTrend = [[1704067200000,1.0],[1704153600000,1.1]];"

        result = PublicFundTotalValue._parse_payload(payload)

        self.assertEqual(result["close"].tolist(), [1.0, 1.1])
        self.assertEqual(result["date"].dt.strftime("%Y-%m-%d").tolist(), ["2024-01-01", "2024-01-02"])

    def test_cumulative_nav_payload_rejects_missing_field(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            PublicFundTotalValue._parse_payload("var other = [];")

    def test_validate_rejects_missing_close(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            PublicEtfHistory._validate(pd.DataFrame({"date": ["2024-01-01"]}))

    def test_proxy_error_falls_back_to_tencent_hfq_and_preserves_source_in_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = PublicEtfHistory(Path(tmp), max_cache_age_days=1)
            qq_df = pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-12-29", "2026-12-30"]),
                    "close": [0.439, 0.440],
                }
            )
            with mock.patch.object(
                fetcher, "_fetch", side_effect=requests.exceptions.ProxyError("proxy down")
            ), mock.patch.object(
                fetcher, "_fetch_eastmoney_direct", side_effect=requests.exceptions.ConnectionError("remote closed")
            ), mock.patch.object(
                fetcher, "_fetch_tencent_fqkline", return_value=qq_df
            ) as mock_qq:
                first = fetcher.fetch("513180", adjustment="hfq")
                self.assertEqual(fetcher.TENCENT_SOURCE, first.source)
                self.assertFalse(first.from_cache)
                self.assertEqual(2, len(first.frame))
                self.assertEqual(1, mock_qq.call_count)

                # 再次命中新鲜缓存时仍保留真实来源标签，不再发起网络请求
                second = fetcher.fetch("513180", adjustment="hfq")
                self.assertTrue(second.from_cache)
                self.assertEqual(fetcher.TENCENT_SOURCE, second.source)
                self.assertEqual(1, mock_qq.call_count)

    def test_proxy_error_uses_eastmoney_direct_before_tencent(self):
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = PublicEtfHistory(Path(tmp), max_cache_age_days=1)
            direct_df = pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-12-29", "2026-12-30"]),
                    "close": [2.518, 2.546],
                }
            )
            with mock.patch.object(
                fetcher, "_fetch", side_effect=requests.exceptions.ProxyError("proxy down")
            ), mock.patch.object(
                fetcher, "_fetch_eastmoney_direct", return_value=direct_df
            ), mock.patch.object(
                fetcher, "_fetch_tencent_fqkline"
            ) as mock_qq:
                res = fetcher.fetch("512890", adjustment="hfq")
                self.assertEqual(fetcher.DIRECT_EM_SOURCE, res.source)
                mock_qq.assert_not_called()

    def test_tencent_extract_rejects_unadjusted_day_when_corporate_action_exists(self):
        # 若返回 qfqday 但缺 hfqday，说明存在分红/拆分事件，绝不用未复权 day 冒充 hfq
        node_with_qfq_only = {
            "qfqday": [["2026-12-30", "1.0", "1.01"]],
            "day": [["2026-12-30", "1.0", "1.01"]],
        }
        with self.assertRaisesRegex(ValueError, "missing hfqday"):
            PublicEtfHistory._extract_tencent_rows(node_with_qfq_only, "hfq")

        # 存在 hfqday 时必须优先取 hfqday
        node_with_hfq = {
            "hfqday": [["2026-12-30", "2.50", "2.546"]],
            "day": [["2026-12-30", "1.25", "1.270"]],
        }
        self.assertEqual([["2026-12-30", "2.50", "2.546"]], PublicEtfHistory._extract_tencent_rows(node_with_hfq, "hfq"))

        # 从未分红/拆分标的仅返回 day，与 hfq 口径等价
        node_no_action = {"day": [["2026-12-30", "0.435", "0.439"]]}
        self.assertEqual([["2026-12-30", "0.435", "0.439"]], PublicEtfHistory._extract_tencent_rows(node_no_action, "hfq"))

    def test_settlement_series_etf_hfq_falls_back_to_cumulative_nav_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            provider = SettlementSeriesProvider(cache_dir=tmp_dir / "cache", paper_db_path=tmp_dir / "missing.db")
            nav_df = pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-12-29", "2026-12-30"]),
                    "close": [0.4395, 0.4400],
                }
            )
            nav_res = EtfHistoryResult(
                frame=nav_df,
                source=PublicFundTotalValue.SOURCE,
                fetched_at="2026-12-30T16:00:00+00:00",
                from_cache=False,
                stale_cache=False,
                adjustment="cumulative_nav",
            )
            # 1) 场内后复权源全挂时，hfq 可降级至累计净值并如实标注来源
            with mock.patch.object(
                PublicEtfHistory, "fetch", side_effect=RuntimeError("all exchange sources failed")
            ), mock.patch.object(
                PublicFundTotalValue, "fetch", return_value=nav_res
            ):
                pt = provider.get_point_as_of("etf:513180", as_of="2026-12-30", adjust="hfq")
                self.assertTrue(pt.available)
                self.assertEqual("OK", pt.status)
                self.assertAlmostEqual(0.4400, pt.value, places=4)
                self.assertIn("hfq_fallback_cumulative_nav", pt.source)

            # 2) 连累计净值也失败时必须严格 fail-closed 返回 DATA_UNAVAILABLE（绝不回退新浪未复权）
            provider2 = SettlementSeriesProvider(cache_dir=tmp_dir / "cache2", paper_db_path=tmp_dir / "missing.db")
            with mock.patch.object(
                PublicEtfHistory, "fetch", side_effect=RuntimeError("all exchange sources failed")
            ), mock.patch.object(
                PublicFundTotalValue, "fetch", side_effect=RuntimeError("nav unavailable")
            ):
                pt_fail = provider2.get_point_as_of("etf:513180", as_of="2026-12-30", adjust="hfq")
                self.assertFalse(pt_fail.available)
                self.assertEqual("DATA_UNAVAILABLE", pt_fail.status)
                self.assertIsNone(pt_fail.value)


if __name__ == "__main__":
    unittest.main()
