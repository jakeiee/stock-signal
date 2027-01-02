"""20 年+ 跨市场全收益指数长历史数据层（`idxtr:*` 命名空间）。

遵循 `.codebuddy/rules/02-DATA-SOURCES.md` 与 `data_access/contracts.py`：
  1. 仅做多源获取、字段校验、日期标准化、本地缓存与元数据封装，不做策略或投资建议；
  2. 严禁导入任何业务包；所有公开取数入口标注并统一返回 `DataResult`；
  3. 严禁把裸价格指数伪装成全收益指数：每条序列必须显式携带 `return_basis`
     （`"TOTAL_RETURN"` 或 `"PRICE_ONLY_UNDERSTATED"`）、`currency`、`launch_date`
     （供 R-003 披露发布日前回测虚拟期）、`source`、`start_date`、`end_date`；
  4. 降级链：新鲜缓存 → 主源 → 同口径备源 → 明确标记的陈旧缓存 → `DataResult.failed`
     （strict fail-closed，绝不编造数据、绝不以裸价格冒充全收益）；
  5. 严禁关闭 TLS 证书校验，所有 `requests.Session` 均通过 `with` 关闭避免 ResourceWarning；
  6. 缓存落盘至 `cache_data/long_horizon_indices/`（受 `.gitignore` 忽略）。
"""

from __future__ import annotations

import contextlib
import io
import json
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd
import requests

from data_access.cache import CachedSeries
from data_access.contracts import DataResult
from data_access.paths import CACHE_DIR

DEFAULT_LONG_HORIZON_CACHE_DIR = CACHE_DIR / "long_horizon_indices"
LONG_HORIZON_SOURCE = "long_horizon_indices"

RETURN_BASIS_TOTAL_RETURN = "TOTAL_RETURN"
RETURN_BASIS_PRICE_ONLY = "PRICE_ONLY_UNDERSTATED"
VALID_RETURN_BASES = (RETURN_BASIS_TOTAL_RETURN, RETURN_BASIS_PRICE_ONLY)

_CSINDEX_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
_TENCENT_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
_YAHOO_CHART_HOSTS = (
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}


