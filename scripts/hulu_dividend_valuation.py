#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""葫芦军师《【深度】红利基金如何筛选？》筛选结果的当前估值核验（只读、可复跑）。

用途：把文章 2025/1/8（Wind 快照）里的 6 只入选指数，用当前公开数据重新取一遍，
产出带证据源分级、日期与口径标注的证据表。不产出交易建议，不改持仓，不接 position_manager。

数据源分级（见 outputs/外部观点检验模板_v0.2.md）：
  O 官方  中证指数公司官网 indicator.xls（PE1/PE2、股息率1/2，最近约 20 个交易日）
         中证指数公司官网 perf/index-perf（价格指数日线）
  T 商业  蛋卷/雪球 index_eva/detail（PE、PB、PE/PB 历史分位、ROE）
  R 研报  文章 2025/1/8 图 25/28 的 Wind 快照（手工转录，仅作历史对照）
  S 自算  价格区间涨幅

已知缺失（一律 DATA_UNAVAILABLE，不填充、不估计）：
  - 中证官网 indicator.xls 不含市净率，也不含长历史分位（只有约 20 个交易日）
  - 蛋卷仅覆盖部分指数；东证红利低波/红利低波100/红利质量/标普红利低波50 无数据
  - 标普中国A股大盘红利低波50（SPCLLHCP.SPI）非中证系，官方估值序列未取得

用法：
  python3 scripts/hulu_dividend_valuation.py
  python3 scripts/hulu_dividend_valuation.py --out /path/to/raw.json
