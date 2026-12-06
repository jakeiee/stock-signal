"""
L2 Signal: Lone Survivor (独苗识别).

Wrapper around market_monitor.analysis.lone_survivor.
"""
from signals.base import Signal
from signals.registry import registry


@registry.register
class LoneSurvivorSignal(Signal):
    signal_id = "lone_survivor"
    signal_name = "独苗识别"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        # Lone survivor uses its own tracker internally
        return {}

    def analyze(self, data):
        from market_monitor.analysis.lone_survivor import LoneSurvivorTracker
        tracker = LoneSurvivorTracker(save_tracking=False)
        result = tracker.detect()
        return {
            "is_slaughter_day": result.get("is_slaughter_day", False),
            "survivors": result.get("survivors", []),
            "up_ratio": result.get("slaughter_detail", {}).get("up_ratio", 0),
            "data_source": result.get("data_source"),
            "total_industries": result.get("total_industries"),
        }

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "独苗识别/主线培养", "date": "2026-05-21",
                        "quote": "通杀日唯一逆势品种=有资金培养"},
        }
