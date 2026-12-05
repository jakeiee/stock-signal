import unittest

import pandas as pd

from market_monitor.data_sources.etf_history import PublicEtfHistory, PublicFundTotalValue


class PublicEtfHistoryTest(unittest.TestCase):
    def test_validate_normalizes_and_sorts_rows(self):
        frame = pd.DataFrame(
            {
                "date": ["2024-01-03", "2024-01-02", "2024-01-03"],
                "close": [1.2, 1.0, 1.3],
                "ignored": [1, 2, 3],
            }
        )

        result = PublicEtfHistory._validate(frame)

        self.assertEqual(result["date"].dt.strftime("%Y-%m-%d").tolist(), ["2024-01-02", "2024-01-03"])
        self.assertEqual(result["close"].tolist(), [1.0, 1.3])

    def test_cumulative_nav_payload_is_parsed_without_eval(self):
        payload = "var Data_ACWorthTrend = [[1704067200000,1.0],[1704153600000,1.1]];"

        result = PublicFundTotalValue._parse_payload(payload)

        self.assertEqual(result["close"].tolist(), [1.0, 1.1])
        self.assertEqual(result["date"].dt.strftime("%Y-%m-%d").tolist(), ["2024-01-01", "2024-01-02"])

    def test_cumulative_nav_payload_rejects_missing_field(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            PublicFundTotalValue._parse_payload("var other = [];")

    def test_validate_rejects_missing_close(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            PublicEtfHistory._validate(pd.DataFrame({"date": ["2024-01-01"]}))


if __name__ == "__main__":
    unittest.main()
