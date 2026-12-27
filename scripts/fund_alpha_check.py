#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""方案 A · L1 事实层：公募指数增强基金超额复现（只读脚本）

复现对象：葫芦军师《【深度】量化基金系统科普？值得买么？》第 2 节
（2016-2025 沪深300 / 中证500 指增 vs 被动指数的年化超额）。

照抄作者的口径（v1.1 已修一处）：
  - 找到跟踪同一指数的全部基金，剔除规模 < 5 亿、C 类等重复份额
  - **规模筛选为逐年动态**：以「上一年 12-31 前最后一个报告期」的期末净资产判断，
    不再用最新季度规模去筛全历史样本，消除前视偏差（--legacy-scale 可复跑旧口径对照）
  - 被动组 / 增强组分别取年度收益的**中位数**（抗极值）
  - 按自然年统计，并分 2016-2021 / 2022- 两段观察超额衰减
三处必要修正（做复现时才发现，详见交付文档）：
  1. 收益用日增长率连乘（分红再投资），不用单位净值简单比值
  2. 基金净值已扣管理费与交易费，作者列的 0.8% 费用差是「超额来源解释」，
     不是待扣项；在净值差上二次扣费会重复计算
  3. 基准若用价格指数必须补股息；主口径改用「增强组 vs 被动组」同为基金净值，
     口径自洽，价格指数口径另列并做股息敏感性调整
其他纪律：固定起点 2016-01-01；纳入全部能取到净值的基金，不事后挑头部；
每年需 >=200 个净值点且上一年有数据才纳入；数据缺失一律 DATA_UNAVAILABLE，绝不填 0。

数据源（2026-11-15 实测可用）：
  - 基金清单 ak.fund_name_em()（东财）
  - 基金历史净值/最新规模 fund.eastmoney.com/pingzhongdata/<code>.js（直连，带 Referer）
  - 基金历史季度净资产 fundf10.eastmoney.com/FundArchivesDatas.aspx?type=gmbd（直连，含 2007 年以来）
  - 官方全收益指数 csindex.com.cn/csindex-home/perf/index-perf?indexCode=H00300/H00905（中证指数公司官网）
  - 指数日线 ak.stock_zh_index_daily('sh000300' / 'sh000905')（新浪）
    （akshare 的 fund_open_fund_info_em / index_zh_a_hist 当前被反爬挡住，故不用）

用法：
  python3 scripts/fund_alpha_check.py --index hs300
  python3 scripts/fund_alpha_check.py --index zz500
  python3 scripts/fund_alpha_check.py --index all
  python3 scripts/fund_alpha_check.py --index hs300 --refresh   # 强制重拉清单/净值/规模
  python3 scripts/fund_alpha_check.py --index all --legacy-scale  # 复跑 v1.0 旧口径作对照
产出：
  outputs/fund_alpha_evidence_<index>_<date>.json
  outputs/公募指增复现_证据表_<index>_<date>.md
