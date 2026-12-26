"""飞书推送精简化（单卡合并 + 智能降噪触发）的离线单元测试。"""

import unittest
from datetime import date
from unittest.mock import patch

import pandas as pd

from dividend_monitor import main as div_main
from market_monitor.report import feishu as mm_feishu
from scripts import qdii_screen as qdii_mod


class MarketSummaryCardTest(unittest.TestCase):
    def test_build_summary_card_is_single_compact_card(self):
        report_data = {
            "generated_at": "2026-12-26 10:40",
            "capital": {"score": 0.4, "data": {}},
            "fundamental": {"score": -0.2, "data": {}},
            "policy": {"score": 0.5, "data": {"monetary": {"signal": "🟢 偏松", "bond_10y": 1.85}}},
            "global": {"score": 0.1, "data": {}},
            "composite": {"score": 0.11, "label": "中性偏多"},
        }
        with patch(
            "market_monitor.report.feishu_cards._glb_kpi_block",
            return_value=("全球文本", "img_mock_key"),
        ):
            card = mm_feishu.build_summary_card(report_data)

        self.assertEqual(card["msg_type"], "interactive")
        self.assertIn("市场监控日报", card["card"]["header"]["title"]["content"])
        elements = card["card"]["elements"]
        self.assertTrue(any(el.get("tag") == "img" and el.get("img_key") == "img_mock_key" for el in elements))
        # 不应包含冗长的多卡片数组
        self.assertIsInstance(card, dict)


class QdiiSmartPushTest(unittest.TestCase):
    def _empty_result(self):
        return {"offshore_hit": pd.DataFrame(), "onshore_hit": pd.DataFrame()}

    def test_smart_skips_quiet_weekday(self):
        # 2026-12-22 为周二
        ok, reason = qdii_mod.should_push_feishu(
            self._empty_result(), True, date(2026, 12, 22), smart=True
        )
        self.assertFalse(ok)
        self.assertIn("跳过", reason)

    def test_smart_pushes_on_friday(self):
        # 2026-12-25 为周五
        ok, reason = qdii_mod.should_push_feishu(
            self._empty_result(), True, date(2026, 12, 25), smart=True
        )
        self.assertTrue(ok)
        self.assertIn("周五", reason)

    def test_smart_pushes_immediately_on_hit(self):
        hit_result = {
            "offshore_hit": pd.DataFrame([{"code": "050025"}]),
            "onshore_hit": pd.DataFrame(),
        }
        ok, reason = qdii_mod.should_push_feishu(
            hit_result, True, date(2026, 12, 22), smart=True
        )
        self.assertTrue(ok)
        self.assertIn("命中 1 只", reason)

    def test_non_smart_always_pushes(self):
        ok, _ = qdii_mod.should_push_feishu(
            self._empty_result(), True, date(2026, 12, 22), smart=False
        )
        self.assertTrue(ok)


class DividendSmartPushTest(unittest.TestCase):
    def _neutral_kdj(self):
        code = div_main.INDEXES[0]["code"]
        return {code: [{"K": 50.0, "D": 50.0, "J": 50.0}, {"K": 48.0, "D": 49.0, "J": 46.0}]}

    def test_smart_skips_neutral_weekday(self):
        ok, _ = div_main.should_push_feishu(
            self._neutral_kdj(),
            {"composite_score": 0.2, "position_label": "适中"},
            date(2026, 12, 22),
            smart=True,
        )
        self.assertFalse(ok)

    def test_smart_pushes_on_kdj_oversold(self):
        code = div_main.INDEXES[0]["code"]
        kdj_data = {code: [{"K": 18.0, "D": 25.0, "J": -3.0}, {"K": 22.0, "D": 28.0, "J": 5.0}]}
        ok, reason = div_main.should_push_feishu(
            kdj_data,
            {"composite_score": 0.2, "position_label": "适中"},
            date(2026, 12, 22),
            smart=True,
        )
        self.assertTrue(ok)
        self.assertIn("KDJ", reason)

    def test_smart_pushes_on_extreme_position(self):
        ok, reason = div_main.should_push_feishu(
            self._neutral_kdj(),
            {"composite_score": 1.2, "position_label": "重仓"},
            date(2026, 12, 22),
            smart=True,
        )
        self.assertTrue(ok)
        self.assertIn("重仓", reason)

    def test_smart_pushes_on_friday(self):
        ok, reason = div_main.should_push_feishu(
            self._neutral_kdj(),
            {"composite_score": 0.0, "position_label": "适中"},
            date(2026, 12, 25),
            smart=True,
        )
        self.assertTrue(ok)
        self.assertIn("周五", reason)


if __name__ == "__main__":
    unittest.main()
