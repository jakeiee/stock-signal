"""L2 Signal: Weakest Alert (最弱反弹→最强回调预警)."""
from signals.base import Signal
from signals.registry import registry


@registry.register
class WeakestAlertSignal(Signal):
    signal_id = "weakest_alert"
    signal_name = "最弱反弹预警"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        from market_monitor.analysis.weakest_alert import fetch_concept_snapshot
        sectors = fetch_concept_snapshot()
        return {
            "sectors": sectors,
            "data_source": "eastmoney(概念板块涨跌)",
            "data_date": None,
        }

    def analyze(self, data):
        from market_monitor.analysis.weakest_alert import find_extreme_sectors
        result = find_extreme_sectors(data["sectors"])
        result["data_source"] = data.get("data_source")
        result["data_date"] = data.get("data_date")
        return result

    def _build_metadata(self):
        return {**super()._build_metadata(),
                "source": {"rule": "最弱反弹预警", "date": "2026-07-01",
                            "quote": "养殖业反弹→科技冲高回落"}}
