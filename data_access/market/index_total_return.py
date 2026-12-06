import contextlib
import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pandas as pd

from data_access.cache import CachedSeries


@dataclass(frozen=True)
class IndexHistoryResult:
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


def _safe_code(code: str) -> str:
    value = re.sub(r"[^0-9A-Za-z_.-]", "_", code)
    if not value:
        raise ValueError("index code is empty")
    return value


class XalphaIndexHistory:
    SOURCE = "xalpha index history"

    def __init__(self, cache_dir: Path, max_cache_age_days: int = 1):
        self.cache_dir = Path(cache_dir)
        self.max_cache_age_days = max_cache_age_days
        self._cache = CachedSeries(self.cache_dir, max_cache_age_days, self.SOURCE)

    def _key(self, code: str):
        return (_safe_code(code),)

    def _paths(self, code: str):
        return self._cache.paths(*self._key(code))

    def _load_cache(self, code: str) -> Optional[pd.DataFrame]:
        return self._cache.load(*self._key(code), validate=self._validate)

    def _cache_is_fresh(self, code: str) -> bool:
        return self._cache.is_fresh(*self._key(code))

    @staticmethod
    def _validate(frame: pd.DataFrame) -> pd.DataFrame:
        required = {"date", "close"}
        missing = required.difference(frame.columns)
        if missing:
            raise ValueError("index history missing: " + ", ".join(sorted(missing)))
        clean = frame[["date", "close"]].copy()
        clean["date"] = pd.to_datetime(clean["date"], errors="raise")
        clean["close"] = pd.to_numeric(clean["close"], errors="coerce")
        clean = clean.dropna().loc[lambda value: value["close"] > 0]
        clean = clean.sort_values("date").drop_duplicates("date", keep="last")
        if len(clean) < 2:
            raise ValueError("index history has fewer than two valid observations")
        return clean.reset_index(drop=True)

    def _fetch(self, code: str, start: str) -> pd.DataFrame:
        import xalpha as xa

        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            frame = xa.get_daily(code, start=start)
        if frame is None or frame.empty:
            raise ValueError("no index history for {}".format(code))
        return self._validate(frame)

    def fetch(self, code: str, start: str = "20050101", force: bool = False) -> IndexHistoryResult:
        entry = self._cache.get(
            *self._key(code),
            fetch=lambda: self._fetch(code, start),
            validate=self._validate,
            force=force,
            metadata={"code": code},
        )
        return IndexHistoryResult(
            frame=entry.frame,
            source=entry.source,
            fetched_at=entry.fetched_at,
            from_cache=entry.from_cache,
            stale_cache=entry.stale_cache,
        )
