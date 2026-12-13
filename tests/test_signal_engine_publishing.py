import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backtesting.signals import engine


class SignalEnginePublishingTests(unittest.TestCase):
    def test_research_save_does_not_publish_production_weights(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            engine, "_PROJECT_ROOT", tmp
        ):
            engine._persist_results({"result": 1}, {"signal": 1.0}, True, False)
            root = Path(tmp)
            self.assertTrue((root / "outputs" / "backtest_results.json").exists())
            self.assertFalse((root / "config" / "signal_weights.json").exists())

    def test_explicit_publish_writes_weights(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            engine, "_PROJECT_ROOT", tmp
        ):
            engine._persist_results({"result": 1}, {"signal": 1.0}, False, True)
            path = Path(tmp) / "config" / "signal_weights.json"
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"signal": 1.0})
            self.assertFalse((Path(tmp) / "outputs" / "backtest_results.json").exists())


if __name__ == "__main__":
    unittest.main()
