"""Public, read-only CNY fund observations for the daily market report."""
from datetime import date, datetime
import json
import math
import re
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import pandas as pd
import requests

from data_access.contracts import DataResult
from .etf_v3 import wealth

ZONE = ZoneInfo("Asia/Shanghai")
PURCHASE = ("https://fund.eastmoney.com/Data/Fund_JJJZ_Data.aspx"
            "?t=8&page=1%2C50000&js=reData&sort=fcode%2Casc")
ETFS = {"513100": "纳指100", "513500": "标普500"}
ERRORS = (requests.RequestException, ValueError, KeyError, TypeError, IndexError,
          AttributeError, OverflowError, OSError)


def get(url):
    response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=(4, 12))
    response.raise_for_status()
    return response.content


def amount(raw):
    text = str(raw).strip()
    if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,4})?", text):
        value = float(text)
        # Sentinel values in the vendor feed are not confirmed trading limits.
        if 0 < value < 1_000_000_000:
            return value
    return None


def purchase(status, minimum, limit, source):
    status = {"限大额": "限大额", "限制大额申购": "限大额", "暂停申购": "暂停申购",
              "开放申购": "开放申购", "封闭期": "封闭期"}.get(status, "待核实")
    active = status in ("开放申购", "限大额")
    return dict(status=status, minimum=amount(minimum) if active else None,
                limit=amount(limit) if active else None, source=source)


def parse_purchase(raw, names, today):
    text = raw.decode("utf-8-sig")
    start = re.search(r"\bdatas\s*:\s*\[", text)
    if not start:
        raise ValueError("missing fund table")
    rows, end = json.JSONDecoder().raw_decode(text, start.end()-1)
    stamp = re.search(r'showday\s*:\s*\[\s*"(\d{4}-\d{2}-\d{2})"', text[end:])
    if not stamp or not 0 <= (today-date.fromisoformat(stamp[1])).days <= 5:
        raise ValueError("invalid reference date")
    found = {}
    for row in rows:
        if not isinstance(row, list) or not row or row[0] not in names:
            continue
        code = row[0]
        if code in found or len(row) != 13 or row[1] != names[code]:
            found[code] = purchase("", None, None, "名称或字段异常")
        else:
            found[code] = purchase(row[5], row[8], row[9], "汇总表")
    if not found:
        raise ValueError("no expected funds")
    return found, stamp[1]


def parse_detail(raw, code, name):
    page = BeautifulSoup(raw.decode("utf-8-sig"), "html.parser")
    if not page.title or not page.title.get_text(strip=True).startswith(f"{name}({code})"):
        raise ValueError("unexpected fund")
    for item in page.select(".staticItem"):
        title, cell = item.select_one(".itemTit"), item.select_one(".staticCell")
        if title and cell and title.get_text(strip=True).startswith("交易状态"):
            text = cell.get_text(" ", strip=True)
            status = re.match(r"暂停申购|开放申购|限大额|限制大额申购|封闭期", text)
            limit = re.search(r"单日累计购买上限\s*([0-9.]+)\s*元", text)
            return purchase(status[0] if status else "", None, limit[1] if limit else None, "详情页")
    raise ValueError("no purchase status")


def fetch_purchase(names, today, read=get) -> DataResult:
    try:
        found, stamp = parse_purchase(read(PURCHASE), names, today)
    except ERRORS:
        return DataResult.failed("申购表缺失、日期异常或格式变化", source=PURCHASE)
    missing = [k for k in names if k not in found]
    # Cap requests during an upstream outage. Never infer a suspension from absence.
    for code in missing[:4]:
        try:
            url = f"https://fund.eastmoney.com/{code}.html"
            found[code] = parse_detail(read(url), code, names[code])
        except ERRORS:
            pass
    for code in missing:
        found.setdefault(code, purchase("", None, None, "缺记录"))
    return DataResult.ok({"funds": found}, data_date=stamp, source=PURCHASE)


def nav_history(code, raw, today):
    chained = wealth(code, raw)
    rows = json.loads(re.search(r"Data_netWorthTrend\s*=\s*([^;]+);", raw.decode("utf-8-sig"))[1])
    dates = chained.index.date
    units = pd.Series([r["y"] for r in rows], index=dates, dtype=float)
    valid = dates < today
    units = units[valid]
    if units.empty or not math.isfinite(units.iloc[-1]) or units.iloc[-1] <= 0:
        raise ValueError("invalid NAV")
    return units, chained[valid]


def closes(code, raw, today):
    chart = json.loads(raw)["chart"]["result"][0]
    if chart["meta"]["symbol"] != code+".SS" or chart["meta"]["currency"] != "CNY":
        raise ValueError("wrong exchange or currency")
    quote = chart["indicators"]["quote"][0]
    result = {}
    for ts, price, vol in zip(chart["timestamp"], quote["close"], quote["volume"], strict=True):
        day = datetime.fromtimestamp(ts, ZONE).date()
        if day >= today or price is None or not vol or vol <= 0:
            continue
        if day in result or not math.isfinite(price) or price <= 0:
            raise ValueError("invalid close")
        result[day] = round(price, 3)
    return result


def fetch_etf(code, today, read=get) -> DataResult:
    if code not in ETFS:
        return DataResult.failed("unsupported fund")
    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    quotes = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.SS?range=3mo&interval=1d"
    out = {}
    try:
        units, levels = nav_history(code, read(url), today)
        day = units.index[-1]
        out.update(nav_date=day.isoformat(), nav=float(units.iloc[-1]))
        for n in (5, 20):
            if len(levels) > n:
                out[f"r{n}"] = float(levels.iloc[-1]/levels.iloc[-1-n]-1)
        if len(levels) >= 250:
            out["dd"] = float(1-levels.iloc[-1]/levels.iloc[-250:].max())
    except ERRORS:
        out.clear()
    try:
        prices = closes(code, read(quotes), today)
        latest = max(prices)
        out.update(close_date=latest.isoformat(), close=prices[latest])
        # Last disclosed NAV date only. Never divide today's quote by an older NAV.
        if "nav" in out and day in prices and (today-day).days <= 5:
            out.update(gap=prices[day]/out["nav"]-1, paired_close=prices[day])
    except ERRORS:
        pass
    stamps = [out[k] for k in ("close_date", "nav_date") if k in out]
    if not stamps:
        return DataResult.failed("未取得净值或收盘价", source=url)
    return DataResult.ok(out, source=url+" "+quotes, data_date=min(stamps),
                         is_stale=(today-date.fromisoformat(min(stamps))).days > 5)
