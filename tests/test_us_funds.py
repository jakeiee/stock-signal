from datetime import date, datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests

from data_access.market import us_funds as f
from market_monitor.report.us_funds import report, terms
from scripts.watch_us_funds import run

DAY = date(2026, 12, 15)
NAMES = {"050025": "博时标普500ETF联接A", "270042": "广发纳指100ETF联接人民币(QDII)A"}


def table(status="限大额", limit="100", stamp="2026-12-14"):
    rows = [[k, v, "", "1", "12-11", status, "开放赎回", "", "5", limit, "", "", ""] for k,v in NAMES.items()]
    return ('var reData={datas:'+json.dumps(rows)+',showday:["'+stamp+'"]}').encode()


def ts(day):
    return int(datetime(2026, 12, day, tzinfo=f.ZONE).timestamp())


def source(url):
    if url == f.PURCHASE:
        return table()
    if "yahoo" in url:
        chart = dict(meta=dict(symbol="513100.SS", currency="CNY"), timestamp=[ts(d) for d in [10, 11, 14, 15]],
                     indicators=dict(quote=[dict(close=[2., 2.1, 3., 4.], volume=[0, 10, 1, 2])]))
        return json.dumps({"chart": {"result": [chart]}}).encode()
    rows = [dict(x=ts(d)*1000, equityReturn=1, y=2.) for d in [3, 4, 7, 8, 9, 10, 11, 15]]
    return ('var fS_code="513100";var Data_netWorthTrend='+json.dumps(rows)+';').encode()


class USFundsTest(unittest.TestCase):
    def test_match_same_date_only_and_no_intraday_or_future(self):
        r = f.fetch_etf("513100", DAY, source)
        self.assertEqual(r["close_date"], "2026-12-14")
        self.assertEqual(r["nav_date"], "2026-12-11")
        self.assertAlmostEqual(r["gap"], .05)
        self.assertAlmostEqual(r["r5"], 1.01**5-1)
        self.assertIsNone(r.get("r20"))
        self.assertFalse(f.fetch_etf("513500", DAY, source).available)
        old = f.fetch_etf("513100", date(2026, 12, 25), source)
        self.assertTrue(old.is_stale)
        self.assertNotIn("gap", old)

    def test_quote_failure_keeps_nav(self):
        r = f.fetch_etf("513100", DAY, lambda url: b"{}" if "yahoo" in url else source(url))
        self.assertTrue(r.available)
        self.assertNotIn("gap", r)
        self.assertNotIn("close", r)

    def test_no_guessing_unknown_or_paused_caps(self):
        for value in ("0", "-", "", "100000000000", "NaN", "-2"):
            self.assertIn("待核实", terms(f.purchase("限大额", 10, value, "test")))
        self.assertIn("低于起购", terms(f.purchase("限大额", 10, 5, "test")))
        self.assertEqual(terms(f.purchase("暂停申购", 10, 100, "test")), "暂停申购")
        self.assertEqual(terms(f.purchase("未知", 10, 100, "test")), "待核实")
        self.assertIn("开放申购", terms(f.purchase("开放申购", 10, None, "test")))

    def test_future_stale_and_malformed_tables_fail_closed(self):
        for raw in [table(stamp="2026-12-16"), table(stamp="2026-12-01"), b"<html>error"]:
            self.assertFalse(f.fetch_purchase(NAMES, DAY, lambda url: raw).available)
        found,_ = f.parse_purchase(table(), {**NAMES, "270042":"另一只"}, DAY)
        self.assertEqual(found["270042"]["status"], "待核实")

    def test_detail_fallback_and_identity_check(self):
        html = ('<title>易方达标普500指数人民币A(161125)基金</title><div class="staticItem">'
                '<span class="itemTit">交易状态：</span><span class="staticCell">'
                '限大额 (<span>单日累计购买上限10.00元</span>)</span></div>').encode()
        names = {**NAMES, "161125":"易方达标普500指数人民币A", "999999":"错误"}
        r = f.fetch_purchase(names, DAY, lambda url: table() if url==f.PURCHASE else html)
        self.assertEqual(r["funds"]["161125"]["limit"], 10)
        self.assertEqual(r["funds"]["999999"]["status"], "待核实")

    def test_transitions_baseline_and_stale_data(self):
        def make(raw, prev=None):
            return report(DAY, NAMES, {}, f.fetch_purchase(NAMES, DAY, lambda url: raw), prev)
        first, _, state = make(table())
        self.assertIn("无近期基线", first)
        change, details, state2 = make(table(limit="50"), state)
        self.assertIn("100 元 → 限大额 · 日限 50 元", change)
        self.assertIn("050025.html", details)
        self.assertIn("→ 暂停申购", make(table("暂停申购"), state2)[0])
        self.assertIn("→ 开放申购", make(table("开放申购"), state2)[0])
        self.assertIsNone(make(table(stamp="2026-12-13"), state2)[2])
        self.assertIsNone(make(b"bad", state2)[2])

    def test_outage_keeps_previous_and_produces_read_only_preview(self):
        def offline(url):
            raise requests.Timeout()
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            self.assertIn("2/45", run(dest, DAY, source))
            baseline = (dest/"previous.json").read_bytes()
            self.assertIn("本次不判断", run(dest, DAY, offline))
            self.assertEqual(baseline, (dest/"previous.json").read_bytes())
            self.assertIn("行情待核实", (dest/"report.md").read_text())

    def test_feishu_watch_is_plain_text_on_global_card(self):
        from market_monitor.report import feishu_cards as cards
        with patch.multiple(cards, _glb_kpi_block=lambda d: ("glb", None),
                            _cap_kpi_block=lambda d: "", _fun_kpi_block=lambda d: "",
                            _policy_kpi_block=lambda d: ""):
            result = cards.build_cards({"fund_watch": "watch"})
        self.assertEqual(result[4]["card"]["elements"][-1]["text"], {"tag":"plain_text","content":"watch"})
