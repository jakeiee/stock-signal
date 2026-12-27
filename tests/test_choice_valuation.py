"""Choice 手动导出估值历史的读取与标准化测试。

覆盖 02-DATA-SOURCES 要求的场景：正常数据、字段变化、空结果、失败降级。
"""

import unittest
from pathlib import Path

import pandas as pd

from data_access.market.choice_valuation import (
    COLUMN_MAP,
    DEFAULT_IMPORT_DIR,
    INDEX_FILES,
    SOURCE,
    _validate,
    expanding_percentile,
    fetch_choice_valuation_history,
    to_monthly,
)

ROOT = Path(__file__).resolve().parents[1]
IMPORT_DIR = ROOT / "data" / "choice_import"


def _raw_frame(rows=5, start="2026-01-01"):
    dates = pd.date_range(start, periods=rows, freq="D")
    return pd.DataFrame({
        "交易日期": dates,
        "收盘价": [1000.0 + i for i in range(rows)],
        "市盈率(TTM)": [12.0 + i for i in range(rows)],
        "市净率(MRQ)": [1.3 + i * 0.01 for i in range(rows)],
        "市销率(TTM)": [1.4] * rows,
        "市现率(TTM)": [4.0] * rows,
        "风险溢价(%)": [5.5] * rows,
        "百分位(%)": [50.0] * rows,
        "百分位(%).1": [20.0] * rows,
        "百分位(%).2": [60.0] * rows,
        "百分位(%).3": [30.0] * rows,
        "百分位(%).4": [70.0] * rows,
        "调仓标志": ["-"] * rows,
    })


class ValidateTest(unittest.TestCase):
    def test_renames_and_drops_unmapped_columns(self):
        frame = _validate(_raw_frame(), "TEST")
        self.assertIn("date", frame.columns)
        self.assertIn("pe", frame.columns)
        self.assertNotIn("调仓标志", frame.columns)
        self.assertNotIn("交易日期", frame.columns)

    def test_drops_rows_with_invalid_dates(self):
        raw = _raw_frame()
        raw["交易日期"] = raw["交易日期"].astype(object)
        raw.loc[2, "交易日期"] = "备注行"
        frame = _validate(raw, "TEST")
        self.assertEqual(len(raw) - 1, len(frame))

    def test_non_positive_valuation_becomes_nan(self):
        raw = _raw_frame()
        raw.loc[1, "市盈率(TTM)"] = -3.0
        frame = _validate(raw, "TEST")
        # 该行保留（收盘价有效），但 PE 必须为 NaN 而非负值
        self.assertEqual(len(raw), len(frame))
        self.assertTrue(pd.isna(frame.loc[1, "pe"]))

    def test_non_positive_close_drops_row(self):
        raw = _raw_frame()
        raw.loc[2, "收盘价"] = 0.0
        frame = _validate(raw, "TEST")
        self.assertEqual(len(raw) - 1, len(frame))
        self.assertTrue((frame["close"] > 0).all())

    def test_negative_erp_is_kept(self):
        raw = _raw_frame()
        raw.loc[0, "风险溢价(%)"] = -2.47
        frame = _validate(raw, "TEST")
        self.assertAlmostEqual(-2.47, frame.loc[0, "erp"])

    def test_zero_percentile_is_kept(self):
        raw = _raw_frame()
        raw.loc[0, "百分位(%)"] = 0.0
        frame = _validate(raw, "TEST")
        self.assertAlmostEqual(0.0, frame.loc[0, "pe_percentile"])

    def test_sorts_and_deduplicates_dates(self):
        raw = _raw_frame(rows=3)
        raw.loc[0, "交易日期"] = raw.loc[2, "交易日期"]
        frame = _validate(raw, "TEST")
        self.assertEqual(2, len(frame))
        self.assertTrue(frame["date"].is_monotonic_increasing)

    def test_missing_required_column_raises(self):
        raw = _raw_frame().drop(columns=["收盘价"])
        with self.assertRaises(ValueError) as ctx:
            _validate(raw, "TEST")
        self.assertIn("收盘价", str(ctx.exception))

    def test_all_invalid_dates_raises(self):
        raw = _raw_frame()
        raw["交易日期"] = "备注"
        with self.assertRaises(ValueError):
            _validate(raw, "TEST")


class MonthlyTest(unittest.TestCase):
    def test_monthly_keeps_last_observation(self):
        daily = _validate(_raw_frame(rows=40), "TEST")
        monthly = to_monthly(daily)
        self.assertLess(len(monthly), len(daily))
        self.assertTrue(monthly["date"].is_monotonic_increasing)

    def test_monthly_does_not_forward_fill_missing_months(self):
        # 1 月与 3 月有观测，2 月无观测：2 月不得被前向填充
        raw = pd.concat([
            _raw_frame(rows=2, start="2026-01-05"),
            _raw_frame(rows=2, start="2026-03-05"),
        ], ignore_index=True)
        daily = _validate(raw, "TEST")
        monthly = to_monthly(daily)
        months = set(monthly["date"].dt.month)
        self.assertNotIn(2, months)
        self.assertEqual({1, 3}, months)

    def test_missing_date_column_raises(self):
        with self.assertRaises(ValueError):
            to_monthly(pd.DataFrame({"close": [1.0]}))


