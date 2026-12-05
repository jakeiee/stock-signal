"""L2 Signal: Korea Conduit (韩股→A股半导体传导)."""
from signals.base import Signal
from signals.registry import registry


@registry.register
class KoreaConduitSignal(Signal):
    signal_id = "korea_conduit"
    signal_name = "韩股传导"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        from market_monitor.analysis.korea_conduit import fetch_kospi_data, fetch_semi_data
        return {"kospi": fetch_kospi_data(), "semi": fetch_semi_data()}

    def analyze(self, data):
        from market_monitor.analysis.korea_conduit import (
            analyze_korea_conduit, LAST_KOSPI_SOURCE,
        )
        result = analyze_korea_conduit(data["kospi"], data["semi"])
        # 显式标记数据源缺失，避免被下游当成「无传导信号」
        kospi_src = LAST_KOSPI_SOURCE
        if isinstance(result, dict) and result.get("signal") == "NO_DATA":
            result = {**result, "label": "数据不可用", "data_unavailable": True,
                      "data_source": f"{kospi_src}(不可用)|新浪科创50"}
        else:
            result["data_source"] = f"{kospi_src}|新浪科创50"
        return result

    def _build_metadata(self):
        return {**super()._build_metadata(),
                "source": {"rule": "韩股传导", "date": "2026-07-01",
                            "quote": "三星+海力士=全球存储双寡头"}}
