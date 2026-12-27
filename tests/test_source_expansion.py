"""数据源自动拓展闭环、FRED 官方宏观与新浪公开外盘/美元指数单元测试。

覆盖：
  1. FRED 宏观适配器（正常、HTML 异常页拦截、负实际利率保留、缓存命中与陈旧回退、快照 CPI 同比）
  2. 新浪公开美元指数 DINIW 与外盘期货（正常解析、畸形/空报文失败、部分缺失标记 missing_fields）
  3. settlement_series 接入 macro:DFII10 / macro:T10YIE / macro:FEDFUNDS
  4. source_discovery 闭环（Stage 1 缺口扫描、Stage 2 交叉校验 PASS/FAIL 闸门、Markdown 报告生成）
"""

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

from data_access.contracts import DataResult
from data_access.market.fred_macro import (
    FRED_SOURCE,
    fetch_fred_series,
    fetch_us_macro_snapshot,
)
from data_access.market.global_public import (
    SINA_DXY_SOURCE,
    SINA_FUTURES_SOURCE,
    fetch_sina_dxy,
    fetch_sina_global_futures,
)
from data_access.market.settlement_series import SettlementSeriesProvider
from tools.source_discovery import (
    build_discovery_report,
    cross_check_series,
    render_markdown_report,
    scan_data_gaps,
)


class _FakeTextResp:
    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FredMacroTest(unittest.TestCase):
    def test_fetch_real_yield_keeps_negative_values_and_caches(self):
        csv_text = "observation_date,DFII10\n2021-08-02,-1.18\n2026-12-21,.\n2026-12-22,2.86\n"
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            r1 = fetch_fred_series(
                "DFII10",
                cache_dir=cache_dir,
                http_get=lambda *a, **kw: _FakeTextResp(csv_text),
            )
            self.assertTrue(r1.available)
            self.assertFalse(r1.from_cache)
            self.assertEqual("2026-12-22", r1.data_date)
            self.assertEqual(2, r1["rows"])
            self.assertAlmostEqual(-1.18, float(r1["df"]["value"].iloc[0]))
            self.assertAlmostEqual(2.86, r1["latest"])

            def boom(*a, **kw):
                raise ConnectionError("offline")

            # 新鲜缓存命中
            r2 = fetch_fred_series("DFII10", cache_dir=cache_dir, http_get=boom)
            self.assertTrue(r2.available)
            self.assertTrue(r2.from_cache)
            self.assertFalse(r2.stale_cache)

            # 过期缓存回退并标记 stale_cache
            csv_path = cache_dir / "DFII10" / "history.csv"
            old_ts = csv_path.stat().st_mtime - 5 * 86400
            os.utime(csv_path, (old_ts, old_ts))
            r3 = fetch_fred_series("DFII10", cache_dir=cache_dir, http_get=boom)
            self.assertTrue(r3.available)
            self.assertTrue(r3.stale_cache)
            self.assertTrue(r3.is_stale)

    def test_html_error_page_and_unknown_series_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            r_html = fetch_fred_series(
                "DGS10",
                cache_dir=Path(tmp),
                http_get=lambda *a, **kw: _FakeTextResp("<html><body>blocked</body></html>"),
            )
            self.assertFalse(r_html.available)
            self.assertIn("HTML", r_html.error)

        r_unk = fetch_fred_series("UNKNOWN_ID")
        self.assertFalse(r_unk.available)
        self.assertEqual(FRED_SOURCE, r_unk.source)

    def test_macro_snapshot_computes_cpi_yoy(self):
        dates = pd.date_range("2025-10-01", periods=14, freq="MS")
        rows = ["observation_date,CPIAUCSL"]
        for i, dt in enumerate(dates):
            val = 300.0 if i < 12 else 309.0  # +3.0% YoY
            rows.append(f"{dt.strftime('%Y-%m-%d')},{val}")
        cpi_csv = "\n".join(rows) + "\n"

        with tempfile.TemporaryDirectory() as tmp:
            res = fetch_us_macro_snapshot(
                ["CPIAUCSL"],
                cache_dir=Path(tmp),
                http_get=lambda *a, **kw: _FakeTextResp(cpi_csv),
            )
            self.assertTrue(res.available)
            self.assertAlmostEqual(3.0, res["items"]["CPIAUCSL"]["yoy_pct"])


