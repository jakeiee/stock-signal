import importlib
import io
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from dividend_monitor import main as dividend_main
from market_monitor import main as market_main
from market_monitor import portfolio_selection_workflow


class EntrypointCheckTest(unittest.TestCase):
    def run_check(self, module, command):
        output = io.StringIO()
        with patch.object(sys, "argv", [command, "--check"]), redirect_stdout(output):
            module.main()
        self.assertIn("check passed", output.getvalue())

    def test_market_monitor_check(self):
        self.run_check(market_main, "market_monitor")

    def test_dividend_monitor_check(self):
        self.run_check(dividend_main, "dividend_monitor")

    def test_portfolio_selection_check(self):
        self.run_check(portfolio_selection_workflow, "portfolio_selection")

    def test_portfolio_report_check(self):
        xalpha = types.ModuleType("xalpha")
        tushare = types.ModuleType("tushare")
        dotenv = types.ModuleType("dotenv")
        dotenv.load_dotenv = lambda *_args, **_kwargs: None

        with patch.dict(
            sys.modules,
            {"xalpha": xalpha, "tushare": tushare, "dotenv": dotenv},
        ):
            module = importlib.import_module(
                "market_monitor.report.portfolio_professional"
            )
            self.run_check(module, "portfolio_professional")


if __name__ == "__main__":
    unittest.main()
