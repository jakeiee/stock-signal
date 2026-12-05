"""
L2 Signal: Golden Pit (黄金坑检测).

Wrapper around market_monitor.analysis.golden_pit.
"""
from signals.base import Signal
from signals.registry import registry


@registry.register
class GoldenPitSignal(Signal):
    signal_id = "golden_pit"
    signal_name = "黄金坑检测"
    signal_level = 2
    dependencies = []

    def fetch_data(self):
        from market_monitor.data_sources.market_index import get_sector_daily
        sector = self.config.get("sector", "有色金属")
        res = get_sector_daily(sector, days=90)
        return {
            "df": res.get("df"),
            "sector": sector,
            "data_date": res.get("data_date"),
            "data_source": res.get("source"),
            "resolved_code": res.get("resolved_code"),
        }

    def analyze(self, data):
        from market_monitor.analysis.golden_pit import detect_golden_pit
        df = data.get("df")
        meta = {
            "data_date": data.get("data_date"),
            "data_source": data.get("data_source"),
            "resolved_code": data.get("resolved_code"),
        }
        if df is None or df.empty:
            # 数据缺失 → 显式标记，不伪装成「不够超卖，等待」
            return {
                "verdict": "NO_DATA",
                "is_golden_pit": False,
                "oversold_score": 0,
                "label": "数据不可用",
                "data_unavailable": True,
                **meta,
            }
        # 核心逻辑完好门控：优先用博主判断（从原文/时间线抽取），失败退人工 config
        sector = self.config.get("sector", "有色金属")
        core_logic = self.config.get("core_logic_intact", None)
        core_source = "config"
        core_evidence = ""
        try:
            from market_monitor.blogger_logic import sector_logic_intact
            bl, ev = sector_logic_intact(sector, data.get("data_date"))
            if bl is not None:
                core_logic = bl
                core_source = "blogger"
                core_evidence = ev
        except Exception:
            pass  # 任何异常都退人工 config
        result = detect_golden_pit(df, core_logic)
        result.update(meta)
        result["core_logic_intact"] = core_logic
        result["core_logic_source"] = core_source
        result["core_logic_evidence"] = core_evidence
        return result

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "黄金坑理论", "date": "2026-06-10",
                        "quote": "宏观利空非基本面恶化→下跌=错误定价"},
            "config": {"sector": self.config.get("sector", "有色金属")},
        }
