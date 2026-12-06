"""data_access 落盘路径与模块可导入性回归测试。

背景：`data_sources/` 迁到 `data_access/market/` 后，基于 `__file__` 的相对路径
整体漂移到不存在的 `data_access/data`，10 个模块的 CSV 读空、写失败；
`index_analysis.py` 因 `from ..analysis import zhixing` 直接无法导入。
这些都没有被原有测试覆盖，此处补上守卫。
"""

import importlib
import unittest
from pathlib import Path

from data_access import paths

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_DATA_FILES = [
    "turnover.csv",
    # northbound.csv 已于 2026-12-06 归档为 northbound.csv.deprecated-20260417：
    # 交易所自 2024-08 起停止实时披露沪深港通资金流向，接口永久废弃，
    # 保留 2026-04-17 的单行缓存会让陈旧值被误当作当前资金面信号。
    "margin.csv",
    "new_accounts.csv",
    "znz_active_cap.csv",
    "gdp.csv",
    "supply_demand.csv",
    "liquidity.csv",
    # 官方解读 CSV 已于 2026-12-06 归档到 data/deprecated/：
    # 统计局网页抓取全部 404，且 title 混入页面导航文本、key_points 为
    # 正则截断残片。解读改为 .codebuddy/skills/macro-interpretation 技能。
    "wind_mags_pe_history.csv",
    "wind_techk_pe_history.csv",
    "wind_a_ex_fin_oil_pe.csv",
]

DATA_ACCESS_MODULES = sorted(
    ".".join(path.relative_to(ROOT).with_suffix("").parts)
    for path in (ROOT / "data_access").rglob("*.py")
    if path.name != "__init__.py" and "__pycache__" not in path.parts
)


class DataAccessPathsTest(unittest.TestCase):
    def test_paths_point_to_repo_directories(self):
        self.assertEqual(ROOT / "data", paths.DATA_DIR)
        self.assertEqual(ROOT / "data" / "history", paths.HISTORY_DIR)
        self.assertEqual(ROOT / "cache_data", paths.CACHE_DIR)

    def test_declared_csv_files_exist_in_data_dir(self):
        missing = [name for name in EXPECTED_DATA_FILES if not paths.data_path(name).exists()]
        self.assertEqual([], missing)

    def test_modules_resolve_csv_to_repo_data_dir(self):
        from data_access.market import capital, fundamental, global_mkt, valuation

        self.assertEqual(str(paths.DATA_DIR), capital.DATA_DIR)
        self.assertEqual(str(paths.DATA_DIR), fundamental._DATA_DIR)
        self.assertEqual(str(paths.DATA_DIR), global_mkt._DATA_DIR)
        self.assertEqual(
            str(paths.data_path("wind_a_ex_fin_oil_pe.csv")), valuation._WA_PE_CSV_PATH
        )

    def test_no_module_falls_back_to_data_access_data_dir(self):
        """data_access/data 是迁移残留的错误路径，任何模块都不应再指向它。"""
        stale = ROOT / "data_access" / "data"
        self.assertFalse(stale.exists())

    def test_all_data_access_modules_import(self):
        failures = []
        for name in DATA_ACCESS_MODULES:
            try:
                importlib.import_module(name)
            except Exception as exc:
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
        self.assertEqual([], failures)


if __name__ == "__main__":
    unittest.main()
