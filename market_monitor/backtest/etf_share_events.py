from typing import Dict, Mapping, Sequence

import numpy as np
import pandas as pd


def _stats(values: pd.Series) -> Dict[str, float]:
    clean = values.dropna()
    if clean.empty:
        return {"n": 0}
    return {
        "n": int(len(clean)),
        "mean_return": float(clean.mean()),
        "median_return": float(clean.median()),
        "positive_share": float((clean > 0).mean()),
        "p10": float(clean.quantile(0.10)),
        "p90": float(clean.quantile(0.90)),
    }


def _deduplicate(events: pd.Series, gap_months: int) -> pd.Series:
    selected = pd.Series(False, index=events.index)
    last_selected = None
    for date, active in events.items():
        if not active:
            continue
        if last_selected is None or date.to_period("M").ordinal - last_selected.to_period("M").ordinal > gap_months:
            selected.loc[date] = True
            last_selected = date
    return selected


def _prepare_one(
    shares: pd.DataFrame,
    prices: pd.Series,
    surge_quantile: float,
    history_months: int,
    bottom_return_threshold: float,
    bottom_distance_threshold: float,
    dedup_gap_months: int,
    horizons_months: Sequence[int],
) -> pd.DataFrame:
    share_series = shares.copy()
    share_series["date"] = pd.to_datetime(share_series["date"]) + pd.offsets.MonthEnd(0)
    share_series = share_series.sort_values("date").drop_duplicates("date", keep="last")
    share_series = share_series.set_index("date")["shares"]

    monthly_price = pd.to_numeric(prices, errors="coerce").dropna().sort_index()
    monthly_price.index = pd.to_datetime(monthly_price.index)
    monthly_price = monthly_price.resample(pd.offsets.MonthEnd()).last()
    frame = pd.concat(
        [share_series.rename("shares"), monthly_price.rename("price")],
        axis=1,
        join="inner",
    ).dropna()
    frame.index.name = "date"
    frame["share_growth_1m"] = frame["shares"].pct_change()
    frame["surge_threshold"] = (
        frame["share_growth_1m"]
        .shift(1)
        .rolling(60, min_periods=history_months)
        .quantile(surge_quantile)
    )
    raw_surge = (
        (frame["share_growth_1m"] > frame["surge_threshold"])
        & (frame["share_growth_1m"] > 0)
        & (frame["share_growth_1m"].shift(1) > 0)
    )
    frame["share_surge"] = _deduplicate(raw_surge.fillna(False), dedup_gap_months)
    frame["return_3m"] = frame["price"] / frame["price"].shift(3) - 1.0
    frame["distance_to_3m_low"] = frame["price"] / frame["price"].rolling(4).min() - 1.0
    frame["bottom_state"] = (
        (frame["return_3m"] <= bottom_return_threshold)
        & (frame["distance_to_3m_low"] <= bottom_distance_threshold)
    )
    centered_low = frame["price"].rolling(7, center=True, min_periods=7).min()
    frame["evaluation_near_local_low"] = frame["price"] <= centered_low * 1.05
    for horizon in horizons_months:
        frame["forward_{}m".format(horizon)] = (
            frame["price"].shift(-horizon) / frame["price"] - 1.0
        )
    return frame