"""

import argparse
import io
import json
import os
import sys
import time
import urllib3

import pandas as pd
import requests

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import OUTPUTS_DIR

OUT_DIR = str(OUTPUTS_DIR)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
HDR = {"User-Agent": UA, "Referer": "https://www.csindex.com.cn/"}

# 文章图 30「葫芦军师看好的指数和逻辑」中的 6 只 + 2 只规模参照
PICKS = [
    ("931446", "东证红利低波", "931446.CSI"),
    ("H30269", "红利低波", "h30269.CSI"),
    ("930955", "红利低波100", "930955.CSI"),
    ("930740", "300红利低波", "930740.CSI"),
    ("SPCLLHCP", "标普中国A股大盘红利低波50", "SPCLLHCP.SPI"),
    ("931468", "红利质量", "931468.CSI"),
    ("000922", "中证红利（规模参照）", "000922.CSI"),
    ("000015", "红利指数（规模参照）", "000015.SH"),
]

# 蛋卷代码覆盖（实测 2026-11-15 可用者），未列出者一律 DATA_UNAVAILABLE
DANJUAN = {
    "H30269": "CSIH30269", "930740": "CSI930740", "000922": "SH000922",
    "000015": "SH000015", "399324": "SZ399324", "000300": "SH000300",
}

# 文章 2025/1/8 图 25 / 图 28（数据来源 Wind，葫芦军师整理）。仅作历史对照，
# 与中证官网/蛋卷口径不同，禁止直接相减当作「变化量」。
ARTICLE_20250108 = {
    "931446":  {"pe": 7.9,  "pb": 0.8, "dy": 5.0, "pe_pct": 79, "pb_pct": 75},
    "H30269":  {"pe": 7.5,  "pb": 0.8, "dy": 5.8, "pe_pct": 69, "pb_pct": 47},
    "930955":  {"pe": 8.1,  "pb": 0.8, "dy": 5.4, "pe_pct": 79, "pb_pct": 59},
    "930740":  {"pe": 8.6,  "pb": 0.9, "dy": 5.0, "pe_pct": 94, "pb_pct": 72},
    "SPCLLHCP": {"pe": 8.3, "pb": 0.9, "dy": 5.3, "pe_pct": 99, "pb_pct": 99},
    "931468":  {"pe": 15.4, "pb": 2.5, "dy": 3.5, "pe_pct": 3,  "pb_pct": 0},
    "000922":  {"pe": 7.5,  "pb": 0.8, "dy": 5.8, "pe_pct": 43, "pb_pct": 32},
    "000015":  {"pe": 7.2,  "pb": 0.7, "dy": 6.0, "pe_pct": 50, "pb_pct": 39},
    "399324":  {"pe": 13.9, "pb": 2.1, "dy": 3.9, "pe_pct": 17, "pb_pct": 39},
}

CSI_IND = ("https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/"
           "file/autofile/indicator/{}indicator.xls")
CSI_PERF = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
DJ = "https://danjuanfunds.com/djapi/index_eva/detail/{}"


def csi_indicator(code):
    """中证官网估值文件：返回最新一行 + 近 20 日区间 + 全部原始行。"""
    try:
        r = requests.get(CSI_IND.format(code), headers=HDR, timeout=25, verify=False)
        if r.status_code != 200 or len(r.content) < 500:
            return {"status": "DATA_UNAVAILABLE", "reason": f"HTTP {r.status_code}"}
        df = pd.read_excel(io.BytesIO(r.content))
        cols = {k: next(c for c in df.columns if c.startswith(k))
                for k in ("市盈率1", "市盈率2", "股息率1", "股息率2")}
        df = df.sort_values("日期Date")
        last = df.iloc[-1]
        rows = [{"date": str(x["日期Date"]),
                 "pe1": float(x[cols["市盈率1"]]), "pe2": float(x[cols["市盈率2"]]),
                 "dy1": float(x[cols["股息率1"]]), "dy2": float(x[cols["股息率2"]])}
                for _, x in df.iterrows()]
        return {"status": "ok", "date": str(int(last["日期Date"])),
                "name": str(last["指数中文简称Index Chinese Name"]),
                "pe1": float(last[cols["市盈率1"]]), "pe2": float(last[cols["市盈率2"]]),
                "dy1": float(last[cols["股息率1"]]), "dy2": float(last[cols["股息率2"]]),
                "window": {"start": rows[0]["date"], "end": rows[-1]["date"],
                           "n": len(rows),
                           "pe2_min": min(x["pe2"] for x in rows),
                           "pe2_max": max(x["pe2"] for x in rows),
                           "dy2_min": min(x["dy2"] for x in rows),
                           "dy2_max": max(x["dy2"] for x in rows)},
                "raw": rows}
    except Exception as e:
        return {"status": "DATA_UNAVAILABLE", "reason": f"{type(e).__name__}: {str(e)[:120]}"}


def csi_price_change(code, base_date="20250108", end="20261113"):
    """同一官方价格指数序列上，文章时点→最新收盘的涨幅（不含分红）。"""
    try:
        r = requests.get(CSI_PERF, params={"indexCode": code,
                                           "startDate": "20250101", "endDate": end},
                         headers=HDR, timeout=25)
        d = r.json().get("data") or []
        if not d:
            return {"status": "DATA_UNAVAILABLE", "reason": "无行情数据"}
        d = sorted(d, key=lambda x: x["tradeDate"])
        prior = [x for x in d if x["tradeDate"] <= base_date]
        if not prior:
            return {"status": "DATA_UNAVAILABLE", "reason": "基期无数据"}
        a, b = prior[-1], d[-1]
        return {"status": "ok", "base_date": a["tradeDate"], "base_close": a["close"],
                "last_date": b["tradeDate"], "last_close": b["close"],
                "price_change_pct": (b["close"] / a["close"] - 1) * 100,
                "note": "价格指数，不含分红；与文章业绩表所用全收益指数口径不同"}
    except Exception as e:
        return {"status": "DATA_UNAVAILABLE", "reason": f"{type(e).__name__}: {str(e)[:120]}"}


def danjuan(code):
    """蛋卷估值：PE / PB / 历史分位 / ROE。分位口径由对方定义，未公开说明。"""
    dj = DANJUAN.get(code)
    if not dj:
        return {"status": "DATA_UNAVAILABLE", "reason": "该指数不在蛋卷覆盖清单"}
    try:
        j = requests.get(DJ.format(dj), headers={"User-Agent": UA}, timeout=15).json()
        d = j.get("data") or {}
        if not d:
            return {"status": "DATA_UNAVAILABLE", "reason": "接口无数据"}
        return {"status": "ok", "source_code": dj, "name": d.get("name"),
                "date": d.get("date"), "pe": d.get("pe"), "pb": d.get("pb"),
                "pe_percentile": d.get("pe_percentile"),
                "pb_percentile": d.get("pb_percentile"), "roe": d.get("roe"),
                "note": "分位口径未公开说明，不可与文章『10年分位』直接相减"}
    except Exception as e:
        return {"status": "DATA_UNAVAILABLE", "reason": f"{type(e).__name__}: {str(e)[:120]}"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(
        OUT_DIR, "红利指数估值_原始数据_{}.json".format(time.strftime("%Y-%m-%d"))))
    args = ap.parse_args()

    out = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "article": "葫芦军师《【深度】红利基金如何筛选？》2025-01-25",
           "article_snapshot_date": "2025-01-08",
           "article_snapshot_source": "文章图25/图28，Wind，葫芦军师整理（R 级转录）",
           "levels": {"O": "中证指数公司官网", "T": "蛋卷/雪球",
                      "R": "文章 Wind 快照", "S": "本脚本自算"},
           "items": []}
    for code, name, full in PICKS + [("399324", "深证红利", "399324.SZ")]:
        print("取数:", name, flush=True)
        out["items"].append({
            "code": code, "full_code": full, "name": name,
            "article_20250108": ARTICLE_20250108.get(code),
            "csi_indicator": csi_indicator(code),
            "csi_price": csi_price_change(code),
            "danjuan": danjuan(code),
        })
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("原始数据:", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
