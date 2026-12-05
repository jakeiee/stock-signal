"""L2 Signal: Crash Diagnosis (巨震三判据)."""
from signals.base import Signal
from signals.registry import registry


@registry.register
class CrashDiagnosisSignal(Signal):
    signal_id = "crash_diagnosis"
    signal_name = "巨震三判据"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        from market_monitor.data_sources.market_index import (
            get_index_daily, get_market_turnover,
        )
        from market_monitor.analysis.lone_survivor import fetch_concept_data

        # 1) 大盘跌幅（沪深300当日 %）—— 自动获取，避免死信号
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

        # 2) 量比 + 量能水位（中证全指，复用 volume_pivot 同口径）
        volume_ratio = self.config.get("volume_ratio", None)
        volume_vs_60d_max = self.config.get("volume_vs_60d_max", None)
        if volume_ratio is None or volume_vs_60d_max is None:
            try:
                t = get_market_turnover(days=60)
                df = t["df"]
                if volume_ratio is None:
                    volume_ratio = float(df["volume_ratio"].iloc[-1])
                if volume_vs_60d_max is None:
                    volume_vs_60d_max = float(df["turnover"].iloc[-1] / df["turnover"].max())
            except Exception:
                if volume_ratio is None:
                    volume_ratio = 1.0
                if volume_vs_60d_max is None:
                    volume_vs_60d_max = 0.0

        # 3) 跌停近似（概念板块跌幅 < -9% 的数量，proxy for 龙头跌停）
        limit_down_count = self.config.get("limit_down_count", None)
        if limit_down_count is None:
            try:
                concepts = fetch_concept_data()
                limit_down_count = sum(1 for s in concepts if s.get("change_pct", 0) < -9)
            except Exception:
                limit_down_count = 0

        return {
            "market_drop": market_drop, "market_drop_source": drop_source,
            "volume_ratio": volume_ratio, "volume_vs_60d_max": volume_vs_60d_max,
            "limit_down_count": limit_down_count,
        }

    def analyze(self, data):
        from market_monitor.analysis.crash_diagnosis import CrashDiagnosisDetector
        d = CrashDiagnosisDetector()
        result = d.detect(
            market_drop=data.get("market_drop", 0.0),
            volume_ratio=data.get("volume_ratio", 1.0),
            volume_vs_60d_max=data.get("volume_vs_60d_max", 0.0),
            limit_down_count=data.get("limit_down_count", 0),
            morning_change=self.config.get("morning_change", 0.0),
            afternoon_change=self.config.get("afternoon_change", 0.0),
        )
        result["data_source"] = (
            f"大盘跌幅:{data.get('market_drop_source')}"
            f"|量比:csindex(中证全指)"
            f"|跌停近似:概念板块<-9%"
        )
        result["data_date"] = result.get("date")
        return result

    def _build_metadata(self):
        return {**super()._build_metadata(),
                "source": {"rule": "巨震三判据", "date": "2026-06-29",
                            "quote": "爆天量？龙头跌停？午后修复？三否=正常回档"}}
