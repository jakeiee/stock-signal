"""宏观供需数据：CPI/PPI/PMI，含 CSV 缓存。

从 data_access/market/fundamental.py 拆出。
"""
from typing import Optional
import csv
import os
import re
import time
from data_access.market.fundamental_common import _DATA_DIR, _EM_BASE_URL, _em_extract_rows, _em_fetch_json, _ensure_data_dir, _safe_float


_SD_CSV_PATH = os.path.join(_DATA_DIR, "supply_demand.csv")

_SD_CSV_FIELDS = [
    "period",
    "cpi_yoy", "cpi_mom", "cpi_accum",
    "ppi_yoy", "ppi_accum",
    "ppi_cpi_spread",
    "pmi_mfg", "pmi_svc",
    "source",
]

def _read_sd_csv() -> dict:
    """读取宏观供需关系 CSV 缓存，返回 {period: row_dict}。"""
    if not os.path.isfile(_SD_CSV_PATH):
        return {}
    result = {}
    with open(_SD_CSV_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            p = row.get("period", "").strip()
            if not p:
                continue
            result[p] = {
                "period":         p,
                "cpi_yoy":        _safe_float(row.get("cpi_yoy")),
                "cpi_mom":        _safe_float(row.get("cpi_mom")),
                "cpi_accum":      _safe_float(row.get("cpi_accum")),
                "ppi_yoy":        _safe_float(row.get("ppi_yoy")),
                "ppi_accum":      _safe_float(row.get("ppi_accum")),
                "ppi_cpi_spread": _safe_float(row.get("ppi_cpi_spread")),
                "pmi_mfg":        _safe_float(row.get("pmi_mfg")),
                "pmi_svc":        _safe_float(row.get("pmi_svc")),
                "source":         row.get("source", ""),
            }
    return {"data": result, "error": None}

def _write_sd_csv(records: dict) -> None:
    """将 {period: row_dict} 写入供需关系 CSV，按 period 升序。"""
    _ensure_data_dir()
    with open(_SD_CSV_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=_SD_CSV_FIELDS)
        writer.writeheader()
        for p in sorted(records.keys()):
            row = records[p]
            writer.writerow({
                k: ("" if row.get(k) is None else row[k])
                for k in _SD_CSV_FIELDS
            })

def _parse_month_period(time_str: str) -> Optional[str]:
    """
    将 TIME 字段文字转换为 "YYYY-MM" 格式 period key。
    "2026年02月份" → "2026-02"
    """
    m = re.match(r"(\d{4})年(\d{1,2})月", time_str)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    return time_str

def fetch_macro_supply_demand(timeout: int = 20) -> dict:
    """
    获取宏观供需关系指标：CPI / PPI / PMI（最新月度数据）。

    数据获取策略：
      1. 同时请求 CPI / PPI / PMI 三个接口，以最新可用月份为准。
      2. 任一接口失败，对应字段置 None，不影响其他字段。
      3. 全部接口失败 → 降级读取 CSV 缓存最新一条。
      接口成功后回写 CSV 缓存。

    返回（最新月度数据）：
        {
            "period":         str,    # 如 "2026-02"
            "cpi_yoy":        float,  # CPI 同比（%），NATIONAL_SAME
            "cpi_mom":        float,  # CPI 环比（%），NATIONAL_SEQUENTIAL
            "cpi_accum":      float,  # CPI 累计同比（%），NATIONAL_ACCUMULATE（基期100换算）
            "ppi_yoy":        float,  # PPI 同比（%），BASE_SAME
            "ppi_accum":      float,  # PPI 累计同比（%），BASE_ACCUMULATE（基期100换算）
            "ppi_cpi_spread": float,  # PPI - CPI 剪刀差（pp）
            "pmi_mfg":        float,  # 制造业 PMI
            "pmi_svc":        float,  # 非制造业 PMI
            "source":         str,
        }
        失败时：{"error": str}

    评分参考（scorer.py 使用）：
        PPI 同比:
            > 0%  → 上游企业盈利改善    +1
            -2~0% → 轻微通缩，偏弱      0
            < -2% → 明显通缩，上游压力  -1
        CPI 同比:
            0–3%  → 温和，消费端健康    +0.5
            > 3%  → 通胀压力            -0.5
            < 0%  → 通缩，需求偏弱      -1
        PPI-CPI 剪刀差:
            > +2pp → 上游盈利优于下游   附加 +0.5
            < -2pp → 下游企业利润承压   附加 -0.5
        制造业 PMI:
            > 50  → 景气扩张            +1
            49–50 → 临界偏弱            0
            < 49  → 明显收缩            -1
    """
    cpi_data: dict = {}
    ppi_data: dict = {}
    pmi_data: dict = {}

    ts = int(time.time() * 1000)

    # ── CPI ──────────────────────────────────────────────────────────────
    try:
        url_cpi = (
            f"{_EM_BASE_URL}"
            "?columns=REPORT_DATE%2CTIME%2CNATIONAL_SAME%2CNATIONAL_BASE"
            "%2CNATIONAL_SEQUENTIAL%2CNATIONAL_ACCUMULATE"
            "&pageNumber=1&pageSize=2"
            "&sortColumns=REPORT_DATE&sortTypes=-1"
            f"&source=WEB&client=WEB&reportName=RPT_ECONOMY_CPI&_={ts}"
        )
        d_cpi  = _em_fetch_json(url_cpi, timeout=timeout)
        rows_c = _em_extract_rows(d_cpi)
        if rows_c:
            r = rows_c[0]
            period_c = _parse_month_period(str(r.get("TIME", "")))
            cpi_yoy  = _safe_float(r.get("NATIONAL_SAME"))
            cpi_mom  = _safe_float(r.get("NATIONAL_SEQUENTIAL"))
            # NATIONAL_ACCUMULATE 字段是以100为基期的指数（如100.8），换算为同比%
            accum_idx = _safe_float(r.get("NATIONAL_ACCUMULATE"))
            cpi_accum = round(accum_idx - 100.0, 2) if accum_idx is not None else None
            cpi_data  = {
                "period":    period_c,
                "cpi_yoy":   cpi_yoy,
                "cpi_mom":   cpi_mom,
                "cpi_accum": cpi_accum,
            }
    except Exception as e:
        cpi_data = {"_err": f"CPI接口失败：{e}"}

    # ── PPI ──────────────────────────────────────────────────────────────
    try:
        url_ppi = (
            f"{_EM_BASE_URL}"
            "?columns=REPORT_DATE%2CTIME%2CBASE%2CBASE_SAME%2CBASE_ACCUMULATE"
            "&pageNumber=1&pageSize=2"
            "&sortColumns=REPORT_DATE&sortTypes=-1"
            f"&source=WEB&client=WEB&reportName=RPT_ECONOMY_PPI&_={ts}"
        )
        d_ppi  = _em_fetch_json(url_ppi, timeout=timeout)
        rows_p = _em_extract_rows(d_ppi)
        if rows_p:
            r = rows_p[0]
            period_p = _parse_month_period(str(r.get("TIME", "")))
            ppi_yoy  = _safe_float(r.get("BASE_SAME"))
            accum_idx2 = _safe_float(r.get("BASE_ACCUMULATE"))
            ppi_accum  = round(accum_idx2 - 100.0, 2) if accum_idx2 is not None else None
            ppi_data   = {
                "period":    period_p,
                "ppi_yoy":   ppi_yoy,
                "ppi_accum": ppi_accum,
            }
    except Exception as e:
        ppi_data = {"_err": f"PPI接口失败：{e}"}

    # ── PMI ──────────────────────────────────────────────────────────────
    try:
        url_pmi = (
            f"{_EM_BASE_URL}"
            "?columns=REPORT_DATE%2CTIME%2CMAKE_INDEX%2CMAKE_SAME%2CNMAKE_INDEX%2CNMAKE_SAME"
            "&pageNumber=1&pageSize=2"
            "&sortColumns=REPORT_DATE&sortTypes=-1"
            f"&source=WEB&client=WEB&reportName=RPT_ECONOMY_PMI&_={ts}"
        )
        d_pmi  = _em_fetch_json(url_pmi, timeout=timeout)
        rows_m = _em_extract_rows(d_pmi)
        if rows_m:
            r = rows_m[0]
            period_m = _parse_month_period(str(r.get("TIME", "")))
            pmi_mfg  = _safe_float(r.get("MAKE_INDEX"))
            pmi_svc  = _safe_float(r.get("NMAKE_INDEX"))
            pmi_data = {
                "period":  period_m,
                "pmi_mfg": pmi_mfg,
                "pmi_svc": pmi_svc,
            }
    except Exception as e:
        pmi_data = {"_err": f"PMI接口失败：{e}"}

    # ── 三接口全部失败 → 降级 CSV 缓存 ───────────────────────────────────
    all_failed = "_err" in cpi_data and "_err" in ppi_data and "_err" in pmi_data
    if all_failed:
        try:
            cached = _read_sd_csv()
            if cached:
                latest_period = sorted(cached.keys())[-1]
                rec = cached[latest_period].copy()
                rec["source"] = "csv_cache"
                return {"data": rec, "error": None}
        except Exception:
            pass
        errs = "; ".join(
            v for v in [
                cpi_data.get("_err"), ppi_data.get("_err"), pmi_data.get("_err")
            ] if v
        )
        return {"data": None, "error": f"宏观供需关系全部接口失败：{errs}"}

    # ── 以 CPI 期为基准 period，PMI/PPI 有独立 period，统一取最新月 ─────
    candidate_periods = [
        d.get("period") for d in [cpi_data, ppi_data, pmi_data]
        if "_err" not in d and d.get("period")
    ]
    period = max(candidate_periods) if candidate_periods else "unknown"

    cpi_yoy   = cpi_data.get("cpi_yoy")
    cpi_mom   = cpi_data.get("cpi_mom")
    cpi_accum = cpi_data.get("cpi_accum")
    ppi_yoy   = ppi_data.get("ppi_yoy")
    ppi_accum = ppi_data.get("ppi_accum")
    pmi_mfg   = pmi_data.get("pmi_mfg")
    pmi_svc   = pmi_data.get("pmi_svc")

    ppi_cpi_spread = (
        round(ppi_yoy - cpi_yoy, 2)
        if ppi_yoy is not None and cpi_yoy is not None
        else None
    )

    result = {
        "period":         period,
        "cpi_yoy":        cpi_yoy,
        "cpi_mom":        cpi_mom,
        "cpi_accum":      cpi_accum,
        "ppi_yoy":        ppi_yoy,
        "ppi_accum":      ppi_accum,
        "ppi_cpi_spread": ppi_cpi_spread,
        "pmi_mfg":        pmi_mfg,
        "pmi_svc":        pmi_svc,
        "source":         "eastmoney",
    }

    # 回写 CSV 缓存（合并，以 period 为 key）
    try:
        cached = _read_sd_csv()
        cached[period] = result
        _write_sd_csv(cached)
    except Exception:
        pass  # 缓存写入失败不影响主流程

    return {"data": result, "error": None}
