"""场内 ETF 实时报价。

替代原 tushare.get_realtime_quotes（需 token 且常返回空），改用免注册的公开行情：
  主源：东方财富 push2 ulist.np（批量 secid）
  备源：新浪 hq.sinajs（逐只查询）

返回约定：
  {"prices": {code: price}, "source": str, "fetched_at": str,
   "missing": [code], "error": str|None}
  取不到报价的代码进入 missing，绝不以 0 冒充真实价格。
"""

import json
import urllib.request
from datetime import datetime
from typing import Any, Dict, List

_HEADERS = {
    "Accept": "*/*",
    "Referer": "https://data.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}
_SINA_HEADERS = {**_HEADERS, "Referer": "https://finance.sina.com.cn/"}


def _market_prefix(code: str) -> str:
    """6 位代码 → 东财 secid 市场前缀（1=沪，0=深）。"""
    return "1" if code.startswith(("5", "6", "9")) else "0"


def _sina_symbol(code: str) -> str:
    return ("sh" if _market_prefix(code) == "1" else "sz") + code


def _fetch_eastmoney(codes: List[str], timeout: int) -> Dict[str, float]:
    secids = ",".join(f"{_market_prefix(c)}.{c}" for c in codes)
    url = (
        "https://push2.eastmoney.com/api/qt/ulist.np/get"
        f"?secids={secids}&fields=f12,f14,f2,f18&fltt=2&invt=2"
    )
    request = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    diff = ((payload.get("data") or {}).get("diff")) or []
    prices: Dict[str, float] = {}
    for item in diff:
        code = str(item.get("f12", ""))
        price = item.get("f2")
        try:
            value = float(price)
        except (TypeError, ValueError):
            continue
        if code and value > 0:
            prices[code] = value
    return prices


def _fetch_sina(codes: List[str], timeout: int) -> Dict[str, float]:
    symbols = ",".join(_sina_symbol(c) for c in codes)
    url = f"https://hq.sinajs.cn/list={symbols}"
    request = urllib.request.Request(url, headers=_SINA_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode("gbk", errors="ignore")
    prices: Dict[str, float] = {}
    for line in text.splitlines():
        if "=" not in line or '"' not in line:
            continue
        symbol = line.split("=")[0].split("_")[-1].strip()
        fields = line.split('"')[1].split(",")
        if len(fields) < 4 or not symbol:
            continue
        try:
            value = float(fields[3])
        except (TypeError, ValueError):
            continue
        code = symbol[2:]
        if code and value > 0:
            prices[code] = value
    return prices


def fetch_etf_realtime_prices(codes: List[str], timeout: int = 10) -> Dict[str, Any]:
    """批量获取场内 ETF 最新价。

    Args:
        codes: 6 位 ETF 代码列表
        timeout: 单次请求超时（秒）

    Returns:
        {"prices", "source", "fetched_at", "missing", "error"}
    """
    codes = [str(c).strip() for c in codes if str(c).strip()]
    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not codes:
        return {"prices": {}, "source": "none", "fetched_at": fetched_at,
                "missing": [], "error": "codes 为空"}

    errors: List[str] = []
    prices: Dict[str, float] = {}
    source = "none"
    for name, fetcher in (("eastmoney push2", _fetch_eastmoney), ("sina hq", _fetch_sina)):
        try:
            prices = fetcher(codes, timeout)
        except Exception as exc:
            errors.append(f"{name}:{type(exc).__name__}:{exc}")
            continue
        if prices:
            source = name
            break

    missing = [c for c in codes if c not in prices]
    return {
        "prices": prices,
        "source": source if prices else "none",
        "fetched_at": fetched_at,
        "missing": missing,
        "error": None if prices else "; ".join(errors) or "无有效报价",
    }
