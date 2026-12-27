import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKIP_PARTS = {".git", ".venv", "__pycache__", "cache_data", "downloads", "outputs"}
LEGACY_MODULES = {
    "market_monitor.data_sources",
    "dividend_monitor.data_sources",
    "market_monitor.backtest",
    "market_monitor.backtest_data",
    "signals.backtest_engine",
    "signals.backtest",
    "protected_data_sources",
}

MARKET_DATA_CLIENTS = ("akshare", "xalpha", "tushare", "baostock", "WindPy")
HTTP_CLIENTS = ("requests", "urllib", "httpx", "aiohttp")
DATA_ANALYSIS_DIRS = (
    "market_monitor/analysis",
    "dividend_monitor/analysis",
)

BUSINESS_PACKAGES = ("market_monitor", "dividend_monitor", "signals", "backtesting", "tools", "decision_ops", "research_loop")


def python_files(base: Path):
    return [
        path
        for path in base.rglob("*.py")
        if not SKIP_PARTS.intersection(path.relative_to(ROOT).parts)
    ]


def imported_modules(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


class ArchitectureBoundaryTest(unittest.TestCase):
    def test_shared_packages_replace_legacy_locations(self):
        self.assertTrue((ROOT / "data_access").is_dir())
        self.assertTrue((ROOT / "backtesting" / "portfolio").is_dir())
        self.assertTrue((ROOT / "backtesting" / "signals" / "engine.py").is_file())
        self.assertTrue((ROOT / "signals" / "snapshot_evaluator.py").is_file())
        self.assertFalse((ROOT / "market_monitor" / "data_sources").exists())
        self.assertFalse((ROOT / "dividend_monitor" / "data_sources").exists())
        self.assertFalse((ROOT / "market_monitor" / "backtest").exists())
        self.assertFalse((ROOT / "market_monitor" / "backtest_data.py").exists())
        self.assertFalse((ROOT / "signals" / "backtest.py").exists())
        self.assertFalse((ROOT / "signals" / "backtest_engine.py").exists())
        self.assertFalse((ROOT / "protected_data_sources").exists())

    def test_python_imports_do_not_reference_legacy_modules(self):
        violations = []
        for path in python_files(ROOT):
            for module in imported_modules(path):
                if any(module == legacy or module.startswith(legacy + ".") for legacy in LEGACY_MODULES):
                    violations.append(f"{path.relative_to(ROOT)}: {module}")
        self.assertEqual([], violations)

    def test_data_access_does_not_depend_on_business_packages(self):
        forbidden = ("market_monitor", "dividend_monitor", "signals", "backtesting", "decision_ops", "research_loop")
        violations = []
        for path in python_files(ROOT / "data_access"):
            for module in imported_modules(path):
                if module.startswith(forbidden):
                    violations.append(f"{path.relative_to(ROOT)}: {module}")
        self.assertEqual([], violations)

    def test_business_layers_do_not_import_market_data_clients(self):
        """业务层与 Harness 不得直接调用三方市场数据客户端，取数必须经 data_access。"""
        violations = []
        for package in BUSINESS_PACKAGES:
            base = ROOT / package
            if not base.is_dir():
                continue
            for path in python_files(base):
                for module in imported_modules(path):
                    root_module = module.split(".")[0]
                    if root_module in MARKET_DATA_CLIENTS:
                        violations.append(f"{path.relative_to(ROOT)}: {module}")
        self.assertEqual([], violations)
    def test_analysis_layers_do_not_import_http_clients(self):
        violations = []
        for relative in DATA_ANALYSIS_DIRS:
            base = ROOT / relative
            for path in python_files(base):
                for module in imported_modules(path):
                    if module.split(".")[0] in HTTP_CLIENTS:
                        violations.append(f"{path.relative_to(ROOT)}: {module}")
                text = path.read_text(encoding="utf-8")
                if "ssl.CERT_NONE" in text or "check_hostname = False" in text:
                    violations.append(f"{path.relative_to(ROOT)}: TLS verification disabled")
        self.assertEqual([], violations)


if __name__ == "__main__":
    unittest.main()