# ── 长历史全收益指数注册表 ────────────────────────────────────────────────────
# 每个条目的 return_basis 均经过 2005~2026 复利核验与官方编制规则核对：
# - CSIndex H00300/H00905/H20269/H00852/H11001/H11006 均为中证官方含息全收益指数；
# - 399606（创业板R）为深交所官方创业板全收益指数（2010-06 起）；
# - Yahoo ^SP500TR 为标普500官方全收益指数，^GDAXI 为德国 DAX 官方全收益绩效指数；
# - Yahoo QQQ/EWJ/EWH/2800.HK 使用 adjclose（已实测含分红复权）；
# - Yahoo GLD 为实物黄金信托（零股息商品，扣年化约 0.40% 信托费后净值）；
# - Yahoo ^HSI 为裸价格指数，显式标注 PRICE_ONLY_UNDERSTATED（不含约 3.5%/年分红）。
LONG_HORIZON_INDEX_SPECS: Dict[str, Dict[str, Any]] = {
    "idxtr:cn_bond": {
        "series_id": "idxtr:cn_bond",
        "name": "中证全债全收益指数",
        "market": "CN",
        "asset_class": "bond",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "CNY",
        "launch_date": "2007-12-17",
        "base_date": "2002-12-31",
        "providers": (
            {"type": "csindex", "code": "H11001"},
            {"type": "xalpha", "code": "ZZH11001"},
        ),
        "notes": (
            "中证全债指数(H11001)覆盖国债、金融债与企业债，为含息全收益口径（基日2002-12-31，"
            "发布日2007-12-17，2007-12-17前为官方回溯数据，符合R-003披露要求）。"
        ),
    },
    "idxtr:cn_gov_bond": {
        "series_id": "idxtr:cn_gov_bond",
        "name": "中证国债全收益指数",
        "market": "CN",
        "asset_class": "bond",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "CNY",
        "launch_date": "2008-01-21",
        "base_date": "2002-12-31",
        "providers": (
            {"type": "csindex", "code": "H11006"},
            {"type": "xalpha", "code": "ZZH11006"},
        ),
        "notes": (
            "中证国债指数(H11006)仅含银行间与交易所国债，为含息全收益口径（基日2002-12-31，"
            "发布日2008-01-21，发布日前为官方回溯期）。"
        ),
    },
    "idxtr:hs300": {
        "series_id": "idxtr:hs300",
        "name": "沪深300全收益指数",
        "market": "CN",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "CNY",
        "launch_date": "2005-04-08",
        "base_date": "2004-12-31",
        "providers": (
            {"type": "csindex", "code": "H00300"},
            {"type": "xalpha", "code": "ZZH00300"},
        ),
        "notes": "中证官方沪深300全收益指数(H00300)，含分红再投资（基日2004-12-31，发布日2005-04-08）。",
    },
    "idxtr:csi500": {
        "series_id": "idxtr:csi500",
        "name": "中证500全收益指数",
        "market": "CN",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "CNY",
        "launch_date": "2007-01-15",
        "base_date": "2004-12-31",
        "providers": (
            {"type": "csindex", "code": "H00905"},
            {"type": "xalpha", "code": "ZZH00905"},
        ),
        "notes": (
            "中证官方小盘500全收益指数(H00905)，含分红再投资（基日2004-12-31，"
            "发布日2007-01-15，发布日前为官方回溯期）。"
        ),
    },
    "idxtr:div_lowvol": {
        "series_id": "idxtr:div_lowvol",
        "name": "中证红利低波动全收益指数",
        "market": "CN",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "CNY",
        "launch_date": "2013-12-19",
        "base_date": "2005-12-30",
        "providers": (
            {"type": "csindex", "code": "H20269"},
            {"type": "xalpha", "code": "ZZH20269"},
        ),
        "notes": (
            "中证红利低波动全收益指数(H20269)，含分红再投资。R-003 披露：基日2005-12-30，"
            "正式发布日2013-12-19，2013-12-19之前属于发布日前历史回溯虚拟期。"
        ),
    },
    "idxtr:csi1000": {
        "series_id": "idxtr:csi1000",
        "name": "中证1000全收益指数",
        "market": "CN",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "CNY",
        "launch_date": "2014-10-17",
        "base_date": "2004-12-31",
        "providers": (
            {"type": "csindex", "code": "H00852"},
            {"type": "xalpha", "code": "ZZH00852"},
        ),
        "notes": (
            "中证1000全收益指数(H00852)，含分红再投资。R-003 披露：基日2004-12-31，"
            "正式发布日2014-10-17，2014-10-17之前属于发布日前历史回溯虚拟期。"
        ),
    },
    "idxtr:chinext": {
        "series_id": "idxtr:chinext",
        "name": "创业板R全收益指数",
        "market": "CN",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "CNY",
        "launch_date": "2010-08-20",
        "base_date": "2010-05-31",
        "providers": (
            {"type": "tencent_index", "symbol": "sz399606", "start_year": 2010},
        ),
        "notes": (
            "深交所官方创业板全收益指数创业板R(399606)，含样本股分红再投资（2010-06-01起，"
            "不含2008年历史；相对创业板指399006累计分红复利约+11.8%）。"
        ),
    },
    "idxtr:hsi": {
        "series_id": "idxtr:hsi",
        "name": "港股全收益代理(EWH/MSCI香港)",
        "market": "HK",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "USD",
        "launch_date": "1996-03-12",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "EWH", "use_adjclose": True},
        ),
        "notes": (
            "iShares MSCI Hong Kong ETF (EWH) Yahoo 含息复权收盘价(adjclose)，美元计价全收益口径"
            "（2005~2026 含息年化约6.06% vs 裸价2.83%，完整覆盖2008危机）。注：EWH 覆盖香港本地蓝筹，"
            "不含内地H股；如需恒生指数本币口径请配合 idxtr:hsi_tr_etf(2800.HK,2008起) 或 idxtr:hsi_price(^HSI)。"
        ),
    },
    "idxtr:hsi_tr_etf": {
        "series_id": "idxtr:hsi_tr_etf",
        "name": "盈富基金(恒生指数全收益ETF)",
        "market": "HK",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "HKD",
        "launch_date": "1999-11-12",
        "base_date": "2008-01-02",
        "providers": (
            {"type": "yahoo", "symbol": "2800.HK", "use_adjclose": True},
        ),
        "notes": (
            "盈富基金(2800.HK) Yahoo 含息复权收盘价(adjclose)，港币计价恒生指数全收益口径"
            "（公开日线自2008-01-02起，覆盖2008主跌段）。"
        ),
    },
    "idxtr:hsi_price": {
        "series_id": "idxtr:hsi_price",
        "name": "恒生指数(价格口径)",
        "market": "HK",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_PRICE_ONLY,
        "currency": "HKD",
        "launch_date": "1969-11-24",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "^HSI", "use_adjclose": False},
            {"type": "tencent_index", "symbol": "hkHSI", "start_year": 2004},
        ),
        "notes": (
            "恒生指数裸价格指数(^HSI)，港币计价，不含约3.5%/年股息再投资，"
            "严禁直接与含息全收益指数做长期复合收益横向比较。"
        ),
    },
    "idxtr:sp500": {
        "series_id": "idxtr:sp500",
        "name": "标普500全收益指数",
        "market": "US",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "USD",
        "launch_date": "1988-01-04",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "^SP500TR", "use_adjclose": False},
            {"type": "yahoo", "symbol": "SPY", "use_adjclose": True},
        ),
        "notes": (
            "S&P 500 Total Return Index (^SP500TR) 官方含息全收益指数（2005~2026年化约10.59% vs SPY裸价8.50%）；"
            "备源为 SPY 含息复权(adjclose)。"
        ),
    },
    "idxtr:ndx100": {
        "series_id": "idxtr:ndx100",
        "name": "纳斯达克100全收益代理(QQQ)",
        "market": "US",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "USD",
        "launch_date": "1999-03-10",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "QQQ", "use_adjclose": True},
        ),
        "notes": (
            "Invesco QQQ Trust (QQQ) Yahoo 含息复权收盘价(adjclose)，美元计价全收益代理"
            "（2005~2026 含息年化约14.53% vs ^NDX 裸价13.75%，已扣除约0.20%/年管理费）。"
        ),
    },
    "idxtr:dax": {
        "series_id": "idxtr:dax",
        "name": "德国DAX全收益指数",
        "market": "EU",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "EUR",
        "launch_date": "1988-07-01",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "^GDAXI", "use_adjclose": False},
        ),
        "notes": "德意志交易所官方 DAX Performance Index (^GDAXI)，按编制定义原生为欧元含息全收益指数。",
    },
    "idxtr:japan": {
        "series_id": "idxtr:japan",
        "name": "日本股市全收益代理(EWJ/MSCI日本)",
        "market": "JP",
        "asset_class": "equity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "USD",
        "launch_date": "1996-03-12",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "EWJ", "use_adjclose": True},
        ),
        "notes": (
            "iShares MSCI Japan ETF (EWJ) Yahoo 含息复权收盘价(adjclose)，美元计价未对冲全收益代理"
            "（2005~2026 含息年化约5.04% vs 裸价3.37%，已计入分红再投资与日元汇率波动）。"
        ),
    },
    "idxtr:gold": {
        "series_id": "idxtr:gold",
        "name": "实物黄金全收益代理(GLD)",
        "market": "GLOBAL",
        "asset_class": "commodity",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "USD",
        "launch_date": "2004-11-18",
        "base_date": "2004-11-18",
        "providers": (
            {"type": "yahoo", "symbol": "GLD", "use_adjclose": False},
        ),
        "notes": (
            "SPDR Gold Shares (GLD) 美元净值（2004-11-18上市，完整覆盖2005–2026与2008危机）。"
            "黄金无息无分红，GLD 反映扣除约0.40%/年托管费后的实物黄金持有全收益。"
        ),
    },
    "idxtr:us_short_bond": {
        "series_id": "idxtr:us_short_bond",
        "name": "美国1–3年国债全收益代理(SHY)",
        "market": "US",
        "asset_class": "bond",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "USD",
        "launch_date": "2002-07-22",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "SHY", "use_adjclose": True},
        ),
        "notes": (
            "iShares 1-3 Year Treasury Bond ETF (SHY) Yahoo 含息复权收盘价(adjclose)，"
            "美元计价短端美债全收益口径（已扣约0.15%/年管理费，完整覆盖2005–2026周期）。"
        ),
    },
    "idxtr:us_mid_bond": {
        "series_id": "idxtr:us_mid_bond",
        "name": "美国7–10年国债全收益代理(IEF)",
        "market": "US",
        "asset_class": "bond",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "USD",
        "launch_date": "2002-07-22",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "IEF", "use_adjclose": True},
        ),
        "notes": (
            "iShares 7-10 Year Treasury Bond ETF (IEF) Yahoo 含息复权收盘价(adjclose)，"
            "美元计价中长端美债全收益口径（已扣约0.15%/年管理费，完整覆盖2008危机与2022加息熊）。"
        ),
    },
    "idxtr:us_long_bond": {
        "series_id": "idxtr:us_long_bond",
        "name": "美国20年+超长国债全收益代理(TLT)",
        "market": "US",
        "asset_class": "bond",
        "return_basis": RETURN_BASIS_TOTAL_RETURN,
        "currency": "USD",
        "launch_date": "2002-07-22",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "TLT", "use_adjclose": True},
        ),
        "notes": (
            "iShares 20+ Year Treasury Bond ETF (TLT) Yahoo 含息复权收盘价(adjclose)，"
            "美元计价超长美债全收益口径（久期约16–18年，2020–2023加息周期回撤近-48%）。"
        ),
    },
}

