import csv
import unittest
from pathlib import Path

from market_monitor.data.etf_index_mapping import get_market, lookup_by_etf_code


EXPECTED = {
    "159217": ("987018", "国证港股通创新药指数", "GZ987018"),
    "513090": ("930709", "中证香港证券投资主题指数", "ZZ930709"),
    "562500": ("H30590", "中证机器人指数", "ZZH30590"),
    "513180": ("HSTECH", "恒生科技指数", "HKHSTECH"),
    "560860": ("H11059", "中证工业有色金属主题指数", "ZZH11059"),
    "159915": ("399006", "创业板指数", "SZ399006"),
}


class EtfIndexMappingTest(unittest.TestCase):
    def test_current_holdings_map_to_correct_indices(self):
        for etf_code, expected in EXPECTED.items():
            mapping = lookup_by_etf_code(etf_code)
            self.assertIsNotNone(mapping)
            self.assertEqual(
                (mapping["index_code"], mapping["index_name"], mapping["xa_code"]),
                expected,
            )

    def test_current_holdings_market_classification(self):
        for etf_code in ["159217", "513090", "513180"]:
            self.assertEqual(get_market(etf_code), "hk_stock")
        for etf_code in ["159915", "560860", "562500"]:
            self.assertEqual(get_market(etf_code), "a_stock")

    def test_current_holdings_python_and_csv_mappings_match(self):
        csv_path = Path(__file__).parents[1] / "market_monitor" / "data" / "etf_index_mapping.csv"
        with csv_path.open(encoding="utf-8") as handle:
            rows = {row["etf_code"]: row for row in csv.DictReader(handle)}

        for etf_code, expected in EXPECTED.items():
            row = rows[etf_code]
            self.assertEqual(
                (row["index_code"], row["index_name"], row["index_code_xalpha"]),
                expected,
            )


if __name__ == "__main__":
    unittest.main()
