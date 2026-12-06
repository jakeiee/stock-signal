"""宏观报告 HTML 生成的回归测试（不触网）。"""

import tempfile
import unittest
from pathlib import Path

from market_monitor.report import macro_report


SAMPLE = {
    "capital": {
        "turnover": {"data": {"turnover": 12345.6, "date": "2026-12-05"}, "error": None},
        "margin": {"error": "接口限流"},
    },
    "fundamental": {"data": {"gdp": {"gdp_yoy": 5.2}}},
    "valuation": {"pe": 12.3, "pe_pct": 35.0},
    "policy": {},
    "global": {"us": {"SPX": {"price": 5000.0}}},
}


class BuildHtmlReportTest(unittest.TestCase):
    def test_all_sections_rendered(self):
        html = macro_report.build_html_report(SAMPLE)
        for title in ("资金面", "基本面", "估值", "政策面", "全球市场"):
            self.assertIn(title, html)
        self.assertIn("12,345.6", html)

    def test_error_is_marked_and_not_hidden(self):
        html = macro_report.build_html_report(SAMPLE)
        self.assertIn("接口限流", html)
        self.assertIn("✗", html)

    def test_empty_section_marked_as_no_data(self):
        html = macro_report.build_html_report({"policy": {}})
        self.assertIn("暂无数据", html)

    def test_values_are_escaped(self):
        html = macro_report.build_html_report({"valuation": {"note": "<script>x</script>"}})
        self.assertNotIn("<script>x</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_missing_keys_do_not_crash(self):
        html = macro_report.build_html_report({})
        self.assertIn("宏观交易分析报告", html)


class GenerateAndSaveTest(unittest.TestCase):
    def test_generate_and_save_writes_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = macro_report.generate_and_save(
                capital_data=SAMPLE["capital"], output_dir=folder
            )
            self.assertTrue(Path(path).exists())
            self.assertTrue(Path(path).name.startswith("macro_report_"))
            self.assertIn("资金面", Path(path).read_text(encoding="utf-8"))

    def test_generate_and_save_accepts_no_arguments(self):
        with tempfile.TemporaryDirectory() as folder:
            path = macro_report.generate_and_save(output_dir=folder)
            self.assertTrue(Path(path).exists())

    def test_legacy_generate_macro_report_returns_html(self):
        html = macro_report.generate_macro_report(SAMPLE)
        self.assertIn("<html", html)


if __name__ == "__main__":
    unittest.main()