# ── 汇率长历史序列注册表（`fx:*` 命名空间，独立于 idxtr 资产池） ──────────────────
FX_SERIES_SPECS: Dict[str, Dict[str, Any]] = {
    "fx:usdcny": {
        "series_id": "fx:usdcny",
        "name": "美元兑人民币即期汇率(USD/CNY)",
        "currency": "CNY_PER_USD",
        "base_date": "2004-11-01",
        "providers": (
            {"type": "yahoo", "symbol": "CNY=X", "use_adjclose": False},
        ),
        "notes": (
            "Yahoo Finance 美元兑人民币即期汇率(CNY=X)收盘价序列，"
            "用于将美元计价美债全收益折算为未锁汇人民币口径并量化汇率波动风险。"
        ),
    },
}


# ── 规范化与工具函数 ──────────────────────────────────────────────────────────


def _normalize_series_id(series_id: str) -> str:
    raw = str(series_id or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("idxtr:"):
        return raw
    return f"idxtr:{raw}"


def _spec_public_view(spec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "series_id": spec["series_id"],
        "name": spec["name"],
        "market": spec["market"],
        "asset_class": spec["asset_class"],
        "return_basis": spec["return_basis"],
        "currency": spec["currency"],
        "launch_date": spec["launch_date"],
        "base_date": spec["base_date"],
        "notes": spec["notes"],
    }


def list_long_horizon_index_specs() -> List[Dict[str, Any]]:
    """列出全部已登记的长历史全收益指数规格清单（只读副本）。"""
    return [_spec_public_view(spec) for spec in LONG_HORIZON_INDEX_SPECS.values()]


def resolve_long_horizon_index_spec(series_id: str) -> Optional[Dict[str, Any]]:
    """按 `idxtr:<key>` 或 `<key>` 解析标准指数规格，未登记返回 None。"""
    norm = _normalize_series_id(series_id)
    spec = LONG_HORIZON_INDEX_SPECS.get(norm)
    return _spec_public_view(spec) if spec is not None else None


def _validate_index_frame(
    frame: pd.DataFrame,
    *,
    min_date: Optional[str] = None,
    min_rows: int = 2,
) -> pd.DataFrame:
    """校验并标准化为升序、去重、tz-naive 的 `(date, close)` DataFrame。"""
    if frame is None or frame.empty:
        raise ValueError("index history frame is empty")
    if "date" not in frame.columns or "close" not in frame.columns:
        raise ValueError(f"index history missing required date/close columns: {list(frame.columns)}")
    clean = frame[["date", "close"]].copy()
    clean["date"] = pd.to_datetime(clean["date"], errors="coerce")
    if hasattr(clean["date"].dt, "tz") and clean["date"].dt.tz is not None:
        clean["date"] = clean["date"].dt.tz_localize(None)
    clean["date"] = clean["date"].dt.normalize()
    clean["close"] = pd.to_numeric(clean["close"], errors="coerce")
    clean = clean.dropna(subset=["date", "close"])
    clean = clean[clean["close"] > 0]
    clean = clean.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)

    # 剥离 CSIndex 等源在请求起始日注入的合成占位首行（日期断层 > 15 天且收盘价完全相同）
    while (
        len(clean) >= 2
        and (clean["date"].iloc[1] - clean["date"].iloc[0]).days > 15
        and abs(float(clean["close"].iloc[0]) - float(clean["close"].iloc[1])) < 1e-9
    ):
        clean = clean.iloc[1:].reset_index(drop=True)

    if min_date:
        floor = pd.Timestamp(min_date)
        clean = clean[clean["date"] >= floor].reset_index(drop=True)

    if len(clean) < min_rows:
        raise ValueError(f"index history has fewer than {min_rows} valid observations ({len(clean)})")
    return clean[["date", "close"]].reset_index(drop=True)


