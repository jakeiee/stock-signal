#!/usr/bin/env python3
"""
回测历史数据层 — Backtest Historical Data Provider.

职责：
  1. 一次性抓取并缓存各信号输入序列的完整历史（新浪源周末可用；东财源工作日可用）。
  2. 提供 slice_to(df, date) 按"截至日期 T"切片，供信号按历史重算（as_of replay）。
  3. 对取不到的序列返回 None，由回放层降级为"中性 tilt"，绝不伪造。

设计原则（与线上一致）：
  - 可追踪：缓存文件存 data/history/*.csv，带 marker 标记"抓取失败"。
  - 优雅降级：东财周六限流时相关序列为 None，回放层相应信号贡献 0 tilt。
  - 工作日重跑：删除 data/history/ 下对应缓存即可重新抓取东财序列。

用法：
  from market_monitor.backtest_data import BacktestData
  bd = BacktestData()
  inputs = bd.get_inputs("2024-03-15")   # 返回截至该日的所有切片输入
"""
import os
import sys
import json
import warnings
from typing import Dict, List, Optional, Tuple
import pandas as pd

warnings.filterwarnings("ignore")

_HERE = os.path.dirname(os.path.abspath(__file__))
_CACHE_DIR = os.path.join(_HERE, "..", "data", "history")
os.makedirs(_CACHE_DIR, exist_ok=True)

# 新浪指数代码（周末可用，完整历史）
_SINA_INDICES = {
    "csi300":   "sh000300",   # 沪深300（crash/emotion 大盘跌幅参考）
    "all_a":    "sz399317",   # 国证A指（全A指数：覆盖全部A股，回测追踪标的）
    "chinext":  "sz399006",   # 创业板指（style / acceleration）
    "dividend": "sh000015",   # 红利指数（style 价值端）
    "star50":   "sh000688",   # 科创50（korea 半导体端）
    "nonferrous": "sh000823", # 中证有色（golden_pit）
}

# 东财序列（周六可能限流 → 抓取失败返回 None，工作日正常）
_EM_KEYS = {
    "csi_all_amount": "sh000985",   # 中证全指成交额（volume_pivot 理想源）
}

# 韩国半导体代理：中韩半导体ETF(513310) 历史（新浪源，避开东财 fund ETF 限流）。
# 作为 korea_conduit 的「kospi」槽位输入，与线上 513310 代理一致。
_KOREA_PROXY_ETF = "sh513310"

# 黄金贵金属代理：华安黄金ETF(518880)，跟踪 AU9999 国内金价。
# 数据源 xalpha.get_daily(走新浪/东财，不依赖被墙的 investing.com)，历史自 2020 起完整。
# 用于「黄金贵金属」板块的纯金价收益序列，替代此前用申万有色金属的近似。
_GOLD_ETF = "SH518880"

# 科技主线代理：博主收盘点评实际持仓/点名的行业 ETF（非申万行业指数近似）。
#   机器人ETF(562500) —— 博主明确"配置两成机器人仓位"，科技核心，点评反复点名"机器人ETF创新高"。
#   中韩半导体ETF(513310) —— 博主以"韩国股市/半导体"为科技方向核心变量；本系统 korea_conduit 亦用此标。
# 两者日收益等权合成「科技」板块收益序列（板块内等权，与黄金/工业金属同为可直接交易标的）。
# 数据源 xalpha.get_daily(新浪/东财)，不依赖被墙源。
_TECH_ETFS = ["SH562500", "SH513310"]

# 板块篮子（申万一级行业代理，用于板块选择信号）。
# 科技主线代理 = 电子/计算机/通信/传媒；资源/商品主线代理 = 有色金属/石油石化/煤炭。
# 这些是博主「双主线底仓」的可量化近似；与现有 sw_industries 复用，无新增脆弱抓取。
_TECH_NAMES = ["电子", "计算机", "通信", "传媒"]
_RESOURCE_NAMES = ["有色金属", "石油石化", "煤炭"]
MAINLINE_NAMES = _TECH_NAMES + _RESOURCE_NAMES


