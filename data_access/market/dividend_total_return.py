"""Official CSI total return series for standalone ETF research."""
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from data_access.contracts import DataResult

URL = ("https://www.csindex.com.cn/csindex-home/perf/index-perf?"
       "indexCode=H20269&startDate=20050101&endDate=20261130")
FACTSHEET = ("https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/"
             "indices/detail/files/zh_CN/H30269factsheet.pdf")
BASE_DATE = "2005-12-30"
LAUNCH = "2013-12-19"


def _parse(raw):
    frame = pd.DataFrame(json.loads(raw)["data"])
    if (frame.empty or not frame.indexCode.eq("H20269").all()
            or not frame.indexNameCnAll.eq("中证红利低波动全收益指数").all()):
        raise ValueError("expected H20269 total return data")
    frame.index = pd.to_datetime(frame.tradeDate, format="%Y%m%d")
    s = frame.close.astype(float).sort_index().loc[BASE_DATE:"2026-11-30"]
    if (s.empty or not s.index.is_unique or s.index.hasnans or (s <= 0).any()
            or not np.isfinite(s).all() or s.index[0] != pd.Timestamp(BASE_DATE)
            or s.iloc[0] != 1000 or s.index[-1] != pd.Timestamp("2026-11-30")
            or s.index.to_series().diff().max() > pd.Timedelta(days=15)):
        raise ValueError("invalid or incomplete H20269 history")
    return s.rename("H20269")


def fetch_dividend_total_return(cache: Path, refresh=False) -> DataResult:
    path = cache / "crisis/H20269.json"
    try:
        if refresh:
            response = requests.get(URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=45)
            response.raise_for_status()
            raw = response.content
        else:
            raw = path.read_bytes()
        s = _parse(raw)
        if refresh:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(raw)
            tmp.replace(path)
    except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
        return DataResult.failed(str(exc), source=URL)
    metadata = dict(url=URL, factsheet=FACTSHEET, launch=LAUNCH, base=BASE_DATE,
                    sha256=hashlib.sha256(raw).hexdigest(), rows=len(s))
    return DataResult.ok({"series": s, "manifest": metadata},
                         source=URL, from_cache=not refresh, data_date=str(s.index[-1].date()))
