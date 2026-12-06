"""
L2 Signal: 双主线完整性（mainline_integrity）.

包装 market_monitor.analysis.mainline_integrity。
实时数据经 BacktestData 复用已有申万行业/全A序列，无新增抓取。
"""
from signals.base import Signal
from signals.registry import registry
from market_monitor.backtest_data import (
    BacktestData, MAINLINE_NAMES, _TECH_NAMES, _RESOURCE_NAMES,
)


@registry.register
class MainlineIntegritySignal(Signal):
    signal_id = "mainline_integrity"
    signal_name = "双主线完整性"
    signal_level = 2
    dependencies = []

    def _bd(self) -> BacktestData:
        return BacktestData()

    def fetch_data(self):
        bd = self._bd()
        aa = bd.series("all_a")
        date = aa["date"].max() if aa is not None and not aa.empty else None
        if date is None:
            return {}
        tech = bd.slice_series(bd.basket_daily_returns(_TECH_NAMES), date, min_rows=60)
        res = bd.slice_series(bd.basket_daily_returns(_RESOURCE_NAMES), date, min_rows=60)
        mkt = bd.slice_series(bd.all_a_returns(), date, min_rows=60)
        vol = bd.volume_ratio_from(bd.series("csi300"), date)
        return {
            "tech_ret": tech, "res_ret": res, "market_ret": mkt,
            "vol_ratio": vol, "date": date,
        }

    def analyze(self, data):
        from market_monitor.analysis.mainline_integrity import (
            classify_mainline_integrity,
        )
        if not data or data.get("tech_ret") is None:
            return {"state": "NO_DATA", "integrity": 0.5}
        st = classify_mainline_integrity(
            data["tech_ret"], data["res_ret"], data["market_ret"],
            vol_ratio=data.get("vol_ratio", 1.0),
        )
        st["data_date"] = str(data.get("date"))
        return st

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "双主线底仓完整性", "date": "2026-07-14",
                       "quote": "双主线同时破位才减仓；单线弱可在主线内轮动"},
        }
