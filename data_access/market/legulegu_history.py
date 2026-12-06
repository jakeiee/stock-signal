import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import pandas as pd
import requests

from data_access.cache import CachedSeries


@dataclass(frozen=True)
class ValuationHistoryResult:
    frame: pd.DataFrame
    source: str
    fetched_at: str
    from_cache: bool
    stale_cache: bool

    def to_result(self):
        """转换为数据层统一契约 DataResult。"""
        from data_access.contracts import DataResult

        return DataResult.ok(
            {"df": self.frame},
            source=self.source,
            fetched_at=self.fetched_at,
            from_cache=self.from_cache,
            stale_cache=self.stale_cache,
            is_stale=self.stale_cache,
            data_date=str(pd.to_datetime(self.frame["date"].iloc[-1]).date())
            if len(self.frame)
            else None,
        )


def _safe_code(index_code: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]", "_", index_code)
    if not value:
        raise ValueError("index_code is empty")
    return value


class LeguleguValuationHistory:
    SOURCE = "https://legulegu.com/api/stockdata"

    def __init__(self, cache_dir: Path, max_cache_age_days: int = 7):
        self.cache_dir = Path(cache_dir)
        self.max_cache_age_days = max_cache_age_days
        self._cache = CachedSeries(
            self.cache_dir,
            max_cache_age_days,
            self.SOURCE,
            read_csv_kwargs={"parse_dates": ["date"]},
        )

    def _key(self, index_code: str):
        return (_safe_code(index_code),)

    def _paths(self, index_code: str):
        return self._cache.paths(*self._key(index_code))

    def _load_cache(self, index_code: str) -> Optional[pd.DataFrame]:
        return self._cache.load(*self._key(index_code), validate=self._validate)

    def _cache_is_fresh(self, index_code: str) -> bool:
        return self._cache.is_fresh(*self._key(index_code))

    @staticmethod
    def _token() -> str:
        from akshare.stock_feature.stock_a_pe_and_pb import hash_code, py_mini_racer

        runtime = py_mini_racer.MiniRacer()
        runtime.eval(hash_code)
        return runtime.call("hex", datetime.now().date().isoformat()).lower()

    def _fetch_endpoint(self, endpoint: str, index_code: str):
        from akshare.stock_feature.stock_a_pe_and_pb import get_cookie_csrf

        url = "{}/{}".format(self.SOURCE, endpoint)
        response = requests.get(
            url,
            params={"token": self._token(), "indexCode": index_code},
            timeout=30,
            **get_cookie_csrf(url="https://legulegu.com/stockdata/sz50-ttm-lyr"),
        )
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("data", [])
        if not isinstance(rows, list) or not rows:
            raise ValueError("no valuation history for {}".format(index_code))
        return rows

    @staticmethod
    def _validate(frame: pd.DataFrame) -> pd.DataFrame:
        required = {"date", "close", "pe", "pb"}
        missing = required.difference(frame.columns)
        if missing:
            raise ValueError("valuation history missing: " + ", ".join(sorted(missing)))
        clean = frame[["date", "close", "pe", "pb"]].copy()
        clean["date"] = pd.to_datetime(clean["date"], errors="raise")
        for column in ["close", "pe", "pb"]:
            clean[column] = pd.to_numeric(clean[column], errors="coerce")
        clean = clean.sort_values("date").drop_duplicates("date", keep="last")
        clean = clean.dropna(subset=["close"])
        if clean.empty:
            raise ValueError("valuation history has no valid prices")
        return clean.reset_index(drop=True)

    def _fetch(self, index_code: str) -> pd.DataFrame:
        pe_rows = self._fetch_endpoint("index-basic-pe", index_code)
        pb_rows = self._fetch_endpoint("index-basic-pb", index_code)
        pe = pd.DataFrame(pe_rows)
        pb = pd.DataFrame(pb_rows)
        required_pe = {"date", "close", "addTtmPe"}
        required_pb = {"date", "addPb"}
        if not required_pe.issubset(pe.columns) or not required_pb.issubset(pb.columns):
            raise ValueError("upstream valuation fields changed")
        frame = pe[["date", "close", "addTtmPe"]].merge(
            pb[["date", "addPb"]], on="date", how="inner"
        )
        frame = frame.rename(columns={"addTtmPe": "pe", "addPb": "pb"})
        return self._validate(frame)

    def fetch(self, index_code: str, force: bool = False) -> ValuationHistoryResult:
        entry = self._cache.get(
            *self._key(index_code),
            fetch=lambda: self._fetch(index_code),
            validate=self._validate,
            force=force,
            metadata={"index_code": index_code},
        )
        return ValuationHistoryResult(
            frame=entry.frame,
            source=entry.source,
            fetched_at=entry.fetched_at,
            from_cache=entry.from_cache,
            stale_cache=entry.stale_cache,
        )
