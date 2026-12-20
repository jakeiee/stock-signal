import json
from pathlib import Path
import tempfile
import unittest

from market_monitor.investment.etf_tracker import ASSETS, MODELS
from market_monitor.report.etf_dashboard import cumulative_pnl, dashboard_data, export_dashboard

ROOT = Path(__file__).resolve().parents[1]


class DashboardTests(unittest.TestCase):
    def setUp(self):
        policy = json.loads((ROOT / "config/etf_v33.json").read_text())
        self.spec = dict(policy=policy, mode="forward", notes="SECRET_NOTE")
        self.rows = [{key: dict(values={**policy["models"][key], "extra": "SECRET_NOTE"},
                                date="2026-12-16", balance=99730, nav=.9973, paid=0,
                                next_review="2027-03", comments="SECRET_NOTE") for key in MODELS}]

    def test_public_fields_and_scenarios(self):
        data = dashboard_data(self.spec, self.rows)
        self.assertEqual(data["source"], "前向模拟")
        self.assertEqual(data["annual"], 3000)
        self.assertEqual(data["costBps"], 30)
        self.assertEqual(set(data["series"]), set(MODELS))
        self.assertEqual(set(sum(data["groups"].values(), [])), set(ASSETS))
        self.assertEqual(set(data["shock"]), set(data["groups"]))
        self.assertNotIn("SECRET_NOTE", json.dumps(data))

    def test_attribution_marks_previous_holdings_and_reconciles_market(self):
        model = next(iter(MODELS))
        prices = [dict.fromkeys(ASSETS, 1.), dict.fromkeys(ASSETS, 1.)]
        prices[1]["510300"] = .9
        rows = [{model: dict(fee=1.2, values={**dict.fromkeys(ASSETS, 0.), "510300": 100})},
                {model: dict(fee=.5, market=-10, values=dict.fromkeys(ASSETS, 0.))}]
        a, b = cumulative_pnl(prices, rows, model)
        self.assertEqual(a, [120] + [0]*len(ASSETS))
        self.assertEqual(b[0], 170)
        self.assertEqual(b[1+list(ASSETS).index("510300")], -1000)
        with self.assertRaisesRegex(ValueError, "history"):
            cumulative_pnl(prices[:1], rows, model)
        rows[1][model]["market"] = 0
        with self.assertRaisesRegex(ValueError, "mismatch"):
            cumulative_pnl(prices, rows, model)

    def test_export_is_self_contained(self):
        self.spec["mode"] = "replay"
        with tempfile.TemporaryDirectory() as dest:
            export_dashboard(Path(dest), self.spec, self.rows)
            page = (Path(dest) / "dashboard.html").read_text()
        for value in ("connect-src 'none'", "历史回放", "2027-03", "E30_G5_D50", "E35_G5_D50",
                      "过渡计划", "下载复核计划", "年度执行纪律", "持仓诊断", "保存诊断摘要",
                      "回撤预算", "保存季度复核表", "持有研究", "未收复前高"):
            self.assertIn(value, page)
        for value in ("__DATA__", "__MATH__", "__UI__", "__PLAN__", "__ENGINE__", "__PLANNER__",
                      "__DIAGNOSIS__", "__DIAGNOSIS_CORE__", "__DIAGNOSIS_UI__",
                      "__GUARDRAILS__", "__GUARDRAILS_CORE__", "__GUARDRAILS_UI__",
                      "__HOLDING__", "__HOLDING_UI__", "SECRET_NOTE", "localStorage",
                      "sessionStorage", "fetch(", "https://", "<script src"):
            self.assertNotIn(value, page)

    def test_automated_artifact_includes_dashboard(self):
        text = (ROOT / ".github/workflows/etf-v34.yml").read_text()
        self.assertIn("var/etf_v34_cloud/dashboard.html", text)
        self.assertNotIn("etf_v34_private", text)
