import unittest

from signals.l3.position_manager import PositionManagerSignal


WEIGHTS = {
    "volume_pivot": 0.73,
    "emotional_logic": 0.24,
    "golden_pit": 0.0,
    "style_divide": 0.0,
    "acceleration_risk": 0.0,
    "weakest_alert": 0.0,
    "lone_survivor": 0.0,
    "korea_conduit": 0.0,
    "crash_diagnosis": 0.0,
    "mainline_integrity": 0.0,
    "oil_regime": 0.0,
    "subrotation": 0.0,
}


def make_dependencies(verdict):
    return {
        "volume_pivot": {"state": "BALANCED", "data_date": "2026-07-10"},
        "emotional_logic": {"market_drop": 0.0, "selloff_type": "NO_SIGNAL"},
        "golden_pit": {
            "verdict": verdict,
            "oversold_score": 70,
            "is_golden_pit": verdict == "GOLDEN_PIT",
        },
    }


class GoldenPitOverlayTest(unittest.TestCase):
    def test_golden_pit_adds_eighteen_percent_position(self):
        manager = PositionManagerSignal()
        baseline = manager._weighted_synthesis(
            make_dependencies("NOT_OVERSOLD"), WEIGHTS
        )
        golden_pit = manager._weighted_synthesis(
            make_dependencies("GOLDEN_PIT"), WEIGHTS
        )

        self.assertAlmostEqual(
            golden_pit["position"] - baseline["position"], 0.18
        )
        self.assertTrue(golden_pit["golden_pit_overlay"])


if __name__ == "__main__":
    unittest.main()
