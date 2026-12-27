"""新浪财经公开外盘期货与美元指数实时行情接入层。

遵循 `.codebuddy/rules/02-DATA-SOURCES.md` 与 `data_access/contracts.py`：
  - 仅做获取、字段解析、校验与元数据封装，不做投资判断；
  - 所有公开取数入口返回 `DataResult`；
  - 严禁关闭 TLS 证书校验，严禁静默伪造空数据或用零值替代；
  - 用于在东财 push2his / 雪球匿名接口不可用时，提供合法免登录的美元指数(DXY)与外盘主连报价。
"""

import re
from typing import Any, Callable, Dict, Iterable, List, Optional

import pandas as pd
import requests

from data_access.contracts import DataResult

SINA_HQ_URL = "https://hq.sinajs.cn/list="
SINA_DXY_SOURCE = "sina_dxy_realtime"
SINA_FUTURES_SOURCE = "sina_global_futures"

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://finance.sina.com.cn/",
}

SINA_GLOBAL_FUTURES_META: Dict[str, Dict[str, str]] = {
    "hf_ES": {"symbol": "ES", "name": "标普500期货", "category": "global_index", "currency": "USD"},
    "hf_NQ": {"symbol": "NQ", "name": "纳指100期货", "category": "global_index", "currency": "USD"},
    "hf_YM": {"symbol": "YM", "name": "道琼斯期货", "category": "global_index", "currency": "USD"},
    "hf_GC": {"symbol": "GC", "name": "COMEX黄金期货", "category": "commodity", "currency": "USD"},
    "hf_CL": {"symbol": "CL", "name": "WTI原油期货", "category": "commodity", "currency": "USD"},
}

_LINE_RE = re.compile(r'var\s+hq_str_([A-Za-z0-9_]+)="([^"]*)";?')


def _parse_sina_lines(text: str) -> Dict[str, List[str]]:
    parsed: Dict[str, List[str]] = {}
    for line in (text or "").splitlines():
        m = _LINE_RE.search(line.strip())
        if not m:
            continue
        code, body = m.group(1), m.group(2).strip()
        if body:
            parsed[code] = [part.strip() for part in body.split(",")]
    return parsed


def _to_pos_float(raw: str) -> Optional[float]:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _parse_diniw_fields(fields: List[str]) -> Optional[Dict[str, Any]]:
    """解析新浪 DINIW 美元指数报文：time,price,?,prev_close,?,open,high,low,?,name,date"""
    if len(fields) < 11:
        return None
    price = _to_pos_float(fields[1])
    prev_close = _to_pos_float(fields[3])
    trade_date = fields[10] if re.match(r"^\d{4}-\d{2}-\d{2}$", fields[10]) else None
    if price is None or not trade_date:
        return None
    chg_pct = round((price / prev_close - 1.0) * 100.0, 4) if prev_close else None
    return {
        "symbol": "DXY",
        "sina_code": "DINIW",
        "name": "美元指数",
        "price": price,
        "prev_close": prev_close,
        "chg_pct": chg_pct,
        "open": _to_pos_float(fields[5]),
        "high": _to_pos_float(fields[6]),
        "low": _to_pos_float(fields[7]),
        "time": fields[0],
        "date": trade_date,
        "currency": "INDEX",
    }


def _parse_hf_fields(sina_code: str, fields: List[str]) -> Optional[Dict[str, Any]]:
    """解析新浪 hf_* 外盘期货报文：price,?,bid,ask,high,low,time,prev_settle,open,...,date,name,..."""
    if len(fields) < 14:
        return None
    price = _to_pos_float(fields[0])
    prev_settle = _to_pos_float(fields[7])
    trade_date = fields[12] if re.match(r"^\d{4}-\d{2}-\d{2}$", fields[12]) else None
    if price is None or not trade_date:
        return None
    meta = SINA_GLOBAL_FUTURES_META.get(sina_code, {})
    chg_pct = round((price / prev_settle - 1.0) * 100.0, 4) if prev_settle else None
    return {
        "symbol": meta.get("symbol", sina_code),
        "sina_code": sina_code,
        "name": meta.get("name", fields[13] or sina_code),
        "category": meta.get("category", "futures"),
        "price": price,
        "prev_settle": prev_settle,
        "chg_pct": chg_pct,
        "open": _to_pos_float(fields[8]),
        "high": _to_pos_float(fields[4]),
        "low": _to_pos_float(fields[5]),
        "time": fields[6],
        "date": trade_date,
        "currency": meta.get("currency", "USD"),
    }


def fetch_sina_dxy(
    *,
    timeout: int = 10,
    http_get: Callable[..., Any] = requests.get,
) -> DataResult:
    """获取新浪公开美元指数（DINIW）实时报价。"""
    try:
        resp = http_get(f"{SINA_HQ_URL}DINIW", headers=_HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        parsed = _parse_sina_lines(resp.text)
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"{type(exc).__name__}: {exc}", source=SINA_DXY_SOURCE)

    fields = parsed.get("DINIW")
    if not fields:
        return DataResult.failed("新浪 DINIW 报文为空", source=SINA_DXY_SOURCE)

    record = _parse_diniw_fields(fields)
    if record is None:
        return DataResult.failed("新浪 DINIW 报文结构不合法或价格非正", source=SINA_DXY_SOURCE)

    return DataResult.ok(
        record,
        source=SINA_DXY_SOURCE,
        data_date=record["date"],
    )


def fetch_sina_global_futures(
    sina_codes: Optional[Iterable[str]] = None,
    *,
    timeout: int = 10,
    http_get: Callable[..., Any] = requests.get,
) -> DataResult:
    """获取新浪公开外盘指数/商品期货实时报价（ES/NQ/YM/GC/CL）。"""
    codes = [str(c).strip() for c in (sina_codes or SINA_GLOBAL_FUTURES_META.keys()) if str(c).strip()]
    if not codes:
        return DataResult.failed("期货代码列表为空", source=SINA_FUTURES_SOURCE)

    try:
        resp = http_get(f"{SINA_HQ_URL}{','.join(codes)}", headers=_HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        parsed = _parse_sina_lines(resp.text)
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"{type(exc).__name__}: {exc}", source=SINA_FUTURES_SOURCE)

    items: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []
    dates: List[str] = []
    for code in codes:
        fields = parsed.get(code)
        rec = _parse_hf_fields(code, fields) if fields else None
        if rec is None:
            missing.append(code)
            continue
        items[rec["symbol"]] = rec
        dates.append(rec["date"])

    if not items:
        return DataResult.failed(
            f"新浪外盘期货全部解析失败: {', '.join(missing)}",
            source=SINA_FUTURES_SOURCE,
            missing_fields=tuple(missing),
        )

    return DataResult.ok(
        {
            "items": items,
            "df": pd.DataFrame(list(items.values())),
            "rows": len(items),
        },
        source=SINA_FUTURES_SOURCE,
        data_date=max(dates) if dates else None,
        missing_fields=tuple(missing),
    )
