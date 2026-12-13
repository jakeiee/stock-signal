import os
import unittest
from unittest import mock

from data_access.contracts import DataResult
from data_access.market import miaoxiang
from market_monitor.analysis import position_monitor


class Response:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class MiaoxiangProviderTests(unittest.TestCase):
    def test_missing_key_is_explicit_failure(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            result = miaoxiang.query_miaoxiang("test")
        self.assertFalse(result.available)
        self.assertIn("MX_APIKEY", result.error)

    def test_query_uses_default_tls_verification(self):
        response = Response({"status": "000", "results": [{"table": {}}]})
        with mock.patch.object(miaoxiang.requests, "post", return_value=response) as post:
            result = miaoxiang.query_miaoxiang("test", api_key="secret")
        self.assertTrue(result.available)
        self.assertNotIn("verify", post.call_args.kwargs)
        self.assertEqual(len(result["items"]), 1)

    def test_positions_are_normalized_in_data_access(self):
        response = Response(
            {
                "code": 0,
                "data": [
                    {
                        "stock_code": "510300",
                        "stock_name": "沪深300ETF",
                        "shares": "100",
                        "avg_cost": "4.0",
                    }
                ],
            }
        )
        with mock.patch.object(miaoxiang.requests, "post", return_value=response) as post:
            result = miaoxiang.fetch_miaoxiang_positions(api_key="secret")
        self.assertTrue(result.available)
        self.assertEqual(result["positions"][0]["code"], "510300")
        self.assertEqual(result["positions"][0]["amount"], 100.0)
        self.assertNotIn("verify", post.call_args.kwargs)
    def test_empty_authorized_account_is_not_a_failure_or_config_fallback(self):
        response = Response({"code": 0, "data": []})
        with mock.patch.object(miaoxiang.requests, "post", return_value=response):
            result = miaoxiang.fetch_miaoxiang_positions(api_key="secret")
        self.assertTrue(result.available)
        self.assertEqual(result["positions"], [])

        with mock.patch.object(
            position_monitor,
            "fetch_miaoxiang_positions",
            return_value=DataResult.ok({"positions": []}, source="test"),
        ), mock.patch.object(position_monitor, "load_positions_from_file") as fallback:
            positions = position_monitor.get_positions(api_key="secret")
        self.assertEqual(positions, [])
        fallback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
