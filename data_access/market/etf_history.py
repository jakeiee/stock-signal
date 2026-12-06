import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import pandas as pd
import requests

from data_access.cache import CachedSeries


@dataclass(frozen=True)
class EtfHistoryResult:
    frame: pd.DataFrame
    source: str
    fetched_at: str
    from_cache: bool
    stale_cache: bool
    adjustment: str

    def to_result(self):
        """转换为数据层统一契约 DataResult。"""
        from data_access.contracts import DataResult

        return DataResult.ok(
            {"df": self.frame, "adjustment": self.adjustment},
            source=self.source,
            fetched_at=self.fetched_at,
            from_cache=self.from_cache,
            stale_cache=self.stale_cache,
            is_stale=self.stale_cache,
            data_date=str(pd.to_datetime(self.frame["date"].iloc[-1]).date())
            if len(self.frame)
            else None,
        )


def _safe_symbol(symbol: str) -> str:
    value = re.sub(r"[^0-9A-Za-z_.-]", "_", symbol)
    if not value:
        raise ValueError("symbol is empty")
    return value


class PublicEtfHistory:
    SOURCE = "AkShare fund_etf_hist_em / Eastmoney"

    def __init__(self, cache_dir: Path, max_cache_age_days: int = 1):
        self.cache_dir = Path(cache_dir)
        self.max_cache_age_days = max_cache_age_days
        self._cache = CachedSeries(self.cache_dir, max_cache_age_days, self.SOURCE)

    def _key(self, symbol: str, adjustment: str):
        return ("{}_{}".format(_safe_symbol(symbol), adjustment),)

    def _paths(self, symbol: str, adjustment: str):
        return self._cache.paths(*self._key(symbol, adjustment))

    def _load_cache(self, symbol: str, adjustment: str) -> Optional[pd.DataFrame]:
        return self._cache.load(*self._key(symbol, adjustment), validate=self._validate)

    def _cache_is_fresh(self, symbol: str, adjustment: str) -> bool:
        return self._cache.is_fresh(*self._key(symbol, adjustment))

    @staticmethod
    def _validate(frame: pd.DataFrame) -> pd.DataFrame:
        required = {"date", "close"}
        missing = required.difference(frame.columns)
        if missing:
            raise ValueError("ETF history missing: " + ", ".join(sorted(missing)))
        clean = frame[["date", "close"]].copy()
        clean["date"] = pd.to_datetime(clean["date"], errors="raise")
        clean["close"] = pd.to_numeric(clean["close"], errors="coerce")
        clean = clean.dropna().loc[lambda value: value["close"] > 0]
        clean = clean.sort_values("date").drop_duplicates("date", keep="last")
        if len(clean) < 2:
            raise ValueError("ETF history has fewer than two valid observations")
        return clean.reset_index(drop=True)

    def _fetch(self, symbol: str, adjustment: str) -> pd.DataFrame:
        import akshare as ak

        raw = ak.fund_etf_hist_em(
            symbol=symbol,
            period="daily",
            start_date="20050101",
            end_date=datetime.now().strftime("%Y%m%d"),
            adjust=adjustment,
        )
        if raw is None or raw.empty:
            raise ValueError("no ETF history for {}".format(symbol))
        if "日期" not in raw.columns or "收盘" not in raw.columns:
            raise ValueError("upstream ETF fields changed")
        return self._validate(raw.rename(columns={"日期": "date", "收盘": "close"}))

    def fetch(
        self,
        symbol: str,
        adjustment: str = "hfq",
        force: bool = False,
    ) -> EtfHistoryResult:
        if adjustment not in {"", "qfq", "hfq"}:
            raise ValueError("adjustment must be empty, qfq, or hfq")
        entry = self._cache.get(
            *self._key(symbol, adjustment),
            fetch=lambda: self._fetch(symbol, adjustment),
            validate=self._validate,
            force=force,
            metadata={"symbol": symbol, "adjustment": adjustment},
        )
        return EtfHistoryResult(
            frame=entry.frame,
            source=entry.source,
            fetched_at=entry.fetched_at,
            from_cache=entry.from_cache,
            stale_cache=entry.stale_cache,
            adjustment=adjustment,
        )


class PublicFundTotalValue:
    SOURCE = "Eastmoney fund cumulative NAV"

    def __init__(self, cache_dir: Path, max_cache_age_days: int = 1):
        self.cache_dir = Path(cache_dir)
        self.max_cache_age_days = max_cache_age_days
        self._cache = CachedSeries(self.cache_dir, max_cache_age_days, self.SOURCE)

    def _key(self, symbol: str):
        return (_safe_symbol(symbol),)

    def _paths(self, symbol: str):
        return self._cache.paths(*self._key(symbol))

    def _load_cache(self, symbol: str) -> Optional[pd.DataFrame]:
        return self._cache.load(
            *self._key(symbol), validate=PublicEtfHistory._validate
        )

    def _cache_is_fresh(self, symbol: str) -> bool:
        return self._cache.is_fresh(*self._key(symbol))

    @staticmethod
    def _parse_payload(text: str) -> pd.DataFrame:
        match = re.search(r"Data_ACWorthTrend = ([^;]*);", text)
        if not match:
            raise ValueError("cumulative NAV field not found")
        rows = json.loads(match.group(1))
        valid = [
            item
            for item in rows
            if isinstance(item, list)
            and len(item) >= 2
            and isinstance(item[0], (int, float))
            and isinstance(item[1], (int, float))
            and item[1] > 0
        ]
        if len(valid) < 2:
            raise ValueError("cumulative NAV has fewer than two valid observations")
        dates = pd.to_datetime(
            [item[0] for item in valid], unit="ms", utc=True
        ).tz_convert("Asia/Shanghai").tz_localize(None)
        return PublicEtfHistory._validate(
            pd.DataFrame(
                {"date": dates, "close": [float(item[1]) for item in valid]}
            )
        )

    def _fetch(self, symbol: str) -> pd.DataFrame:
        url = "https://fund.eastmoney.com/pingzhongdata/{}.js".format(symbol)
        response = requests.get(
            url,
            timeout=30,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
        return self._parse_payload(response.text)

    def fetch(self, symbol: str, force: bool = False) -> EtfHistoryResult:
        entry = self._cache.get(
            *self._key(symbol),
            fetch=lambda: self._fetch(symbol),
            validate=PublicEtfHistory._validate,
            force=force,
            metadata={"symbol": symbol, "adjustment": "cumulative_nav"},
        )
        return EtfHistoryResult(
            frame=entry.frame,
            source=entry.source,
            fetched_at=entry.fetched_at,
            from_cache=entry.from_cache,
            stale_cache=entry.stale_cache,
            adjustment="cumulative_nav",
        )
