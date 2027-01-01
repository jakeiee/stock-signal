"""data_access 统一返回契约测试与迁移守卫。

约定见 data_access/contracts.py：
  - 已迁移模块的公开取数入口必须标注 `-> DataResult`
  - 新增数据层模块必须归入 MIGRATED_MODULES 或 PENDING_MODULES，
    避免再次出现「各写各的返回结构」
  - 缓存型 provider 的结果 dataclass 必须提供 to_result()
"""

import ast
import unittest
from pathlib import Path

from data_access.contracts import METADATA_FIELDS, DataResult

ROOT = Path(__file__).resolve().parents[1]

MIGRATED_MODULES = {
    "data_access.market.dividend_total_return",
    "data_access.market.etf_crisis",
    "data_access.market.etf_v3",
    "data_access.market.us_funds",
    "data_access.market.ohlcv",
    "data_access.market.sector_spot",
    "data_access.market.cross_asset",
    "data_access.market.realtime",
    "data_access.market.market_index",
    "data_access.market.choice_valuation",
    "data_access.market.fred_macro",
    "data_access.market.global_public",
    "data_access.market.live_valuation",
    "data_access.market.long_horizon_indices",
    "data_access.market.miaoxiang",
    "data_access.market.paper_portfolio",
    "data_access.market.qdii_screen",
    "data_access.market.settlement_series",
    "data_access.content.rss_adapter",
    "data_access.content.weread_adapter",
    "data_access.content.feishu_inbox_adapter",
    "data_access.content.official_filing_adapter",
}

CACHE_RESULT_MODULES = {
    "data_access.market.etf_history": "EtfHistoryResult",
    "data_access.market.index_total_return": "IndexHistoryResult",
    "data_access.market.legulegu_history": "ValuationHistoryResult",
}

INFRASTRUCTURE_MODULES = {
    "data_access.cache",
    "data_access.contracts",
    "data_access.paths",
    "data_access.paper_ledger",
    "data_access.etf_ledger",
    "data_access.source_registry",
    "data_access.source_scheduler",
    "data_access.market.fundamental_common",
    "data_access.content.models",
    "data_access.content.dedup",
    "data_access.content.store",
}

# 本地工作区可能存在的未提交可选基础设施模块（CI 洁净检出中不存在时不报错）
OPTIONAL_INFRASTRUCTURE_MODULES = {
    "data_access.trade_ledger",
    "data_access.market.trade_pricing",
}

# 尚未迁移到 DataResult 的存量模块（返回 dict 或裸 DataFrame）。
# 新增模块不得直接加入此处，必须先迁移到契约。
PENDING_MODULES = {
    "data_access.dividend.bond",
    "data_access.dividend.csindex",
    "data_access.dividend.wind_app",
    "data_access.market.capital",
    "data_access.market.etf_history",
    "data_access.market.etf_selector",
    "data_access.market.etf_shares",
    "data_access.market.fundamental",
    "data_access.market.fundamental_gdp",
    "data_access.market.fundamental_income",
    "data_access.market.fundamental_liquidity",
    "data_access.market.fundamental_social_finance",
    "data_access.market.fundamental_supply_demand",
    "data_access.market.global_mkt",
    "data_access.market.hk_tech_valuation",
    "data_access.market.hk_valuation",
    "data_access.market.index_total_return",
    "data_access.market.legulegu_history",
    "data_access.market.policy",
    "data_access.market.shiller_api",
    "data_access.market.trendonify",
    "data_access.market.valuation",
    "data_access.market.worldperatio",
    "data_access.signal_history",
}


def module_path(name: str) -> Path:
    return ROOT.joinpath(*name.split(".")).with_suffix(".py")


def public_entry_points(name: str):
    """返回模块内以 fetch_/get_ 开头的公开函数名与返回注解。"""
    tree = ast.parse(module_path(name).read_text(encoding="utf-8"))
    entries = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name.startswith("_") or not node.name.startswith(("fetch_", "get_")):
            continue
        annotation = node.returns
        entries.append((node.name, ast.unparse(annotation) if annotation else None))
    return entries


class DataResultContractTest(unittest.TestCase):
    def test_ok_and_failed_semantics(self):
        ok = DataResult.ok({"rows": [1, 2]}, source="unit")
        self.assertTrue(ok.available)
        self.assertIsNone(ok.error)
        self.assertEqual("unit", ok.source)
        self.assertEqual([1, 2], ok["rows"])

        failed = DataResult.failed("upstream down")
        self.assertFalse(failed.available)
        self.assertEqual("upstream down", failed.error)
        self.assertTrue(failed.is_stale)

    def test_mapping_compatibility(self):
        result = DataResult.ok({"df": "frame"}, source="unit", data_date="2026-12-05")
        self.assertEqual("frame", result.get("df"))
        self.assertEqual("unit", result.get("source"))
        self.assertEqual("2026-12-05", result["data_date"])
        self.assertTrue(result.get("available"))
        self.assertIn("df", result)
        self.assertIn("error", result)
        self.assertEqual("fallback", result.get("missing_key", "fallback"))
        with self.assertRaises(KeyError):
            result["missing_key"]
        for name in METADATA_FIELDS:
            self.assertIn(name, result.to_dict())

    def test_with_payload_returns_new_result(self):
        base = DataResult.ok({"df": 1}, source="unit")
        extended = base.with_payload(resolved_code="sh000300")
        self.assertEqual("sh000300", extended["resolved_code"])
        self.assertNotIn("resolved_code", base)

    def test_failed_never_claims_available(self):
        result = DataResult.failed("boom", payload={"df": None})
        self.assertFalse(result["available"])
        self.assertEqual("boom", result["error"])


class MigrationGuardTest(unittest.TestCase):
    def test_migrated_entry_points_annotated_with_data_result(self):
        violations = []
        for name in sorted(MIGRATED_MODULES):
            for func, annotation in public_entry_points(name):
                if annotation != "DataResult":
                    violations.append(f"{name}.{func} -> {annotation}")
        self.assertEqual([], violations)

    def test_every_data_access_module_is_classified(self):
        discovered = {
            ".".join(path.relative_to(ROOT).with_suffix("").parts)
            for path in (ROOT / "data_access").rglob("*.py")
            if path.name != "__init__.py" and "__pycache__" not in path.parts
        }
        known = (
            MIGRATED_MODULES
            | PENDING_MODULES
            | INFRASTRUCTURE_MODULES
            | {name for name in OPTIONAL_INFRASTRUCTURE_MODULES if module_path(name).exists()}
        )
        self.assertEqual(set(), discovered - known)
        self.assertEqual(set(), known - discovered)

    def test_cache_result_dataclasses_expose_to_result(self):
        violations = []
        for name, class_name in CACHE_RESULT_MODULES.items():
            tree = ast.parse(module_path(name).read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.name == class_name:
                    methods = {n.name for n in node.body if isinstance(n, ast.FunctionDef)}
                    if "to_result" not in methods:
                        violations.append(f"{name}.{class_name}")
        self.assertEqual([], violations)

    def test_to_result_returns_data_result(self):
        import pandas as pd

        from data_access.market.etf_history import EtfHistoryResult

        frame = pd.DataFrame({"date": pd.to_datetime(["2024-01-02"]), "close": [1.0]})
        result = EtfHistoryResult(frame, "unit", "2024-01-02T00:00:00", True, False, "hfq")
        converted = result.to_result()
        self.assertIsInstance(converted, DataResult)
        self.assertTrue(converted["from_cache"])
        self.assertFalse(converted["stale_cache"])
        self.assertEqual("hfq", converted["adjustment"])


if __name__ == "__main__":
    unittest.main()
