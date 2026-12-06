import contextlib
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd


@dataclass(frozen=True)
class IndexHistoryResult:
    frame: pd.DataFrame
    source: str
    fetched_at: str
    from_cache: bool
    stale_cache: bool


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

    def _paths(self, code: str):
        folder = self.cache_dir / _safe_code(code)
        return folder, folder / "history.csv", folder / "metadata.json"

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

    def _load_cache(self, code: str) -> Optional[pd.DataFrame]:
        _, history_path, _ = self._paths(code)
        if not history_path.exists():
            return None
        return self._validate(pd.read_csv(history_path))

    def _cache_is_fresh(self, code: str) -> bool:
        _, history_path, _ = self._paths(code)
        if not history_path.exists():
            return False
        age = datetime.now(timezone.utc).timestamp() - history_path.stat().st_mtime
        return age <= self.max_cache_age_days * 86400

    def _fetch(self, code: str, start: str) -> pd.DataFrame:
        import xalpha as xa

        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            frame = xa.get_daily(code, start=start)
        if frame is None or frame.empty:
            raise ValueError("no index history for {}".format(code))
        return self._validate(frame)

    def fetch(self, code: str, start: str = "20050101", force: bool = False) -> IndexHistoryResult:
        fetched_at = datetime.now(timezone.utc).isoformat()
        cached = self._load_cache(code)
        if not force and cached is not None and self._cache_is_fresh(code):
            return IndexHistoryResult(cached, self.SOURCE, fetched_at, True, False)
        try:
            frame = self._fetch(code, start)
        except Exception:
            if cached is None:
                raise
            return IndexHistoryResult(cached, self.SOURCE, fetched_at, True, True)

        folder, history_path, metadata_path = self._paths(code)
        folder.mkdir(parents=True, exist_ok=True)
        frame.to_csv(history_path, index=False)
        metadata_path.write_text(
            json.dumps(
                {
                    "code": code,
                    "source": self.SOURCE,
                    "fetched_at": fetched_at,
                    "rows": len(frame),
                    "start": str(frame.iloc[0]["date"].date()),
                    "end": str(frame.iloc[-1]["date"].date()),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return IndexHistoryResult(frame, self.SOURCE, fetched_at, False, False)
