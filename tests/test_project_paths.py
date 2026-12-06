import json
import unittest
from pathlib import Path

from market_monitor import blogger_backtest
from market_monitor.analysis import position_manager as allocation_manager
from signals import snapshot_evaluator
from signals.l3 import position_manager as signal_position_manager


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ProjectPathTest(unittest.TestCase):
    def test_runtime_configuration_lives_in_config(self):
        weights_path = PROJECT_ROOT / "config" / "signal_weights.json"
        position_config_path = PROJECT_ROOT / "config" / "position_config.json"

        self.assertEqual(signal_position_manager._WEIGHTS_FILE, weights_path)
        self.assertEqual(allocation_manager.CONFIG_FILE_PATH, position_config_path)
        self.assertTrue(weights_path.exists())
        self.assertTrue(position_config_path.exists())
        self.assertTrue(json.loads(weights_path.read_text(encoding="utf-8")))

    def test_generated_backtests_live_in_outputs(self):
        outputs = PROJECT_ROOT / "outputs"

        self.assertEqual(snapshot_evaluator._OUTPUTS_DIR, outputs)
        self.assertEqual(blogger_backtest.OUTPUTS_DIR, outputs)
        self.assertFalse((PROJECT_ROOT / "data" / "backtest_results.json").exists())
        self.assertFalse((PROJECT_ROOT / "data" / "opt_weights.json").exists())


if __name__ == "__main__":
    unittest.main()
