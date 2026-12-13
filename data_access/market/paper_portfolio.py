import hashlib
import io
import json
import re
from datetime import date
from typing import Dict, Iterable, Mapping

import pandas as pd
import requests

from data_access.contracts import DataResult
from data_access.market.ohlcv import fetch_etf_ohlcv


_EVENT_URL = "https://fundf10.eastmoney.com/fhsp_{}.html"


def _hash_frame(frame: pd.DataFrame) -> str:
    normalized = frame.copy()
    for column in normalized.columns:
        if pd.api.types.is_datetime64_any_dtype(normalized[column]):
            normalized[column] = normalized[column].dt.strftime("%Y-%m-%d")
    payload = normalized.to_csv(index=False, lineterminator="\n").encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _parse_cash_per_share(value: object) -> float:
    match = re.search(r"每\s*10\s*份.*?([0-9]+(?:\.[0-9]+)?)\s*元", str(value))
    if not match:
        raise ValueError(f"unrecognized distribution amount: {value}")
    return float(match.group(1)) / 10.0


def _parse_split_ratio(value: object) -> float:
    match = re.search(r"1\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)", str(value))
    if not match:
        raise ValueError(f"unrecognized split ratio: {value}")
    return float(match.group(1))


def fetch_etf_events(code: str, timeout: int = 30) -> DataResult:
    try:
        response = requests.get(
            _EVENT_URL.format(code),
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        )
        response.raise_for_status()
        tables = pd.read_html(io.StringIO(response.text))
        if len(tables) < 3:
            raise ValueError("fund event page has fewer than three tables")

        distributions = tables[1].iloc[:, :5].copy()
        distributions.columns = [
            "year",
            "record_date",
            "ex_date",
            "reported_amount",
            "payment_date",
        ]
        if len(distributions):
            original_distributions = distributions.copy()
            invalid = pd.Series(False, index=distributions.index)
            for column in ("record_date", "ex_date", "payment_date"):
                parsed = pd.to_datetime(distributions[column], errors="coerce")
                invalid |= parsed.isna()
                distributions[column] = parsed
            if invalid.any():
                invalid_text = original_distributions.loc[invalid].astype(str).agg(" ".join, axis=1)
                if not invalid_text.str.contains("暂无").all():
                    raise ValueError("unrecognized distribution date row")
                distributions = distributions.loc[~invalid].copy()
            if len(distributions):
                distributions["cny_per_share"] = distributions[
                    "reported_amount"
                ].map(_parse_cash_per_share)

        splits = tables[2].iloc[:, :4].copy()
        splits.columns = ["year", "effective_date", "type", "reported_ratio"]
        if len(splits):
            parsed = pd.to_datetime(splits["effective_date"], errors="coerce")
            invalid = parsed.isna()
            if invalid.any():
                invalid_text = splits.loc[invalid].astype(str).agg(" ".join, axis=1)
                if not invalid_text.str.contains("暂无").all():
                    raise ValueError("unrecognized split date row")
                splits = splits.loc[~invalid].copy()
                parsed = parsed.loc[~invalid]
            splits["effective_date"] = parsed
            if len(splits):
                splits["new_shares_per_old"] = splits["reported_ratio"].map(
                    _parse_split_ratio
                )

        data_dates = []
        if len(distributions):
            data_dates.append(distributions["ex_date"].max())
        if len(splits):
            data_dates.append(splits["effective_date"].max())
        data_date = max(data_dates).date().isoformat() if data_dates else None
        return DataResult.ok(
            {"distributions": distributions, "splits": splits},
            source="Eastmoney fund event table",
            data_date=data_date,
        )
    except Exception as exc:
        return DataResult.failed(
            f"ETF event fetch failed for {code}: {type(exc).__name__}: {exc}",
            source="Eastmoney fund event table",
            payload={"distributions": pd.DataFrame(), "splits": pd.DataFrame()},
        )


