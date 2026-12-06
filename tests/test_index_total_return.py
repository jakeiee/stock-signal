import unittest

import pandas as pd

from market_monitor.data_sources.index_total_return import XalphaIndexHistory


class XalphaIndexHistoryTest(unittest.TestCase):
    def test_validate_sorts_and_deduplicates(self):
        frame = pd.DataFrame(
            {"date": ["2024-01-02", "2024-01-01", "2024-01-02"], "close": [2, 1, 3]}
        )

        result = XalphaIndexHistory._validate(frame)

        self.assertEqual(result["close"].tolist(), [1, 3])


if __name__ == "__main__":
    unittest.main()