class ExpandingPercentileTest(unittest.TestCase):
    def test_first_observation_is_nan(self):
        """单样本无法定义分位，必须为 NaN 而非 100%。"""
        result = expanding_percentile([10.0, 12.0, 11.0])
        self.assertTrue(pd.isna(result.iloc[0]))

    def test_matches_rank_over_all_history(self):
        result = expanding_percentile([10.0, 12.0, 11.0, 13.0])
        # 第 4 个值 13 是历史最大，分位应为 100
        self.assertAlmostEqual(100.0, result.iloc[3])
        # 第 3 个值 11 在 {10,12,11} 中排第 2/3
        self.assertAlmostEqual(200.0 / 3.0, result.iloc[2])

    def test_skips_nan_without_fabricating(self):
        result = expanding_percentile([10.0, float("nan"), 12.0])
        self.assertTrue(pd.isna(result.iloc[1]))
        self.assertAlmostEqual(100.0, result.iloc[2])

    def test_is_not_rolling_window(self):
        """扩张窗口与滚动窗口必须给出不同结果，证明两者不可混用。"""
        values = [10.0, 11.0, 12.0, 13.0, 14.0, 9.0]
        expanding = expanding_percentile(values)
        # 最后一个值 9 是全历史最小 → 扩张分位 1/6
        self.assertAlmostEqual(100.0 / 6.0, expanding.iloc[-1])
        # 若是 3 月滚动窗口，9 在 {13,14,9} 中仍是最小 → 1/3
        self.assertNotAlmostEqual(100.0 / 3.0, expanding.iloc[-1])


class FetchTest(unittest.TestCase):
    def test_default_import_dir_is_repository_relative(self):
        self.assertEqual(ROOT / "data" / "choice_import", DEFAULT_IMPORT_DIR)

    def test_unregistered_index_code_fails(self):
        result = fetch_choice_valuation_history("NOT_A_CODE")
        self.assertFalse(result.available)
        self.assertIn("未登记", result.error)
        self.assertEqual(SOURCE, result.source)

    def test_missing_file_fails_without_fabricating_data(self):
        result = fetch_choice_valuation_history(
            "H00300.CSI", import_dir=ROOT / "does_not_exist"
        )
        self.assertFalse(result.available)
        self.assertIn("文件不存在", result.error)
        self.assertNotIn("df", result.payload)

    def test_registered_indexes_declare_return_caliber(self):
        for code in INDEX_FILES:
            self.assertIn("total_return", INDEX_FILES[code])
            self.assertIsInstance(INDEX_FILES[code]["total_return"], bool)

    def test_registered_indexes_declare_percentile_caliber(self):
        """每个指数必须标注官方百分位口径，避免与滚动分位混用。"""
        for code, spec in INDEX_FILES.items():
            self.assertIn("official_percentile_caliber", spec, code)
            self.assertIn("基日以来", str(spec["official_percentile_caliber"]), code)

    def test_total_return_caliber_is_declared_correctly(self):
        """H00300/H20269 为全收益口径，其余为价格口径，不得混用。"""
        for code in ("H00300.CSI", "H20269.CSI"):
            self.assertTrue(INDEX_FILES[code]["total_return"])
        for code in ("HSI.HI", "HSTECH.HI", "NDX.GI"):
            self.assertFalse(INDEX_FILES[code]["total_return"])

    @unittest.skipUnless(IMPORT_DIR.exists(), "需要 data/choice_import 手动导出文件")
    def test_real_exports_load_with_expected_caliber(self):
        for code, spec in INDEX_FILES.items():
            result = fetch_choice_valuation_history(code, import_dir=IMPORT_DIR)
            self.assertTrue(result.available, f"{code}: {result.error}")
            frame = result["df"]
            self.assertGreater(len(frame), 100)
            self.assertTrue(frame["date"].is_monotonic_increasing)
            self.assertEqual(bool(spec["total_return"]), result["total_return"])
            # 价格与估值比率不得出现非正值
            for column in ("close", "pe", "pb"):
                valid = frame[column].dropna()
                self.assertTrue((valid > 0).all(), f"{code}.{column} 存在非正值")

    @unittest.skipUnless(IMPORT_DIR.exists(), "需要 data/choice_import 手动导出文件")
    def test_official_percentile_is_expanding_caliber(self):
        """实测确认官方百分位为基日以来口径，与滚动分位不同。"""
        result = fetch_choice_valuation_history("NDX.GI", import_dir=IMPORT_DIR)
        self.assertTrue(result.available, result.error)
        frame = result["df"]
        valid = frame.dropna(subset=["pe", "pe_percentile"])
        self.assertGreater(len(valid), 100)
        # 末期扩张自算应与官方接近（实测差异 0.03pp）
        expanding = expanding_percentile(valid["pe"].values)
        self.assertAlmostEqual(
            float(valid["pe_percentile"].iloc[-1]),
            float(expanding.iloc[-1]),
            delta=1.0,
        )


class ColumnMapTest(unittest.TestCase):
    def test_percentile_columns_are_passed_through_only(self):
        """Choice 官方百分位仅透传，标准字段名必须带 _percentile 后缀。"""
        percentile_targets = [v for k, v in COLUMN_MAP.items() if k.startswith("百分位")]
        self.assertEqual(5, len(percentile_targets))
        for name in percentile_targets:
            self.assertTrue(name.endswith("_percentile"))


if __name__ == "__main__":
    unittest.main()