def run_etf_share_event_study(
    share_history: pd.DataFrame,
    total_return_prices: Mapping[str, pd.Series],
    surge_quantile: float = 0.95,
    history_months: int = 36,
    bottom_return_threshold: float = -0.10,
    bottom_distance_threshold: float = 0.05,
    dedup_gap_months: int = 3,
    horizons_months: Sequence[int] = (1, 3, 6, 12),
) -> Dict[str, object]:
    required = {"date", "code", "shares"}
    missing = required.difference(share_history.columns)
    if missing:
        raise ValueError("share history missing: " + ", ".join(sorted(missing)))

    frames = []
    per_etf = {}
    for code, prices in total_return_prices.items():
        history = share_history.loc[share_history["code"].astype(str).str.zfill(6) == code]
        if history.empty:
            continue
        frame = _prepare_one(
            history,
            prices,
            surge_quantile,
            history_months,
            bottom_return_threshold,
            bottom_distance_threshold,
            dedup_gap_months,
            horizons_months,
        )
        frame["code"] = code
        frames.append(frame.reset_index())
        per_etf[code] = {
            "months": int(len(frame)),
            "start": str(frame.index[0].date()),
            "end": str(frame.index[-1].date()),
            "share_surge_events": int(frame["share_surge"].sum()),
            "share_surge_at_bottom_events": int((frame["share_surge"] & frame["bottom_state"]).sum()),
        }
    if not frames:
        raise ValueError("no ETF has both share and price history")
    pooled = pd.concat(frames, ignore_index=True)

    event_at_bottom = pooled["share_surge"] & pooled["bottom_state"]
    groups = {
        "all_months": pd.Series(True, index=pooled.index),
        "share_surge_all": pooled["share_surge"],
        "share_surge_at_bottom": event_at_bottom,
        "bottom_without_share_surge": pooled["bottom_state"] & ~pooled["share_surge"],
    }
    summaries = {}
    for name, mask in groups.items():
        selected = pooled.loc[mask]
        summaries[name] = {
            "events": int(len(selected)),
            "near_local_low_share": None
            if selected["evaluation_near_local_low"].dropna().empty
            else float(selected["evaluation_near_local_low"].dropna().mean()),
            "forward": {
                str(horizon): _stats(selected["forward_{}m".format(horizon)])
                for horizon in horizons_months
            },
        }

    matched_event_rows = []
    matched_control_rows = []
    for _, event in pooled.loc[event_at_bottom].iterrows():
        candidates = pooled.loc[
            (pooled["code"] == event["code"])
            & pooled["bottom_state"]
            & ~pooled["share_surge"]
        ].copy()
        if candidates.empty:
            continue
        month_distance = (
            candidates["date"].dt.to_period("M").astype(int)
            - event["date"].to_period("M").ordinal
        ).abs()
        candidates = candidates.loc[month_distance > dedup_gap_months]
        if candidates.empty:
            continue
        distance = (candidates["return_3m"] - event["return_3m"]).abs()
        control = candidates.loc[distance.idxmin()]
        matched_event_rows.append(event)
        matched_control_rows.append(control)

    matched = {}
    for label, rows in (
        ("events", matched_event_rows),
        ("controls", matched_control_rows),
    ):
        frame = pd.DataFrame(rows)
        matched[label] = {
            "n": int(len(frame)),
            "near_local_low_share": None
            if frame.empty
            else float(frame["evaluation_near_local_low"].dropna().mean()),
            "forward": {
                str(horizon): _stats(
                    pd.Series(dtype=float)
                    if frame.empty
                    else frame["forward_{}m".format(horizon)]
                )
                for horizon in horizons_months
            },
        }

    event_columns = [
        "date",
        "code",
        "share_growth_1m",
        "surge_threshold",
        "return_3m",
        "distance_to_3m_low",
        "bottom_state",
        "evaluation_near_local_low",
        *["forward_{}m".format(horizon) for horizon in horizons_months],
    ]
    event_details = pooled.loc[pooled["share_surge"], event_columns].copy()
    event_details["date"] = event_details["date"].dt.strftime("%Y-%m-%d")
    event_details = event_details.astype(object).where(event_details.notna(), None).to_dict("records")

    return {
        "method": {
            "surge": "Monthly share growth above the prior-history quantile and two consecutive positive-growth months",
            "surge_quantile": surge_quantile,
            "minimum_history_months": history_months,
            "bottom_state": "Prior 3-month total return <= {:.0%} and within {:.0%} of prior 3-month low".format(
                bottom_return_threshold, bottom_distance_threshold
            ),
            "execution": "Forward return starts after the event month; no future data defines the signal",
            "dedup_gap_months": dedup_gap_months,
            "local_low_label": "Evaluation only: event price within 5% of centered plus/minus 3-month low",
            "matched_control": "Same ETF, bottom state without share surge, nearest prior 3-month return, outside event cluster",
        },
        "etfs": per_etf,
        "events": event_details,
        "groups": summaries,
        "matched": matched,
    }
