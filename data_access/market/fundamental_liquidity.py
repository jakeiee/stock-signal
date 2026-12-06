"""宏观流动性数据：M1/M2、10 年国债收益率与社融，含 CSV 缓存。

从 data_access/market/fundamental.py 拆出。
"""
from typing import Optional
import csv
import json
import os
import time
import urllib.request
from data_access.market.fundamental_common import _DATA_DIR, _EM_BASE_URL, _EM_HEADERS, _SSL_CTX, _em_extract_rows, _em_fetch_json, _ensure_data_dir, _safe_float
from data_access.market.fundamental_social_finance import fetch_social_finance
from data_access.market.fundamental_supply_demand import _parse_month_period


_LIQ_CSV_PATH = os.path.join(_DATA_DIR, "liquidity.csv")

_LIQ_CSV_FIELDS = [
    "period",
    "m2_yoy",           # M2 同比增速（%）
    "m2_bal",           # M2 余额（亿元）
    "m1_yoy",           # M1 同比增速（%）
    "bond_10y",         # 10年国债到期收益率YTM（%）
    "bond_10y_code",    # 使用的国债代码
    "bond_10y_price",   # 国债收盘价（元/百元面值）
    "social_fin_yoy",   # 社融存量同比（%）
    "source",
]

def _read_liq_csv() -> dict:
    """读取宏观流动性 CSV 缓存，返回 {period: row_dict}。"""
    if not os.path.isfile(_LIQ_CSV_PATH):
        return {}
    result = {}
    with open(_LIQ_CSV_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            p = row.get("period", "").strip()
            if not p:
                continue
            result[p] = {
                "period":         p,
                "m2_yoy":         _safe_float(row.get("m2_yoy")),
                "m2_bal":         _safe_float(row.get("m2_bal")),
                "m1_yoy":         _safe_float(row.get("m1_yoy")),
                "bond_10y":       _safe_float(row.get("bond_10y")),
                "bond_10y_code":  row.get("bond_10y_code", ""),
                "bond_10y_price": _safe_float(row.get("bond_10y_price")),
                "social_fin_yoy": _safe_float(row.get("social_fin_yoy")),
                "source":         row.get("source", ""),
            }
    return result

def _write_liq_csv(records: dict) -> None:
    """将 {period: row_dict} 写入流动性 CSV，按 period 升序。"""
    _ensure_data_dir()
    with open(_LIQ_CSV_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=_LIQ_CSV_FIELDS)
        writer.writeheader()
        for p in sorted(records.keys()):
            row = records[p]
            writer.writerow({
                k: ("" if row.get(k) is None else row[k])
                for k in _LIQ_CSV_FIELDS
            })

def _calc_bond_ytm(
    price: float,
    coupon_rate: float,
    maturity_date,
    face: float = 100.0,
    ref_date=None,
) -> Optional[float]:
    """
    通过二分法计算债券到期收益率（YTM，年化，简化年付息模型）。

    Args:
        price:        净价（元/百元面值，如 102.651）
        coupon_rate:  票面利率（%，如 2.1）
        maturity_date:到期日（datetime.date）
        face:         面值（默认100元）
        ref_date:     计算基准日（默认今日）

    Returns:
        YTM（%，保留4位小数），计算失败返回 None。
    """
    import datetime
    if ref_date is None:
        ref_date = datetime.date.today()
    if isinstance(maturity_date, str):
        maturity_date = datetime.date.fromisoformat(maturity_date)

    T = (maturity_date - ref_date).days / 365.0
    if T <= 0:
        return None

    coupon = face * coupon_rate / 100.0
    n = max(1, int(T))

    def _pv(ytm):
        pv = 0.0
        for i in range(1, n + 1):
            pv += coupon / (1 + ytm) ** i
        pv += face / (1 + ytm) ** n
        return pv

    try:
        lo, hi = 0.0001, 0.50
        for _ in range(200):
            mid = (lo + hi) / 2
            if _pv(mid) > price:
                lo = mid
            else:
                hi = mid
        return round(mid * 100, 4)
    except Exception:
        return None

_BOND_10Y_INFO = {
    # 代码     : (票面利率%, 到期日)
    "019753": (2.10, "2034-11-18"),   # 24国债17（当前活跃）
    "019748": (2.10, "2034-09-18"),   # 24国债14
    "019740": (2.25, "2034-08-18"),   # 24国债08
    "019735": (2.33, "2034-06-18"),   # 24国债04
    "019731": (2.53, "2034-04-18"),   # 24国债01
}

def _fetch_bond_10y_price(bond_code: str, timeout: int = 10) -> Optional[float]:
    """
    通过 push2his K线接口获取指定国债代码最新收盘价。
    """
    import datetime
    today_str = datetime.date.today().strftime("%Y%m%d")
    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        f"?secid=1.{bond_code}"
        "&fields1=f1,f2,f3,f4,f5,f6"
        "&fields2=f51,f52,f53,f54,f55,f56"
        "&klt=101&fqt=1"
        "&beg=20260101"
        f"&end={today_str}"
        "&smplmt=10&lmt=10"
    )
    req = urllib.request.Request(url, headers=_EM_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    klines = (data.get("data") or {}).get("klines") or []
    if not klines:
        return None
    # 取最后一条：格式 "日期,开盘,收盘,最高,最低,成交量"
    last = klines[-1].split(",")
    close_price = _safe_float(last[2]) if len(last) >= 3 else None
    return close_price

def _fetch_bond_10y_chinamoney(timeout: int = 15) -> Optional[float]:
    """
    从中国外汇交易中心（ChinaMoney）获取10年国债收益率。

    API: https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/currency/sdds-intr-rate.json

    返回:
        10年国债收益率（%），如 1.83；失败返回 None
    """
    try:
        ts = int(time.time() * 1000)
        url = f"https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/currency/sdds-intr-rate.json?t={ts}"
        headers = {
            "accept": "application/json, text/javascript, */*; q=0.01",
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6",
            "sec-ch-ua": "\"Not:A-Brand\";v=\"99\", \"Microsoft Edge\";v=\"145\", \"Chromium\";v=\"145\"",
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": "\"macOS\"",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "x-requested-with": "XMLHttpRequest",
        }
        req = urllib.request.Request(url, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        bond_10y = _safe_float(data.get("data", {}).get("bond10Y"))
        return bond_10y
    except Exception as e:
        print(f"[ChinaMoney国债] 获取失败: {e}")
        return None

def fetch_macro_liquidity(timeout: int = 20) -> dict:
    """
    获取宏观流动性指标：M2 同比增速、10年国债收益率（YTM）、社融增速。

    数据获取策略：
      M2：东方财富 RPT_ECONOMY_CURRENCY_SUPPLY 接口（最新2条）
          字段：BASIC_CURRENCY_SAME（M2同比%）、BASIC_CURRENCY（余额亿元）
          CURRENCY_SAME（M1同比%）
      10年国债收益率：
          - 中国外汇交易中心（ChinaMoney）API
            https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/currency/sdds-intr-rate.json
          - 直接返回10年国债收益率（bond10Y字段），无须计算
      社融存量同比：
          - 使用国家统计局接口 fetch_social_finance()

      全部接口失败 → 降级读取 CSV 缓存最新一条。
      接口成功后回写 CSV 缓存。

    Args:
        timeout: 请求超时时间（秒）

    Returns:
        {
            "period":         str,    # 如 "2026-02"（以 M2 数据月份为准）
            "m2_yoy":         float,  # M2 同比增速（%）
            "m2_bal":         float,  # M2 余额（亿元）
            "m1_yoy":         float,  # M1 同比增速（%）
            "bond_10y":       float,  # 10年国债 YTM（%）
            "bond_10y_code":  str,    # 数据来源标识（chinamoney）
            "bond_10y_price": float,  # 对应债券最新收盘价（ChinaMoney不需要）
            "social_fin_yoy": float|None,  # 社融存量同比（%）
            "source":         str,
        }
        失败时：{"error": str}

    评分参考（scorer.py 使用）：
        M2 同比:
            ≥ 10%  → 货币宽松，流动性充裕           +1
            7–10%  → 正常偏松                         0
            < 7%   → 货币偏紧，流动性收缩             -1
        10年国债收益率:
            下行（当月 vs 上月 环比下行）            +0.5（附加）
            上行（当月 vs 上月 环比上行）            -0.5（附加）
            绝对水平：
            < 2%   → 利率低位，估值溢价               +1
            2–3%   → 利率正常                          0
            > 3%   → 利率偏高，高估值成长股承压       -1
        社融同比:
            ≥ 12%  → 融资旺盛，经济增长动力强         +1
            8–12%  → 正常偏松                          0
            5–8%   → 偏弱，稳增长压力                 -1
            < 5%   → 融资低迷                         -2
    """
    m2_data:   dict = {}
    bond_data: dict = {}
    sf_data:   dict = {}
    ts = int(time.time() * 1000)

    # ── M2 ──────────────────────────────────────────────────────────────
    try:
        url_m2 = (
            f"{_EM_BASE_URL}"
            "?columns=REPORT_DATE%2CTIME%2CBASIC_CURRENCY%2CBASIC_CURRENCY_SAME"
            "%2CCURRENCY%2CCURRENCY_SAME%2CFREE_CASH%2CFREE_CASH_SAME"
            "&pageNumber=1&pageSize=2"
            "&sortColumns=REPORT_DATE&sortTypes=-1"
            f"&source=WEB&client=WEB&reportName=RPT_ECONOMY_CURRENCY_SUPPLY&_={ts}"
        )
        d_m2   = _em_fetch_json(url_m2, timeout=timeout)
        rows_m = _em_extract_rows(d_m2)
        if rows_m:
            r = rows_m[0]
            period_m = _parse_month_period(str(r.get("TIME", "")))
            m2_data  = {
                "period":  period_m,
                "m2_yoy":  _safe_float(r.get("BASIC_CURRENCY_SAME")),
                "m2_bal":  _safe_float(r.get("BASIC_CURRENCY")),   # 亿元
                "m1_yoy":  _safe_float(r.get("CURRENCY_SAME")),
            }
    except Exception as e:
        m2_data = {"_err": f"M2接口失败：{e}"}

    # ── 10年国债收益率（YTM）────────────────────────────────────────────
    # 数据源：中国外汇交易中心（ChinaMoney）API
    # API: https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/currency/sdds-intr-rate.json
    bond_yield = _fetch_bond_10y_chinamoney(timeout=min(timeout, 10))
    if bond_yield is not None:
        bond_data = {
            "bond_10y":       bond_yield,
            "bond_10y_code":  "chinamoney",
            "bond_10y_price": None,
        }
    else:
        bond_data = {"_err": "ChinaMoney API 获取失败"}

    # ── 社融存量同比（使用国家统计局接口）────────────────────────────────
    try:
        sf_result = fetch_social_finance(timeout=timeout)
        if sf_result.get("error"):
            sf_data = {"_err": sf_result["error"]}
        else:
            sf_data = sf_result.get("data") or {}
    except Exception as e:
        sf_data = {"_err": f"社融接口失败：{e}"}

    # ── 全部失败 → 降级 CSV 缓存 ─────────────────────────────────────────
    all_m2_err = "_err" in m2_data
    all_bond_err = "_err" in bond_data
    all_sf_err = "_err" in sf_data

    if all_m2_err and all_bond_err and all_sf_err:
        try:
            cached = _read_liq_csv()
            if cached:
                latest_period = sorted(cached.keys())[-1]
                rec = cached[latest_period].copy()
                rec["source"] = "csv_cache"
                return {"data": rec, "error": None}
        except Exception:
            pass
        errs = "; ".join(
            v for v in [m2_data.get("_err"), bond_data.get("_err"), sf_data.get("_err")] if v
        )
        return {"data": None, "error": f"宏观流动性全部接口失败：{errs}"}

    # ── 合并结果 ─────────────────────────────────────────────────────────
    period = m2_data.get("period") or bond_data.get("period") or sf_data.get("period") or "unknown"
    result = {
        "period":         period,
        "m2_yoy":         m2_data.get("m2_yoy"),
        "m2_bal":         m2_data.get("m2_bal"),
        "m1_yoy":         m2_data.get("m1_yoy"),
        "bond_10y":       bond_data.get("bond_10y"),
        "bond_10y_code":  bond_data.get("bond_10y_code", ""),
        "bond_10y_price": bond_data.get("bond_10y_price"),
        "social_fin_yoy": sf_data.get("sf_yoy"),   # 社融存量同比
        "source":         "eastmoney+stats.gov.cn",
    }

    # 回写 CSV 缓存
    try:
        cached = _read_liq_csv()
        cached[period] = result
        _write_liq_csv(cached)
    except Exception:
        pass

    return {"data": result, "error": None}
