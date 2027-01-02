"""大类资产统一 as-of 历史序列门面（供决策核验与自动结算使用）。

职责与硬约束：
  1. 收口所有第三方行情/宏观/估值/红利取数逻辑在 data_access 层内，
     业务包（如 decision_ops）严禁直接 import akshare / xalpha 等客户端。
  2. 统一返回 DataResult，携带 currency / source_tier ("auto" | "manual") /
     max_staleness_days / data_date / error 元数据。
  3. 严格执行 as-of 历史切片（date <= as_of），禁止任何未来函数渗透。
  4. 缺数、停牌、接口报错或超出新鲜度容忍期一律 fail-closed，
     返回 available=False 与明确原因（DATA_UNAVAILABLE / DATA_STALE），
     严禁填 0、估算或用过时旧价冒充。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Optional, Protocol

import pandas as pd

from data_access.cache import CachedSeries
from data_access.contracts import DataResult
from data_access.paths import CACHE_DIR, DATA_DIR, PROJECT_ROOT

DEFAULT_PAPER_DB_PATH = PROJECT_ROOT / "var" / "paper_portfolios.db"
PAPER_PORTFOLIO_FROZEN_AT = "2026-12-12"

# 自动/手动数据源默认新鲜度容忍天数（自然日；auto=10 天以覆盖 A 股春节/国庆最长 9 天休市，同时拦截真实断更）
DEFAULT_STALENESS_DAYS: Dict[str, int] = {
    "auto": 10,
    "monthly_auto": 45,
    "manual": 45,
}

# 常用指数中文别名 -> 乐咕/中证代码映射
LEGULEGU_INDEX_ALIASES: Dict[str, str] = {
    "csi300": "000300.XSHG",
    "000300": "000300.XSHG",
    "csi500": "000905.XSHG",
    "000905": "000905.XSHG",
    "sz50": "000016.XSHG",
    "000016": "000016.XSHG",
    "csi1000": "000852.XSHG",
    "000852": "000852.XSHG",
    "chinext": "399006.XSHE",
    "399006": "399006.XSHE",
}

# 中证红利指数代码别名（用于 akshare stock_zh_index_value_csindex）
CSINDEX_DIVIDEND_ALIASES: Dict[str, str] = {
    "csi_dividend": "000922",
    "000922": "000922",
    "csi_dividend_low_vol": "H30269",
    "h30269": "H30269",
    "sse_dividend": "000015",
    "000015": "000015",
    "hk_dividend": "930914",
    "930914": "930914",
}


@dataclass(frozen=True)
class PointObservation:
    """单时点 as-of 观测值。"""

    available: bool
    status: str  # OK | DATA_UNAVAILABLE | DATA_STALE
    value: Optional[float] = None
    data_date: Optional[str] = None
    currency: str = "UNKNOWN"
    source: str = "none"
    source_tier: str = "auto"
    reason: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WindowObservation:
    """区间 [start_date, as_of] as-of 观测值（供涨跌幅、超额、回撤计算）。"""

    available: bool
    status: str  # OK | DATA_UNAVAILABLE | DATA_STALE
    start_value: Optional[float] = None
    start_date: Optional[str] = None
    end_value: Optional[float] = None
    end_date: Optional[str] = None
    peak_value: Optional[float] = None
    max_drawdown_from_entry: Optional[float] = None
    max_drawdown_from_peak: Optional[float] = None
    currency: str = "UNKNOWN"
    source: str = "none"
    source_tier: str = "auto"
    reason: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


class SeriesProviderProtocol(Protocol):
    """供 evaluator 依赖注入的数据协议（便于单测 mock）。"""

    def get_point_as_of(
        self,
        series_id: str,
        as_of: str,
        adjust: str = "hfq",
        max_staleness_days: Optional[int] = None,
    ) -> PointObservation: ...

    def get_window_as_of(
        self,
        series_id: str,
        start_date: str,
        as_of: str,
        adjust: str = "hfq",
        max_staleness_days: Optional[int] = None,
    ) -> WindowObservation: ...


def _parse_iso_date(value: str) -> date:
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _infer_index_currency(code: str) -> str:
    upper = code.upper()
    if any(k in upper for k in ("HSI", "HSTECH", "HK", ".HI")):
        return "HKD"
    if any(k in upper for k in ("SPX", "NDX", "IXIC", "SOX", "GSPC", ".GI", "US")):
        return "USD"
    return "CNY"


def _validate_date_value_frame(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        raise ValueError("empty series")
    required = {"date", "value"}
    if not required.issubset(df.columns):
        raise ValueError("series missing date/value columns")
    clean = df[["date", "value"]].copy()
    clean["date"] = pd.to_datetime(clean["date"], errors="coerce")
    clean["value"] = pd.to_numeric(clean["value"], errors="coerce")
    clean = clean.dropna(subset=["date", "value"])
    clean = clean.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
    if clean.empty:
        raise ValueError("series has no valid numeric observations")
    return clean


def slice_series_as_of(
    df: pd.DataFrame,
    as_of: str,
    max_staleness_days: int,
    *,
    currency: str,
    source: str,
    source_tier: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> PointObservation:
    """对标准化 (date, value) 序列执行严格 as-of 切片与新鲜度门禁。"""
    meta = dict(metadata or {})
    if df is None or df.empty:
        return PointObservation(
            available=False,
            status="DATA_UNAVAILABLE",
            currency=currency,
            source=source,
            source_tier=source_tier,
            reason="序列为空",
            metadata=meta,
        )
    target = pd.Timestamp(_parse_iso_date(as_of))
    sliced = df[df["date"] <= target]
    if sliced.empty:
        first_dt = str(pd.to_datetime(df["date"].iloc[0]).date())
        return PointObservation(
            available=False,
            status="DATA_UNAVAILABLE",
            currency=currency,
            source=source,
            source_tier=source_tier,
            reason=f"as_of={as_of} 早于序列最早观测日 {first_dt}",
            metadata=meta,
        )
    latest = sliced.iloc[-1]
    obs_date = pd.to_datetime(latest["date"]).date()
    gap_days = (_parse_iso_date(as_of) - obs_date).days
    if gap_days > max_staleness_days:
        return PointObservation(
            available=False,
            status="DATA_STALE",
            value=float(latest["value"]),
            data_date=obs_date.isoformat(),
            currency=currency,
            source=source,
            source_tier=source_tier,
            reason=f"数据过期: 最新观测 {obs_date.isoformat()} 距 as_of={as_of} 已 {gap_days} 天 (上限 {max_staleness_days} 天)",
            metadata=meta,
        )
    return PointObservation(
        available=True,
        status="OK",
        value=float(latest["value"]),
        data_date=obs_date.isoformat(),
        currency=currency,
        source=source,
        source_tier=source_tier,
        metadata=meta,
    )


def slice_window_as_of(
    df: pd.DataFrame,
    start_date: str,
    as_of: str,
    max_staleness_days: int,
    *,
    currency: str,
    source: str,
    source_tier: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> WindowObservation:
    """计算 [start_date, as_of] 区间起点、终点与最大回撤（严格防未来函数）。"""
    meta = dict(metadata or {})
    if _parse_iso_date(as_of) < _parse_iso_date(start_date):
        return WindowObservation(
            available=False,
            status="DATA_UNAVAILABLE",
            currency=currency,
            source=source,
            source_tier=source_tier,
            reason=f"as_of({as_of}) 早于起点({start_date})",
            metadata=meta,
        )
    start_obs = slice_series_as_of(
        df,
        start_date,
        max_staleness_days=max_staleness_days,
        currency=currency,
        source=source,
        source_tier=source_tier,
        metadata=meta,
    )
    if not start_obs.available or start_obs.value is None or start_obs.value <= 0:
        return WindowObservation(
            available=False,
            status=start_obs.status,
            currency=currency,
            source=source,
            source_tier=source_tier,
            reason=f"起点不可用: {start_obs.reason or '非正价格'}",
            metadata=meta,
        )
    end_obs = slice_series_as_of(
        df,
        as_of,
        max_staleness_days=max_staleness_days,
        currency=currency,
        source=source,
        source_tier=source_tier,
        metadata=meta,
    )
    if not end_obs.available or end_obs.value is None or end_obs.value <= 0:
        return WindowObservation(
            available=False,
            status=end_obs.status,
            currency=currency,
            source=source,
            source_tier=source_tier,
            reason=f"终点不可用: {end_obs.reason or '非正价格'}",
            metadata=meta,
        )

    t0 = pd.Timestamp(_parse_iso_date(start_obs.data_date))
    t1 = pd.Timestamp(_parse_iso_date(end_obs.data_date))
    seg = df[(df["date"] >= t0) & (df["date"] <= t1)].copy()
    if seg.empty:
        return WindowObservation(
            available=False,
            status="DATA_UNAVAILABLE",
            currency=currency,
            source=source,
            source_tier=source_tier,
            reason=f"区间 [{start_obs.data_date}, {end_obs.data_date}] 无有效观测",
            metadata=meta,
        )

    values = seg["value"].astype(float)
    entry_val = float(start_obs.value)
    end_val = float(end_obs.value)
    min_val = float(values.min())
    peak_series = values.cummax()
    dd_from_peak_series = values / peak_series - 1.0

    # from_entry: 区间内相对入场价的最深回撤，以及当前相对入场价的回撤取较小值（均 <= 0 时表亏损）
    dd_from_entry = float(min(0.0, min_val / entry_val - 1.0))
    # 若需要当前相对入场价涨跌幅，可通过 end_value / start_value - 1 计算；
    # 此处 max_drawdown_from_entry 表示入场后截至 as_of 的最深跌幅（相对入场价），
    # max_drawdown_from_peak 表示区间内峰值到谷底的最大回撤。
    dd_from_peak = float(dd_from_peak_series.min())

    return WindowObservation(
        available=True,
        status="OK",
        start_value=entry_val,
        start_date=start_obs.data_date,
        end_value=end_val,
        end_date=end_obs.data_date,
        peak_value=float(values.max()),
        max_drawdown_from_entry=dd_from_entry,
        max_drawdown_from_peak=dd_from_peak,
        currency=currency,
        source=source,
        source_tier=source_tier,
        metadata=meta,
    )


class SettlementSeriesProvider:
    """大类资产标准化历史序列供给器（带内存+磁盘缓存）。"""

    def __init__(
        self,
        *,
        cache_dir: Optional[Path] = None,
        paper_db_path: Optional[Path] = None,
        paper_frozen_at: str = PAPER_PORTFOLIO_FROZEN_AT,
        staleness_policy: Optional[Dict[str, int]] = None,
    ):
        self.cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR / "settlement_series"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.paper_db_path = Path(paper_db_path) if paper_db_path else DEFAULT_PAPER_DB_PATH
        self.paper_frozen_at = paper_frozen_at
        self.staleness_policy = {**DEFAULT_STALENESS_DAYS, **(staleness_policy or {})}
        self._mem_cache: Dict[str, DataResult] = {}

    def _default_staleness(self, source_tier: str) -> int:
        return int(self.staleness_policy.get(source_tier, DEFAULT_STALENESS_DAYS["auto"]))

    # ── 统一加载入口 ──────────────────────────────────────────────────────────

    def load_series(self, series_id: str, adjust: str = "hfq") -> DataResult:
        """按标准 series_id 加载完整标准化 (date, value) 序列。

        支持的命名空间：
          - etf:<code>                 ETF 日线（默认 hfq 后复权含息，CNY）
          - idx:<code>                 全收益/宽基指数（Xalpha，按代码推断币种）
          - idxtr:<key>                20 年+ 跨市场全收益指数（显式标注 return_basis / launch_date / currency）
          - fx:<pair>                  长历史汇率序列（如 fx:usdcny，CNY_PER_USD）
          - paper:<portfolio_id>       本地纸面组合净值（var/paper_portfolios.db，CNY）
          - macro:US10Y / CN10Y / US_CN_10Y_SPREAD  中美 10Y 收益率历史（PCT）
          - gold:etf / gold:sge / gold:comex        黄金历史（CNY / CNY / USD）
          - dy:csindex:<code>[:spread_cn10y]        中证红利指数公开股息率及利差（PCT）
          - dy:wind_app:<code>                      Wind APP 手动红利股息率（manual）
          - val:legulegu:<code>:<pe|pb|pe_pct>      乐咕指数估值历史（auto）
          - val:hk_tech:<pe|pe_pct|pb|yield>        雪球蛋卷恒生科技估值快照（auto）
          - val:shiller:<cape|pe_ttm|gs10>          Shiller 官方月度数据（monthly_auto）
          - val:wind_a:<pe|pe_pct>                  万得全A除金融石油石化手动记录（manual）
          - val:choice:<code>:<pe|pb|pe_pct|pb_pct|erp> Choice 手动导出估值（manual）
          - val:danjuan:<code>:<pe|pb>              雪球蛋卷实时+10年指数估值（auto）
          - val:csindex:<code>:<pe1|pe2|dy1|dy2>    中证指数官网官方估值（auto，pe2为R-004调和PE）
        """
        cache_key = f"{series_id}|adjust={adjust}"
        if cache_key in self._mem_cache:
            return self._mem_cache[cache_key]

        sid = str(series_id or "").strip()
        if not sid or ":" not in sid:
            res = DataResult.failed(
                f"DATA_UNAVAILABLE: 非法 series_id={series_id!r}，需包含命名空间前缀（如 etf:510880）",
                source="settlement_series",
            )
            return res

        ns, rest = sid.split(":", 1)
        ns = ns.lower().strip()
        rest = rest.strip()

        try:
            if ns == "etf":
                res = self._load_etf(rest, adjust=adjust)
            elif ns == "idx":
                res = self._load_index(rest)
            elif ns == "idxtr":
                res = self._load_long_horizon_index(rest)
            elif ns == "fx":
                res = self._load_fx(rest)
            elif ns == "paper":
                res = self._load_paper_portfolio(rest)
            elif ns == "macro":
                res = self._load_macro_rate(rest)
            elif ns == "gold":
                res = self._load_gold(rest)
            elif ns == "dy":
                res = self._load_dividend_yield(rest)
            elif ns == "val":
                res = self._load_valuation(rest)
            else:
                res = DataResult.failed(
                    f"DATA_UNAVAILABLE: 不支持的 series 命名空间 {ns!r}",
                    source="settlement_series",
                )
        except Exception as exc:  # noqa: BLE001 - 数据层 fail-closed
            res = DataResult.failed(
                f"DATA_UNAVAILABLE: {type(exc).__name__}: {exc}",
                source=f"settlement_series:{ns}",
            )

        self._mem_cache[cache_key] = res
        return res

    # ── 公开 as-of 查询接口 ──────────────────────────────────────────────────

    def get_point_as_of(
        self,
        series_id: str,
        as_of: str,
        adjust: str = "hfq",
        max_staleness_days: Optional[int] = None,
    ) -> PointObservation:
        res = self.load_series(series_id, adjust=adjust)
        meta = dict(res.get("metadata") or {})
        if not res.available:
            return PointObservation(
                available=False,
                status="DATA_UNAVAILABLE",
                currency=str(res.get("currency", "UNKNOWN")),
                source=res.source,
                source_tier=str(res.get("source_tier", "auto")),
                reason=res.error or "DATA_UNAVAILABLE",
                metadata=meta,
            )
        source_tier = str(res.get("source_tier", "auto"))
        limit = (
            int(max_staleness_days)
            if max_staleness_days is not None
            else int(res.get("max_staleness_days") or self._default_staleness(source_tier))
        )
        return slice_series_as_of(
            res["df"],
            as_of=as_of,
            max_staleness_days=limit,
            currency=str(res.get("currency", "UNKNOWN")),
            source=res.source,
            source_tier=source_tier,
            metadata=meta,
        )

    def get_window_as_of(
        self,
        series_id: str,
        start_date: str,
        as_of: str,
        adjust: str = "hfq",
        max_staleness_days: Optional[int] = None,
    ) -> WindowObservation:
        if series_id.lower().startswith("paper:") and _parse_iso_date(start_date) <= _parse_iso_date(
            self.paper_frozen_at
        ):
            return WindowObservation(
                available=False,
                status="DATA_UNAVAILABLE",
                currency="CNY",
                source=f"paper_ledger:{series_id}",
                source_tier="auto",
                reason=(
                    f"DATA_UNAVAILABLE: 观察起点 {start_date} 不晚于纸面组合冻结日 "
                    f"{self.paper_frozen_at}（禁历史回填）"
                ),
            )
        res = self.load_series(series_id, adjust=adjust)
        meta = dict(res.get("metadata") or {})
        if not res.available:
            return WindowObservation(
                available=False,
                status="DATA_UNAVAILABLE",
                currency=str(res.get("currency", "UNKNOWN")),
                source=res.source,
                source_tier=str(res.get("source_tier", "auto")),
                reason=res.error or "DATA_UNAVAILABLE",
                metadata=meta,
            )
        source_tier = str(res.get("source_tier", "auto"))
        limit = (
            int(max_staleness_days)
            if max_staleness_days is not None
            else int(res.get("max_staleness_days") or self._default_staleness(source_tier))
        )
        return slice_window_as_of(
            res["df"],
            start_date=start_date,
            as_of=as_of,
            max_staleness_days=limit,
            currency=str(res.get("currency", "UNKNOWN")),
            source=res.source,
            source_tier=source_tier,
            metadata=meta,
        )

    # ── 各资产域适配实现 ─────────────────────────────────────────────────────

    def _load_etf(self, code: str, adjust: str = "hfq") -> DataResult:
        from data_access.market.etf_history import PublicEtfHistory, PublicFundTotalValue

        adj = "" if adjust in {"none", ""} else adjust
        source_label = ""
        from_cache = False
        stale_cache = False
        if adj == "cumulative_nav":
            fetcher = PublicFundTotalValue(CACHE_DIR / "etf_cumulative_nav")
            hist = fetcher.fetch(code)
            df = _validate_date_value_frame(hist.frame.rename(columns={"close": "value"}))
            source_label = f"{hist.source}({adjust})"
            from_cache = hist.from_cache
            stale_cache = hist.stale_cache
        else:
            fetcher = PublicEtfHistory(CACHE_DIR / "etf_history")
            try:
                hist = fetcher.fetch(code, adjustment=adj)
                df = _validate_date_value_frame(hist.frame.rename(columns={"close": "value"}))
                source_label = f"{hist.source}({adjust})"
                from_cache = hist.from_cache
                stale_cache = hist.stale_cache
            except Exception as primary_exc:
                if adj == "hfq":
                    # 场内后复权日线源全部不可达时，仅对 hfq 安全降级至天天基金累计净值（R-001 含息口径，如实标注来源）
                    try:
                        nav_fetcher = PublicFundTotalValue(CACHE_DIR / "etf_cumulative_nav")
                        nav_hist = nav_fetcher.fetch(code)
                        df = _validate_date_value_frame(nav_hist.frame.rename(columns={"close": "value"}))
                        source_label = f"{nav_hist.source}(hfq_fallback_cumulative_nav)"
                        from_cache = nav_hist.from_cache
                        stale_cache = nav_hist.stale_cache
                    except Exception:
                        raise primary_exc
                elif adj == "":
                    # 东财/腾讯接口均不可用时，仅对不复权价位(none)安全回退至新浪公开日线，绝不冒充后复权(hfq)
                    import akshare as ak

                    prefix = "sh" if str(code).startswith(("5", "6")) else "sz"
                    raw = ak.fund_etf_hist_sina(symbol=f"{prefix}{code}")
                    if raw is None or raw.empty:
                        raise primary_exc
                    df = _validate_date_value_frame(raw[["date", "close"]].rename(columns={"close": "value"}))
                    source_label = f"akshare.fund_etf_hist_sina({adjust})"
                else:
                    raise
        return DataResult.ok(
            {
                "df": df,
                "currency": "CNY",
                "source_tier": "auto",
                "max_staleness_days": self._default_staleness("auto"),
                "adjustment": adjust,
                "series_id": f"etf:{code}",
            },
            source=source_label,
            data_date=str(df["date"].iloc[-1].date()),
            from_cache=from_cache,
            stale_cache=stale_cache,
            is_stale=stale_cache,
        )

    def _load_index(self, code: str) -> DataResult:
        from data_access.market.index_total_return import XalphaIndexHistory

        fetcher = XalphaIndexHistory(CACHE_DIR / "index_total_return")
        hist = fetcher.fetch(code)
        df = _validate_date_value_frame(hist.frame.rename(columns={"close": "value"}))
        return DataResult.ok(
            {
                "df": df,
                "currency": _infer_index_currency(code),
                "source_tier": "auto",
                "max_staleness_days": self._default_staleness("auto"),
                "series_id": f"idx:{code}",
            },
            source=hist.source,
            data_date=str(df["date"].iloc[-1].date()),
            from_cache=hist.from_cache,
            stale_cache=hist.stale_cache,
            is_stale=hist.stale_cache,
        )

    def _load_long_horizon_index(self, key: str) -> DataResult:
        from data_access.market.long_horizon_indices import fetch_long_horizon_index

        series_id = f"idxtr:{key}"
        res = fetch_long_horizon_index(series_id)
        meta = dict(res.get("metadata") or {})
        if not res.available:
            return DataResult.failed(
                res.error or f"DATA_UNAVAILABLE: {series_id} 不可用",
                source=res.source,
                payload={
                    "currency": str(res.get("currency", "UNKNOWN")),
                    "source_tier": "auto",
                    "series_id": series_id,
                    "return_basis": res.get("return_basis"),
                    "launch_date": res.get("launch_date"),
                    "metadata": meta,
                },
            )
        df = _validate_date_value_frame(res["df"].rename(columns={"close": "value"}))
        return DataResult.ok(
            {
                "df": df,
                "currency": str(res.get("currency", "UNKNOWN")),
                "source_tier": "auto",
                "max_staleness_days": self._default_staleness("auto"),
                "series_id": str(res.get("series_id", series_id)),
                "name": res.get("name"),
                "market": res.get("market"),
                "asset_class": res.get("asset_class"),
                "return_basis": res.get("return_basis"),
                "launch_date": res.get("launch_date"),
                "start_date": res.get("start_date"),
                "end_date": res.get("end_date"),
                "notes": res.get("notes"),
                "metadata": meta,
            },
            source=res.source,
            fetched_at=res.fetched_at,
            data_date=str(df["date"].iloc[-1].date()),
            is_stale=res.is_stale,
            from_cache=res.from_cache,
            stale_cache=res.stale_cache,
        )

    def _load_fx(self, pair: str) -> DataResult:
        from data_access.market.long_horizon_indices import fetch_fx_series

        series_id = f"fx:{pair.lower()}"
        res = fetch_fx_series(series_id)
        meta = dict(res.get("metadata") or {})
        if not res.available:
            return DataResult.failed(
                res.error or f"DATA_UNAVAILABLE: {series_id} 不可用",
                source=res.source,
                payload={
                    "currency": str(res.get("currency", "UNKNOWN")),
                    "source_tier": "auto",
                    "series_id": series_id,
                    "metadata": meta,
                },
            )
        df = _validate_date_value_frame(res["df"].rename(columns={"close": "value"}))
        return DataResult.ok(
            {
                "df": df,
                "currency": str(res.get("currency", "CNY_PER_USD")),
                "source_tier": "auto",
                "max_staleness_days": self._default_staleness("auto"),
                "series_id": str(res.get("series_id", series_id)),
                "name": res.get("name"),
                "start_date": res.get("start_date"),
                "end_date": res.get("end_date"),
                "notes": res.get("notes"),
                "metadata": meta,
            },
            source=res.source,
            fetched_at=res.fetched_at,
            data_date=str(df["date"].iloc[-1].date()),
            is_stale=res.is_stale,
            from_cache=res.from_cache,
            stale_cache=res.stale_cache,
        )

    def _load_paper_portfolio(self, portfolio_id: str) -> DataResult:
        if not self.paper_db_path.exists():
            return DataResult.failed(
                f"DATA_UNAVAILABLE: 本地纸面账本 {self.paper_db_path} 尚未初始化，请先运行 scripts/update_paper_portfolios.py",
                source="paper_ledger",
                payload={"currency": "CNY", "source_tier": "auto"},
            )
        with closing(sqlite3.connect(self.paper_db_path)) as conn:
            rows = conn.execute(
                """SELECT valuation_date, nav FROM paper_valuations
                   WHERE portfolio_id = ?
                   ORDER BY valuation_date ASC""",
                (portfolio_id,),
            ).fetchall()
        if not rows:
            return DataResult.failed(
                f"DATA_UNAVAILABLE: 纸面组合 {portfolio_id} 在账本中无净值记录",
                source="paper_ledger",
                payload={"currency": "CNY", "source_tier": "auto"},
            )
        df = _validate_date_value_frame(
            pd.DataFrame(rows, columns=["date", "value"])
        )
        return DataResult.ok(
            {
                "df": df,
                "currency": "CNY",
                "source_tier": "auto",
                "max_staleness_days": self._default_staleness("auto"),
                "series_id": f"paper:{portfolio_id}",
            },
            source=f"paper_ledger:{portfolio_id}",
            data_date=str(df["date"].iloc[-1].date()),
        )

    def _fetch_bond_zh_us_history_frame(self) -> pd.DataFrame:
        cache = CachedSeries(
            self.cache_dir / "bond_rates",
            max_cache_age_days=1,
            source="akshare bond_zh_us_rate",
            read_csv_kwargs={"parse_dates": ["date"]},
        )

        def _fetch() -> pd.DataFrame:
            import akshare as ak

            raw = ak.bond_zh_us_rate()
            if raw is None or raw.empty:
                raise ValueError("bond_zh_us_rate returned empty")
            out = pd.DataFrame(
                {
                    "date": pd.to_datetime(raw["日期"], errors="coerce"),
                    "US10Y": pd.to_numeric(raw.get("美国国债收益率10年"), errors="coerce"),
                    "CN10Y": pd.to_numeric(raw.get("中国国债收益率10年"), errors="coerce"),
                }
            ).dropna(subset=["date"])
            out = out.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
            return out

        def _validate(frame: pd.DataFrame) -> pd.DataFrame:
            clean = frame.copy()
            clean["date"] = pd.to_datetime(clean["date"], errors="coerce")
            for col in ("US10Y", "CN10Y"):
                clean[col] = pd.to_numeric(clean[col], errors="coerce")
            clean = clean.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
            if clean.empty:
                raise ValueError("bond history empty")
            return clean

        entry = cache.get("cn_us_10y", fetch=_fetch, validate=_validate)
        return entry.frame

    def _load_macro_rate(self, series_name: str) -> DataResult:
        key = series_name.upper().strip()
        if key.startswith("FRED:") or key in {"DFII10", "T10YIE", "FEDFUNDS", "CPIAUCSL", "UNRATE"}:
            from data_access.market.fred_macro import FRED_SERIES_META, fetch_fred_series

            fred_id = key.split(":", 1)[1].strip() if key.startswith("FRED:") else key
            res = fetch_fred_series(fred_id)
            if not res.available:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: {res.error}",
                    source=res.source,
                    payload={"currency": "PCT", "source_tier": "auto"},
                )
            meta = FRED_SERIES_META.get(fred_id, {})
            tier = "monthly_auto" if meta.get("frequency") == "monthly" else "auto"
            df = _validate_date_value_frame(res["df"][["date", "value"]])
            return DataResult.ok(
                {
                    "df": df,
                    "currency": str(meta.get("unit") or "PCT"),
                    "source_tier": tier,
                    "max_staleness_days": self._default_staleness(tier),
                    "series_id": f"macro:{key}",
                },
                source=res.source,
                data_date=str(df["date"].iloc[-1].date()),
                is_stale=res.is_stale,
                from_cache=res.from_cache,
                stale_cache=res.stale_cache,
            )

        if key == "DGS10":
            key = "US10Y"
        if key not in {"US10Y", "CN10Y", "US_CN_10Y_SPREAD"}:
            return DataResult.failed(
                f"DATA_UNAVAILABLE: 不支持的宏观利率序列 macro:{series_name}",
                source="akshare bond_zh_us_rate",
                payload={"currency": "PCT", "source_tier": "auto"},
            )
        frame = self._fetch_bond_zh_us_history_frame()
        if key == "US_CN_10Y_SPREAD":
            sub = frame.dropna(subset=["US10Y", "CN10Y"]).copy()
            sub["value"] = sub["US10Y"] - sub["CN10Y"]
            df = _validate_date_value_frame(sub[["date", "value"]])
        else:
            df = _validate_date_value_frame(frame[["date", key]].rename(columns={key: "value"}))
        return DataResult.ok(
            {
                "df": df,
                "currency": "PCT",
                "source_tier": "auto",
                "max_staleness_days": self._default_staleness("auto"),
                "series_id": f"macro:{key}",
            },
            source="akshare bond_zh_us_rate",
            data_date=str(df["date"].iloc[-1].date()),
        )

    def _load_gold(self, kind: str) -> DataResult:
        k = kind.lower().strip()
        if k in {"etf", "518880"}:
            return self._load_etf("518880", adjust="hfq")
        if k not in {"sge", "comex"}:
            return DataResult.failed(
                f"DATA_UNAVAILABLE: 不支持的黄金序列 gold:{kind}（支持 etf / sge / comex）",
                source="gold_series",
            )
        cache = CachedSeries(
            self.cache_dir / "gold",
            max_cache_age_days=1,
            source=f"akshare gold:{k}",
            read_csv_kwargs={"parse_dates": ["date"]},
        )

        def _fetch() -> pd.DataFrame:
            import akshare as ak

            if k == "sge":
                raw = ak.spot_golden_benchmark_sge()
                date_col = "交易时间" if "交易时间" in raw.columns else ("日期" if "日期" in raw.columns else raw.columns[0])
                val_col = "晚盘价" if "晚盘价" in raw.columns else ("收盘价" if "收盘价" in raw.columns else raw.columns[-1])
                return _validate_date_value_frame(
                    pd.DataFrame({"date": raw[date_col], "value": raw[val_col]})
                )
            for sym in ("GC", "黄金", "COMEX黄金"):
                try:
                    raw = ak.futures_foreign_hist(symbol=sym)
                    if raw is not None and not raw.empty:
                        dcol = "date" if "date" in raw.columns else "日期"
                        vcol = "close" if "close" in raw.columns else "收盘价"
                        return _validate_date_value_frame(
                            pd.DataFrame({"date": raw[dcol], "value": raw[vcol]})
                        )
                except Exception:
                    continue
            raise ValueError("COMEX gold history unavailable")

        entry = cache.get(k, fetch=_fetch, validate=_validate_date_value_frame)
        currency = "CNY" if k == "sge" else "USD"
        return DataResult.ok(
            {
                "df": entry.frame,
                "currency": currency,
                "source_tier": "auto",
                "max_staleness_days": self._default_staleness("auto"),
                "series_id": f"gold:{k}",
            },
            source=entry.source,
            data_date=str(entry.frame["date"].iloc[-1].date()),
            from_cache=entry.from_cache,
            stale_cache=entry.stale_cache,
        )

    def _load_dividend_yield(self, rest: str) -> DataResult:
        parts = [p.strip() for p in rest.split(":")]
        if len(parts) < 2:
            return DataResult.failed(
                f"DATA_UNAVAILABLE: 非法股息率序列 dy:{rest}",
                source="dividend_yield",
            )
        provider = parts[0].lower()
        raw_code = parts[1]
        is_spread = len(parts) >= 3 and parts[2].lower() == "spread_cn10y"

        if provider == "wind_app":
            from data_access.dividend.wind_app import load_wind_app_data

            wind_data = load_wind_app_data()
            matched = None
            for k, v in wind_data.items():
                if k.lower() == raw_code.lower():
                    matched = v
                    break
            if not matched:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: wind_app_recorded_data 未找到指数 {raw_code}",
                    source="wind_app_manual",
                    payload={"currency": "PCT", "source_tier": "manual"},
                )
            dy_info = (matched.get("valuation_data") or {}).get("dividend_yield") or {}
            dy_val = dy_info.get("value")
            rec_date = matched.get("record_date") or matched.get("date") or matched.get("updated_at")
            if dy_val is None or not rec_date:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: wind_app 指数 {raw_code} 缺少股息率或记录日期",
                    source="wind_app_manual",
                    payload={"currency": "PCT", "source_tier": "manual"},
                )
            df = _validate_date_value_frame(
                pd.DataFrame([{"date": str(rec_date)[:10], "value": float(dy_val)}])
            )
            if is_spread:
                cn_res = self._load_macro_rate("CN10Y")
                if not cn_res.available:
                    return DataResult.failed(
                        f"DATA_UNAVAILABLE: 计算利差需 CN10Y，但 {cn_res.error}",
                        source="wind_app_manual",
                    )
                cn_pt = slice_series_as_of(
                    cn_res["df"],
                    str(df["date"].iloc[-1].date()),
                    max_staleness_days=10,
                    currency="PCT",
                    source=cn_res.source,
                    source_tier="auto",
                )
                if not cn_pt.available or cn_pt.value is None:
                    return DataResult.failed(
                        f"DATA_UNAVAILABLE: CN10Y 在 {df['date'].iloc[-1].date()} 不可用",
                        source="wind_app_manual",
                    )
                df["value"] = df["value"] - cn_pt.value
            return DataResult.ok(
                {
                    "df": df,
                    "currency": "PCT",
                    "source_tier": "manual",
                    "max_staleness_days": self._default_staleness("manual"),
                    "series_id": f"dy:{rest}",
                },
                source=f"wind_app_manual:{raw_code}",
                data_date=str(df["date"].iloc[-1].date()),
            )

        if provider != "csindex":
            return DataResult.failed(
                f"DATA_UNAVAILABLE: 不支持的股息率源 dy:{provider}（支持 csindex / wind_app）",
                source="dividend_yield",
            )

        index_code = CSINDEX_DIVIDEND_ALIASES.get(raw_code.lower(), raw_code)
        cache = CachedSeries(
            self.cache_dir / "csindex_dy",
            max_cache_age_days=1,
            source=f"akshare stock_zh_index_value_csindex({index_code})",
            read_csv_kwargs={"parse_dates": ["date"]},
        )

        def _fetch() -> pd.DataFrame:
            import akshare as ak

            raw = ak.stock_zh_index_value_csindex(symbol=index_code)
            if raw is None or raw.empty:
                raise ValueError(f"csindex value empty for {index_code}")
            date_col = "日期" if "日期" in raw.columns else raw.columns[0]
            dy_col = None
            for candidate in ("股息率1", "股息率2", "股息率"):
                if candidate in raw.columns:
                    dy_col = candidate
                    break
            if dy_col is None:
                raise ValueError(f"csindex response missing dividend yield column: {list(raw.columns)}")
            return _validate_date_value_frame(
                pd.DataFrame({"date": raw[date_col], "value": raw[dy_col]})
            )

        entry = cache.get(index_code, fetch=_fetch, validate=_validate_date_value_frame)
        df = entry.frame.copy()
        source = entry.source
        if is_spread:
            cn_res = self._load_macro_rate("CN10Y")
            if not cn_res.available:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: 计算股债利差需 CN10Y，但 {cn_res.error}",
                    source=source,
                )
            cn_df = cn_res["df"].rename(columns={"value": "cn10y"}).sort_values("date")
            merged = pd.merge_asof(
                df.sort_values("date"),
                cn_df,
                on="date",
                direction="backward",
                tolerance=pd.Timedelta(days=10),
            ).dropna(subset=["cn10y"])
            if merged.empty:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: {index_code} 股息率与 CN10Y 无法对齐",
                    source=source,
                )
            merged["value"] = merged["value"] - merged["cn10y"]
            df = _validate_date_value_frame(merged[["date", "value"]])
            source = f"{source} - CN10Y"

        return DataResult.ok(
            {
                "df": df,
                "currency": "PCT",
                "source_tier": "auto",
                "max_staleness_days": self._default_staleness("auto"),
                "series_id": f"dy:{rest}",
            },
            source=source,
            data_date=str(df["date"].iloc[-1].date()),
            from_cache=entry.from_cache,
            stale_cache=entry.stale_cache,
        )

    def _load_valuation(self, rest: str) -> DataResult:
        parts = [p.strip() for p in rest.split(":")]
        if len(parts) < 2:
            return DataResult.failed(f"DATA_UNAVAILABLE: 非法估值序列 val:{rest}", source="valuation")
        provider = parts[0].lower()

        if provider == "legulegu" and len(parts) >= 3:
            from data_access.market.legulegu_history import LeguleguValuationHistory

            raw_code, field = parts[1], parts[2].lower()
            index_code = LEGULEGU_INDEX_ALIASES.get(raw_code.lower(), raw_code)
            fetcher = LeguleguValuationHistory(CACHE_DIR / "legulegu_valuation")
            hist = fetcher.fetch(index_code)
            frame = hist.frame.copy().sort_values("date").reset_index(drop=True)
            if field in {"pe", "pb"}:
                df = _validate_date_value_frame(frame[["date", field]].rename(columns={field: "value"}))
                currency = "RATIO"
            elif field in {"pe_pct", "pb_pct"}:
                base_col = "pe" if field == "pe_pct" else "pb"
                # 严格因果滚动 10 年（2520 交易日）分位，样本不足 250 日置 NaN
                vals = frame[base_col].astype(float)
                pcts = []
                for idx in range(len(vals)):
                    cur = vals.iloc[idx]
                    if pd.isna(cur):
                        pcts.append(float("nan"))
                        continue
                    win = vals.iloc[max(0, idx - 2519) : idx + 1].dropna()
                    pcts.append(float((win <= cur).mean() * 100.0) if len(win) >= 250 else float("nan"))
                df = _validate_date_value_frame(pd.DataFrame({"date": frame["date"], "value": pcts}))
                currency = "PCT"
            else:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: legulegu 不支持字段 {field}",
                    source="legulegu",
                )
            return DataResult.ok(
                {
                    "df": df,
                    "currency": currency,
                    "source_tier": "auto",
                    "max_staleness_days": self._default_staleness("auto"),
                    "series_id": f"val:{rest}",
                },
                source=f"{hist.source}({index_code}:{field})",
                data_date=str(df["date"].iloc[-1].date()),
            )

        if provider == "hk_tech":
            from data_access.market.hk_tech_valuation import fetch_hk_tech_valuation

            field = parts[1].lower()
            snap = fetch_hk_tech_valuation()
            if snap.get("error") or not snap.get("date"):
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: 恒生科技估值获取失败 ({snap.get('error')})",
                    source="danjuan_hk_tech",
                )
            mapping = {
                "pe": ("pe", "RATIO", 1.0),
                "pb": ("pb", "RATIO", 1.0),
                "pe_pct": ("pe_percentile", "PCT", 100.0),
                "pb_pct": ("pb_percentile", "PCT", 100.0),
                "yield": ("yield", "PCT", 1.0),
            }
            if field not in mapping:
                return DataResult.failed(f"DATA_UNAVAILABLE: hk_tech 不支持字段 {field}", source="danjuan_hk_tech")
            src_key, currency, scale = mapping[field]
            val = snap.get(src_key)
            if val is None:
                return DataResult.failed(f"DATA_UNAVAILABLE: hk_tech 缺少字段 {src_key}", source="danjuan_hk_tech")
            df = _validate_date_value_frame(
                pd.DataFrame([{"date": snap["date"], "value": float(val) * scale}])
            )
            return DataResult.ok(
                {
                    "df": df,
                    "currency": currency,
                    "source_tier": "auto",
                    "max_staleness_days": self._default_staleness("auto"),
                    "series_id": f"val:{rest}",
                },
                source=f"danjuan_hk_tech:{field}",
                data_date=str(df["date"].iloc[-1].date()),
            )

        if provider == "shiller":
            from data_access.market.shiller_api import fetch_shiller_stock_data

            field = parts[1].lower()
            if field not in {"cape", "tr_cape", "pe_ttm", "gs10"}:
                return DataResult.failed(f"DATA_UNAVAILABLE: shiller 不支持字段 {field}", source="shiller")
            raw = fetch_shiller_stock_data()
            if raw.get("error") or not raw.get("data"):
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: Shiller 数据失败 ({raw.get('error')})",
                    source="shiller",
                )
            rows = [
                {"date": item.get("date"), "value": item.get(field)}
                for item in raw["data"]
                if item.get("date") and item.get(field) is not None
            ]
            df = _validate_date_value_frame(pd.DataFrame(rows))
            return DataResult.ok(
                {
                    "df": df,
                    "currency": "PCT" if field == "gs10" else "RATIO",
                    "source_tier": "monthly_auto",
                    "max_staleness_days": self._default_staleness("monthly_auto"),
                    "series_id": f"val:{rest}",
                },
                source=f"shillerdata.com:{field}",
                data_date=str(df["date"].iloc[-1].date()),
            )

        if provider == "wind_a":
            from data_access.market.valuation import _load_wa_pe_csv

            field = parts[1].lower()
            rows, *_ = _load_wa_pe_csv()
            if not rows:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: {DATA_DIR / 'wind_a_ex_fin_oil_pe.csv'} 无数据",
                    source="wind_a_manual",
                    payload={"currency": "PCT", "source_tier": "manual"},
                )
            col = "pe" if field == "pe" else ("max分位" if field == "pe_pct" else None)
            if col is None:
                return DataResult.failed(f"DATA_UNAVAILABLE: wind_a 不支持字段 {field}", source="wind_a_manual")
            df = _validate_date_value_frame(
                pd.DataFrame([{"date": r.get("date"), "value": r.get(col)} for r in rows])
            )
            return DataResult.ok(
                {
                    "df": df,
                    "currency": "RATIO" if field == "pe" else "PCT",
                    "source_tier": "manual",
                    "max_staleness_days": self._default_staleness("manual"),
                    "series_id": f"val:{rest}",
                },
                source="wind_a_ex_fin_oil_pe.csv(manual)",
                data_date=str(df["date"].iloc[-1].date()),
            )

        if provider == "choice" and len(parts) >= 3:
            from data_access.market.choice_valuation import fetch_choice_valuation_history

            index_code, field = parts[1], parts[2].lower()
            col_map = {
                "pe": ("pe", "RATIO"),
                "pb": ("pb", "RATIO"),
                "pe_pct": ("pe_percentile", "PCT"),
                "pb_pct": ("pb_percentile", "PCT"),
                "erp": ("erp", "PCT"),
            }
            if field not in col_map:
                return DataResult.failed(f"DATA_UNAVAILABLE: choice 不支持字段 {field}", source="choice_manual")
            res = fetch_choice_valuation_history(index_code)
            if not res.available:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: {res.error}",
                    source=res.source,
                    payload={"currency": col_map[field][1], "source_tier": "manual"},
                )
            col_name, currency = col_map[field]
            df = _validate_date_value_frame(res["df"][["date", col_name]].rename(columns={col_name: "value"}))
            return DataResult.ok(
                {
                    "df": df,
                    "currency": currency,
                    "source_tier": "manual",
                    "max_staleness_days": self._default_staleness("manual"),
                    "series_id": f"val:{rest}",
                },
                source=f"choice_manual:{index_code}:{field}",
                data_date=str(df["date"].iloc[-1].date()),
            )

        if provider == "danjuan" and len(parts) >= 3:
            from data_access.market.live_valuation import fetch_danjuan_valuation_history

            index_code, field = parts[1], parts[2].lower()
            if field not in {"pe", "pb"}:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: danjuan 历史序列仅支持 pe/pb，收到 {field}",
                    source="danjuan_valuation_history",
                )
            res = fetch_danjuan_valuation_history(index_code)
            if not res.available:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: {res.error}",
                    source=res.source,
                    payload={"currency": "RATIO", "source_tier": "auto"},
                )
            df = _validate_date_value_frame(res["df"][["date", field]].rename(columns={field: "value"}))
            return DataResult.ok(
                {
                    "df": df,
                    "currency": "RATIO",
                    "source_tier": "auto",
                    "max_staleness_days": self._default_staleness("auto"),
                    "series_id": f"val:{rest}",
                },
                source=f"danjuan_valuation_history:{res['index_code']}:{field}",
                data_date=str(df["date"].iloc[-1].date()),
                is_stale=res.is_stale,
                from_cache=res.from_cache,
                stale_cache=res.stale_cache,
            )

        if provider == "csindex" and len(parts) >= 3:
            from data_access.market.live_valuation import fetch_csindex_official_valuation

            index_code, field = parts[1], parts[2].lower()
            col_map = {
                "pe1": ("pe1", "RATIO"),
                "pe2": ("pe2", "RATIO"),
                "dy1": ("dividend_yield1", "PCT"),
                "dy2": ("dividend_yield2", "PCT"),
            }
            if field not in col_map:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: csindex 官方估值仅支持 pe1/pe2/dy1/dy2，收到 {field}",
                    source="csindex_official_valuation",
                )
            res = fetch_csindex_official_valuation(index_code)
            if not res.available:
                return DataResult.failed(
                    f"DATA_UNAVAILABLE: {res.error}",
                    source=res.source,
                    payload={"currency": col_map[field][1], "source_tier": "auto"},
                )
            col_name, currency = col_map[field]
            df = _validate_date_value_frame(res["df"][["date", col_name]].rename(columns={col_name: "value"}))
            return DataResult.ok(
                {
                    "df": df,
                    "currency": currency,
                    "source_tier": "auto",
                    "max_staleness_days": self._default_staleness("auto"),
                    "series_id": f"val:{rest}",
                },
                source=f"csindex_official_valuation:{res['index_code']}:{field}",
                data_date=str(df["date"].iloc[-1].date()),
                is_stale=res.is_stale,
                from_cache=res.from_cache,
                stale_cache=res.stale_cache,
            )

        return DataResult.failed(f"DATA_UNAVAILABLE: 不支持的估值源 val:{rest}", source="valuation")


def fetch_settlement_series(
    series_id: str,
    adjust: str = "hfq",
    *,
    paper_db_path: Optional[Path] = None,
    staleness_policy: Optional[Dict[str, int]] = None,
) -> DataResult:
    """模块级统一取数入口（严格遵循 data_access DataResult 契约）。"""
    provider = SettlementSeriesProvider(
        paper_db_path=paper_db_path,
        staleness_policy=staleness_policy,
    )
    return provider.load_series(series_id, adjust=adjust)

