"""新增 data_access provider 的离线单元测试（不触网）。"""

import sys
import types
import unittest
from unittest import mock

import pandas as pd

from data_access.market import cross_asset, ohlcv, realtime, sector_spot


def fake_module(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


class SectorSpotTest(unittest.TestCase):
    def test_board_change_snapshot_normalizes_rows(self):
        frame = pd.DataFrame({
            "板块名称": ["半导体", "养殖业"],
            "板块代码": ["BK01", "BK02"],
            "涨跌幅": [1.5, -0.4],
            "主力净流入": [1000, -200],
        })
        fake = fake_module("akshare", stock_board_change_em=lambda: frame)
        with mock.patch.dict(sys.modules, {"akshare": fake}):
            res = sector_spot.fetch_board_change_snapshot(tries=1)

        self.assertEqual(2, len(res["rows"]))
        self.assertEqual("半导体", res["rows"][0]["name"])
        self.assertEqual(1.5, res["rows"][0]["change_pct"])
        self.assertEqual(1000, res["rows"][0]["net_inflow"])
        self.assertFalse(res["all_zero"])
        self.assertFalse(res["is_stale"])
        self.assertIsNone(res["error"])

    def test_board_change_snapshot_marks_all_zero_as_stale(self):
        frame = pd.DataFrame({"板块名称": ["A"], "板块代码": ["B"], "涨跌幅": [0.0], "主力净流入": [0]})
        fake = fake_module("akshare", stock_board_change_em=lambda: frame)
        with mock.patch.dict(sys.modules, {"akshare": fake}):
            res = sector_spot.fetch_board_change_snapshot(tries=1)

        self.assertTrue(res["all_zero"])
        self.assertTrue(res["is_stale"])

    def test_board_change_snapshot_reports_failure(self):
        def boom():
            raise RuntimeError("rate limited")

        fake = fake_module("akshare", stock_board_change_em=boom)
        with mock.patch.dict(sys.modules, {"akshare": fake}):
            res = sector_spot.fetch_board_change_snapshot(tries=1)

        self.assertEqual([], res["rows"])
        self.assertIn("stock_board_change_em", res["error"])
        self.assertTrue(res["is_stale"])


class CrossAssetTest(unittest.TestCase):
    def test_cn_us_10y_returns_yields_and_spread(self):
        frame = pd.DataFrame({
            "日期": ["2026-12-04", "2026-12-05"],
            "美国国债收益率10年": [4.10, 4.25],
            "中国国债收益率10年": [1.90, 1.95],
        })
        fake = fake_module("akshare", bond_zh_us_rate=lambda: frame)
        with mock.patch.dict(sys.modules, {"akshare": fake}):
            res = cross_asset.fetch_cn_us_10y()

        self.assertTrue(res["available"])
        self.assertEqual(4.25, res["us"]["yield_pct"])
        self.assertEqual(4.10, res["us"]["prev_yield_pct"])
        self.assertAlmostEqual(2.30, res["spread_pct"], places=6)
        self.assertEqual("2026-12-05", res["data_date"])

    def test_gold_falls_back_to_sge(self):
        def boom(symbol):
            raise RuntimeError("blocked")

        sge = pd.DataFrame({"date": ["2026-12-04", "2026-12-05"], "close": [600.0, 606.0]})
        fake = fake_module(
            "akshare",
            futures_foreign_hist=boom,
            spot_golden_benchmark_sge=lambda: sge,
        )
        with mock.patch.dict(sys.modules, {"akshare": fake}):
            res = cross_asset.fetch_gold_daily_change()

        self.assertTrue(res["available"])
        self.assertIn("上海金", res["source"])
        self.assertEqual(606.0, res["current_price"])
        self.assertEqual(1.0, res["change_pct"])

    def test_gold_reports_unavailable_when_empty(self):
        empty = pd.DataFrame()
        fake = fake_module(
            "akshare",
            futures_foreign_hist=lambda symbol: empty,
            spot_golden_benchmark_sge=lambda: empty,
        )
        with mock.patch.dict(sys.modules, {"akshare": fake}):
            res = cross_asset.fetch_gold_daily_change()

        self.assertFalse(res["available"])
        self.assertIsNotNone(res["error"])


class OhlcvTest(unittest.TestCase):
    def test_normalize_em_keeps_ohlcv(self):
        raw = pd.DataFrame({
            "日期": ["2026-12-04", "2026-12-05"],
            "开盘": [1.0, 1.1], "收盘": [1.2, 1.3],
            "最高": [1.4, 1.5], "最低": [0.9, 1.0],
            "成交量": [100, 200], "成交额": [1000, 2000],
        })
        out = ohlcv._normalize_em(raw)
        for column in ("date", "open", "high", "low", "close", "volume"):
            self.assertIn(column, out.columns)
        self.assertTrue(pd.api.types.is_datetime64_any_dtype(out["date"]))

    def test_etf_ohlcv_reports_error_on_empty(self):
        fake = fake_module("akshare", fund_etf_hist_em=lambda **kwargs: pd.DataFrame())
        with mock.patch.dict(sys.modules, {"akshare": fake}):
            res = ohlcv.fetch_etf_ohlcv("510300")

        self.assertTrue(res["df"].empty)
        self.assertIn("fund_etf_hist_em", res["error"])
        self.assertTrue(res["is_stale"])

    def test_etf_ohlcv_uses_sina_for_unadjusted_fallback(self):
        sina = pd.DataFrame({
            "date": ["2026-12-11"],
            "open": [4.0], "high": [4.1], "low": [3.9],
            "close": [4.05], "volume": [100],
        })
        fake = fake_module(
            "akshare",
            fund_etf_hist_em=lambda **kwargs: pd.DataFrame(),
            fund_etf_hist_sina=lambda **kwargs: sina,
        )
        with mock.patch.dict(sys.modules, {"akshare": fake}):
            res = ohlcv.fetch_etf_ohlcv(
                "510300", start_date="20261201", end_date="20261212", adjust=""
            )

        self.assertEqual(res["source"], "sina fund_etf_hist_sina(adjust=none)")
        self.assertEqual(res["data_date"], "2026-12-11")
        self.assertEqual(len(res["df"]), 1)

    def test_index_ohlcv_declares_missing_fields(self):
        price = pd.DataFrame({
            "date": pd.to_datetime(["2026-12-04", "2026-12-05"]),
            "close": [100.0, 101.0],
        })
        info = types.SimpleNamespace(price=price)
        fake = fake_module("xalpha", indexinfo=lambda code: info)
        with mock.patch.dict(sys.modules, {"xalpha": fake}):
            res = ohlcv.fetch_index_ohlcv("HKHSTECH", start_date="20261201", end_date="20261205")

        self.assertEqual(2, len(res["df"]))
        self.assertIn("open", res["missing_fields"])
        self.assertIn("high", res["missing_fields"])
        self.assertIsNone(res["error"])


class RealtimeTest(unittest.TestCase):
    def test_market_prefix_and_sina_symbol(self):
        self.assertEqual("1", realtime._market_prefix("510300"))
        self.assertEqual("0", realtime._market_prefix("159915"))
        self.assertEqual("sh510300", realtime._sina_symbol("510300"))
        self.assertEqual("sz159915", realtime._sina_symbol("159915"))

    def test_falls_back_to_sina_and_reports_missing(self):
        with mock.patch.object(realtime, "_fetch_eastmoney", side_effect=RuntimeError("blocked")), \
                mock.patch.object(realtime, "_fetch_sina", return_value={"510300": 1.23}):
            res = realtime.fetch_etf_realtime_prices(["510300", "159915"])

        self.assertEqual({"510300": 1.23}, res["prices"])
        self.assertEqual("sina hq", res["source"])
        self.assertEqual(["159915"], res["missing"])

    def test_empty_codes(self):
        res = realtime.fetch_etf_realtime_prices([])
        self.assertEqual({}, res["prices"])
        self.assertEqual("none", res["source"])


if __name__ == "__main__":
    unittest.main()