class BacktestData:
    """历史数据缓存 + 切片供给。"""

    def __init__(self, cache_dir: str = None):
        self.cache_dir = cache_dir or _CACHE_DIR
        os.makedirs(self.cache_dir, exist_ok=True)
        self._mem = {}  # key -> DataFrame（已加载）
        self._fetch_ok = {}  # key -> bool（是否成功抓取过）

    # ---------- 缓存 I/O ----------
    def _path(self, key: str) -> str:
        return os.path.join(self.cache_dir, f"{key}.csv")

    def _save(self, key: str, df: pd.DataFrame):
        try:
            df.to_csv(self._path(key), index=False)
        except Exception:
            pass

    def _load(self, key: str):
        p = self._path(key)
        if not os.path.exists(p):
            return None
        try:
            df = pd.read_csv(p)
            if df.empty or (len(df) == 1 and "EMPTY_MARKER" in df.columns):
                return None
            if "date" in df.columns:
                df["date"] = pd.to_datetime(df["date"])
            return df
        except Exception:
            return None

    # ---------- 新浪抓取（周末可用） ----------
    def _fetch_sina(self, symbol: str) -> pd.DataFrame:
        import akshare as ak
        df = ak.stock_zh_index_daily(symbol=symbol)
        if df is None or df.empty:
            return pd.DataFrame()
        df["date"] = pd.to_datetime(df["date"])
        return df.sort_values("date").reset_index(drop=True)

    # ---------- 东财抓取（工作日可用，失败返回 None） ----------
    def _fetch_em_index(self, symbol: str) -> pd.DataFrame:
        import akshare as ak
        try:
            df = ak.stock_zh_index_daily_em(symbol=symbol)
            if df is None or df.empty:
                return None
            df["date"] = pd.to_datetime(df["date"])
            return df.sort_values("date").reset_index(drop=True)
        except Exception:
            return None

    # ---------- 序列获取（带缓存） ----------
    def series(self, key: str, force: bool = False) -> pd.DataFrame:
        """返回完整历史 DataFrame（缓存优先）。force=True 时跳过缓存强制重抓。

        缓存陷阱（2026-07-20 修复）：原实现有 csv 缓存就永远返回、不再抓取，
        导致 oil 等信号 data_date 长期停在旧值。对需每日刷新的序列（如 oil），
        调用方应传 force=True。
        """
        if not force and key in self._mem:
            return self._mem[key]
        if not force:
            cached = self._load(key)
            if cached is not None:
                self._mem[key] = cached
                return cached
        # 未缓存 / 强制刷新 → 抓取
        df = self._dispatch_fetch(key)
        if df is None or (isinstance(df, pd.DataFrame) and df.empty):
            # 标记抓取失败，避免每次重抓
            self._save(key, pd.DataFrame(columns=["EMPTY_MARKER"]))
            self._mem[key] = None
            return None
        self._save(key, df)
        self._mem[key] = df
        return df

    def _dispatch_fetch(self, key: str) -> pd.DataFrame:
        """实际抓取分支（供 series 缓存/强制刷新共用）。"""
        if key in _SINA_INDICES:
            return self._fetch_sina(_SINA_INDICES[key])
        elif key == "kospi":
            return self._fetch_korea_proxy()  # 中韩半导体ETF(513310) 新浪源
        elif key in _EM_KEYS:
            return self._fetch_em_index(_EM_KEYS[key])
        elif key == "sw_industries":
            return self._fetch_sw_industries()  # 见下方
        elif key == "gold_etf":
            return self._fetch_gold_etf()  # 黄金ETF(518880) via xalpha
        elif key == "us10y" or key == "cn10y" or key == "gold":
            return self._fetch_bond_gold(key)
        elif key == "oil":
            return self._fetch_oil()  # 原油：INE 连续优先，失败→申万石油石化代理
        else:
            return pd.DataFrame()

    def _fetch_sw_industries(self) -> pd.DataFrame:
        """申万一级行业截面历史（申万源 index_hist_sw，避开东财行业板限流）。
        返回长表：columns=[date, name, close]，便于按日构建截面。"""
        import akshare as ak
        try:
            info = ak.sw_index_first_info()
            rows = []
            for _, r in info.iterrows():
                code = str(r["行业代码"]).replace(".SI", "")
                name = r["行业名称"]
                try:
                    h = ak.index_hist_sw(symbol=code, period="day")
                    if h is None or h.empty:
                        continue
                    h = h.copy()
                    h["name"] = name
                    h["date"] = pd.to_datetime(h["日期"])
                    h["close"] = h["收盘"].astype(float)
                    # 仅保留 2019 年起，控制缓存体积（回测窗口 2020+）
                    h = h[h["date"] >= pd.Timestamp("2019-01-01")]
                    if len(h) >= 2:
                        rows.append(h[["date", "name", "close"]])
                except Exception:
                    continue
            if not rows:
                return None
            return pd.concat(rows, ignore_index=True)
        except Exception:
            return None

    def _fetch_korea_proxy(self) -> pd.DataFrame:
        """韩国半导体代理：中韩半导体ETF(513310) 历史（新浪 fund_etf_hist_sina）。
        避开东财 fund ETF 接口限流；与线上 korea_conduit 的 513310 代理一致。
        作为 korea_conduit 的「kospi」槽位输入（历史自 2022-12 起）。"""
        import akshare as ak
        try:
            df = ak.fund_etf_hist_sina(symbol=_KOREA_PROXY_ETF)
            if df is None or df.empty:
                return None
            df = df.copy()
            df["date"] = pd.to_datetime(df["date"])
            df = df.rename(columns={"close": "close"})
            return df.sort_values("date").reset_index(drop=True)
        except Exception:
            return None

    def _fetch_gold_etf(self) -> pd.DataFrame:
        """黄金ETF(518880 华安黄金)历史日线，作为「黄金贵金属」板块的纯金价代理。

        数据源 xalpha.get_daily(_GOLD_ETF)（走新浪/东财，不依赖被墙的 investing.com）。
        实测 2020-01-02 起完整覆盖回测窗口。返回 columns=[date, close]。
        xalpha 抓取失败时打印噪声日志，此处静默重定向；失败返回 None（由上层标记 EMPTY）。
        """
        try:
            import io
            import contextlib
            import xalpha as xa
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                # 默认不带 start 仅返回近 1 年；显式 start 覆盖回测窗口(2020+)
                df = xa.get_daily(_GOLD_ETF, start="20190101")
            if df is None or df.empty or "close" not in df.columns:
                return None
            df = df.copy()
            df["date"] = pd.to_datetime(df["date"])
            df["close"] = df["close"].astype(float)
            return df[["date", "close"]].sort_values("date").reset_index(drop=True)
        except Exception:
            return None

    def _fetch_bond_gold(self, key: str):
        import akshare as ak
        try:
            if key == "us10y":
                # 美债10年：尝试 bond_zh_us_rate 历史；无则 None
                df = ak.bond_zh_us_rate()
                if df is None or df.empty:
                    return None
                if "日期" in df.columns:
                    df = df.copy()
                    df["date"] = pd.to_datetime(df["日期"])
                    df = df.sort_values("date")
                    return df
                return None  # 仅快照无历史
            if key == "cn10y":
                df = ak.bond_china_yield(start_date="20200101",
                                        end_date="20260711",
                                        bond_type="国债", term="10")
                if df is None or df.empty:
                    return None
                df = df.copy()
                df["date"] = pd.to_datetime(df["日期"] if "日期" in df.columns else df["date"])
                return df.sort_values("date").reset_index(drop=True)
            if key == "gold":
                df = ak.futures_foreign_hist(symbol="COMEX黄金")
                if df is None or df.empty:
                    return None
                df = df.copy()
                df["date"] = pd.to_datetime(df["date"])
                return df.sort_values("date").reset_index(drop=True)
        except Exception:
            return None
        return None

    def _fetch_oil(self) -> pd.DataFrame:
        """原油价格水平序列（date, close）。

        优先：INE 原油连续(sc0) 新浪源；本环境该接口常被墙/改版。
        回退：申万一级「石油石化」行业指数水平作为原油 regime 代理
              （油气开采+炼化与原油价格高度相关，且已缓存、稳健）。
        返回 None 表示完全不可用。
        """
        import akshare as ak
        try:
            df = ak.futures_zh_daily_sina(symbol="sc0")
            if df is not None and not df.empty and "close" in df.columns:
                df = df.copy()
                df["date"] = pd.to_datetime(df["date"])
                return df[["date", "close"]].sort_values("date").reset_index(drop=True)
        except Exception:
            pass
        # 回退：石油石化行业指数水平
        df = self.series("sw_industries")
        if df is None:
            return None
        try:
            g = df[df["name"] == "石油石化"].sort_values("date")
            if len(g) < 2:
                return None
            return g[["date", "close"]].reset_index(drop=True)
        except Exception:
            return None

    def basket_daily_returns(self, names) -> pd.Series:
        """等权板块篮子的日收益序列（DatetimeIndex，小数）。

        由 sw_industries 长表 pivot 出各行业水平→等权平均→pct_change。
        结果按 names 组合缓存。
        """
        key = "basket_ret_" + "_".join(names)
        if key in self._mem:
            return self._mem[key]
        df = self.series("sw_industries")
        if df is None:
            return pd.Series(dtype=float)
        wide = df.pivot_table(index="date", columns="name", values="close")
        wide = wide.sort_index().ffill()
        cols = [n for n in names if n in wide.columns]
        if not cols:
            return pd.Series(dtype=float)
        level = wide[cols].mean(axis=1)
        ret = level.pct_change().dropna()
        self._mem[key] = ret
        return ret

    def gold_etf_daily_returns(self) -> pd.Series:
        """黄金ETF(518880)日收益序列（DatetimeIndex，小数），缓存。

        作为「黄金贵金属」板块的纯金价代理（跟踪 AU9999），替代此前用申万有色金属的近似。
        注意：ETF 价格含 A 股折溢价 + 人民币计价，与 COMEX 黄金有细微偏差，但作为
        国内「黄金贵金属」板块收益序列已足够纯粹。取不到时返回空序列（上层跳过该板块）。
        """
        key = "gold_etf_ret"
        if key in self._mem:
            return self._mem[key]
        df = self.series("gold_etf")
        if df is None or df.empty:
            s = pd.Series(dtype=float)
            self._mem[key] = s
            return s
        s = df.set_index("date")["close"].sort_index().pct_change().dropna()
        self._mem[key] = s
        return s

    def _fetch_single_etf(self, code: str) -> pd.DataFrame:
        """单只场内 ETF 历史日线（xalpha.get_daily，新浪/东财源），缓存 etf_{code}.csv。

        返回 columns=[date, close]，DatetimeIndex 友好的日期列。取不到返回空 DataFrame。
        """
        cache = self._path(f"etf_{code}")
        if os.path.exists(cache):
            try:
                d = pd.read_csv(cache, parse_dates=["date"])
                if not d.empty:
                    return d
            except Exception:
                pass
        try:
            import io
            import contextlib
            import xalpha as xa
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                df = xa.get_daily(code, start="20190101")
            if df is None or df.empty or "close" not in df.columns:
                return pd.DataFrame()
            df = df.copy()
            df["date"] = pd.to_datetime(df["date"])
            df["close"] = df["close"].astype(float)
            out = df[["date", "close"]].sort_values("date").reset_index(drop=True)
            try:
                out.to_csv(cache, index=False)
            except Exception:
                pass
            return out
        except Exception:
            return pd.DataFrame()

    def tech_etf_daily_returns(self) -> pd.Series:
        """科技主线板块收益序列 = 博主点名行业 ETF 日收益等权合成（DatetimeIndex）。

        成分：机器人ETF(562500) + 中韩半导体ETF(513310)，板块内等权（每日再平衡）。
        替代此前用申万 电子/计算机/通信/传媒 行业指数近似——更贴合博主实际可交易持仓。
        任一只取不到则仅用可取部分；全取不到返回空序列（上层跳过科技板块）。
        """
        key = "tech_etf_ret"
        if key in self._mem:
            return self._mem[key]
        frames = []
        for code in _TECH_ETFS:
            d = self._fetch_single_etf(code)
            if d is None or d.empty:
                continue
            s = d.set_index("date")["close"].sort_index().pct_change()
            if not s.dropna().empty:
                frames.append(s.rename(code))
        if not frames:
            s = pd.Series(dtype=float)
            self._mem[key] = s
            return s
        wide = pd.concat(frames, axis=1).sort_index()
        ret = wide.mean(axis=1).dropna()  # 等权合成日收益（每日再平衡）
        self._mem[key] = ret
        return ret

    def all_a_returns(self) -> pd.Series:
        """国证A指日收益序列（DatetimeIndex，小数），缓存。"""
        key = "all_a_ret"
        if key in self._mem:
            return self._mem[key]
        df = self.series("all_a")
        if df is None:
            return pd.Series(dtype=float)
        c = df["close"].astype(float)
        r = c.pct_change().dropna()
        r.index = df["date"].iloc[1:].iloc[: len(r)]
        self._mem[key] = r
        return r

    def sw_momentum_panel(self, date, names, win: int = 20) -> Dict[str, float]:
        """截至 date，各板块近 win 日动量（close[T]/close[T-win]-1，小数）。
        仅返回 names 中可用者。用于 subrotation（主线内轮动）。"""
        df = self.slice_to(self.series("sw_industries"), date, min_rows=1)
        if df is None:
            return {}
        out = {}
        for n in names:
            g = df[df["name"] == n].sort_values("date")
            if len(g) >= win + 1:
                try:
                    out[n] = float(g["close"].iloc[-1] / g["close"].iloc[-win - 1] - 1)
                except Exception:
                    pass
        return out

    def basket_forward_return(self, names, date, horizon: int) -> Optional[float]:
        """板块篮子自 date 起未来 horizon 日累计收益（小数），用于板块轮动 IC 验证。"""
        r = self.basket_daily_returns(names)
        if r is None or len(r) == 0:
            return None
        d = pd.to_datetime(date)
        sub = r[r.index > d].head(horizon)
        if len(sub) == 0:
            return None
        return float((1 + sub).prod() - 1)

    @staticmethod
    def slice_series(s: pd.Series, date, min_rows: int = 0) -> Optional[pd.Series]:
        """按日期切片时间序列（DatetimeIndex）。"""
        if s is None or len(s) == 0:
            return None
        d = pd.to_datetime(date)
        sub = s[s.index <= d]
        if min_rows and len(sub) < min_rows:
            return None
        return sub

    # ---------- 切片 ----------
    @staticmethod
    def slice_to(df: pd.DataFrame, date, min_rows: int = 0) -> pd.DataFrame:
        if df is None:
            return None
        d = pd.to_datetime(date)
        sub = df[df["date"] <= d].copy()
        if min_rows and len(sub) < min_rows:
            return None
        return sub.reset_index(drop=True)

    # ---------- 衍生量 ----------
    def volume_ratio_from(self, df: pd.DataFrame, date, win: int = 20) -> float:
        """量比 = 当日volume / MA(win)volume。用于 volume_pivot / crash 代理。"""
        sub = self.slice_to(df, date, min_rows=win + 1)
        if sub is None or "volume" not in sub.columns:
            return 1.0
        vol = sub["volume"].astype(float)
        if len(vol) < win + 1:
            return 1.0
        last = vol.iloc[-1]
        ma = vol.iloc[-win - 1:-1].mean()
        return round(last / ma, 4) if ma > 0 else 1.0

    def volume_vs_60max(self, df: pd.DataFrame, date, win: int = 60) -> float:
        sub = self.slice_to(df, date, min_rows=2)
        if sub is None or "volume" not in sub.columns:
            return 0.0
        vol = sub["volume"].astype(float)
        if len(vol) < 2:
            return 0.0
        return round(vol.iloc[-1] / vol.max(), 4) if vol.max() > 0 else 0.0

    def daily_return(self, df: pd.DataFrame, date) -> float:
        """截至 date 的当日收益率（close[T]/close[T-1]-1）。"""
        sub = self.slice_to(df, date, min_rows=2)
        if sub is None or len(sub) < 2:
            return 0.0
        c = sub["close"].astype(float)
        return round((c.iloc[-1] / c.iloc[-2] - 1) * 100, 4)

    def returns_series(self, df: pd.DataFrame, date, win: int = 60) -> pd.Series:
        """截至 date 的尾部日收益序列（用于 style_divide 相关性）。

        关键：收益序列必须用真实交易日（date 列）做索引，而非原始位置索引。
        否则 tech/value 因各自全长不同导致位置索引错位，inner join 后为空 → corr 恒 0。
        """
        sub = self.slice_to(df, date, min_rows=win + 2)
        if sub is None:
            return pd.Series(dtype=float)
        c = sub["close"].astype(float)
        r = c.pct_change().dropna()
        # 用对应交易日做索引，确保 tech/value 按日期对齐
        r.index = sub["date"].iloc[1:].iloc[: len(r)].values
        return r.tail(win)

    # ---------- 汇总：某日全部输入 ----------
    def get_inputs(self, date) -> dict:
        out = {}
        # 基础序列
        out["csi300"] = self.slice_to(self.series("csi300"), date, min_rows=60)
        out["chinext"] = self.slice_to(self.series("chinext"), date, min_rows=30)
        out["dividend"] = self.slice_to(self.series("dividend"), date, min_rows=30)
        out["star50"] = self.slice_to(self.series("star50"), date, min_rows=30)
        out["nonferrous"] = self.slice_to(self.series("nonferrous"), date, min_rows=60)
        # 量能代理（沪深300 量比）
        out["vol_ratio_300"] = self.volume_ratio_from(self.series("csi300"), date)
        out["vol_vs_60max_300"] = self.volume_vs_60max(self.series("csi300"), date)
        out["market_drop"] = self.daily_return(self.series("csi300"), date)
        # 东财依赖（可能 None）
        out["csi_all_amount"] = self.slice_to(self.series("csi_all_amount"), date, min_rows=20)
        out["kospi"] = self.slice_to(self.series("kospi"), date, min_rows=5)
        out["sw_industries"] = self.slice_to(self.series("sw_industries"), date, min_rows=1)
        out["us10y"] = self.slice_to(self.series("us10y"), date, min_rows=2)
        out["cn10y"] = self.slice_to(self.series("cn10y"), date, min_rows=2)
        out["gold"] = self.slice_to(self.series("gold"), date, min_rows=2)
        return out

    # ---------- 目标变量（全A：国证A指 sz399317） ----------
    def target_returns(self, start="2020-01-01", end="2026-07-10") -> pd.Series:
        """全A择时代理：国证A指（sz399317，覆盖全部A股）日收益率（%）。
        作为仓位建议的追踪标的——衡量'权益配置比例'应相对全A市场表现。"""
        df = self.series("all_a")
        if df is None:
            return pd.Series(dtype=float)
        d = df.copy()
        d = d[(d["date"] >= pd.to_datetime(start)) & (d["date"] <= pd.to_datetime(end))]
        c = d["close"].astype(float)
        r = (c.pct_change() * 100).round(4)
        r.index = d["date"].values
        return r.dropna()

    def coverage_report(self) -> dict:
        """报告各序列是否可用（用于说明回测覆盖）。"""
        rep = {}
        for k in list(_SINA_INDICES) + ["kospi"] + list(_EM_KEYS) + ["sw_industries", "us10y", "cn10y", "gold"]:
            df = self.series(k)
            if df is None:
                rep[k] = "不可用"
            else:
                rep[k] = f"{len(df)}行 {df['date'].min().date()}~{df['date'].max().date()}"
        return rep


if __name__ == "__main__":
    bd = BacktestData()
    import pprint
    pprint.pprint(bd.coverage_report())
    # 测试切片
    inp = bd.get_inputs("2024-03-15")
    print("\n2024-03-15 样例:")
    print("  vol_ratio_300 =", inp["vol_ratio_300"])
    print("  market_drop   =", inp["market_drop"])
    print("  csi300 rows   =", None if inp["csi300"] is None else len(inp["csi300"]))
