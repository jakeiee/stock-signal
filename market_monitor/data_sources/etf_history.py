import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
import requests


@dataclass(frozen=True)
class EtfHistoryResult:
    frame: pd.DataFrame
    source: str
    fetched_at: str
    from_cache: bool
    stale_cache: bool
    adjustment: str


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

    def _paths(self, symbol: str, adjustment: str):
        folder = self.cache_dir / "{}_{}".format(_safe_symbol(symbol), adjustment)
        return folder, folder / "history.csv", folder / "metadata.json"

    def _load_cache(self, symbol: str, adjustment: str) -> Optional[pd.DataFrame]:
        _, history_path, _ = self._paths(symbol, adjustment)
        if not history_path.exists():
            return None
        return self._validate(pd.read_csv(history_path))

    def _cache_is_fresh(self, symbol: str, adjustment: str) -> bool:
        _, history_path, _ = self._paths(symbol, adjustment)
        if not history_path.exists():
            return False
        age = datetime.now(timezone.utc).timestamp() - history_path.stat().st_mtime
        return age <= self.max_cache_age_days * 86400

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
        fetched_at = datetime.now(timezone.utc).isoformat()
        cached = self._load_cache(symbol, adjustment)
        if not force and cached is not None and self._cache_is_fresh(symbol, adjustment):
            return EtfHistoryResult(
                frame=cached,
                source=self.SOURCE,
                fetched_at=fetched_at,
                from_cache=True,
                stale_cache=False,
                adjustment=adjustment,
            )

        try:
            frame = self._fetch(symbol, adjustment)
        except Exception:
            if cached is None:
                raise
            return EtfHistoryResult(
                frame=cached,
                source=self.SOURCE,
                fetched_at=fetched_at,
                from_cache=True,
                stale_cache=True,
                adjustment=adjustment,
            )

        folder, history_path, metadata_path = self._paths(symbol, adjustment)
        folder.mkdir(parents=True, exist_ok=True)
        frame.to_csv(history_path, index=False)
        metadata_path.write_text(
            json.dumps(
                {
                    "symbol": symbol,
                    "adjustment": adjustment,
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
        return EtfHistoryResult(
            frame=frame,
            source=self.SOURCE,
            fetched_at=fetched_at,
            from_cache=False,
            stale_cache=False,
            adjustment=adjustment,
        )


class PublicFundTotalValue:
    SOURCE = "Eastmoney fund cumulative NAV"

    def __init__(self, cache_dir: Path, max_cache_age_days: int = 1):
        self.cache_dir = Path(cache_dir)
        self.max_cache_age_days = max_cache_age_days

    def _paths(self, symbol: str):
        folder = self.cache_dir / _safe_symbol(symbol)
        return folder, folder / "history.csv", folder / "metadata.json"

    def _load_cache(self, symbol: str) -> Optional[pd.DataFrame]:
        _, history_path, _ = self._paths(symbol)
        if not history_path.exists():
            return None
        return PublicEtfHistory._validate(pd.read_csv(history_path))

    def _cache_is_fresh(self, symbol: str) -> bool:
        _, history_path, _ = self._paths(symbol)
        if not history_path.exists():
            return False
        age = datetime.now(timezone.utc).timestamp() - history_path.stat().st_mtime
        return age <= self.max_cache_age_days * 86400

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
        fetched_at = datetime.now(timezone.utc).isoformat()
        cached = self._load_cache(symbol)
        if not force and cached is not None and self._cache_is_fresh(symbol):
            return EtfHistoryResult(
                frame=cached,
                source=self.SOURCE,
                fetched_at=fetched_at,
                from_cache=True,
                stale_cache=False,
                adjustment="cumulative_nav",
            )

        try:
            frame = self._fetch(symbol)
        except Exception:
            if cached is None:
                raise
            return EtfHistoryResult(
                frame=cached,
                source=self.SOURCE,
                fetched_at=fetched_at,
                from_cache=True,
                stale_cache=True,
                adjustment="cumulative_nav",
            )

        folder, history_path, metadata_path = self._paths(symbol)
        folder.mkdir(parents=True, exist_ok=True)
        frame.to_csv(history_path, index=False)
        metadata_path.write_text(
            json.dumps(
                {
                    "symbol": symbol,
                    "adjustment": "cumulative_nav",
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
        return EtfHistoryResult(
            frame=frame,
            source=self.SOURCE,
            fetched_at=fetched_at,
            from_cache=False,
            stale_cache=False,
            adjustment="cumulative_nav",
        )
