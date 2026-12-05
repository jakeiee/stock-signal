import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import pandas as pd


@dataclass(frozen=True)
class EtfShareHistoryResult:
    frame: pd.DataFrame
    source: str
    fetched_at: str
    from_cache: bool


class PublicEtfShareHistory:
    SSE_SOURCE = "Shanghai Stock Exchange via AkShare"
    SZSE_SOURCE = "Shenzhen Stock Exchange via AkShare"

    def __init__(self, cache_dir: Path, request_delay_seconds: float = 0.15):
        self.cache_dir = Path(cache_dir)
        self.request_delay_seconds = request_delay_seconds

    @staticmethod
    def _normalize(frame: pd.DataFrame) -> pd.DataFrame:
        required = {"date", "code", "shares"}
        missing = required.difference(frame.columns)
        if missing:
            raise ValueError("ETF share history missing: " + ", ".join(sorted(missing)))
        clean = frame[["date", "code", "shares"]].copy()
        clean["date"] = pd.to_datetime(clean["date"], errors="raise")
        clean["code"] = clean["code"].astype(str).str.extract(r"(\d+)", expand=False).str.zfill(6)
        clean["shares"] = pd.to_numeric(clean["shares"], errors="coerce")
        clean = clean.dropna().loc[lambda value: value["shares"] > 0]
        return clean.sort_values(["code", "date"]).drop_duplicates(
            ["code", "date"], keep="last"
        ).reset_index(drop=True)

    def _cache_path(self, exchange: str) -> Path:
        return self.cache_dir / "{}_monthly.csv".format(exchange)

    def _load_raw_cache(self, exchange: str):
        path = self._cache_path(exchange)
        if not path.exists():
            return pd.DataFrame(columns=["date", "code", "shares"])
        return self._normalize(pd.read_csv(path))

    def _save_cache(self, exchange: str, frame: pd.DataFrame):
        clean = self._normalize(frame)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        clean.to_csv(self._cache_path(exchange), index=False)
        return clean

    def _load_cache(self, exchange: str, codes, start, end):
        frame = self._load_raw_cache(exchange)
        subset = frame.loc[frame["code"].isin(codes)]
        if set(subset["code"].unique()) != set(codes):
            return None
        coverage = subset.groupby("code")["date"].agg(["min", "max"])
        if (coverage["min"] > start + pd.offsets.MonthEnd(0)).any():
            return None
        if (coverage["max"] < end - pd.offsets.MonthEnd(1)).any():
            return None
        return subset.loc[(subset["date"] >= start) & (subset["date"] <= end)].copy()

    @staticmethod
    def _month_end_trading_dates(start: pd.Timestamp, end: pd.Timestamp):
        import akshare as ak

        calendar = ak.tool_trade_date_hist_sina()
        dates = pd.to_datetime(calendar["trade_date"])
        dates = dates.loc[(dates >= start) & (dates <= end)]
        return dates.groupby(dates.dt.to_period("M")).max().tolist()

    def fetch_sse_monthly(
        self,
        codes: Iterable[str],
        start: str,
        end: str,
        force: bool = False,
    ) -> EtfShareHistoryResult:
        import akshare as ak

        normalized_codes = sorted({str(code).zfill(6) for code in codes})
        start_date = pd.Timestamp(start)
        end_date = pd.Timestamp(end)
        fetched_at = datetime.now(timezone.utc).isoformat()
        expected_dates = self._month_end_trading_dates(start_date, end_date)
        frame = (
            pd.DataFrame(columns=["date", "code", "shares"])
            if force
            else self._load_raw_cache("sse")
        )
        known_dates = set(pd.to_datetime(frame["date"]))
        missing_dates = [date for date in expected_dates if date not in known_dates]
        if not missing_dates:
            subset = frame.loc[
                frame["code"].isin(normalized_codes)
                & (frame["date"] >= start_date)
                & (frame["date"] <= end_date)
            ].copy()
            return EtfShareHistoryResult(subset, self.SSE_SOURCE, fetched_at, True)

        rows = [frame]
        try:
            for index, date in enumerate(missing_dates, start=1):
                snapshot = ak.fund_etf_scale_sse(date=date.strftime("%Y%m%d"))
                if not snapshot.empty:
                    selected = snapshot.loc[
                        snapshot["基金代码"].astype(str).str.zfill(6).isin(normalized_codes),
                        ["统计日期", "基金代码", "基金份额"],
                    ].copy()
                    selected.columns = ["date", "code", "shares"]
                    rows.append(selected)
                if index % 12 == 0:
                    frame = self._save_cache("sse", pd.concat(rows, ignore_index=True))
                    rows = [frame]
                time.sleep(self.request_delay_seconds)
        except Exception:
            self._save_cache("sse", pd.concat(rows, ignore_index=True))
            raise
        frame = self._save_cache("sse", pd.concat(rows, ignore_index=True))
        subset = frame.loc[
            frame["code"].isin(normalized_codes)
            & (frame["date"] >= start_date)
            & (frame["date"] <= end_date)
        ].copy()
        return EtfShareHistoryResult(subset, self.SSE_SOURCE, fetched_at, False)

    def fetch_szse_monthly(
        self,
        codes: Iterable[str],
        start: str,
        end: str,
        force: bool = False,
    ) -> EtfShareHistoryResult:
        import akshare as ak

        normalized_codes = sorted({str(code).zfill(6) for code in codes})
        start_date = pd.Timestamp(start)
        end_date = pd.Timestamp(end)
        fetched_at = datetime.now(timezone.utc).isoformat()
        cached = None if force else self._load_cache(
            "szse", normalized_codes, start_date, end_date
        )
        if cached is not None:
            return EtfShareHistoryResult(cached, self.SZSE_SOURCE, fetched_at, True)

        frame = (
            pd.DataFrame(columns=["date", "code", "shares"])
            if force
            else self._load_raw_cache("szse")
        )
        cursor = start_date.to_period("M").start_time
        if not frame.empty:
            cursor = max(cursor, (frame["date"].max() + pd.offsets.MonthBegin(1)).normalize())
        while cursor <= end_date:
            chunk_end = min(cursor + pd.offsets.MonthEnd(5), end_date)
            snapshot = ak.fund_scale_daily_szse(
                start_date=cursor.strftime("%Y%m%d"),
                end_date=chunk_end.strftime("%Y%m%d"),
                symbol="ETF",
            )
            if not snapshot.empty:
                selected = snapshot.loc[
                    snapshot["基金代码"].astype(str).str.zfill(6).isin(normalized_codes),
                    ["日期", "基金代码", "基金份额"],
                ].copy()
                selected.columns = ["date", "code", "shares"]
                daily = self._normalize(selected)
                monthly = (
                    daily.set_index("date")
                    .groupby("code")["shares"]
                    .resample(pd.offsets.MonthEnd())
                    .last()
                    .dropna()
                    .rename("shares")
                    .reset_index()
                )
                frame = self._save_cache(
                    "szse", pd.concat([frame, monthly], ignore_index=True)
                )
            cursor = (chunk_end + pd.offsets.MonthBegin(1)).normalize()
            time.sleep(self.request_delay_seconds)
        if frame.empty:
            raise ValueError("no SZSE ETF share history")
        subset = frame.loc[
            frame["code"].isin(normalized_codes)
            & (frame["date"] >= start_date)
            & (frame["date"] <= end_date)
        ].copy()
        return EtfShareHistoryResult(subset, self.SZSE_SOURCE, fetched_at, False)