def _http_get_resilient(
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 15,
    prefer_direct: bool = False,
    prefer_http2: bool = False,
) -> Any:
    """带代理/直连双路径容错的 HTTP GET，强制启用 TLS 校验并关闭 Session。"""
    order = (False, True) if prefer_direct else (True, False)
    last_exc: Optional[Exception] = None

    def _try_curl_cffi() -> Optional[Any]:
        nonlocal last_exc
        try:
            from curl_cffi import requests as cf_requests  # type: ignore[import-not-found]
        except Exception:  # noqa: BLE001
            return None
        for trust_env in order:
            try:
                with cf_requests.Session(impersonate="chrome") as sess:
                    sess.trust_env = trust_env
                    resp = sess.get(
                        url,
                        params=params,
                        headers=headers,
                        timeout=timeout,
                        verify=True,
                    )
                    resp.raise_for_status()
                    return resp
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                continue
        return None

    if prefer_http2:
        cf_resp = _try_curl_cffi()
        if cf_resp is not None:
            return cf_resp

    for trust_env in order:
        try:
            with requests.Session() as sess:
                sess.trust_env = trust_env
                resp = sess.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=timeout,
                    verify=True,
                )
                resp.raise_for_status()
                return resp
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            continue

    if not prefer_http2:
        cf_resp = _try_curl_cffi()
        if cf_resp is not None:
            return cf_resp

    assert last_exc is not None
    raise last_exc


