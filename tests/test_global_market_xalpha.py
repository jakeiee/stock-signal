"""全球市场 xalpha 备用源测试。

背景：东财 push2his 在部分网络环境不可达，导致全球市场维度整体失效。
2026-12-06 接入 xalpha 备用源时发现严重隐患：xalpha 对裸代码按**美股个股**
解析，会静默返回错误标的——

    DJIA → 道琼斯Cboe BuyWrite（个股，非道指）
    GOLD → Gold.com（个股，非黄金）
    WTI  → W&T海底钻探（个股，非原油）
    USD  → 半导体2X做多（个股，非美元）

因此必须只用 `_XA_PROXY` 白名单代码。此处守卫该约束，防止后续误加裸代码。
"""

import unittest
from unittest import mock

from data_access.market import global_mkt as g


class XalphaProxyWhitelistTest(unittest.TestCase):
    """白名单必须只包含已验证的指数/ETF 代码。"""

    # 已验证会被 xalpha 误解析为美股个股的裸代码，禁止进入白名单
    DANGEROUS_BARE_CODES = {
        "DJIA", "SPX", "NDX", "GOLD", "WTI", "BRENT",
        "DXY", "USDCNY", "USD", "CNY", "HSI", "HSTECH",
        "N225", "KOSPI", "KOSDAQ",
    }

    def test_no_bare_code_in_whitelist(self):
        for symbol, (xa_code, _, _) in g._XA_PROXY.items():
            with self.subTest(symbol=symbol):
                self.assertNotIn(
                    xa_code, self.DANGEROUS_BARE_CODES,
                    f"{symbol} 使用了裸代码 {xa_code}，会被 xalpha 误解析为个股",
                )

    def test_whitelist_codes_have_expected_prefix_or_are_etf(self):
        """港股指数必须带 HK 前缀，其余必须是 3 字母美股 ETF 代码。"""
        for symbol, (xa_code, _, kind) in g._XA_PROXY.items():
            with self.subTest(symbol=symbol):
                if kind == "index":
                    self.assertTrue(
                        xa_code.startswith("HK"),
                        f"{symbol} 标为 index 但代码 {xa_code} 无 HK 前缀",
                    )
                else:
                    self.assertEqual(
                        kind, "etf_proxy",
                        f"{symbol} 的 kind 非法: {kind}",
                    )
                    self.assertEqual(len(xa_code), 3, f"{xa_code} 不是 3 字母 ETF 代码")

    def test_every_entry_has_name_and_kind(self):
        for symbol, entry in g._XA_PROXY.items():
            with self.subTest(symbol=symbol):
                xa_code, xa_name, xa_kind = entry
                self.assertTrue(xa_code and xa_name)
                self.assertIn(xa_kind, ("index", "etf_proxy"))

    def test_unsupported_symbols_not_in_whitelist(self):
        """无替代源的标的不得出现在白名单中。"""
        for symbol in g._XA_UNSUPPORTED:
            with self.subTest(symbol=symbol):
                self.assertNotIn(symbol, g._XA_PROXY)


class XalphaFetchGuardTest(unittest.TestCase):
    def test_unlisted_symbol_returns_empty(self):
        """未登记的 symbol 必须直接返回空，不得交给 xalpha 解析。"""
        self.assertEqual(g._fetch_kline_xalpha("NOPE"), [])
        self.assertEqual(g._fetch_kline_xalpha("DJIA_bare"), [])

    def test_unsupported_symbol_returns_empty(self):
        for symbol in ("BRENT", "DXY", "N225"):
            with self.subTest(symbol=symbol):
                self.assertEqual(g._fetch_kline_xalpha(symbol), [])

    def test_xalpha_not_called_for_unlisted_symbol(self):
        """白名单外的 symbol 不应触发任何 xalpha 调用。"""
        with mock.patch("xalpha.indexinfo") as mocked:
            g._fetch_kline_xalpha("UNKNOWN")
            mocked.assert_not_called()

    def test_returned_klines_are_date_close_tuples(self):
        fake = mock.Mock()
        fake.price = __import__("pandas").DataFrame({
            "date": ["2026-12-01", "2026-12-02", "2026-12-03"],
            "close": [100.0, 101.0, 102.0],
        })
        with mock.patch("xalpha.indexinfo", return_value=fake):
            klines = g._fetch_kline_xalpha("SPX", n=3)
        self.assertEqual(len(klines), 3)
        for date_str, close in klines:
            self.assertIsInstance(date_str, str)
            self.assertIsInstance(close, float)
        self.assertEqual(klines[-1], ("2026-12-03", 102.0))


class FallbackChainTest(unittest.TestCase):
    """东财可用时不应调用 xalpha。"""

    def test_us_market_prefers_eastmoney(self):
        klines = [("2026-12-04", 4000.0)] * 15
        with mock.patch.object(g, "_fetch_kline", return_value=klines), \
             mock.patch.object(g, "_fetch_kline_xalpha") as xa:
            r = g.fetch_us_market()
        xa.assert_not_called()
        self.assertEqual(r["source"], "eastmoney")
        self.assertEqual(r["proxy"], {})

    def test_us_market_falls_back_and_records_proxy(self):
        xa_klines = [("2026-12-04", 700.0)] * 220
        with mock.patch.object(g, "_fetch_kline", return_value=[]), \
             mock.patch.object(g, "_fetch_kline_xalpha", return_value=xa_klines):
            r = g.fetch_us_market()
        self.assertEqual(r["source"], "eastmoney+xalpha")
        self.assertIn("SPX", r["proxy"])
        self.assertEqual(r["proxy"]["SPX"]["code"], "SPY")
        self.assertIsNotNone(r["SPX"]["price"])

    def test_commodities_marks_etf_proxy_unit(self):
        xa_klines = [("2026-12-04", 350.0)] * 15
        with mock.patch.object(g, "_fetch_kline", return_value=[]), \
             mock.patch.object(g, "_fetch_kline_xalpha", return_value=xa_klines):
            r = g.fetch_commodities()
        self.assertIn("ETF代理", r["GOLD"]["unit"])
        self.assertEqual(r["proxy"]["GOLD"]["code"], "GLD")

    def test_brent_stays_none_without_proxy(self):
        def only_gold_wti(symbol, n=15):
            return [("2026-12-04", 100.0)] * 15 if symbol in ("GOLD", "WTI") else []

        with mock.patch.object(g, "_fetch_kline", return_value=[]), \
             mock.patch.object(g, "_fetch_kline_xalpha", side_effect=only_gold_wti):
            r = g.fetch_commodities()
        self.assertIsNone(r["BRENT"]["price"])
        self.assertNotIn("BRENT", r["proxy"])

    def test_asia_market_records_index_proxy(self):
        def only_hk(symbol, n=15):
            return [("2026-12-04", 22000.0)] * 15 if symbol in ("HSI", "HSTECH") else []

        with mock.patch.object(g, "_fetch_kline_with_fallback", return_value=[]), \
             mock.patch.object(g, "_fetch_kline_xalpha", side_effect=only_hk):
            r = g.fetch_asia_market()
        self.assertEqual(r["proxy"]["HSI"]["code"], "HKHSI")
        self.assertEqual(r["proxy"]["HSI"]["kind"], "index")
        self.assertIsNone(r["N225"]["price"])

    def test_all_sources_fail_returns_error(self):
        with mock.patch.object(g, "_fetch_kline", return_value=[]), \
             mock.patch.object(g, "_fetch_kline_xalpha", return_value=[]):
            r = g.fetch_us_market()
        self.assertIn("error", r)


if __name__ == "__main__":
    unittest.main()
