"""社会融资规模数据，含 CSV 缓存。

从 data_access/market/fundamental.py 拆出。
"""
import csv
import json
import os
import time
import urllib.request
from data_access.market.fundamental_common import _DATA_DIR, _SSL_CTX, _STATS_BASE_URL, _STATS_HEADERS, _ensure_data_dir, _safe_float


_SF_CSV_PATH = os.path.join(_DATA_DIR, "social_finance.csv")

_SF_CSV_FIELDS = [
    "period",
    "sf_yoy",           # 社融存量同比增速（%）
    "sf_bal",           # 社融存量（亿元）
    "source",
]

def fetch_social_finance(timeout: int = 20) -> dict:
    """
    获取社会融资规模存量同比增速（年度）。

    数据来源：国家统计局 API
      - dbcode: hgnd (年度数据)
      - 指标: A0L0801 = 社会融资规模 (亿元)
    
    Returns:
        {
            "period":   str,    # 如 "2025"
            "sf_yoy":   float,  # 社融存量同比增速（%）
            "sf_bal":   float|None,  # 社融存量（亿元）
            "source":   str,
        }
        失败时：{"error": str}

    评分参考：
        社融同比增速：
            ≥ 12%  → 融资旺盛，经济增长动力强  +1
            8–12%  → 正常偏松                    0
            5–8%   → 偏弱，稳增长压力            -1
            < 5%   → 融资低迷，经济下行风险大    -2
    """
    try:
        # 国家统计局 API - 社会融资规模
        # 指标 A0L0801 = 社会融资规模 (亿元)
        ts = int(time.time() * 1000)
        import urllib.parse as _up
        dfwds_val = _up.quote(json.dumps([
            {"wdcode": "zb", "valuecode": "A0L0801"},
            {"wdcode": "sj", "valuecode": "LAST20"},
        ]))
        url = (
            f"{_STATS_BASE_URL}"
            f"?m=QueryData&dbcode=hgnd&rowcode=zb&colcode=sj"
            f"&wds=%5B%5D"
            f"&dfwds={dfwds_val}"
            f"&k1={ts}"
        )
        print(f"[接口URL] {url}")
        
        req = urllib.request.Request(url, headers=_STATS_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
            raw = resp.read().decode("utf-8")
        
        data = json.loads(raw)
        print(f"[原始数据] {json.dumps(data, ensure_ascii=False)[:500]}")
        
        returndata = data.get("returndata", {})
        datanodes = returndata.get("datanodes", [])
        
        if not datanodes:
            raise RuntimeError("国家统计局社融接口返回空数据")
        
        # 提取 A0L0801 数据
        sf_data = {}  # {年份: 社融存量(亿元)}
        for node in datanodes:
            code = node.get("code", "")
            val = node.get("data", {}).get("data")
            hasdata = node.get("data", {}).get("hasdata", False)
            
            if "A0L0801" in code and hasdata and val is not None and val > 100000:
                year = code.split(".")[-1]
                sf_data[year] = val
                print(f"[数据节点] {year}年: {val}亿元")
        
        print(f"[计算步骤] 获取到 {len(sf_data)} 年数据: {sorted(sf_data.keys(), reverse=True)[:5]}")
        
        if not sf_data:
            raise RuntimeError("未找到社融数据(A0L0801)")
        
        # 计算同比
        sorted_years = sorted(sf_data.keys(), reverse=True)
        latest_year = sorted_years[0]
        prev_year = str(int(latest_year) - 1)
        
        sf_bal = sf_data[latest_year]
        
        if prev_year in sf_data:
            prev_val = sf_data[prev_year]
            sf_yoy = (sf_bal / prev_val - 1) * 100
            print(f"[计算步骤] {latest_year}年: {sf_bal}亿 vs {prev_year}年: {prev_val}亿 → 同比={sf_yoy:.2f}%")
        else:
            sf_yoy = None
            print(f"[计算步骤] {latest_year}年: {sf_bal}亿 (无去年数据，无法计算同比)")
        
        print(f"[最终结果] period={latest_year}, sf_bal={sf_bal:.0f}亿, sf_yoy={round(sf_yoy, 1) if sf_yoy else 'N/A'}%")
        
        result = {
            "period":   latest_year,
            "sf_yoy":   round(sf_yoy, 1) if sf_yoy else None,
            "sf_bal":   sf_bal,
            "source":   "stats.gov.cn",
        }
        
        # 回写 CSV 缓存
        try:
            cached = _read_sf_csv()
            cached[latest_year] = result
            _write_sf_csv(cached)
        except Exception:
            pass
        
        return {"data": result, "error": None}
        
    except Exception as e:
        # 降级：读取 CSV 缓存
        try:
            cached = _read_sf_csv()
            if cached:
                latest_period = sorted(cached.keys())[-1]
                rec = cached[latest_period].copy()
                rec["source"] = "csv_cache"
                print(f"[降级] 使用CSV缓存: {rec}")
                return {"data": rec, "error": None}
        except Exception:
            pass
        return {"data": None, "error": f"社融数据获取失败：{e}"}

def _read_sf_csv() -> dict:
    """读取社融 CSV 缓存，返回 {period: row_dict}。"""
    if not os.path.isfile(_SF_CSV_PATH):
        return {}
    result = {}
    with open(_SF_CSV_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            p = row.get("period", "").strip()
            if not p:
                continue
            result[p] = {
                "period":   p,
                "sf_yoy":   _safe_float(row.get("sf_yoy")),
                "sf_bal":   _safe_float(row.get("sf_bal")),
                "source":   row.get("source", ""),
            }
    return result

def _write_sf_csv(records: dict) -> None:
    """将 {period: row_dict} 写入社融 CSV，按 period 升序。"""
    _ensure_data_dir()
    with open(_SF_CSV_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=_SF_CSV_FIELDS)
        writer.writeheader()
        for p in sorted(records.keys()):
            row = records[p]
            writer.writerow({
                k: ("" if row.get(k) is None else row[k])
                for k in _SF_CSV_FIELDS
            })