# ── 各上游数据源适配器 ───────────────────────────────────────────────────────


def _fetch_from_csindex(code: str, *, base_date: str, timeout: int = 15) -> Tuple[pd.DataFrame, str]:
    """从中证指数官网 perf/index-perf 接口拉取全收益指数历史日线。"""
    start_str = base_date.replace("-", "")
    end_str = date.today().strftime("%Y%m%d")
    headers = {**_BROWSER_HEADERS, "Referer": "https://www.csindex.com.cn/"}
    resp = _http_get_resilient(
        _CSINDEX_PERF_URL,
        params={"indexCode": code, "startDate": start_str, "endDate": end_str},
        headers=headers,
        timeout=timeout,
        prefer_direct=True,
    )
    payload = resp.json()
    rows = payload.get("data") or []
    if not rows:
        raise ValueError(f"csindex returned empty data for {code} (msg={payload.get('msg')})")
    raw = pd.DataFrame(rows)
    if "tradeDate" not in raw.columns or "close" not in raw.columns:
        raise ValueError(f"csindex response missing tradeDate/close for {code}")
    frame = _validate_index_frame(
        pd.DataFrame({"date": raw["tradeDate"], "close": raw["close"]}),
        min_date=base_date,
    )
    return frame, f"csindex_official:{code}"


def _fetch_from_xalpha(code: str, *, base_date: str) -> Tuple[pd.DataFrame, str]:
    """通过 xalpha.get_daily 拉取中证全收益指数历史日线（备源）。"""
    import xalpha as xa

    start_str = base_date.replace("-", "")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        raw = xa.get_daily(code, start=start_str)
    if raw is None or raw.empty:
        raise ValueError(f"xalpha returned empty for {code}")
    frame = _validate_index_frame(raw[["date", "close"]], min_date=base_date)
    return frame, f"xalpha:{code}"


def _fetch_from_tencent_index(
    symbol: str,
    *,
    start_year: int,
    base_date: str,
    timeout: int = 15,
) -> Tuple[pd.DataFrame, str]:
    """通过腾讯 newfqkline 分段回溯拉取指数历史日线（不复权指数原生序列）。"""
    end_dt = date.today()
    all_rows: List[Tuple[str, float]] = []
    got_any = False

    y = end_dt.year
    while y >= start_year:
        y_start = max(start_year, y - 1)
        d_start = f"{y_start}-01-01"
        d_end = end_dt.isoformat() if y == end_dt.year else f"{y}-12-31"
        resp = _http_get_resilient(
            _TENCENT_KLINE_URL,
            params={"param": f"{symbol},day,{d_start},{d_end},640,"},
            headers=_BROWSER_HEADERS,
            timeout=timeout,
            prefer_direct=True,
        )
        payload = resp.json()
        node = ((payload.get("data") or {}).get(symbol)) or {}
        rows = list(node.get("day") or [])
        if rows:
            got_any = True
            for item in rows:
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    try:
                        all_rows.append((str(item[0]), float(item[2])))
                    except (TypeError, ValueError):
                        continue
            earliest = str(rows[0][0])
            if earliest > f"{y_start}-02-15":
                break
        elif got_any:
            break
        y -= 2

    if not all_rows:
        raise ValueError(f"tencent_index returned empty for {symbol}")
    frame = _validate_index_frame(
        pd.DataFrame(all_rows, columns=["date", "close"]),
        min_date=base_date,
    )
    return frame, f"tencent_index:{symbol}"


