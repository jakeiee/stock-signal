import importlib
import os
import unittest
from unittest.mock import patch

from dividend_monitor.report import feishu as dividend_feishu
from market_monitor.report import daily_report_schemes
from market_monitor.report import feishu as market_feishu


class FeishuConfigurationTest(unittest.TestCase):
    def test_configs_default_to_empty_webhook(self):
        with patch.dict(os.environ, {}, clear=True):
            from dividend_monitor import config as dividend_config
            from market_monitor import config as market_config

            importlib.reload(dividend_config)
            importlib.reload(market_config)

            self.assertEqual(dividend_config.FEISHU_WEBHOOK, "")
            self.assertEqual(market_config.FEISHU_WEBHOOK, "")

    def test_empty_webhook_never_sends_requests(self):
        with patch.object(market_feishu.requests, "post") as market_post:
            self.assertFalse(market_feishu.send({}, webhook=""))
            self.assertFalse(market_feishu.send_cards([], webhook=""))
            self.assertFalse(market_feishu.send_portfolio_etf_md([], webhook=""))
            market_post.assert_not_called()

        with patch.object(dividend_feishu.requests, "post") as dividend_post:
            self.assertFalse(dividend_feishu.send({}, webhook=""))
            dividend_post.assert_not_called()

    def test_daily_report_card_uses_requests_client(self):
        with (
            patch.object(daily_report_schemes, "FEISHU_WEBHOOK", "https://example.invalid"),
            patch.object(daily_report_schemes.requests, "post") as post,
        ):
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"code": 0}

            self.assertTrue(
                daily_report_schemes.send_feishu_card(
                    "https://example.invalid/report", "测试"
                )
            )
            post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
