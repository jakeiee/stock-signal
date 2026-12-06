import unittest
from pathlib import Path


WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"
RUNTIME_WORKFLOWS = (
    "market-monitor.yml",
    "dividend-monitor.yml",
    "portfolio-daily.yml",
    "portfolio-report.yml",
    "portfolio-selection.yml",
)


class WorkflowConfigurationTest(unittest.TestCase):
    def test_only_full_daily_workflow_runs_at_close(self):
        files = list(WORKFLOWS.glob("*.yml"))
        scheduled = [
            path.name
            for path in files
            if "cron: '0 8 * * 1-5'" in path.read_text(encoding="utf-8")
        ]

        self.assertEqual(scheduled, ["portfolio-daily.yml"])
        self.assertNotIn(
            "schedule:",
            (WORKFLOWS / "portfolio-selection.yml").read_text(encoding="utf-8"),
        )

    def test_feishu_workflows_require_secret(self):
        for name in ("market-monitor.yml", "dividend-monitor.yml"):
            content = (WORKFLOWS / name).read_text(encoding="utf-8")
            self.assertIn(
                "FEISHU_WEBHOOK: ${{ secrets.FEISHU_WEBHOOK }}", content
            )
            self.assertIn('test -n "$FEISHU_WEBHOOK"', content)

    def test_only_real_report_producer_uploads_portfolio_markdown(self):
        daily = (WORKFLOWS / "portfolio-daily.yml").read_text(encoding="utf-8")
        selection = (WORKFLOWS / "portfolio-selection.yml").read_text(
            encoding="utf-8"
        )

        self.assertNotIn("upload-artifact", daily)
        self.assertIn("portfolio_report_*.md", selection)

    def test_daily_secret_check_expands_environment_variable(self):
        daily = (WORKFLOWS / "portfolio-daily.yml").read_text(encoding="utf-8")

        self.assertIn('[ -n "$CODEBUDDY_API_KEY" ]', daily)
        self.assertNotIn("[ -n '$CODEBUDDY_API_KEY' ]", daily)

    def test_runtime_workflows_use_pinned_dependencies(self):
        for name in RUNTIME_WORKFLOWS:
            content = (WORKFLOWS / name).read_text(encoding="utf-8")

            self.assertIn("actions/setup-python@v5", content)
            self.assertIn("python-version: '3.13'", content)
            self.assertIn("cache-dependency-path: requirements/runtime.txt", content)
            self.assertIn("python -m pip install -r requirements/runtime.txt", content)
            self.assertNotIn("pip install xalpha", content)

    def test_ci_runs_complete_unit_suite(self):
        content = (WORKFLOWS / "tests.yml").read_text(encoding="utf-8")

        self.assertIn("pull_request:", content)
        self.assertIn("permissions:\n  contents: read", content)
        self.assertIn(
            "python -m unittest discover -s tests -p 'test_*.py'", content
        )
        for command in (
            "python -m market_monitor --check",
            "python dividend_monitor/main.py --check",
            "python -m market_monitor.report.portfolio_professional --check",
            "python -m market_monitor.portfolio_selection_workflow --check",
        ):
            self.assertIn(command, content)
        self.assertNotIn("secrets.", content)


if __name__ == "__main__":
    unittest.main()