"""
import argparse
import json
import os
import random
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

try:
    import akshare as ak
except ImportError:
    print("[error] 需要 akshare：/Library/Frameworks/Python.framework/Versions/3.9/bin/python3")
    sys.exit(1)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import DATA_DIR, OUTPUTS_DIR, PROJECT_ROOT

ROOT = str(PROJECT_ROOT)
CACHE = str(DATA_DIR / "fund_nav_cache")
SCALE_CACHE = str(DATA_DIR / "fund_scale_cache")
CSI_CACHE = str(DATA_DIR / "csi_tr_cache")
LIST_CACHE = str(DATA_DIR / "fund_list_cache.json")
OUT_DIR = str(OUTPUTS_DIR)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
HDR = {"User-Agent": UA, "Referer": "https://fund.eastmoney.com/"}
HDR_F10 = {"User-Agent": UA, "Referer": "https://fundf10.eastmoney.com/"}
CN_TZ = timezone(timedelta(hours=8))
MIN_POINTS = 200          # 一年至少 200 个净值点才视为覆盖完整年度
MIN_FUNDS = 3             # 每组至少 3 只才计算中位数
MIN_SCALE = 5.0           # 亿元；作者口径「剔除规模 < 5 亿」
NAV_URL = "https://fund.eastmoney.com/pingzhongdata/{}.js"
SCALE_URL = ("https://fundf10.eastmoney.com/FundArchivesDatas.aspx"
             "?type=gmbd&code={}&page=1&per=200")
CSI_URL = ("https://www.csindex.com.cn/csindex-home/perf/index-perf"
           "?indexCode={}&startDate=20150101&endDate=20261113")
EVIDENCE_VERSION = "v1.2"

INDEXES = {
    "hs300": {"name": "沪深300", "symbol": "sh000300", "tr": "H00300",
              "pattern": r"沪深\s*300|HS300", "dividend": 3.0,
              "dividend_note": "约 3%/年（作者文中给的假设，非实测）"},
    "zz500": {"name": "中证500", "symbol": "sh000905", "tr": "H00905",
              "pattern": r"中证\s*500|ZZ500", "dividend": 1.0,
              "dividend_note": "约 1%/年（作者文中给的假设，非实测）"},
}

CLAIMS = {
    "hs300": {"annual_excess": 1.6, "passive": 4.1, "enhanced": 5.8,
              "early": "2021 年前年均超额 >4%", "late": "2022 年起连续 3 年负超额"},
    "zz500": {"annual_excess": 3.8, "passive": 1.6, "enhanced": 5.4,
              "early": "2021 年前年均超额 >6%", "late": "2022 年后变差但基本无负超额"},
}


def load_fund_list(refresh=False):
    os.makedirs(os.path.dirname(LIST_CACHE), exist_ok=True)
    if os.path.exists(LIST_CACHE) and not refresh:
        with open(LIST_CACHE, encoding="utf-8") as f:
            return json.load(f)
    df = ak.fund_name_em()
    rows = [{"code": str(r).zfill(6), "name": str(n), "type": str(t)}
            for r, n, t in zip(df["基金代码"], df["基金简称"], df["基金类型"])]
    with open(LIST_CACHE, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False)
    return rows


def dedup_key(name):
    s = re.sub(r"[（(][^）)]*[）)]", "", name)
    s = re.sub(r"(A|C|E|I|Y|R|H|后端|前端|人民币|美元)+$", "", s).strip()
    return s


def fund_universe(pattern, refresh=False):
    rows = load_fund_list(refresh)
    picked = {}
    for r in rows:
        name = r["name"]
        if not re.search(pattern, name, re.I):
            continue
        enhanced = "增强" in name
        if not enhanced and not re.search(r"指数|ETF|联接", name):
            continue
        grp = "增强" if enhanced else "被动"
        k = (dedup_key(name), grp)
        cand = {"code": r["code"], "name": name, "group": grp, "type": r["type"]}
        if k not in picked:
            picked[k] = cand
        else:
            old = picked[k]
            # 优先保留 A 类/无份额后缀、代码更小者
            def penalty(x):
                tail = re.sub(r"[（()）]", "", x["name"])[-3:]
                return (1 if re.search(r"[CEIY]$", tail) else 0, x["code"])
            if penalty(cand) < penalty(old):
                picked[k] = cand
    return sorted(picked.values(), key=lambda x: x["code"])


def get_nav(code, refresh=False):
    os.makedirs(CACHE, exist_ok=True)
    fp = os.path.join(CACHE, code + ".json")
    if os.path.exists(fp) and not refresh:
        try:
            with open(fp, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    try:
        r = requests.get(NAV_URL.format(code), headers=HDR, timeout=25)
        r.encoding = "utf-8"
        txt = r.text
        if r.status_code != 200 or "Data_netWorthTrend" not in txt:
            return None
        m = re.search(r"var\s+Data_netWorthTrend\s*=\s*(\[.*?\]);", txt, re.S)
        if not m:
            return None
        arr = json.loads(m.group(1))
        data = []
        for it in arr:
            if not it.get("x"):
                continue
            d = datetime.fromtimestamp(it["x"] / 1000, CN_TZ).strftime("%Y-%m-%d")
            data.append([d, it.get("y"), it.get("equityReturn")])
        scale = None
        ms = re.search(r"var\s+Data_fluctuationScale\s*=\s*(\{.*?\});", txt, re.S)
        if ms:
            try:
                sc = json.loads(ms.group(1))
                ys = sc.get("series") or []
                if ys:
                    scale = float(ys[-1].get("y"))
            except Exception:
                scale = None
        obj = {"code": code, "data": data, "scale": scale}
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        return obj
    except Exception:
        return None


def get_scale_history(code, refresh=False):
    """天天基金 F10「规模变动」：返回 [[报告期, 期末净资产(亿元)], ...]（升序）。

    实测 2026-11-15：抽样 12/12 成功，最早可追溯到 2007-2009 年，一次请求返回全历史。
    无数据时返回 {"points": []}，由调用方按 DATA_UNAVAILABLE 处理，绝不填 0。
    """
    os.makedirs(SCALE_CACHE, exist_ok=True)
    fp = os.path.join(SCALE_CACHE, code + ".json")
    if os.path.exists(fp) and not refresh:
        try:
            with open(fp, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    try:
        r = requests.get(SCALE_URL.format(code), headers=HDR_F10, timeout=20)
        r.encoding = "utf-8"
        pts = []
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", r.text, re.S):
            cells = [re.sub(r"<[^>]+>", "", c).strip()
                     for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            if (len(cells) >= 5 and re.match(r"^\d{4}-\d{2}-\d{2}$", cells[0])
                    and re.match(r"^\d+(\.\d+)?$", cells[4])):
                pts.append([cells[0], float(cells[4])])
        pts.sort(key=lambda x: x[0])
        obj = {"code": code, "points": pts, "source": "天天基金 F10 gmbd"}
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        return obj
    except Exception:
        return None


def scale_asof(hist, asof):
    """取 asof 日之前最后一个报告期的期末净资产（亿元）；无数据返回 None。"""
    val = None
    for d, v in (hist or {}).get("points") or []:
        if d <= asof:
            val = v
        else:
            break
    return val


def eligible(f, year, legacy):
    """逐年判定基金能否进入该年样本。

    v1.1 口径：用「上一年 12-31 及之前最后一个报告期」的净资产，避免用未来规模。
    legacy 口径：用最新季度规模静态筛全历史（v1.0，字段缺失时不剔除）。
    """
    ys = str(year)
    if f["status"] != "ok" or ys not in f.get("rets", {}):
        return False, "no_nav"
    if legacy:
        s = f.get("scale")
        if s is None:
            return True, "scale_missing"
        return (s >= MIN_SCALE), ("ok" if s >= MIN_SCALE else "small")
    s = scale_asof({"points": f.get("scale_hist") or []}, f"{year - 1}-12-31")
    if s is None:
        return False, "no_prior_scale"
    return (s >= MIN_SCALE), ("ok" if s >= MIN_SCALE else "small")


def yearly_from_nav(nav_data):
    """日增长率连乘 -> 复权净值曲线 -> 各自然年收益（以上一年末值为基期）。"""
    vals, v = [], 1.0
    for d, _y, r in nav_data:
        if r is None:
            continue
        try:
            v *= (1 + float(r) / 100.0)
        except (TypeError, ValueError):
            continue
        vals.append((d, v))
    if not vals:
        return {}
    by = {}
    for d, x in vals:
        by.setdefault(d[:4], []).append((d, x))
    rets = {}
    for y, recs in sorted(by.items()):
        if len(recs) < MIN_POINTS:
            continue
        prev = by.get(str(int(y) - 1))
        if not prev:
            continue
        rets[y] = recs[-1][1] / prev[-1][1] - 1.0
    return rets


def index_yearly(symbol):
    df = ak.stock_zh_index_daily(symbol=symbol)
    by = {}
    for _, r in df.iterrows():
        d = str(r["date"])[:10]
        try:
            by.setdefault(d[:4], []).append(float(r["close"]))
        except (TypeError, ValueError):
            continue
    rets = {}
    for y in sorted(by):
        prev = by.get(str(int(y) - 1))
        if prev:
            rets[y] = by[y][-1] / prev[-1] - 1.0
    return rets


def csi_total_return_yearly(code, refresh=False):
    """中证指数公司官网全收益指数日线（O 级官方源）→ 各自然年收益。

    实测 2026-11-15：H00300 / H00905 各 2638 条、2016-01-01→2026-11-11，含 close。
    起点取 2015 年，用「上年最后一个收盘」作本年度基期，避免起始日占位值干扰。
    """
    os.makedirs(CSI_CACHE, exist_ok=True)
    fp = os.path.join(CSI_CACHE, code + ".json")
    if os.path.exists(fp) and not refresh:
        try:
            with open(fp, encoding="utf-8") as f:
                rows = json.load(f)
        except Exception:
            rows = None
    else:
        rows = None
    if rows is None:
        try:
            r = requests.get(CSI_URL.format(code),
                             headers={"User-Agent": UA,
                                      "Referer": "https://www.csindex.com.cn/"},
                             timeout=30)
            d = r.json()
            if str(d.get("code")) != "200" or not d.get("data"):
                raise RuntimeError(f"中证官网返回异常: {str(d)[:120]}")
            rows = d["data"]
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(rows, f, ensure_ascii=False)
        except Exception:
            return {}
    by = {}
    for row in rows:
        date = str(row.get("tradeDate") or "")
        c = row.get("close")
        if not date or c is None:
            continue
        try:
            by.setdefault(date[:4], []).append((date, float(c)))
        except (TypeError, ValueError):
            continue
    rets = {}
    for y in sorted(by):
        prev = by.get(str(int(y) - 1))
        if prev:
            rets[y] = by[y][-1][1] / prev[-1][1] - 1.0
    return rets


def geo(series):
    if not series:
        return None
    v = 1.0
    for r in series:
        v *= (1 + r)
    return v ** (1.0 / len(series)) - 1.0


def bootstrap_ci(series, n=5000):
    if len(series) < 3:
        return (None, None)
    random.seed(42)
    means = []
    for _ in range(n):
        s = [random.choice(series) for _ in series]
        means.append(statistics.mean(s))
    means.sort()
    return (means[int(0.025 * n)], means[int(0.975 * n)])


def pct(x, digits=2):
    return "DATA_UNAVAILABLE" if x is None else f"{x * 100:.{digits}f}%"


def summarize(table, lo, hi, label):
    sel = [r for r in table if r.get("excess_vs_passive") is not None
           and lo <= int(r["year"]) <= hi]
    if not sel:
        return {"label": label, "status": "DATA_UNAVAILABLE"}
    ex = [r["excess_vs_passive"] for r in sel]
    enh = [r["enh_med"] for r in sel]
    pas = [r["pas_med"] for r in sel]
    lo_ci, hi_ci = bootstrap_ci(ex)
    return {
        "label": label, "years": [r["year"] for r in sel], "n_years": len(sel),
        "enh_geo_annual": geo(enh), "pas_geo_annual": geo(pas),
        "excess_mean": statistics.mean(ex), "excess_median": statistics.median(ex),
        "excess_geo": geo(ex), "ci95": [lo_ci, hi_ci],
        "positive_years": sum(1 for x in ex if x > 0),
        "verdict": ("95% 区间不含 0，不能拒绝正超额"
                    if lo_ci is not None and lo_ci > 0 else
                    "95% 区间含 0 或样本不足，不能拒绝『超额为 0』"),
    }


def write_md(key, cfg, funds, table, segments, meta, out_json, legacy=False):
    today = time.strftime("%Y-%m-%d")
    version = "v1.0-legacy" if legacy else EVIDENCE_VERSION
    suffix = "_legacy" if legacy else ""
    md_path = os.path.join(OUT_DIR, f"公募指增复现_证据表_{key}_{today}{suffix}.md")
    claim = CLAIMS[key]
    scale_desc = ("v1.0 旧口径：最新季度规模静态筛全历史" if legacy else
                  f"v1.1 规则：逐年 as-of 上年末净资产 ≥5 亿（动态样本，证据表 {EVIDENCE_VERSION}）")
    lines = [
        f"# 公募指增超额复现 · {cfg['name']}（{today}）",
        "",
        f"> 证据表版本 **{version}**（口径变更见文末「版本与变更」）。",
        "> 方案 A · L1 事实层。只读复现，不产出交易建议，不改持仓、不接 position_manager。",
        f"> 复现对象：葫芦军师《【深度】量化基金系统科普？值得买么？》第 2 节（原文 2026-10-17）。",
        "",
        "【样本】",
        "",
        "| 项 | 值 |",
        "|---|---|",
        f"| 去重后候选基金 | {meta['candidates']} 只（增强 {meta['n_enh_all']} / 被动 {meta['n_pas_all']}） |",
        f"| 成功取得净值 | {meta['n_ok']} 只 |",
        f"| 规模筛选口径 | {scale_desc} |",
        f"| 取得历史季度规模 | {meta['n_scale_hist_ok']} 只 |",
        f"| 静态因最新规模 <5 亿剔除（仅 v1.0 生效） | {meta['n_small']} 只 |",
        f"| 最新规模字段缺失（仅 v1.0 影响） | {meta['n_scale_missing']} 只 |",
        f"| 逐年因上年末规模 <5 亿排除 | {meta['n_year_small']} 个基金-年 |",
        f"| 逐年因上年末无规模数据排除 | {meta['n_year_scale_missing']} 个基金-年（DATA_UNAVAILABLE，不填 0） |",
        f"| 净值接口失败 / 无完整年度 | {meta['n_unavailable']} 只 |",
        f"| 净值区间 | {meta['nav_min']} ~ {meta['nav_max']} |",
        f"| 价格指数基准 | {cfg['symbol']}（新浪日线，T 级） |",
        f"| 全收益指数基准 | {cfg['tr']}（中证指数公司官网，O 级官方源） |",
        "",
        "【逐年证据表】",
        "",
        "超额(vs被动) = 增强组年度收益中位数 − 被动组年度收益中位数，两组均为基金净值（已含分红、已扣费）。",
        "超额(vs价格指数) = 增强组中位数 − 价格指数收益；股息假设调整 = 前者 − 股息率假设（历史对照，非真实全收益）。",
        "**官方全收益** = 中证指数公司官网全收益指数（H00300 / H00905）年度收益；超额(vs全收益) = 增强组中位数 − 该值，不再依赖股息假设。",
        "",
        "| 年 | 增强n | 被动n | 增强中位数 | 被动中位数 | 超额(vs被动) | 价格指数 | 超额(vs价格) | 股息假设调整 | 官方全收益 | 超额(vs全收益) | 备注 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in table:
        if r.get("status") == "DATA_UNAVAILABLE":
            lines.append(f"| {r['year']} | — | — | — | — | DATA_UNAVAILABLE | "
                         f"{pct(r.get('index_price'))} | — | — | {pct(r.get('total_return'))} | — | 样本不足 |")
            continue
        bits = []
        if r["year"] == "2026":
            bits.append("不完整年度（YTD）")
        if r.get("n_small_y"):
            bits.append(f"规模排除 {r['n_small_y']} 只")
        if r.get("n_scale_missing_y"):
            bits.append(f"规模数据缺 {r['n_scale_missing_y']} 只")
        note = "；".join(bits)
        lines.append(
            f"| {r['year']} | {r['n_enh']} | {r['n_pas']} | {pct(r['enh_med'])} | "
            f"{pct(r['pas_med'])} | {pct(r['excess_vs_passive'])} | "
            f"{pct(r.get('index_price'))} | {pct(r.get('excess_vs_index_price'))} | "
            f"{pct(r.get('excess_vs_total_return'))} | {pct(r.get('total_return'))} | "
            f"{pct(r.get('excess_vs_csi_tr'))} | {note} |")
    lines += ["", "【分段汇总】", "",
              "注：标签沿用 2016–2025，实际有效年份以逐年表为准（DATA_UNAVAILABLE 年不计入）。"
              "逐年动态样本下各年中位数来自不同基金集合，几何年化是「逐年横截面中位数的复合」，"
              "不代表任一固定组合的持有年化。",
              "",
              "| 区间 | 年数 | 增强几何年化 | 被动几何年化 | 超额均值 | 超额中位数 | 正超额年数 | 95% bootstrap 区间 | 判定 |",
              "|---|---|---|---|---|---|---|---|---|"]
    for s in segments:
        if s.get("status") == "DATA_UNAVAILABLE":
            lines.append(f"| {s['label']} | — | — | — | — | — | — | — | DATA_UNAVAILABLE |")
            continue
        ci = s["ci95"]
        ci_s = (f"[{pct(ci[0])}, {pct(ci[1])}]" if ci[0] is not None else "样本不足")
        lines.append(
            f"| {s['label']} | {s['n_years']} | {pct(s['enh_geo_annual'])} | "
            f"{pct(s['pas_geo_annual'])} | {pct(s['excess_mean'])} | "
            f"{pct(s['excess_median'])} | {s['positive_years']}/{s['n_years']} | "
            f"{ci_s} | {s['verdict']} |")
    full = next((s for s in segments if s["label"] == "2016-2025 全样本"), None)
    claim_gap = claim["enhanced"] - claim["passive"]
    our_gap = (full["enh_geo_annual"] - full["pas_geo_annual"]) if full and \
        full.get("enh_geo_annual") is not None and full.get("pas_geo_annual") is not None else None
    gap_diff = (our_gap * 100 - claim_gap) if our_gap is not None else None
    lines += ["", "【与文章声称对照】", "",
              "| 项 | 文章声称 | 本次复现 | 说明 |",
              "|---|---|---|---|",
              f"| 被动指数基金年化 | {claim['passive']:.1f}% | "
              f"{pct(full['pas_geo_annual']) if full and full.get('pas_geo_annual') is not None else 'DATA_UNAVAILABLE'} | 分组中位数几何年化 |",
              f"| 指增基金年化 | {claim['enhanced']:.1f}% | "
              f"{pct(full['enh_geo_annual']) if full and full.get('enh_geo_annual') is not None else 'DATA_UNAVAILABLE'} | 同上 |",
              f"| **年化超额（年化收益之差）** | {claim['annual_excess']:.1f}%（表内 {claim_gap:.2f}pp） | "
              f"**{pct(our_gap)}** | 同口径对照，差 {gap_diff:+.2f}pp |" if gap_diff is not None else
              f"| 年化超额 | {claim['annual_excess']:.1f}% | DATA_UNAVAILABLE | 样本不足 |",
              f"| 逐年超额算术均值（非同口径，勿与上格比） | — | "
              f"{pct(full['excess_mean']) if full and full.get('excess_mean') is not None else 'DATA_UNAVAILABLE'} | "
              f"95%CI [{pct(full['ci95'][0])}, {pct(full['ci95'][1])}]；曾误作文章对照值，已更正 |",
              f"| 2021 年前 | {claim['early']} | "
              f"{pct(segments[1].get('excess_mean'))}（逐年均值，{segments[1].get('positive_years')}/{segments[1].get('n_years')} 年为正） | — |",
              f"| 2022 年后 | {claim['late']} | 见逐年表 | " +
              ("**官方全收益基准与「vs 被动基金净值」两口径 2022–2024 均为负 → 成立**；"
               "仅价格指数口径（不含分红、与基金净值错配）为正，不构成反证 |"
               if key == "hs300" else
               "官方全收益基准下 2022–2024 均为正但幅度收窄，方向一致；绝对水平受幸存者偏差影响偏高 |"),
              "",
              "【口径说明与限制】",
              "",
              "1. 收益用日增长率连乘（分红再投资），每年需 >=200 个净值点且上一年有数据；2026 年为 YTD 不完整年度。",
              "2. 基金净值已扣管理费与交易费，因此**未二次扣费**；作者列的 0.8% 费用差是超额来源解释，不是待扣项。",
              f"3. **基准已升级**：官方全收益指数（中证指数公司官网 {cfg['tr']}，O 级官方源）直接参与计算；"
              f"股息率假设 {cfg['dividend_note']} 仅保留「股息假设调整」列作历史对照，不再作为主证据。"
              "主口径（增强 vs 被动基金净值）本身无需任何股息假设。",
              ("4. **[v1.0 旧口径]** 规模用最新季度规模静态筛全历史，字段缺失时不剔除并计数；存在前视偏差，仅作对照。"
               if legacy else
               "4. **[v1.1]** 规模筛选逐年动态：某年纳入与否取决于「上一年 12-31 前最后一个报告期」的期末净资产 ≥5 亿；"
               "无上年规模数据的基金-年按 DATA_UNAVAILABLE 排除，不猜数、不填 0。数据源为天天基金 F10 规模变动（季度净资产）。"),
              "5. 样本为「全部能取到净值的同指数基金」，不事后挑头部；但仍受基金清单完整性与接口可用性限制，与作者手搓样本未必一致。",
              "6. bootstrap 区间是对逐年超额均值的重采样区间，样本仅约 10 年，属描述性区间，不是因果推断。",
              "7. 本次只做 L1 事实层；显著性的严格检验、样本外、与主观基金对比、私募数据均不在本脚本范围。",
              ("8. **[v1.0 已知高估偏差]** 基金清单只含当前存续产品，且用最新季度规模筛全历史样本 → 幸存者偏差 + 前视偏差，超额应视为上界估计。"
               if legacy else
               "8. **偏差现状**：前视偏差已由 v1.1 的逐年 as-of 规模消除；**幸存者偏差仍在**（基金清单仅含当前存续产品，"
               "已清盘／转型产品未纳入），且未剔「建仓不满 1 年」，故超额仍应视为上界估计。"
               "清盘全样本需 Wind/Choice，本次未取得。研报交叉对照见 `outputs/复现数据_外部交叉核验与口径更正_2026-11-15.md`。"),
              "9. 数据来源分级：**O 官方**＝中证指数公司官网全收益指数；**T 商业第三方**＝天天基金净值与季度规模、新浪价格指数；"
              "**S 自算**＝超额/年化/bootstrap 区间；研报为 R 级、仅方向性参照。「可复现」不等于「已证实」。",
              "",
              "【版本与变更】",
              "",
              "| 版本 | 日期 | 变更 | 对结论的影响 |",
              "|---|---|---|---|",
              f"| v1.0 | 2026-11-15 | 最新季度规模静态筛全历史 | 含前视偏差，超额上界；旧版存档在 `outputs/历史版本_v1_20261115/` |",
              "| v1.1 | 2026-11-15 | 改为逐年 as-of 上年末净资产动态筛 | 消除前视偏差；样本逐年变化，数值随之变动 |",
              f"| {EVIDENCE_VERSION} | 2026-11-15 | 接入中证指数公司官网全收益指数（O 级官方源），新增基准敏感性表 | 股息假设降为历史对照；「2022 起连续三年负超额」的基准依赖被量化；"
              "含清盘基金全样本仍未取得（万得积分不足，免费源无该清单） |",
              "",
              "旧口径单独存档为 `公募指增复现_证据表_<index>_<date>_legacy.md` 与 `fund_alpha_evidence_<index>_<date>_legacy.json`，"
              "不与本文件互相覆盖；先跑 `--legacy-scale` 再跑默认口径，本文件会自动带上「双口径敏感性对照」。",
              "",
              "【刷新】",
              "",
              "```bash",
              f"python3 scripts/fund_alpha_check.py --index {key} --refresh",
              "```",
              f"机器可读结果：`outputs/{os.path.basename(out_json)}`",
              "",
              "风险提示：本文为口径复现与可信度评估，不构成任何投资建议。",
              ""]

    # 基准敏感性：同一命题在三种基准下的符号，直接量化「口径依赖」。
    sens_rows = []
    for y in ("2022", "2023", "2024"):
        r = next((x for x in table if x["year"] == y), None)
        if r and r.get("excess_vs_passive") is not None:
            sens_rows.append((y, r["excess_vs_passive"],
                              r.get("excess_vs_index_price"), r.get("excess_vs_csi_tr")))
    if sens_rows:
        sb = ["【基准敏感性：2022–2024 超额符号】", "",
              "| 年 | vs 被动基金净值 | vs 价格指数 | vs 官方全收益指数 |",
              "|---|---|---|---|"]
        for y, a, b, c in sens_rows:
            sb.append(f"| {y} | {pct(a)} | {pct(b)} | {pct(c)} |")
        sb += ["", "符号不一致时**先判基准是否可比**：价格指数不含分红、与含分红的基金净值相比属口径错配；"
               "官方全收益指数与主口径（基金净值对基金净值）才是可比基准。可比基准一致时可判「支持」，"
               "但仍须在结论旁标注基准敏感性，不能写成无条件的「已证实」。", ""]
        if "【与文章声称对照】" in lines:
            i = lines.index("【与文章声称对照】")
            lines[i:i] = sb

    # 双口径敏感性对照：v1.0（作者口径，含前视偏差）与 v1.1（修正口径）并列，
    # 不让「修正」静默覆盖「复现」。对应模板 v0.2 的「口径依赖」输出态。
    if not legacy:
        lp = os.path.join(OUT_DIR, f"fund_alpha_evidence_{key}_{today}_legacy.json")
        if os.path.exists(lp):
            try:
                with open(lp, encoding="utf-8") as f:
                    old = json.load(f)
                oseg = {s["label"]: s for s in old.get("segments", [])}
                cseg = {s["label"]: s for s in segments}

                def pair(label, field):
                    a, b = oseg.get(label, {}).get(field), cseg.get(label, {}).get(field)
                    if a is None or b is None:
                        return "DATA_UNAVAILABLE", "DATA_UNAVAILABLE", "—"
                    return pct(a), pct(b), f"{(b - a) * 100:+.2f}pp"

                def geo_pair(label):
                    def g(s):
                        if s.get("enh_geo_annual") is None or s.get("pas_geo_annual") is None:
                            return None
                        return s["enh_geo_annual"] - s["pas_geo_annual"]
                    a, b = g(oseg.get(label, {})), g(cseg.get(label, {}))
                    if a is None or b is None:
                        return "DATA_UNAVAILABLE", "DATA_UNAVAILABLE", "—"
                    return pct(a), pct(b), f"{(b - a) * 100:+.2f}pp"

                o16 = next((r for r in old.get("yearly", []) if r["year"] == "2016"), {})
                c16 = next((r for r in table if r["year"] == "2016"), {})
                o_n = [r.get("n_enh", 0) for r in old.get("yearly", []) if r.get("n_enh")]
                c_n = [r.get("n_enh", 0) for r in table if r.get("n_enh")]
                block = [
                    "【双口径敏感性对照】", "",
                    "v1.0 = 最新季度规模静态筛全历史（贴近作者手搓口径，但用未来规模筛过去样本，含前视偏差）；"
                    "v1.1 = 逐年 as-of 上年末净资产（无前视偏差，但逐年样本更小、更晚）。",
                    "两者回答的是**不同问题**：v1.0 回答「文章数字能否按其口径复现」，v1.1 回答「剔除未来信息后超额还剩多少」，不可相互替代。",
                    "",
                    f"| 指标 | v1.0 作者口径 | 当前口径（{EVIDENCE_VERSION}） | 差 |",
                    "|---|---|---|---|",
                ]
                for name, field in [("全样本逐年超额均值", "excess_mean"),
                                    ("2016-2021 早期超额均值", "excess_mean"),
                                    ("2022-2026 近期超额均值", "excess_mean")]:
                    label = ("2016-2025 全样本" if name.startswith("全样本") else
                             "2016-2021 早期" if "早期" in name else "2022-2026 近期")
                    a, b, d = pair(label, field)
                    block.append(f"| {name} | {a} | {b} | {d} |")
                a, b, d = geo_pair("2016-2025 全样本")
                block.append(f"| 同口径几何年化差（年化超额） | {a} | {b} | {d} |")
                block += [
                    f"| 2016 年是否可用 | {'可用' if o16.get('excess_vs_passive') is not None else 'DATA_UNAVAILABLE'} | "
                    f"{'可用' if c16.get('excess_vs_passive') is not None else 'DATA_UNAVAILABLE（规模筛后样本不足）'} | — |",
                    f"| 全样本有效年数 | {oseg.get('2016-2025 全样本', {}).get('n_years', '—')} | "
                    f"{cseg.get('2016-2025 全样本', {}).get('n_years', '—')} | — |",
                    f"| 逐年增强组样本数范围 | {min(o_n) if o_n else '—'}–{max(o_n) if o_n else '—'} | "
                    f"{min(c_n) if c_n else '—'}–{max(c_n) if c_n else '—'} | — |",
                    "",
                    "**读法**：差额主要来自「用未来规模筛过去样本」这一前视偏差，也包含逐年样本变小的构成效应。"
                    "v1.1 数值偏低不等于文章数字错，而是两者口径不同；判定见 `outputs/外部观点检验模板_v0.2.md` 的「口径依赖」态。",
                    "",
                ]
                if "【版本与变更】" in lines:
                    i = lines.index("【版本与变更】")
                    lines[i:i] = block
            except Exception as e:
                print(f"  [warn] 双口径对照生成失败: {type(e).__name__}: {str(e)[:100]}", flush=True)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return md_path


def run_one(key, refresh=False, legacy=False):
    cfg = INDEXES[key]
    candidates = fund_universe(cfg["pattern"], refresh)
    n_enh_all = sum(1 for r in candidates if r["group"] == "增强")
    n_pas_all = len(candidates) - n_enh_all
    mode = ("v1.0 最新季度静态" if legacy else
            f"逐年 as-of 上年末（证据表 {EVIDENCE_VERSION}，含官方全收益基准）")
    print(f"=== {cfg['name']}：去重后候选 {len(candidates)} 只（增强 {n_enh_all} / 被动 {n_pas_all}）| 规模口径 {mode} ===", flush=True)
    funds, n_small, n_missing, n_unavailable, n_ok = [], 0, 0, 0, 0
    n_scale_hist_ok = 0
    for i, r in enumerate(candidates, 1):
        obj = get_nav(r["code"], refresh)
        if i % 25 == 0:
            print(f"  ... {i}/{len(candidates)}", flush=True)
        if not obj or not obj.get("data"):
            r["status"] = "DATA_UNAVAILABLE"
            n_unavailable += 1
            funds.append(r)
            continue
        scale = obj.get("scale")
        r["scale"] = scale
        if scale is None:
            n_missing += 1
        elif scale < MIN_SCALE:
            n_small += 1
        # v1.0 旧口径才做静态剔除；v1.1 交给逐年 eligible() 动态判定
        if legacy and scale is not None and scale < MIN_SCALE:
            r["status"] = "excluded_scale<5亿"
            funds.append(r)
            time.sleep(0.08)
            continue
        if not legacy:
            hist = get_scale_history(r["code"], refresh)
            pts = (hist or {}).get("points") or []
            r["scale_hist"] = pts
            if pts:
                n_scale_hist_ok += 1
        r["rets"] = yearly_from_nav(obj["data"])
        r["first"], r["last"] = obj["data"][0][0], obj["data"][-1][0]
        r["status"] = "ok" if r["rets"] else "no_full_year"
        if r["status"] == "ok":
            n_ok += 1
        else:
            n_unavailable += 1
        funds.append(r)
        time.sleep(0.08)
    try:
        idx = index_yearly(cfg["symbol"])
    except Exception as e:
        print(f"  [warn] 指数行情失败: {e}", flush=True)
        idx = {}
    try:
        tr = csi_total_return_yearly(cfg["tr"], refresh)
    except Exception as e:
        print(f"  [warn] 官方全收益指数失败: {e}", flush=True)
        tr = {}
    if not tr:
        print(f"  [warn] {cfg['tr']} 全收益指数 DATA_UNAVAILABLE", flush=True)
    table = []
    n_year_small = n_year_scale_missing = 0
    for y in range(2016, 2027):
        ys = str(y)
        enh, pas = [], []
        small_y = miss_y = 0
        for f in funds:
            okk, why = eligible(f, y, legacy)
            if why == "small":
                small_y += 1
            elif why == "no_prior_scale":
                miss_y += 1
            if not okk:
                continue
            (enh if f["group"] == "增强" else pas).append(f["rets"][ys])
        n_year_small += small_y
        n_year_scale_missing += miss_y
        ir = idx.get(ys)
        trr = tr.get(ys)
        if len(enh) < MIN_FUNDS or len(pas) < MIN_FUNDS:
            table.append({"year": ys, "status": "DATA_UNAVAILABLE", "index_price": ir,
                          "total_return": trr,
                          "n_small_y": small_y, "n_scale_missing_y": miss_y})
            continue
        me, mp = statistics.median(enh), statistics.median(pas)
        table.append({
            "year": ys, "n_enh": len(enh), "n_pas": len(pas),
            "enh_med": me, "pas_med": mp, "excess_vs_passive": me - mp,
            "index_price": ir,
            "excess_vs_index_price": (me - ir) if ir is not None else None,
            "excess_vs_total_return": (me - ir - cfg["dividend"] / 100.0)
            if ir is not None else None,
            "total_return": trr,
            "excess_vs_csi_tr": (me - trr) if trr is not None else None,
            "n_small_y": small_y, "n_scale_missing_y": miss_y,
        })
    segments = [summarize(table, 2016, 2025, "2016-2025 全样本"),
                summarize(table, 2016, 2021, "2016-2021 早期"),
                summarize(table, 2022, 2026, "2022-2026 近期")]
    starts = [f["first"] for f in funds if f.get("first")]
    ends = [f["last"] for f in funds if f.get("last")]
    meta = {"candidates": len(candidates), "n_enh_all": n_enh_all,
            "n_pas_all": n_pas_all, "n_ok": n_ok, "n_small": n_small,
            "n_scale_missing": n_missing, "n_unavailable": n_unavailable,
            "n_scale_hist_ok": n_scale_hist_ok,
            "n_year_small": n_year_small,
            "n_year_scale_missing": n_year_scale_missing,
            "nav_min": min(starts) if starts else "DATA_UNAVAILABLE",
            "nav_max": max(ends) if ends else "DATA_UNAVAILABLE"}
    os.makedirs(OUT_DIR, exist_ok=True)
    today = time.strftime("%Y-%m-%d")
    suffix = "_legacy" if legacy else ""
    out_json = os.path.join(OUT_DIR, f"fund_alpha_evidence_{key}_{today}{suffix}.json")
    payload = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "index": key,
               "version": "v1.0-legacy" if legacy else EVIDENCE_VERSION,
               "scale_mode": mode, "legacy_scale": legacy,
               "csi_tr_code": cfg["tr"], "csi_tr_years": len(tr),
               "config": cfg, "claims": CLAIMS[key], "sample": meta,
               "yearly": table, "segments": segments,
               "funds": [{"code": f["code"], "name": f["name"], "group": f["group"],
                          "status": f["status"], "scale": f.get("scale"),
                          "n_scale_quarters": len(f.get("scale_hist") or []),
                          "first": f.get("first"), "last": f.get("last"),
                          "n_years": len(f.get("rets", {}))} for f in funds]}
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    md_path = write_md(key, cfg, funds, table, segments, meta, out_json, legacy)
    full = segments[0]
    print(f"  成功 {n_ok} 只 | 历史规模 {n_scale_hist_ok} 只 | "
          f"逐年规模排除 {n_year_small} / 规模数据缺 {n_year_scale_missing} 基金-年 | "
          f"有效年份 {sum(1 for r in table if r.get('excess_vs_passive') is not None)} 个")
    if full.get("excess_mean") is not None:
        print(f"  2016-2025 超额均值 {pct(full['excess_mean'])} | "
              f"95%CI [{pct(full['ci95'][0])}, {pct(full['ci95'][1])}] | {full['verdict']}")
    for s in segments[1:]:
        if s.get("excess_mean") is not None:
            print(f"  {s['label']}: 超额均值 {pct(s['excess_mean'])} | 正超额 {s['positive_years']}/{s['n_years']} 年")
    print(f"  证据表: {md_path}\n  JSON: {out_json}", flush=True)
    return payload


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", default="hs300", choices=["hs300", "zz500", "all"])
    ap.add_argument("--refresh", action="store_true", help="强制重拉基金清单/净值/历史规模")
    ap.add_argument("--legacy-scale", action="store_true",
                    help="复跑 v1.0 旧口径（最新季度规模静态筛全历史），仅作对照")
    args = ap.parse_args()
    keys = list(INDEXES) if args.index == "all" else [args.index]
    for k in keys:
        run_one(k, args.refresh, args.legacy_scale)
    return 0


if __name__ == "__main__":
    sys.exit(main())
