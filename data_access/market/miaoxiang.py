import os
import time
from typing import Dict, List, Optional

import requests

from data_access.contracts import DataResult


QUERY_URL = "https://mkapi2.dfcfs.com/finskillshub/api/claw"
POSITION_URLS = (
    "https://miaoxiang.mxapi.com/api/selfselect/list",
    "https://miaoxiang.mxapi.com/api/position/list",
    "https://api.miaoxiang.cn/selfselect/list",
)


def _api_key(value: Optional[str]) -> str:
    key = (value or os.environ.get("MX_APIKEY", "")).strip()
    if not key:
        raise RuntimeError("MX_APIKEY is not configured")
    return key


def query_miaoxiang(
    question: str,
    api_key: Optional[str] = None,
    timeout: int = 30,
) -> DataResult:
    try:
        key = _api_key(api_key)
        response = requests.post(
            QUERY_URL,
            headers={"Content-Type": "application/json", "apikey": key},
            json={"question": question, "api_type": "stock", "req_num": 10},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        status = str(data.get("status", ""))
        if status == "113":
            raise RuntimeError("妙想API今日配额已用尽")
        if status != "000":
            raise RuntimeError(
                f"妙想API错误: status={status}, msg={data.get('msg', '')}"
            )
        items = data.get("results", [])
        if not items:
            raise RuntimeError("妙想API返回空结果")
        return DataResult.ok({"items": items}, source="Miaoxiang query API")
    except Exception as exc:
        return DataResult.failed(
            f"Miaoxiang query failed: {type(exc).__name__}: {exc}",
            source="Miaoxiang query API",
            payload={"items": []},
        )


def _normalize_positions(data: Dict[str, object]) -> List[Dict[str, object]]:
    records = data.get("data", []) or data.get("result", []) or data.get("list", [])
    if isinstance(records, dict):
        records = [records]
    positions = []
    for item in records:
        code = str(item.get("code", item.get("stock_code", ""))).strip()
        if not code:
            continue
        positions.append(
            {
                "code": code,
                "name": item.get("name", item.get("stock_name", "")),
                "amount": float(item.get("amount", item.get("shares", 0))),
                "cost": float(item.get("cost", item.get("avg_cost", 0))),
            }
        )
    return positions


def fetch_miaoxiang_positions(
    api_key: Optional[str] = None,
    timeout: int = 30,
) -> DataResult:
    try:
        key = _api_key(api_key)
    except Exception as exc:
        return DataResult.failed(
            str(exc), source="Miaoxiang positions", payload={"positions": []}
        )

    body = {"apikey": key, "timestamp": int(time.time() * 1000)}
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "X-API-Key": key,
    }
    errors = []
    valid_empty_response = False
    for url in POSITION_URLS:
        try:
            response = requests.post(
                url, headers=headers, json=body, timeout=timeout
            )
            response.raise_for_status()
            data = response.json()
            if data.get("code") != 0 and not data.get("success"):
                raise RuntimeError(
                    f"upstream rejected request: code={data.get('code')}"
                )
            positions = _normalize_positions(data)
            if positions:
                return DataResult.ok(
                    {"positions": positions}, source="Miaoxiang positions"
                )
            valid_empty_response = True
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
    if valid_empty_response:
        return DataResult.ok({"positions": []}, source="Miaoxiang positions")
    return DataResult.failed(
        "Miaoxiang positions failed: " + " | ".join(errors),
        source="Miaoxiang positions",
        payload={"positions": []},
    )
