"""实时指数估值与中证官方全收益数据层单元测试。

按 `.codebuddy/rules/02-DATA-SOURCES.md` 覆盖全部必需场景：
  1. 正常数据（蛋卷快照/历史、中证官网估值表/全收益日线）
  2. 字段变化与缺列校验报错
  3. 空结果与非正值置 NaN（不伪造、不前向填充）
  4. 新鲜缓存命中（from_cache=True, stale_cache=False）
  5. 上游失败时回退陈旧缓存（from_cache=True, stale_cache=True, is_stale=True）
  6. 无缓存且上游失败时返回 DataResult.failed（available=False）
  7. source_scheduler 严格注册表主备降级与 settlement_series 集成
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from data_access.contracts import DataResult
from data_access.market.live_valuation import (
    CSINDEX_TRI_SOURCE,
    CSINDEX_VALUATION_SOURCE,
    DANJUAN_HISTORY_SOURCE,
    DANJUAN_SNAPSHOT_SOURCE,
    _validate_csindex_tri_frame,
    _validate_csindex_valuation_frame,
    _validate_danjuan_history_frame,
    fetch_csindex_official_valuation,
    fetch_csindex_total_return_history,
    fetch_danjuan_valuation_history,
    fetch_danjuan_valuation_snapshot,
    fetch_live_index_valuation,
)
from data_access.market.settlement_series import SettlementSeriesProvider


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class ValidationUnitTest(unittest.TestCase):
    def test_danjuan_history_drops_non_positive_and_deduplicates(self):
        raw = pd.DataFrame(
            {
                "date": ["2026-12-25", "2026-12-18", "2026-12-25"],
                "pe": [13.10, -2.0, 13.15],
                "pb": [1.35, 1.32, 1.36],
            }
        )
        clean = _validate_danjuan_history_frame(raw)
        self.assertEqual(2, len(clean))
        self.assertTrue(clean["date"].is_monotonic_increasing)
        self.assertTrue(pd.isna(clean.loc[0, "pe"]))
        self.assertAlmostEqual(1.32, clean.loc[0, "pb"])
        self.assertAlmostEqual(13.15, clean.loc[1, "pe"])

    def test_danjuan_history_missing_date_raises(self):
        with self.assertRaises(ValueError):
            _validate_danjuan_history_frame(pd.DataFrame({"pe": [12.0]}))

    def test_csindex_valuation_maps_chinese_headers_and_filters_invalid(self):
        raw = pd.DataFrame(
            {
                "日期": ["2026-12-25", "2026-12-24"],
                "市盈率1": [8.49, 0.0],
                "市盈率2": [7.59, 7.55],
                "股息率1": [4.69, 4.73],
                "股息率2": [4.96, -1.0],
            }
        )
        clean = _validate_csindex_valuation_frame(raw)
        self.assertEqual(2, len(clean))
        self.assertEqual("2026-12-24", str(clean.loc[0, "date"].date()))
        self.assertTrue(pd.isna(clean.loc[0, "pe1"]))
        self.assertTrue(pd.isna(clean.loc[0, "dividend_yield2"]))
        self.assertAlmostEqual(7.59, clean.loc[1, "pe2"])
        self.assertAlmostEqual(4.96, clean.loc[1, "dividend_yield2"])

    def test_csindex_valuation_missing_columns_raises(self):
        with self.assertRaises(ValueError):
            _validate_csindex_valuation_frame(pd.DataFrame({"日期": ["2026-12-25"], "其他": [1]}))

    def test_csindex_tri_filters_non_positive_close(self):
        raw = pd.DataFrame(
            {
                "tradeDate": ["20261224", "20261225"],
                "close": [0.0, 25194.94],
                "peg": [8.4, 8.52],
            }
        )
        clean = _validate_csindex_tri_frame(raw)
        self.assertEqual(1, len(clean))
        self.assertAlmostEqual(25194.94, clean.loc[0, "close"])
        self.assertAlmostEqual(8.52, clean.loc[0, "pe_static"])


class DanjuanAdapterTest(unittest.TestCase):
    def test_snapshot_normal_and_filtered(self):
        payload = {
            "result_code": 0,
            "data": {
                "items": [
                    {
                        "index_code": "SH000300",
                        "name": "沪深300",
                        "ts": 1798128000000,
                        "pe": 13.0995,
                        "pb": 1.3596,
                        "yeild": 0.0283,
                        "pe_percentile": 0.5684,
                        "pb_percentile": 0.2708,
                        "eva_type": "mid",
                    },
                    {
                        "index_code": "CSIH30269",
                        "name": "红利低波",
                        "ts": 1798128000000,
                        "pe": 9.1731,
                        "pb": 0.8815,
                        "yeild": 0.0454,
                        "pe_percentile": 0.7944,
                        "pb_percentile": 0.6456,
                        "eva_type": "high",
                    },
                ]
            },
        }
        res = fetch_danjuan_valuation_snapshot(
            index_codes=["H20269.CSI"],
            http_get=lambda *a, **kw: _FakeResponse(payload),
        )
        self.assertTrue(res.available)
        self.assertEqual(DANJUAN_SNAPSHOT_SOURCE, res.source)
        self.assertIn("CSIH30269", res["items"])
        self.assertNotIn("SH000300", res["items"])
        self.assertAlmostEqual(9.1731, res["items"]["CSIH30269"]["pe"])
        self.assertAlmostEqual(4.54, res["items"]["CSIH30269"]["dividend_yield_pct"])

    def test_snapshot_empty_or_upstream_error_fails(self):
        res_empty = fetch_danjuan_valuation_snapshot(
            http_get=lambda *a, **kw: _FakeResponse({"result_code": 0, "data": {"items": []}})
        )
        self.assertFalse(res_empty.available)
        self.assertTrue(res_empty.is_stale)

        def boom(*a, **kw):
            raise ConnectionError("network down")

        res_err = fetch_danjuan_valuation_snapshot(http_get=boom)
        self.assertFalse(res_err.available)
        self.assertIn("ConnectionError", res_err.error)

    def test_history_cache_fresh_and_stale_fallback(self):
        pe_payload = {
            "result_code": 0,
            "data": {
                "index_eva_pe_growths": [
                    {"ts": 1797523200000, "pe": 9.10},
                    {"ts": 1798128000000, "pe": 9.17},
                ]
            },
        }
        pb_payload = {
            "result_code": 0,
            "data": {
                "index_eva_pb_growths": [
                    {"ts": 1797523200000, "pb": 0.87},
                    {"ts": 1798128000000, "pb": 0.88},
                ]
            },
        }

        def fake_get(url, **kw):
            if "pe_history" in url:
                return _FakeResponse(pe_payload)
            return _FakeResponse(pb_payload)

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            # 1. 首次抓取写缓存
            r1 = fetch_danjuan_valuation_history("H20269.CSI", cache_dir=cache_dir, http_get=fake_get)
            self.assertTrue(r1.available)
            self.assertFalse(r1.from_cache)
            self.assertFalse(r1.stale_cache)
            self.assertEqual("CSIH30269", r1["index_code"])
            self.assertEqual(2, r1["rows"])

            # 2. 新鲜缓存直接命中（即使上游断开也不报错）
            def boom(*a, **kw):
                raise RuntimeError("upstream down")

            r2 = fetch_danjuan_valuation_history("H20269.CSI", cache_dir=cache_dir, http_get=boom)
            self.assertTrue(r2.available)
            self.assertTrue(r2.from_cache)
            self.assertFalse(r2.stale_cache)
            self.assertFalse(r2.is_stale)

            # 3. 缓存过期 + 上游失败 → 明确标记陈旧缓存
            hist_csv = cache_dir / "CSIH30269" / "history.csv"
            old_ts = hist_csv.stat().st_mtime - 5 * 86400
            os.utime(hist_csv, (old_ts, old_ts))
            r3 = fetch_danjuan_valuation_history("H20269.CSI", cache_dir=cache_dir, http_get=boom)
            self.assertTrue(r3.available)
            self.assertTrue(r3.from_cache)
            self.assertTrue(r3.stale_cache)
            self.assertTrue(r3.is_stale)

            # 4. 无缓存 + 上游失败 → DataResult.failed
            r4 = fetch_danjuan_valuation_history("SH000300", cache_dir=cache_dir, http_get=boom)
            self.assertFalse(r4.available)
            self.assertEqual(DANJUAN_HISTORY_SOURCE, r4.source)


class CsindexAdapterTest(unittest.TestCase):
    def test_official_valuation_normal_and_stale_fallback(self):
        raw = pd.DataFrame(
            {
                "日期": ["2026-12-25", "2026-12-24"],
                "市盈率1": [8.49, 8.40],
                "市盈率2": [7.59, 7.55],
                "股息率1": [4.69, 4.73],
                "股息率2": [4.96, 4.99],
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            r1 = fetch_csindex_official_valuation("H20269.CSI", cache_dir=cache_dir, fetcher=lambda code: raw)
            self.assertTrue(r1.available)
            self.assertEqual(CSINDEX_VALUATION_SOURCE, r1.source)
            self.assertEqual("H30269", r1["index_code"])
            self.assertEqual("2026-12-25", r1.data_date)
            self.assertAlmostEqual(7.59, float(r1["df"]["pe2"].iloc[-1]))

            # 无缓存失败返回 failed
            r_fail = fetch_csindex_official_valuation(
                "000300",
                cache_dir=cache_dir,
                fetcher=lambda code: (_ for _ in ()).throw(RuntimeError("api fail")),
            )
            self.assertFalse(r_fail.available)

    def test_total_return_history_normal_and_failure(self):
        payload = {
            "code": "200",
            "data": [
                {"tradeDate": "20261224", "close": 25060.61, "peg": 8.45},
                {"tradeDate": "20261225", "close": 25194.94, "peg": 8.52},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            r1 = fetch_csindex_total_return_history(
                "H20269.CSI",
                cache_dir=cache_dir,
                http_get=lambda *a, **kw: _FakeResponse(payload),
            )
            self.assertTrue(r1.available)
            self.assertEqual(CSINDEX_TRI_SOURCE, r1.source)
            self.assertTrue(r1["total_return"])
            self.assertAlmostEqual(25194.94, float(r1["df"]["close"].iloc[-1]))

            r_empty = fetch_csindex_total_return_history(
                "H00300",
                cache_dir=cache_dir,
                http_get=lambda *a, **kw: _FakeResponse({"code": "200", "data": []}),
            )
            self.assertFalse(r_empty.available)


class SchedulerAndSettlementIntegrationTest(unittest.TestCase):
    def test_scheduler_prefers_danjuan_then_falls_back_to_choice(self):
        dj_ok = DataResult.ok(
            {"df": pd.DataFrame({"date": pd.to_datetime(["2026-12-25"]), "pe": [13.10], "pb": [1.36]})},
            source=DANJUAN_HISTORY_SOURCE,
            data_date="2026-12-25",
        )
        ch_ok = DataResult.ok(
            {"df": pd.DataFrame({"date": pd.to_datetime(["2026-12-25"]), "pe": [13.16], "pb": [1.35]})},
            source="choice_terminal_export",
            data_date="2026-12-25",
        )

        r_primary = fetch_live_index_valuation(
            "H00300.CSI",
            danjuan_provider=lambda: dj_ok,
            choice_provider=lambda: ch_ok,
        )
        self.assertTrue(r_primary.available)
        self.assertEqual(DANJUAN_HISTORY_SOURCE, r_primary["resolved_source_key"])

        r_backup = fetch_live_index_valuation(
            "H00300.CSI",
            danjuan_provider=lambda: DataResult.failed("danjuan timeout", source=DANJUAN_HISTORY_SOURCE),
            choice_provider=lambda: ch_ok,
        )
        self.assertTrue(r_backup.available)
        self.assertEqual("choice_terminal_export", r_backup["resolved_source_key"])

        r_both_fail = fetch_live_index_valuation(
            "H00300.CSI",
            danjuan_provider=lambda: DataResult.failed("dj down", source=DANJUAN_HISTORY_SOURCE),
            choice_provider=lambda: DataResult.failed("choice missing", source="choice_terminal_export"),
        )
        self.assertFalse(r_both_fail.available)
        self.assertIn("resolution_trace", r_both_fail)

    def test_settlement_series_wires_danjuan_and_csindex_namespaces(self):
        provider = SettlementSeriesProvider()
        fake_dj = DataResult.ok(
            {
                "df": pd.DataFrame({"date": pd.to_datetime(["2026-12-25"]), "pe": [9.17], "pb": [0.88]}),
                "index_code": "CSIH30269",
            },
            source=DANJUAN_HISTORY_SOURCE,
            data_date="2026-12-25",
        )
        fake_csi = DataResult.ok(
            {
                "df": pd.DataFrame(
                    {
                        "date": pd.to_datetime(["2026-12-25"]),
                        "pe1": [8.49],
                        "pe2": [7.59],
                        "dividend_yield1": [4.69],
                        "dividend_yield2": [4.96],
                    }
                ),
                "index_code": "H30269",
            },
            source=CSINDEX_VALUATION_SOURCE,
            data_date="2026-12-25",
        )

        with mock.patch(
            "data_access.market.live_valuation.fetch_danjuan_valuation_history",
            return_value=fake_dj,
        ):
            r1 = provider.load_series("val:danjuan:CSIH30269:pe")
            self.assertTrue(r1.available)
            self.assertEqual("auto", r1["source_tier"])
            self.assertAlmostEqual(9.17, float(r1["df"]["value"].iloc[-1]))

        with mock.patch(
            "data_access.market.live_valuation.fetch_csindex_official_valuation",
            return_value=fake_csi,
        ):
            r2 = provider.load_series("val:csindex:H30269:pe2")
            self.assertTrue(r2.available)
            self.assertEqual("RATIO", r2["currency"])
            self.assertAlmostEqual(7.59, float(r2["df"]["value"].iloc[-1]))

            r3 = provider.load_series("val:csindex:H30269:dy2")
            self.assertTrue(r3.available)
            self.assertEqual("PCT", r3["currency"])
            self.assertAlmostEqual(4.96, float(r3["df"]["value"].iloc[-1]))


if __name__ == "__main__":
    unittest.main()
