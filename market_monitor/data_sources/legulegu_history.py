import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
import requests


@dataclass(frozen=True)
class ValuationHistoryResult:
    frame: pd.DataFrame
    source: str
    fetched_at: str
    from_cache: bool
    stale_cache: bool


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

    def _paths(self, index_code: str):
        folder = self.cache_dir / _safe_code(index_code)
        return folder, folder / "history.csv", folder / "metadata.json"

    def _load_cache(self, index_code: str) -> Optional[pd.DataFrame]:
        _, history_path, _ = self._paths(index_code)
        if not history_path.exists():
            return None
        frame = pd.read_csv(history_path, parse_dates=["date"])
        return self._validate(frame)

    def _cache_is_fresh(self, index_code: str) -> bool:
        _, history_path, _ = self._paths(index_code)
        if not history_path.exists():
            return False
        age = datetime.now(timezone.utc).timestamp() - history_path.stat().st_mtime
        return age <= self.max_cache_age_days * 86400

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
        fetched_at = datetime.now(timezone.utc).isoformat()
        cached = self._load_cache(index_code)
        if not force and cached is not None and self._cache_is_fresh(index_code):
            return ValuationHistoryResult(
                frame=cached,
                source=self.SOURCE,
                fetched_at=fetched_at,
                from_cache=True,
                stale_cache=False,
            )

        try:
            frame = self._fetch(index_code)
        except Exception:
            if cached is None:
                raise
            return ValuationHistoryResult(
                frame=cached,
                source=self.SOURCE,
                fetched_at=fetched_at,
                from_cache=True,
                stale_cache=True,
            )

        folder, history_path, metadata_path = self._paths(index_code)
        folder.mkdir(parents=True, exist_ok=True)
        frame.to_csv(history_path, index=False)
        metadata_path.write_text(
            json.dumps(
                {
                    "index_code": index_code,
                    "source": self.SOURCE,
                    "fetched_at": fetched_at,
                    "rows": len(frame),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return ValuationHistoryResult(
            frame=frame,
            source=self.SOURCE,
            fetched_at=fetched_at,
            from_cache=False,
            stale_cache=False,
        )
