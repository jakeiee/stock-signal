"""全包结构性守卫。

覆盖本轮暴露的几类问题，防止回潮：
  1. 模块无法导入（如 data_access 迁后 `from ..analysis import zhixing`）
  2. 数据层引用业务包路径或向业务包目录写缓存
  3. 生产包反向依赖 scripts
  4. 在 data 目录中放置 Python 业务代码
"""

import ast
import importlib
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PRODUCTION_PACKAGES = (
    "data_access",
    "market_monitor",
    "dividend_monitor",
    "signals",
    "backtesting",
    "tools",
)

BUSINESS_PATH_TOKENS = ("market_monitor", "dividend_monitor")

# data 目录中历史遗留的 Python 业务代码（待迁移，禁止新增）
DATA_DIR_PY_ALLOWLIST = {
    "market_monitor/data/etf_index_mapping.py",
    "market_monitor/data/portfolio_db.py",
}

DATA_DIRS = ("data", "market_monitor/data", "dividend_monitor/data")


def iter_modules(package: str):
    base = ROOT / package
    for path in sorted(base.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield ".".join(path.relative_to(ROOT).with_suffix("").parts)


def imported_modules(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def docstring_nodes(tree: ast.AST):
    nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    nodes.add(id(body[0].value))
    return nodes


class ImportSmokeTest(unittest.TestCase):
    def test_all_production_modules_import(self):
        warnings.filterwarnings("ignore")
        failures = []
        for package in PRODUCTION_PACKAGES:
            for name in iter_modules(package):
                try:
                    importlib.import_module(name)
                except Exception as exc:
                    failures.append(f"{name}: {type(exc).__name__}: {exc}")
        self.assertEqual([], failures)


class DependencyDirectionTest(unittest.TestCase):
    def test_production_packages_do_not_import_scripts(self):
        violations = []
        for package in PRODUCTION_PACKAGES:
            for path in (ROOT / package).rglob("*.py"):
                if "__pycache__" in path.parts:
                    continue
                for module in imported_modules(path):
                    if module == "scripts" or module.startswith("scripts."):
                        violations.append(f"{path.relative_to(ROOT)}: {module}")
        self.assertEqual([], violations)

    def test_data_access_does_not_reference_business_paths(self):
        """数据层不得在代码中引用业务包目录（文档字符串中的历史说明除外）。"""
        violations = []
        for path in (ROOT / "data_access").rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            skip = docstring_nodes(tree)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                    continue
                if id(node) in skip:
                    continue
                if any(token in node.value for token in BUSINESS_PATH_TOKENS):
                    violations.append(f"{path.relative_to(ROOT)}: {node.value[:60]}")
        self.assertEqual([], violations)


class DataDirectoryHygieneTest(unittest.TestCase):
    def test_data_directories_hold_no_new_python_code(self):
        violations = []
        for folder in DATA_DIRS:
            base = ROOT / folder
            if not base.is_dir():
                continue
            for path in base.rglob("*.py"):
                if "__pycache__" in path.parts:
                    continue
                relative = str(path.relative_to(ROOT))
                if relative not in DATA_DIR_PY_ALLOWLIST:
                    violations.append(relative)
        self.assertEqual([], violations)


if __name__ == "__main__":
    unittest.main()
