"""
L2 Signal: Style Divide (风格割裂/划江而治).

Wrapper around market_monitor.analysis.style_divide.
"""
from signals.base import Signal
from signals.registry import registry


@registry.register
class StyleDivideSignal(Signal):
    signal_id = "style_divide"
    signal_name = "风格割裂"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        from market_monitor.analysis.style_divide import (
            fetch_index_returns,
        )
        from market_monitor.data_sources.market_index import get_index_daily
        # 成长侧：创业板指(sz399006)；价值侧：红利指数(sh000015)
        # （原申万电子 801080 / 申万银行 801780 经 L1 适配层自动映射为上述代理指数，
        #   解决新浪不支持申万代码的问题）
        tech = fetch_index_returns("sz399006", days=60)
        value = fetch_index_returns("sh000015", days=60)
        # 元数据用于数据来源追踪
        tech_meta = get_index_daily("sz399006", days=2)
        value_meta = get_index_daily("sh000015", days=2)
        return {
            "tech_returns": tech, "value_returns": value,
            "tech_date": tech_meta.get("data_date"), "tech_source": tech_meta.get("source"),
            "value_date": value_meta.get("data_date"), "value_source": value_meta.get("source"),
        }

    def analyze(self, data):
        from market_monitor.analysis.style_divide import (
            compute_style_correlation,
            classify_style_state,
        )
        corr, history = compute_style_correlation(
            data["tech_returns"], data["value_returns"]
        )
        vol_ratio = self.config.get("volume_ratio", 1.0)
        result = classify_style_state(corr, history, vol_ratio)
        result["correlation"] = round(corr, 4) if corr is not None else None
        result["vol_ratio"] = vol_ratio
        result["data_date"] = data.get("tech_date")
        result["data_source"] = data.get("tech_source")
        return result

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "划江而治", "date": "2026-06-29",
                        "quote": "两类资金不同源→不再联动"},
        }