class SinaGlobalPublicTest(unittest.TestCase):
    def test_dxy_normal_and_invalid(self):
        body = 'var hq_str_DINIW="06:02:17,106.1201,106.1201,106.1171,1045,106.1335,106.1946,106.0901,106.1201,美元指数,2026-12-26";'
        r = fetch_sina_dxy(http_get=lambda *a, **kw: _FakeTextResp(body))
        self.assertTrue(r.available)
        self.assertEqual(SINA_DXY_SOURCE, r.source)
        self.assertEqual("2026-12-26", r.data_date)
        self.assertAlmostEqual(106.1201, r["price"])

        r_empty = fetch_sina_dxy(http_get=lambda *a, **kw: _FakeTextResp('var hq_str_DINIW="";'))
        self.assertFalse(r_empty.available)

    def test_global_futures_partial_missing_tracked(self):
        body = (
            'var hq_str_hf_ES="7491.105,,7490.250,7490.500,7499.750,7440.000,02:14:59,7441.500,7454.250,0,4,17,2026-12-25,标普500,0";\n'
            'var hq_str_hf_GC="";\n'
        )
        r = fetch_sina_global_futures(
            ["hf_ES", "hf_GC"],
            http_get=lambda *a, **kw: _FakeTextResp(body),
        )
        self.assertTrue(r.available)
        self.assertEqual(SINA_FUTURES_SOURCE, r.source)
        self.assertIn("ES", r["items"])
        self.assertEqual(("hf_GC",), r.missing_fields)


class SettlementFredIntegrationTest(unittest.TestCase):
    def test_settlement_loads_fred_real_yield(self):
        provider = SettlementSeriesProvider()
        fake = DataResult.ok(
            {"df": pd.DataFrame({"date": pd.to_datetime(["2026-12-22"]), "value": [2.86]})},
            source="fred_official_macro:DFII10",
            data_date="2026-12-22",
        )
        with mock.patch("data_access.market.fred_macro.fetch_fred_series", return_value=fake):
            res = provider.load_series("macro:DFII10")
            self.assertTrue(res.available)
            self.assertEqual("auto", res["source_tier"])
            self.assertAlmostEqual(2.86, float(res["df"]["value"].iloc[-1]))


class SourceDiscoveryClosedLoopTest(unittest.TestCase):
    def test_scan_data_gaps_ranks_p0_before_p1_and_excludes_abandoned(self):
        hc = [
            {"metric": "cn_10y", "ok": False, "known_unavailable": False, "detail": "timeout"},
            {"metric": "northbound_flow", "ok": False, "known_unavailable": True, "detail": "stop"},
        ]
        gaps = scan_data_gaps(hc, today=date(2026, 12, 27))
        self.assertEqual("P0", gaps[0].severity)
        self.assertEqual("cn_10y", gaps[0].target)
        targets = {g.target for g in gaps}
        self.assertNotIn("northbound_flow", targets)
        self.assertIn("wind_app_recorded", targets)

    def test_crosscheck_gate_pass_and_fail(self):
        dates = pd.date_range("2025-01-01", periods=60, freq="W")
        ref = pd.DataFrame({"date": dates, "value": [10.0 + i * 0.1 for i in range(60)]})
        good = pd.DataFrame({"date": dates, "value": [10.0 + i * 0.1 + 0.02 for i in range(60)]})
        bad = pd.DataFrame({"date": dates, "value": [15.0 - i * 0.05 for i in range(60)]})

        v_ok = cross_check_series("good", good, ref, candidate_source="cand", reference_source="ref")
        self.assertTrue(v_ok.passed)
        self.assertGreaterEqual(v_ok.corr, 0.99)

        v_bad = cross_check_series("bad", bad, ref, candidate_source="cand", reference_source="ref")
        self.assertFalse(v_bad.passed)
        self.assertTrue(v_bad.reasons)

    def test_build_and_render_offline_report(self):
        report = build_discovery_report(run_crosschecks=False, today=date(2026, 12, 27))
        md = render_markdown_report(report)
        self.assertIn("数据源缺口与自动拓展评审报告", md)
        self.assertIn("wind_app_recorded", md)


if __name__ == "__main__":
    unittest.main()
