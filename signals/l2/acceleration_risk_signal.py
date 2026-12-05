"""L2 Signal: Acceleration Risk (强势板块加速预警)."""
from signals.base import Signal
from signals.registry import registry


@registry.register
class AccelerationRiskSignal(Signal):
    signal_id = "acceleration_risk"
    signal_name = "加速风险预警"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        from market_monitor.analysis.acceleration_risk import fetch_index_data
        from market_monitor.data_sources.market_index import get_index_daily, resolve_index_symbol
        # 成长/科技侧默认创业板指(sz399006)；申万电子 801080 经 L1 自动映射
        symbol = self.config.get("symbol", "sz399006")
        resolved = resolve_index_symbol(symbol)
        meta = get_index_daily(resolved, days=2)
        return {
            "df": fetch_index_data(symbol), "symbol": symbol,
            "data_date": meta.get("data_date"), "data_source": meta.get("source"),
        }

    def analyze(self, data):
        from market_monitor.analysis.acceleration_risk import compute_acceleration_risk
        result = compute_acceleration_risk(data["df"])
        result["data_date"] = data.get("data_date")
        result["data_source"] = data.get("data_source")
        return result

    def _build_metadata(self):
        return {**super()._build_metadata(),
                "source": {"rule": "加速预警", "date": "2026-06-24",
                            "quote": "加速≠逃顶，深水=低吸窗口"}}
