"""
L2 Signal: Volume Pivot (成交量分水岭).

Wrapper around market_monitor.analysis.volume_pivot.
"""
from signals.base import Signal
from signals.registry import registry


@registry.register
class VolumePivotSignal(Signal):
    signal_id = "volume_pivot"
    signal_name = "成交量分水岭"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        from market_monitor.analysis.volume_pivot import fetch_market_volume
        # 返回原始 df + 元数据，由 analyze 统一处理「数据缺失」分支，
        # 避免把 0 喂给 classify_volume_state 被误判为「垃圾时间」。
        res = fetch_market_volume(days=30)
        return {
            "df": res.get("df"),
            "data_date": res.get("data_date"),
            "data_source": res.get("source") or res.get("data_source"),
            "is_stale": res.get("is_stale"),
        }

    def analyze(self, data):
        from market_monitor.analysis.volume_pivot import classify_volume_state
        df = data.get("df")
        meta = {
            "data_date": data.get("data_date"),
            "data_source": data.get("data_source"),
            "is_stale": data.get("is_stale"),
        }
        if df is None or df.empty:
            # 数据源不可用 → 显式标记，绝不伪装成某种真实量能状态
            return {
                "state": "DATA_UNAVAILABLE",
                "label": "数据不可用",
                "position_suggestion": "量能数据缺失，无法判断，观望",
                "volume_ratio": None,
                "source": None,
                "prediction": None,
                "data_unavailable": True,
                **meta,
            }
        latest = df.iloc[-1]
        volume_ratio = float(latest["volume_ratio"])
        result = classify_volume_state(volume_ratio)
        result.update(meta)
        # 透传证据数值：保证「可追踪」——下游与仪表盘能核实数值来源，
        # 不能只给状态不给数字（否则看起来像「无数据」）。
        result["volume_ratio"] = round(volume_ratio, 3)
        # 全市场成交额（亿元，中证全指口径）——博主「3.5万亿成交」的正统来源
        result["turnover_yi"] = round(float(latest["turnover"]), 0)
        result["ma20_turnover_yi"] = round(float(latest.get("ma20_turnover", 0)), 0)
        result["volume_unit"] = "亿元"
        result["turnover_trillion"] = round(float(latest["turnover"]) / 10000, 3)
        return result

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "成交量分水岭", "date": "2026-06-24",
                        "quote": "3.5万亿成交是分水岭"},
        }
