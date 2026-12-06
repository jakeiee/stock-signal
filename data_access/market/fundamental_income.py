"""居民人均可支配收入数据，含 CSV 缓存。

从 data_access/market/fundamental.py 拆出。
"""
import csv
import json
import os
import time
from data_access.market.fundamental_common import _DATA_DIR, _STATS_BASE_URL, _ensure_data_dir, _safe_float, _stats_fetch_json


_DI_CSV_PATH = os.path.join(_DATA_DIR, "disposable_income.csv")

_DI_CSV_FIELDS = [
    "period",
    "income_yoy",       # 人均可支配收入同比增速（%）
    "real_yoy",         # 扣除价格因素后实际增速（%）
    "source",
]

# 备用源：东方财富宏观（统计局 API 返回 403 时启用）
_EM_INCOME_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?reportName=RPT_ECONOMY_INCOME&columns=ALL&source=WEB"
    "&sortColumns=REPORT_DATE&sortTypes=-1&pageNumber=1&pageSize=12"
)


def _fetch_income_from_eastmoney(timeout: int = 20) -> dict:
    """备用源：东方财富宏观「居民人均可支配收入」累计同比。

    统计局 API 持续返回 403 时使用。口径为累计同比（ACCUMULATE_SAME），
    与统计局 A050102 累计增长一致；实际增速（real_yoy）东财不提供，置 None。
    """
    import requests

    from data_access.market.fundamental_common import _EM_HEADERS

    resp = requests.get(_EM_INCOME_URL, headers=_EM_HEADERS, timeout=timeout)
    resp.raise_for_status()
    rows = (resp.json().get("result") or {}).get("data") or []
    if not rows:
        raise RuntimeError("东财收入接口返回空数据")

    def _period(row: dict) -> str:
        raw = (row.get("REPORT_DATE") or "")[:10]
        year, month = raw.split("-")[:2]
        quarter = {"03": "Q1", "06": "Q2", "09": "Q3", "12": "Q4"}.get(month)
        if not quarter:
            raise RuntimeError(f"无法识别报告期: {raw}")
        return f"{year}{quarter}"

    best = None
    for row in rows:
        yoy = _safe_float(row.get("ACCUMULATE_SAME"))
        if yoy is None:
            continue
        try:
            period = _period(row)
        except (RuntimeError, ValueError):
            continue
        if best is None or period > best["period"]:
            best = {"period": period, "income_yoy": round(yoy, 1), "real_yoy": None}

    if best is None:
        raise RuntimeError("东财收入接口未找到累计同比数据")
    best["source"] = "eastmoney"
    return best

def _fetch_income_from_stats(timeout: int = 20) -> dict:
    """主源：国家统计局 API（dbcode=hgjd, 指标 A050102 累计增长%）。

    实测 2026-12-06 该接口持续返回 403，因此由调度器按注册表优先级
    自动降级到东财备用源。
    """
    ts = int(time.time() * 1000)
    import urllib.parse as _up
    dfwds_val = _up.quote(
        json.dumps([
            {"wdcode": "zb", "valuecode": "A0501"},
            {"wdcode": "sj", "valuecode": "LAST10"},
        ])
    )
    url = (
        f"{_STATS_BASE_URL}"
        f"?m=QueryData&dbcode=hgjd&rowcode=sj&colcode=zb"
        f"&wds=%5B%5D"
        f"&dfwds={dfwds_val}"
        f"&k1={ts}"
    )
    print(f"[接口URL] {url}")
    data = _stats_fetch_json(url, timeout=timeout)

    returndata = data.get("returndata", {})
    datanodes = returndata.get("datanodes", [])
    print(f"[原始数据] {json.dumps(data, ensure_ascii=False)[:500]}")

    if not datanodes:
        raise RuntimeError("国家统计局接口返回空数据")

    # 查找 A050102（居民人均可支配收入_累计增长%）的最新数据
    # 数据结构：{"code": "zb.A050102_sj.2025D", "data": {"data": 4.9939...}}
    yoy_data = {}  # {"2025D": 4.9939, "2025C": 5.2, ...}
    for node in datanodes:
        code = node.get("code", "")
        if "A050102" in code:
            period_key = code.split(".")[-1]  # 如 "2025D"
            val = node.get("data", {}).get("data")
            hasdata = node.get("data", {}).get("hasdata", False)
            if val and hasdata:
                yoy_data[period_key] = val

    print(f"[计算步骤] A050102 各期数据: {yoy_data}")

    if not yoy_data:
        raise RuntimeError("未找到居民人均收入同比增速数据(A050102)")

    sorted_periods = sorted(yoy_data.keys(), reverse=True)
    latest_period = sorted_periods[0]  # 如 "2025D"
    income_yoy = yoy_data[latest_period]

    # 转换period格式: 2025D -> 2025Q4, 2025C -> 2025Q3, 2025B -> 2025Q2, 2025A -> 2025Q1
    period_map = {"D": "Q4", "C": "Q3", "B": "Q2", "A": "Q1"}
    period_type = latest_period[-1]
    period_year = latest_period[:-1]
    period_label = period_map.get(period_type, "")
    display_period = f"{period_year}{period_label}"

    print(f"[计算步骤] 最新期={latest_period} → period={display_period}, income_yoy={income_yoy}%")
    print(f"[最终结果] period={display_period}, income_yoy={round(income_yoy, 1)}%")

    return {
        "period":       display_period,
        "income_yoy":   round(income_yoy, 1),
        "real_yoy":     None,
        "source":       "stats.gov.cn",
    }


