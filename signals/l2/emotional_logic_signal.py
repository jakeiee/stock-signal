"""
L2 Signal: Emotional Logic (情绪利空 vs 逻辑利空).

Wrapper around market_monitor.analysis.emotional_logic.
"""
from datetime import datetime

from signals.base import Signal
from signals.registry import registry


@registry.register
class EmotionalLogicSignal(Signal):
    signal_id = "emotional_logic"
    signal_name = "情绪/逻辑利空验证"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        from market_monitor.analysis.emotional_logic import (
            fetch_bond_data,
            fetch_gold_data,
        )
        from market_monitor.data_sources.market_index import get_index_daily

        bond_data = fetch_bond_data()
        gold_data = fetch_gold_data()

        # 自动获取大盘跌幅（沪深300当日 %），config 未显式给时启用
        # —— 否则 pipeline 中 market_drop 恒为 0，信号永远 NO_SIGNAL（死信号）
        market_drop = self.config.get("market_drop", None)
        drop_source = "config"
        if market_drop is None:
            market_drop = 0.0
            drop_source = "none"
            try:
                res = get_index_daily("sh000300", days=2)
                df = res.get("df")
                if df is not None and not df.empty and len(df) >= 2:
                    market_drop = float(df["close"].iloc[-1] / df["close"].iloc[-2] - 1) * 100
                    drop_source = res.get("source", "sina")
            except Exception:
                pass
            self.config["market_drop"] = market_drop

        return {
            "bond_data": bond_data,
            "gold_data": gold_data,
            "market_drop": market_drop,
            "market_drop_source": drop_source,
        }

    def analyze(self, data):
        from market_monitor.analysis.emotional_logic import classify_selloff
        market_drop = data.get("market_drop", 0.0)
        result = classify_selloff(market_drop, data["bond_data"], data["gold_data"])
        # 透传数据来源，满足「可追踪可预测」
        result["data_source"] = (
            f"债券:{data['bond_data'].get('source', '?')}"
            f"|黄金:COMEX"
            f"|大盘跌幅:{data.get('market_drop_source')}"
        )
        result["data_date"] = datetime.now().strftime("%Y-%m-%d")
        result["market_drop"] = round(market_drop, 2)
        return result

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "情绪vs逻辑利空", "date": "2026-06-29",
                        "quote": "用美债验证'错误交易'"},
            "config": {"market_drop": self.config.get("market_drop", 0.0)},
        }
