"""基本面数据源共享部分：HTTP 会话、东财/统计局请求与通用工具。

从 data_access/market/fundamental.py 拆出。
"""
from data_access.paths import DATA_DIR
from typing import Optional
import json
import os
import re
import ssl
import urllib.request


_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

_EM_BASE_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"

_EM_HEADERS = {
    "Accept":          "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer":         "https://data.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
}

_DATA_DIR = str(DATA_DIR)

_STATS_BASE_URL = "https://data.stats.gov.cn/easyquery.htm"

_STATS_HEADERS = {
    "Accept":          "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6",
    "Accept-Encoding": "gzip, deflate, br",
    "Referer":         "https://data.stats.gov.cn/easyquery.htm?cn=C01",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "X-Requested-With": "XMLHttpRequest",
    "Origin":          "https://data.stats.gov.cn",
    "Connection":      "keep-alive",
    "Sec-Fetch-Site":  "same-origin",
    "Sec-Fetch-Mode":  "cors",
    "Sec-Fetch-Dest":  "empty",
}

def _get_stats_session():
    """创建并保持 stats.gov.cn 会话（先访问主页获取 cookie）。"""
    import requests
    session = requests.Session()
    session.headers.update(_STATS_HEADERS)
    # 先访问主页，获取 cookie
    try:
        session.get("https://data.stats.gov.cn/", timeout=10, verify=False)
    except Exception:
        pass
    return session

_stats_session_cache = None

def _stats_fetch_json(url: str, timeout: int = 15) -> dict:
    """从国家统计局 API 获取 JSON 数据（使用 requests + Session）。"""
    global _stats_session_cache
    if _stats_session_cache is None:
        _stats_session_cache = _get_stats_session()
    resp = _stats_session_cache.get(url, timeout=timeout, verify=False)
    resp.raise_for_status()
    return resp.json()

def _ensure_data_dir() -> None:
    os.makedirs(_DATA_DIR, exist_ok=True)

def _em_fetch_json(url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers=_EM_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        raw = resp.read().decode("utf-8")
    m = re.search(r"(?:datatable\w+|jQuery\w+)\((.+)\)\s*;?\s*$", raw, re.DOTALL)
    return json.loads(m.group(1) if m else raw)

def _em_extract_rows(data: dict) -> list:
    result = data.get("result") or {}
    if isinstance(result, dict):
        return result.get("data") or []
    return []

def _safe_float(value) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None