def _cache_income(result: dict) -> None:
    """回写 CSV 缓存（失败不影响主流程）。"""
    try:
        cached = _read_di_csv()
        cached[result["period"]] = result
        _write_di_csv(cached)
    except Exception:
        pass


def fetch_disposable_income(timeout: int = 20) -> dict:
    """
    获取全国居民人均可支配收入增速（季度）。

    数据源由 `data_access.source_registry` 与 `source_scheduler` 统一调度：
      p1 东财宏观（em_macro）  —— 当前可用主源
      p2 国家统计局（stats_gov_api） —— 403 已阻断，作为备用登记

    Returns:
        {
            "period":     str,    # 如 "2026Q3"
            "income_yoy": float,  # 人均可支配收入同比增速（%）
            "real_yoy":   float|None,  # 扣除价格因素后实际增速（%）
            "source":     str,
        }
        失败时：{"data": None, "error": str}

    评分参考：
        实际增速 ≥ 6%  → 收入强劲增长，消费/可选板块预期改善  +1
        4–6%          → 正常                                    0
        2–4%          → 偏弱，可选消费谨慎                     -1
        < 2%          → 居民收入压力大，消费板块下行风险         -2
    """
    from data_access.source_scheduler import resolve

    resolution = resolve(
        "disposable_income",
        {
            "em_macro": lambda: _fetch_income_from_eastmoney(timeout=timeout),
            "stats_gov_api": lambda: _fetch_income_from_stats(timeout=timeout),
        },
    )
    print(resolution.trace())

    if resolution.ok:
        result = dict(resolution.value)
        result.setdefault("source", resolution.source_key)
        _cache_income(result)
        return {"data": result, "error": None}

    # 全部数据源失败：降级读取 CSV 缓存，并明确标注来源
    try:
        cached = _read_di_csv()
        if cached:
            latest_period = sorted(cached.keys())[-1]
            rec = cached[latest_period].copy()
            rec["source"] = "csv_cache"
            return {"data": rec, "error": None}
    except Exception:
        pass
    return {"data": None, "error": f"居民人均收入接口获取失败：{resolution.error}"}

def _read_di_csv() -> dict:
    """读取居民人均可支配收入 CSV 缓存，返回 {period: row_dict}。"""
    if not os.path.isfile(_DI_CSV_PATH):
        return {}
    result = {}
    with open(_DI_CSV_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            p = row.get("period", "").strip()
            if not p:
                continue
            result[p] = {
                "period":       p,
                "income_yoy":   _safe_float(row.get("income_yoy")),
                "real_yoy":     _safe_float(row.get("real_yoy")),
                "source":       row.get("source", ""),
            }
    return result

def _write_di_csv(records: dict) -> None:
    """将 {period: row_dict} 写入居民人均收入 CSV，按 period 升序。"""
    _ensure_data_dir()
    with open(_DI_CSV_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=_DI_CSV_FIELDS)
        writer.writeheader()
        for p in sorted(records.keys()):
            row = records[p]
            writer.writerow({
                k: ("" if row.get(k) is None else row[k])
                for k in _DI_CSV_FIELDS
            })
