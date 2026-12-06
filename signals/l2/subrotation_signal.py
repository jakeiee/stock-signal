"""
L2 Signal: 主线内轮动（subrotation）.

包装 market_monitor.analysis.subrotation。
取主线内各申万细分行业近 20 日动量，找滞后（laggard）接力方向
与领涨（leader）回避方向。复用 BacktestData.sw_momentum_panel。
"""
from signals.base import Signal
from signals.registry import registry
from market_monitor.backtest_data import BacktestData, MAINLINE_NAMES


@registry.register
class SubrotationSignal(Signal):
    signal_id = "subrotation"
    signal_name = "主线内轮动"
    signal_level = 2
    dependencies = []

    def _bd(self) -> BacktestData:
        return BacktestData()

    def fetch_data(self):
        bd = self._bd()
        sw = bd.series("sw_industries")
        date = sw["date"].max() if sw is not None and not sw.empty else None
        if date is None:
            return {}
        return {
            "mom20": bd.sw_momentum_panel(date, MAINLINE_NAMES, win=20),
            "date": date,
        }

    def analyze(self, data):
        from market_monitor.analysis.subrotation import recommend_subrotation
        if not data or not data.get("mom20"):
            return {"state": "NO_DATA", "laggard": None, "leader": None}
        st = recommend_subrotation(data["mom20"], MAINLINE_NAMES)
        st["data_date"] = str(data.get("date"))
        return st

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "主线内水位差轮动", "date": "2026-07-14",
                       "quote": "买绿不买红：接力同主线内滞涨细分方向"},
        }