def _events_for_asset(
    asset: str,
    code: str,
    distributions: pd.DataFrame,
    splits: pd.DataFrame,
) -> Iterable[Dict[str, object]]:
    for row in distributions.itertuples(index=False):
        ex_date = pd.Timestamp(row.ex_date).date().isoformat()
        payment_date = pd.Timestamp(row.payment_date).date().isoformat()
        yield {
            "event_key": f"{code}:dividend:{ex_date}:{payment_date}",
            "asset": asset,
            "code": code,
            "kind": "dividend",
            "effective_date": ex_date,
            "payment_date": payment_date,
            "value": float(row.cny_per_share),
        }
    for row in splits.itertuples(index=False):
        effective_date = pd.Timestamp(row.effective_date).date().isoformat()
        yield {
            "event_key": f"{code}:split:{effective_date}",
            "asset": asset,
            "code": code,
            "kind": "split",
            "effective_date": effective_date,
            "payment_date": None,
            "value": float(row.new_shares_per_old),
        }


def fetch_paper_portfolio_market(
    assets: Mapping[str, str],
    effective_after: date,
    as_of: date,
    max_stale_days: int = 5,
) -> DataResult:
    frames: Dict[str, pd.DataFrame] = {}
    events = []
    manifest: Dict[str, object] = {"as_of": as_of.isoformat(), "assets": {}}
    errors = []

    for asset, code in assets.items():
        quote_result = fetch_etf_ohlcv(
            code,
            start_date=effective_after.isoformat(),
            end_date=as_of.isoformat(),
            adjust="",
        )
        event_result = fetch_etf_events(code)
        if not quote_result.available:
            errors.append(quote_result.error or f"quote unavailable for {code}")
            continue
        if not event_result.available:
            errors.append(event_result.error or f"events unavailable for {code}")
            continue

        frame = quote_result["df"][["date", "close"]].copy()
        frame["date"] = pd.to_datetime(frame["date"], errors="raise")
        frame["close"] = pd.to_numeric(frame["close"], errors="raise")
        frame = frame.drop_duplicates("date", keep="last").sort_values("date")
        frames[asset] = frame
        distributions = event_result["distributions"]
        splits = event_result["splits"]
        events.extend(_events_for_asset(asset, code, distributions, splits))
        manifest["assets"][asset] = {
            "code": code,
            "quote_source": quote_result.source,
            "quote_data_date": quote_result.data_date,
            "quote_sha256": _hash_frame(frame),
            "event_source": event_result.source,
            "event_data_date": event_result.data_date,
            "distributions_sha256": _hash_frame(distributions),
            "splits_sha256": _hash_frame(splits),
        }

    if errors:
        return DataResult.failed(
            " | ".join(errors),
            source="paper portfolio market bundle",
            payload={"input_manifest": manifest},
        )
    if set(frames) != set(assets):
        return DataResult.failed(
            "paper portfolio quote bundle is incomplete",
            source="paper portfolio market bundle",
            payload={"input_manifest": manifest},
        )

    common = None
    for frame in frames.values():
        dates = set(frame.loc[frame["date"].dt.date <= as_of, "date"].dt.date)
        common = dates if common is None else common & dates
    eligible = sorted(day for day in common or set() if day > effective_after)
    if not eligible:
        return DataResult.failed(
            f"no complete common quote strictly after {effective_after.isoformat()}",
            source="paper portfolio market bundle",
            payload={"input_manifest": manifest},
        )

    quote_date = eligible[-1]
    age = (as_of - quote_date).days
    quotes = {}
    for asset, frame in frames.items():
        row = frame.loc[frame["date"].dt.date == quote_date]
        quotes[asset] = float(row.iloc[-1]["close"])
    relevant_events = sorted(
        (
            event
            for event in events
            if date.fromisoformat(str(event["effective_date"])) <= quote_date
        ),
        key=lambda item: (str(item["effective_date"]), str(item["event_key"])),
    )
    manifest["quote_date"] = quote_date.isoformat()
    manifest_json = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
    manifest_hash = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
    result = DataResult.ok(
        {
            "quote_date": quote_date.isoformat(),
            "quotes": quotes,
            "events": relevant_events,
            "input_manifest": manifest,
            "input_hash": manifest_hash,
        },
        source="Eastmoney raw ETF closes and fund event tables",
        data_date=quote_date.isoformat(),
        is_stale=age > max_stale_days,
    )
    if result.is_stale:
        return DataResult.failed(
            f"latest common quote {quote_date.isoformat()} is {age} days old",
            source=result.source,
            payload=result.payload,
            data_date=result.data_date,
        )
    return result