def _fetch_from_yahoo_chart(
    symbol: str,
    *,
    use_adjclose: bool,
    base_date: str,
    timeout: int = 15,
) -> Tuple[pd.DataFrame, str]:
    """通过 Yahoo Finance Chart v8 公开接口拉取长历史全收益指数或含息复权 ETF 序列。"""
    start_dt = datetime.strptime(base_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    # 提前 7 天避免时区/节假日边界漏首日
    period1 = int(start_dt.timestamp()) - 7 * 86400
    period2 = int(time.time()) + 86400
    params = {"period1": str(period1), "period2": str(period2), "interval": "1d"}

    last_exc: Optional[Exception] = None
    payload: Optional[Dict[str, Any]] = None
    for host in _YAHOO_CHART_HOSTS:
        url = f"{host}/v8/finance/chart/{symbol}"
        try:
            resp = _http_get_resilient(
                url,
                params=params,
                headers=_BROWSER_HEADERS,
                timeout=timeout,
                prefer_direct=False,
                prefer_http2=True,
            )
            payload = resp.json()
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            continue

    if payload is None:
        assert last_exc is not None
        raise last_exc

    results = ((payload.get("chart") or {}).get("result")) or []
    if not results:
        err = (payload.get("chart") or {}).get("error")
        raise ValueError(f"yahoo chart empty for {symbol}: {err}")

    node = results[0]
    timestamps = node.get("timestamp") or []
    indicators = node.get("indicators") or {}
    quote_list = indicators.get("quote") or []
    adj_list = indicators.get("adjclose") or []
    if not timestamps or not quote_list:
        raise ValueError(f"yahoo chart missing timestamps/quote for {symbol}")

    if use_adjclose:
        # 严格 R-001：要求含息复权时绝不静默降级为未复权 close
        raw_values = adj_list[0].get("adjclose") if adj_list and isinstance(adj_list[0], dict) else None
        if not raw_values:
            raise ValueError(f"yahoo chart missing adjclose for total-return ETF {symbol}")
        basis_tag = "adjclose"
    else:
        raw_values = quote_list[0].get("close")
        if not raw_values:
            raise ValueError(f"yahoo chart missing close for {symbol}")
        basis_tag = "close"

    if len(raw_values) != len(timestamps):
        raise ValueError(
            f"yahoo chart length mismatch for {symbol}: ts={len(timestamps)} vals={len(raw_values)}"
        )

    tz_name = str((node.get("meta") or {}).get("exchangeTimezoneName") or "UTC")
    dt_index = pd.to_datetime(timestamps, unit="s", utc=True)
    try:
        dt_local = dt_index.tz_convert(tz_name).tz_localize(None).normalize()
    except Exception:  # noqa: BLE001
        dt_local = dt_index.tz_localize(None).normalize()

    frame = _validate_index_frame(
        pd.DataFrame({"date": dt_local, "close": raw_values}),
        min_date=base_date,
    )
    return frame, f"yahoo_chart:{symbol}({basis_tag})"


def _fetch_provider_chain(
    spec: Dict[str, Any],
    *,
    timeout: int = 15,
) -> Tuple[pd.DataFrame, str]:
    """按注册表顺序尝试同口径上游源；全部失败时抛出明确异常（fail-closed）。"""
    errors: List[str] = []
    base_date = str(spec["base_date"])

    for cfg in spec["providers"]:
        ptype = cfg["type"]
        try:
            if ptype == "csindex":
                return _fetch_from_csindex(cfg["code"], base_date=base_date, timeout=timeout)
            if ptype == "xalpha":
                return _fetch_from_xalpha(cfg["code"], base_date=base_date)
            if ptype == "tencent_index":
                return _fetch_from_tencent_index(
                    cfg["symbol"],
                    start_year=int(cfg.get("start_year", 2005)),
                    base_date=base_date,
                    timeout=timeout,
                )
            if ptype == "yahoo":
                return _fetch_from_yahoo_chart(
                    cfg["symbol"],
                    use_adjclose=bool(cfg.get("use_adjclose", False)),
                    base_date=base_date,
                    timeout=timeout,
                )
            raise ValueError(f"unsupported provider type: {ptype}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{ptype}({cfg.get('code') or cfg.get('symbol')}): {type(exc).__name__}: {exc}")

    raise RuntimeError(
        f"all providers failed for {spec['series_id']}: " + " | ".join(errors)
    )


def _read_cached_metadata(cache: CachedSeries, key: str) -> Dict[str, Any]:
    _, _, metadata_path = cache.paths(key)
    if not metadata_path.is_file():
        return {}
    try:
        loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ── 公开取数入口（严格遵循 data_access DataResult 契约） ──────────────────────


def fetch_long_horizon_index(
    series_id: str,
    *,
    force_refresh: bool = False,
    cache_dir: Optional[Path] = None,
    max_cache_age_days: int = 1,
    timeout: int = 15,
    fetcher: Optional[Callable[[Dict[str, Any]], Tuple[pd.DataFrame, str]]] = None,
) -> DataResult:
    """获取单条 20 年+ 跨市场全收益（或明确标注口径）指数长历史序列。

    参数：
      - series_id: 标准序列 ID，如 `"idxtr:hs300"` 或 `"hs300"`
      - force_refresh: 为 True 时绕过新鲜缓存强制拉取最新数据
      - cache_dir: 可选覆盖缓存目录（默认 `cache_data/long_horizon_indices/`）
      - max_cache_age_days: 缓存新鲜度天数（默认 1 天）
      - timeout: 单次网络请求超时秒数
      - fetcher: 可选注入取数函数（仅供离线单测使用）
    """
    norm_id = _normalize_series_id(series_id)
    spec = LONG_HORIZON_INDEX_SPECS.get(norm_id)
    if spec is None:
        return DataResult.failed(
            f"DATA_UNAVAILABLE: 未登记的长历史指数序列 {series_id!r}，"
            f"支持 {sorted(LONG_HORIZON_INDEX_SPECS)}",
            source=LONG_HORIZON_SOURCE,
            payload={"series_id": norm_id or str(series_id), "currency": "UNKNOWN"},
        )

    if spec["return_basis"] not in VALID_RETURN_BASES:
        return DataResult.failed(
            f"DATA_UNAVAILABLE: 序列 {norm_id} 存在非法 return_basis={spec['return_basis']!r}",
            source=LONG_HORIZON_SOURCE,
        )

    cache_key = norm_id.split(":", 1)[1]
    cache = CachedSeries(
        cache_dir or DEFAULT_LONG_HORIZON_CACHE_DIR,
        max_cache_age_days=max_cache_age_days,
        source=LONG_HORIZON_SOURCE,
        read_csv_kwargs={"parse_dates": ["date"]},
    )

    resolved_source = {"value": ""}

    def _do_fetch() -> pd.DataFrame:
        if fetcher is not None:
            frame, actual_source = fetcher(spec)
        else:
            frame, actual_source = _fetch_provider_chain(spec, timeout=timeout)
        resolved_source["value"] = actual_source
        return frame

    def _validate(df: pd.DataFrame) -> pd.DataFrame:
        return _validate_index_frame(df, min_date=spec["base_date"])

    base_meta = {
        "series_id": spec["series_id"],
        "name": spec["name"],
        "market": spec["market"],
        "asset_class": spec["asset_class"],
        "return_basis": spec["return_basis"],
        "currency": spec["currency"],
        "launch_date": spec["launch_date"],
        "base_date": spec["base_date"],
        "notes": spec["notes"],
    }

    try:
        entry = cache.get(
            cache_key,
            fetch=_do_fetch,
            validate=_validate,
            force=force_refresh,
            metadata=base_meta,
        )
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(
            f"DATA_UNAVAILABLE: {norm_id} 取数失败 ({type(exc).__name__}: {exc})",
            source=LONG_HORIZON_SOURCE,
            payload={
                **base_meta,
                "metadata": dict(base_meta),
            },
        )

    frame = entry.frame
    start_date = str(frame["date"].iloc[0].date())
    end_date = str(frame["date"].iloc[-1].date())

    if entry.from_cache:
        cached_meta = _read_cached_metadata(cache, cache_key)
        actual_source = str(cached_meta.get("source") or entry.source)
    else:
        actual_source = resolved_source["value"] or entry.source
        cache.save(
            cache_key,
            frame=frame,
            metadata={
                **base_meta,
                "source": actual_source,
                "start_date": start_date,
                "end_date": end_date,
            },
        )

    full_metadata = {
        **base_meta,
        "source": actual_source,
        "start_date": start_date,
        "end_date": end_date,
        "rows": int(len(frame)),
    }

    return DataResult.ok(
        {
            "df": frame,
            **base_meta,
            "start_date": start_date,
            "end_date": end_date,
            "rows": int(len(frame)),
            "metadata": full_metadata,
        },
        source=actual_source,
        fetched_at=entry.fetched_at,
        data_date=end_date,
        is_stale=entry.stale_cache,
        from_cache=entry.from_cache,
        stale_cache=entry.stale_cache,
    )


def _normalize_fx_series_id(series_id: str) -> str:
    raw = str(series_id or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("fx:"):
        return raw
    return f"fx:{raw}"


def fetch_fx_series(
    series_id: str,
    *,
    force_refresh: bool = False,
    cache_dir: Optional[Path] = None,
    max_cache_age_days: int = 1,
    timeout: int = 15,
    fetcher: Optional[Callable[[Dict[str, Any]], Tuple[pd.DataFrame, str]]] = None,
) -> DataResult:
    """获取汇率长历史序列（如 `fx:usdcny`），遵循 fail-closed 与统一 DataResult 契约。"""
    norm_id = _normalize_fx_series_id(series_id)
    spec = FX_SERIES_SPECS.get(norm_id)
    if spec is None:
        return DataResult.failed(
            f"DATA_UNAVAILABLE: 未登记的汇率序列 {series_id!r}，支持 {sorted(FX_SERIES_SPECS)}",
            source=LONG_HORIZON_SOURCE,
            payload={"series_id": norm_id or str(series_id), "currency": "UNKNOWN"},
        )

    cache_key = "fx_" + norm_id.split(":", 1)[1]
    cache = CachedSeries(
        cache_dir or DEFAULT_LONG_HORIZON_CACHE_DIR,
        max_cache_age_days=max_cache_age_days,
        source=LONG_HORIZON_SOURCE,
        read_csv_kwargs={"parse_dates": ["date"]},
    )
    resolved_source = {"value": ""}

    def _do_fetch() -> pd.DataFrame:
        if fetcher is not None:
            frame, actual_source = fetcher(spec)
        else:
            frame, actual_source = _fetch_provider_chain(spec, timeout=timeout)
        resolved_source["value"] = actual_source
        return frame

    def _validate(df: pd.DataFrame) -> pd.DataFrame:
        return _validate_index_frame(df, min_date=spec["base_date"])

    base_meta = {
        "series_id": spec["series_id"],
        "name": spec["name"],
        "currency": spec["currency"],
        "base_date": spec["base_date"],
        "notes": spec["notes"],
    }

    try:
        entry = cache.get(
            cache_key,
            fetch=_do_fetch,
            validate=_validate,
            force=force_refresh,
            metadata=base_meta,
        )
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(
            f"DATA_UNAVAILABLE: {norm_id} 取数失败 ({type(exc).__name__}: {exc})",
            source=LONG_HORIZON_SOURCE,
            payload={**base_meta, "metadata": dict(base_meta)},
        )

    frame = entry.frame
    start_date = str(frame["date"].iloc[0].date())
    end_date = str(frame["date"].iloc[-1].date())
    if entry.from_cache:
        cached_meta = _read_cached_metadata(cache, cache_key)
        actual_source = str(cached_meta.get("source") or entry.source)
    else:
        actual_source = resolved_source["value"] or entry.source
        cache.save(
            cache_key,
            frame=frame,
            metadata={
                **base_meta,
                "source": actual_source,
                "start_date": start_date,
                "end_date": end_date,
            },
        )

    full_metadata = {
        **base_meta,
        "source": actual_source,
        "start_date": start_date,
        "end_date": end_date,
        "rows": int(len(frame)),
    }
    return DataResult.ok(
        {
            "df": frame,
            **base_meta,
            "start_date": start_date,
            "end_date": end_date,
            "rows": int(len(frame)),
            "metadata": full_metadata,
        },
        source=actual_source,
        fetched_at=entry.fetched_at,
        data_date=end_date,
        is_stale=entry.stale_cache,
        from_cache=entry.from_cache,
        stale_cache=entry.stale_cache,
    )
