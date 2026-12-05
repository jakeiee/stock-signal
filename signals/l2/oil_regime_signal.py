"""
L2 Signal: 油价 regime（oil_regime）.

包装 market_monitor.analysis.oil_regime。
原油直连源不可达时，回退申万「石油石化」行业指数作代理（已在
BacktestData 内处理），无新增脆弱抓取。
"""
from signals.base import Signal
from signals.registry import registry
from market_monitor.backtest_data import BacktestData


@registry.register
class OilRegimeSignal(Signal):
    signal_id = "oil_regime"
    signal_name = "油价regime"
    signal_level = 2
    dependencies = []

    def _bd(self) -> BacktestData:
        return BacktestData()

    def fetch_data(self):
        bd = self._bd()
        # force=True：油价需每日刷新，绕过 backtest_data 的 csv 缓存（见 2026-07-20 修复）
        oil = bd.series("oil", force=True)
        date = oil["date"].max() if oil is not None and not oil.empty else None
        if date is None:
            return {}
        return {
            "oil_level": bd.slice_to(oil, date, min_rows=20),
            "date": date,
        }

    def analyze(self, data):
        from market_monitor.analysis.oil_regime import classify_oil_regime
        if not data or data.get("oil_level") is None:
            return {"regime": "UNKNOWN", "ret20": None}
        st = classify_oil_regime(data["oil_level"])
        st["data_date"] = str(data.get("date"))
        return st

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "油价≈110分水岭切换科技/资源", "date": "2026-07-14",
                       "quote": "油价高→资源占优；油价低→成长占优"},
        }
