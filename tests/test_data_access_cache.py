"""data_access.cache 通用缓存层单元测试（不触网）。"""

import os
import tempfile
import time
import unittest
from pathlib import Path

import pandas as pd

from data_access.cache import CachedSeries, safe_key


def frame(dates=("2024-01-02", "2024-01-03"), closes=(1.0, 1.1)) -> pd.DataFrame:
    return pd.DataFrame({"date": pd.to_datetime(list(dates)), "close": list(closes)})


def validate(df: pd.DataFrame) -> pd.DataFrame:
    clean = df[["date", "close"]].copy()
    clean["date"] = pd.to_datetime(clean["date"])
    return clean.sort_values("date").reset_index(drop=True)


class CachedSeriesTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cache = CachedSeries(self.dir, max_cache_age_days=1, source="unit-test")

    def test_safe_key_sanitizes_and_rejects_empty(self):
        self.assertEqual("a_b_c.1", safe_key("a/b c.1"))
        self.assertEqual("___", safe_key("///"))
        with self.assertRaises(ValueError):
            safe_key("")

    def test_fresh_cache_short_circuits_fetch(self):
        calls = []

        def fetch():
            calls.append(1)
            return frame()

        first = self.cache.get("k", fetch=fetch, validate=validate)
        second = self.cache.get("k", fetch=fetch, validate=validate)

        self.assertFalse(first.from_cache)
        self.assertTrue(second.from_cache)
        self.assertFalse(second.stale_cache)
        self.assertEqual(1, len(calls))

    def test_force_bypasses_cache(self):
        self.cache.get("k", fetch=lambda: frame(), validate=validate)
        entry = self.cache.get(
            "k", fetch=lambda: frame(closes=(2.0, 2.2)), validate=validate, force=True
        )
        self.assertFalse(entry.from_cache)
        self.assertEqual([2.0, 2.2], entry.frame["close"].tolist())

    def test_fetch_failure_falls_back_to_stale_cache(self):
        self.cache.get("k", fetch=lambda: frame(), validate=validate)

        def boom():
            raise RuntimeError("upstream down")

        entry = self.cache.get("k", fetch=boom, validate=validate, force=True)
        self.assertTrue(entry.from_cache)
        self.assertTrue(entry.stale_cache)
        self.assertEqual([1.0, 1.1], entry.frame["close"].tolist())

    def test_fetch_failure_without_cache_raises(self):
        def boom():
            raise RuntimeError("upstream down")

        with self.assertRaises(RuntimeError):
            self.cache.get("missing", fetch=boom, validate=validate)

    def test_expired_cache_triggers_refetch(self):
        self.cache.get("k", fetch=lambda: frame(), validate=validate)
        _, history_path, _ = self.cache.paths("k")
        stale_time = time.time() - 3 * 86400
        os.utime(history_path, (stale_time, stale_time))

        self.assertFalse(self.cache.is_fresh("k"))
        entry = self.cache.get("k", fetch=lambda: frame(closes=(3.0, 3.3)), validate=validate)
        self.assertFalse(entry.from_cache)
        self.assertEqual([3.0, 3.3], entry.frame["close"].tolist())

    def test_save_writes_history_and_metadata(self):
        entry = self.cache.get(
            "k", fetch=lambda: frame(), validate=validate, metadata={"symbol": "510300"}
        )
        _, history_path, metadata_path = self.cache.paths("k")

        self.assertTrue(history_path.exists())
        self.assertTrue(metadata_path.exists())
        self.assertEqual(2, len(pd.read_csv(history_path)))
        self.assertEqual("unit-test", entry.source)

        import json

        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        self.assertEqual("510300", payload["symbol"])
        self.assertEqual("unit-test", payload["source"])
        self.assertEqual(2, payload["rows"])
        self.assertEqual("2024-01-02", payload["start"])
        self.assertEqual("2024-01-03", payload["end"])


if __name__ == "__main__":
    unittest.main()
