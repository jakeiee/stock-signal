"""GDP 数据：季度 GDP 总量与分项同比，含 CSV 缓存。

从 data_access/market/fundamental.py 拆出。
"""
from typing import Optional
import csv
import os
import re
import time
from data_access.market.fundamental_common import _DATA_DIR, _EM_BASE_URL, _em_extract_rows, _em_fetch_json, _ensure_data_dir, _safe_float


_GDP_CSV_PATH = os.path.join(_DATA_DIR, "gdp.csv")

_GDP_CSV_FIELDS = [
    "period", "time_str",
    "gdp_yoy", "p1_yoy", "p2_yoy", "p3_yoy",
    "p1_pct", "p2_pct", "p3_pct",
    "p3_pct_yoy_delta",
    "source",
]

def _read_gdp_csv() -> dict:
    """读取 GDP CSV 缓存，返回 {period: row_dict}。"""
    if not os.path.isfile(_GDP_CSV_PATH):
        return {}
    result = {}
    with open(_GDP_CSV_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            p = row.get("period", "").strip()
            if not p:
                continue
            result[p] = {
                "period":           p,
                "time_str":         row.get("time_str", ""),
                "gdp_yoy":          _safe_float(row.get("gdp_yoy")),
                "p1_yoy":           _safe_float(row.get("p1_yoy")),
                "p2_yoy":           _safe_float(row.get("p2_yoy")),
                "p3_yoy":           _safe_float(row.get("p3_yoy")),
                "p1_pct":           _safe_float(row.get("p1_pct")),
                "p2_pct":           _safe_float(row.get("p2_pct")),
                "p3_pct":           _safe_float(row.get("p3_pct")),
                "p3_pct_yoy_delta": _safe_float(row.get("p3_pct_yoy_delta")),
                "source":           row.get("source", ""),
            }
    return {"data": result, "error": None}

def _write_gdp_csv(records: dict) -> None:
    """将 {period: row_dict} 写入 GDP CSV，按 period 升序。"""
    _ensure_data_dir()
    with open(_GDP_CSV_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=_GDP_CSV_FIELDS)
        writer.writeheader()
        for p in sorted(records.keys()):
            row = records[p]
            writer.writerow({
                k: ("" if row.get(k) is None else row[k])
                for k in _GDP_CSV_FIELDS
            })

def _parse_quarter(time_str: str) -> Optional[int]:
    """
    从 TIME 字段文本解析最新季度序号（1–4）。
    "2025年第1季度"      → 1
    "2025年第1-2季度"    → 2
    "2025年第1-3季度"    → 3
    "2025年第1-4季度"    → 4
    """
    m = re.search(r"第1[-–~]?(\d)季度", time_str)
    if m:
        return int(m.group(1))
    m2 = re.search(r"第(\d)季度", time_str)
    if m2:
        return int(m2.group(1))
    return None

def _extract_year(time_str: str) -> Optional[int]:
    m = re.match(r"(\d{4})年", time_str)
    return int(m.group(1)) if m else None

def fetch_gdp(timeout: int = 20) -> dict:
    """
    获取 A 股 GDP 季度增速及三产结构数据。

    数据获取策略：
      1. 东方财富 RPT_ECONOMY_GDP 接口（最新8条，用于单季拆算及同期对比）
      2. 接口失败 → 降级读取 CSV 缓存最新一条
      接口成功后回写 CSV 缓存。

    返回（最新完整季度数据）：
        {
            "period":      str,    # 季度标识，如 "2025Q4"
            "time_str":    str,    # 接口原始文字，如 "2025年第1-4季度"
            "gdp_yoy":     float,  # GDP 同比增速（%），接口直给累计值
            "p1_yoy":      float,  # 第一产业同比（%）
            "p2_yoy":      float,  # 第二产业同比（%）
            "p3_yoy":      float,  # 第三产业同比（%）
            "p1_pct":      float,  # 第一产业占比（%）
            "p2_pct":      float,  # 第二产业占比（%）
            "p3_pct":      float,  # 第三产业占比（%）
            "p3_pct_yoy_delta": float|None,  # 第三产业占比较去年同期变化（pp）
            "source":      str,
        }
        失败时：{"error": str}

    评分参考：
        GDP 同比增速（累计）:
            ≥ 5.5%  → 强劲  +2
            5.0–5.5% → 良好  +1
            4.0–5.0% → 正常   0
            3.0–4.0% → 偏弱  -1
            < 3.0%  → 偏差  -2
        第三产业占比趋势：
            同比提升 ≥ 0.5pp → 消费/服务结构改善 +0.5（附加）
            同比下降 ≥ 0.5pp → 内需偏弱           -0.5（附加）
    """
    try:
        ts  = int(time.time() * 1000)
        url = (
            f"{_EM_BASE_URL}"
            "?columns=REPORT_DATE%2CTIME%2CDOMESTICL_PRODUCT_BASE"
            "%2CFIRST_PRODUCT_BASE%2CSECOND_PRODUCT_BASE%2CTHIRD_PRODUCT_BASE"
            "%2CSUM_SAME%2CFIRST_SAME%2CSECOND_SAME%2CTHIRD_SAME"
            f"&pageNumber=1&pageSize=8"
            "&sortColumns=REPORT_DATE&sortTypes=-1"
            f"&source=WEB&client=WEB&reportName=RPT_ECONOMY_GDP&_={ts}"
        )
        data = _em_fetch_json(url, timeout=timeout)
        rows = _em_extract_rows(data)
        if not rows:
            raise RuntimeError("RPT_ECONOMY_GDP 返回空数据")

        def _f(row, key):
            return _safe_float(row.get(key))

        # 最新一条（降序排列，rows[0] 为最新）
        r0       = rows[0]
        time_str = str(r0.get("TIME", "")).strip()
        quarter  = _parse_quarter(time_str)
        year     = _extract_year(time_str)
        period   = f"{year}Q{quarter}" if year and quarter else time_str

        gdp_yoy = _f(r0, "SUM_SAME")
        p1_yoy  = _f(r0, "FIRST_SAME")
        p2_yoy  = _f(r0, "SECOND_SAME")
        p3_yoy  = _f(r0, "THIRD_SAME")

        gdp_base = _f(r0, "DOMESTICL_PRODUCT_BASE") or 0.0
        p1_base  = _f(r0, "FIRST_PRODUCT_BASE") or 0.0
        p2_base  = _f(r0, "SECOND_PRODUCT_BASE") or 0.0
        p3_base  = _f(r0, "THIRD_PRODUCT_BASE") or 0.0

        p1_pct = round(p1_base / gdp_base * 100, 2) if gdp_base > 0 else None
        p2_pct = round(p2_base / gdp_base * 100, 2) if gdp_base > 0 else None
        p3_pct = round(p3_base / gdp_base * 100, 2) if gdp_base > 0 else None

        # 查找上年同期（相同季度）
        p3_pct_yoy_delta = None
        if quarter and year:
            for r in rows[1:]:
                t2 = str(r.get("TIME", "")).strip()
                y2 = _extract_year(t2)
                q2 = _parse_quarter(t2)
                if y2 == year - 1 and q2 == quarter:
                    gdp_base2 = _f(r, "DOMESTICL_PRODUCT_BASE") or 0.0
                    p3_base2  = _f(r, "THIRD_PRODUCT_BASE") or 0.0
                    if gdp_base2 > 0 and p3_pct is not None:
                        p3_pct2 = round(p3_base2 / gdp_base2 * 100, 2)
                        p3_pct_yoy_delta = round(p3_pct - p3_pct2, 2)
                    break

        result = {
            "period":            period,
            "time_str":          time_str,
            "gdp_yoy":           gdp_yoy,
            "p1_yoy":            p1_yoy,
            "p2_yoy":            p2_yoy,
            "p3_yoy":            p3_yoy,
            "p1_pct":            p1_pct,
            "p2_pct":            p2_pct,
            "p3_pct":            p3_pct,
            "p3_pct_yoy_delta":  p3_pct_yoy_delta,
            "source":            "eastmoney",
        }

        # 回写 CSV 缓存（合并，以 period 为 key）
        try:
            cached = _read_gdp_csv()
            cached[period] = result
            _write_gdp_csv(cached)
        except Exception:
            pass  # 缓存写入失败不影响主流程

        return {"data": result, "error": None}

    except Exception as e:
        # 降级：读取 CSV 缓存最新一条
        try:
            cached = _read_gdp_csv()
            if cached:
                latest_period = sorted(cached.keys())[-1]
                rec = cached[latest_period].copy()
                rec["source"] = "csv_cache"
                return {"data": rec, "error": None}
        except Exception:
            pass
        return {"data": None, "error": f"GDP 接口获取失败：{e}"}
