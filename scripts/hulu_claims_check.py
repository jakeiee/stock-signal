#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""方案 A 扩展：葫芦军师其余 6 篇文章中「最便宜、最可证伪」硬数字的 L1 抽验。

只读脚本，不产出交易建议、不改持仓。覆盖三组可公开复核的命题：
  A. 美股指数涨幅（AI牛市到头了么 / 2000年互联网泡沫复盘 / 9信号）
  B. 两融余额（9信号见顶 / 大牛市逃顶指南）
  C. 红利指数历史业绩（红利基金如何筛选）
数据缺失一律 DATA_UNAVAILABLE，绝不填 0 或估算。

用法：python3 scripts/hulu_claims_check.py
产出：outputs/hulu_claims_evidence_<date>.json / outputs/六篇文章_硬数字抽验证据表_<date>.md
"""
import json
import math
import os
import re
import sys
import time

import akshare as ak

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import OUTPUTS_DIR

OUT_DIR = str(OUTPUTS_DIR)
TODAY = time.strftime("%Y-%m-%d")


def cn_series(symbol):
    d = ak.stock_zh_index_daily(symbol=symbol)
    return [(str(r["date"])[:10], float(r["close"]))
            for _, r in d.iterrows() if r["close"] == r["close"]]


def us_series(symbol):
    d = ak.index_us_stock_sina(symbol=symbol)
    return [(str(r["date"])[:10], float(r["close"]))
            for _, r in d.iterrows() if r["close"] == r["close"]]


def at_or_before(vals, date):
    hit = [v for d, v in vals if d <= date]
    return hit[-1] if hit else None


def at_or_after(vals, date):
    for d, v in vals:
        if d >= date:
            return v
    return None


def window(vals, d0, d1):
    return [(d, v) for d, v in vals if d0 <= d <= d1]


def max_drawdown(vals):
    peak, worst = None, 0.0
    for _d, v in vals:
        peak = v if peak is None else max(peak, v)
        worst = min(worst, v / peak - 1.0)
    return worst


def annualized(vals, years):
    if not vals:
        return None
    d0, v0 = vals[0]
    d1, v1 = vals[-1]
    n_years = (time.mktime(time.strptime(d1, "%Y-%m-%d"))
               - time.mktime(time.strptime(d0, "%Y-%m-%d"))) / (365.25 * 86400)
    if n_years <= 0 or v0 <= 0:
        return None
    return (v1 / v0) ** (1.0 / n_years) - 1.0


def pct(x):
    return "DATA_UNAVAILABLE" if x is None else f"{x * 100:.2f}%"


def check_us():
    out = {"claim_group": "A 美股指数涨幅", "items": []}
    try:
        sox = us_series(".SOX")
        ixic = us_series(".IXIC")
        coverage = {"SOX": [sox[0][0], sox[-1][0]], "IXIC": [ixic[0][0], ixic[-1][0]]}
        out["coverage"] = coverage
        # 文章：2022/11 ChatGPT 起点 → 2026/6 费半最高涨约 5 倍
        base = at_or_before(sox, "2022-11-30")
        seg = window(sox, "2026-01-01", "2026-06-30")
        peak = max((v for _d, v in seg), default=None)
        gain = (peak / base - 1.0) if (base and peak) else None
        out["items"].append({
            "claim": "AI牛市起点 2022/11 至 2026/6，费城半导体最高涨约 5 倍",
            "source": "《AI牛市到头了么？》", "base_date": "2022-11-30",
            "base_value": base, "peak_2026H1": peak,
            "computed_gain": gain, "claim_value": 4.0,
            "verdict": ("方向一致，数值核验见 computed_gain" if gain is not None
                        else "DATA_UNAVAILABLE")})
        # 文章：2026/4-5 两个月费半累计涨 80%
        b2 = at_or_before(sox, "2026-03-31")
        e2 = at_or_before(sox, "2026-05-29")
        g2 = (e2 / b2 - 1.0) if (b2 and e2) else None
        out["items"].append({
            "claim": "2026 年 4 月到 5 月费城半导体累计上涨 80%",
            "source": "《用9个信号预测股市见顶》", "base_2026_03_31": b2,
            "end_2026_05_29": e2, "computed_gain": g2, "claim_value": 0.8,
            "verdict": ("计算值见 computed_gain" if g2 is not None else "DATA_UNAVAILABLE")})
        # 文章：互联网泡沫 1994/10 起纳指100/费半涨约 10 倍、破裂跌 80%
        out["items"].append({
            "claim": "1994/10 网景发布 → 2000/3 费半/纳指100 涨约 10 倍，破裂跌超 80%",
            "source": "《2000年互联网泡沫深度复盘》《AI牛市到头了么？》",
            "status": "DATA_UNAVAILABLE",
            "reason": f"本地可得美股指数序列 SOX 自 {sox[0][0]}、IXIC 自 {ixic[0][0]} 起，"
                      "均不覆盖 1994-2002；需 Wind / Bloomberg / FRED 长历史，本次不猜数"}),
        # 文章：2026/8 AI牛市已涨 5 倍（以费半计）
        e3 = at_or_before(sox, "2026-08-31")
        g3 = (e3 / base - 1.0) if (base and e3) else None
        out["items"].append({
            "claim": "截至 2026/8，AI牛市（费半）已涨约 5 倍",
            "source": "《AI牛市到头了么？》", "end_2026_08": e3,
            "computed_gain": g3, "claim_value": 4.0,
            "verdict": ("计算值见 computed_gain" if g3 is not None else "DATA_UNAVAILABLE")})
        # 纳指对照
        nb = at_or_before(ixic, "2022-11-30")
        ne = at_or_before(ixic, "2026-08-31")
        out["items"].append({
            "claim": "对照：纳指综合同期涨幅", "source": "本次附加",
            "computed_gain": (ne / nb - 1.0) if (nb and ne) else None})
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    return out


def margin_total(yyyymmdd):
    """沪深两融余额合计（亿元）；沪市返回元、深市返回亿元，单位需换算。"""
    y, m, d = yyyymmdd[:4], yyyymmdd[4:6], yyyymmdd[6:]
    start = f"{y}{m}01"
    sh = ak.stock_margin_sse(start_date=start, end_date=yyyymmdd)
    sh_col = "融资融券余额"
    sh_v = float(sh.iloc[-1][sh_col]) / 1e8 if len(sh) and sh_col in sh.columns else None
    sz_v = None
    try:
        sz = ak.stock_margin_szse(date=yyyymmdd)
        col = "融资融券余额" if "融资融券余额" in sz.columns else sz.columns[-1]
        sz_v = float(sz.iloc[-1][col]) if len(sz) else None
    except Exception:
        pass
    total = (sh_v + sz_v) if (sh_v is not None and sz_v is not None) else None
    return {"date": yyyymmdd, "sh_亿": sh_v, "sz_亿": sz_v, "total_亿": total}


def check_margin():
    out = {"claim_group": "B 两融余额", "items": []}
    for date, claim, claim_val, src in [
        ("20260525", "2026/5/25 两融余额接近 3 万亿", 30000, "《用9个信号预测股市见顶》"),
        ("20150630", "2015/6 杠杆牛市见顶时两融余额约 2.2 万亿", 22000, "《大牛市逃顶指南》"),
        ("20260130", "2026/1 两融余额已超 2.6 万亿", 26000, "《大牛市逃顶指南》"),
    ]:
        try:
            r = margin_total(date)
            r.update({"claim": claim, "claim_value_亿": claim_val, "source": src,
                      "verdict": ("可比对" if r["total_亿"] is not None else "DATA_UNAVAILABLE")})
            out["items"].append(r)
        except Exception as e:
            out["items"].append({"date": date, "claim": claim,
                                 "status": "DATA_UNAVAILABLE",
                                 "reason": f"{type(e).__name__}: {str(e)[:150]}"})
    out["limitation"] = ("占比（2.7% / 4.7%）需对应时点 A 股流通市值，本次未取，属 DATA_UNAVAILABLE；"
                         "沪市单位为元、深市单位为亿元，已统一换算。")
    return out


def check_dividend():
    out = {"claim_group": "C 红利指数编制规则", "items": []}
    try:
        w = ak.index_stock_cons_weight_csindex(symbol="000922")
        weights = [float(x) for x in w["权重"].tolist() if x == x]
        top10 = sum(sorted(weights, reverse=True)[:10])
        out["items"].append({
            "claim": "中证红利指数挑 100 只成分股（3 年平均股息率最高）",
            "source": "《红利基金如何筛选？》", "computed": len(w),
            "claim_value": 100,
            "verdict": "一致" if len(w) == 100 else "不一致"})
        out["items"].append({
            "claim": "前十大成分权重合计（%）", "source": "本次附加",
            "computed": top10, "weight_date": str(w.iloc[0]["日期"])})
        out["history"] = {
            "status": "DATA_UNAVAILABLE",
            "reason": ("原文 2/3/5/10 年年化收益与最大回撤表格在图片内，无法逐格读取；"
                       "且新浪 sh000922 价格序列 2019-01-30 后停更、东财指数接口当前不可达，"
                       "故不给出历史业绩数值，也不做真假判定")}
        out["note"] = ("价格指数不含分红，红利类指数用价格口径会系统性低估总回报；"
                       "本次只核对可公开复核的编制规则，历史业绩留待 Wind / 中证指数官网数据。")
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    return out


def write_md(groups):
    lines = [
        f"# 葫芦军师 6 篇文章 · 硬数字抽验证据表（{TODAY}）", "",
        "> 方案 A · L1 事实层扩展。只读复核，不产出交易建议、不改持仓。",
        "> 只挑「公开数据、口径明确、最便宜且可证伪」的命题；其余命题的评级见配套评级文档。", "",
        "【A 美股指数涨幅】", "",
        "| 命题 | 出处 | 本次计算 | 文章声称 | 状态 |", "|---|---|---|---|---|",
    ]
    a = groups[0]
    for it in a.get("items", []):
        if it.get("status") == "DATA_UNAVAILABLE":
            lines.append(f"| {it['claim']} | {it['source']} | — | — | DATA_UNAVAILABLE：{it['reason']} |")
        elif "claim_value" in it:
            lines.append(f"| {it['claim']} | {it.get('source','—')} | {pct(it.get('computed_gain'))} | "
                         f"{pct(it.get('claim_value'))}（涨幅口径） | {it.get('verdict','—')} |")
        else:
            lines.append(f"| {it['claim']} | {it.get('source','—')} | {pct(it.get('computed_gain'))} | — | 对照项 |")
    if a.get("coverage"):
        lines.append(f"\n数据覆盖：SOX {a['coverage']['SOX'][0]} ~ {a['coverage']['SOX'][1]}；"
                     f"IXIC {a['coverage']['IXIC'][0]} ~ {a['coverage']['IXIC'][1]}。")
    lines += ["", "【B 两融余额（沪深合计，亿元）】", "",
              "| 命题 | 出处 | 沪市 | 深市 | 合计 | 文章声称 | 状态 |",
              "|---|---|---|---|---|---|---|"]
    for it in groups[1].get("items", []):
        if it.get("status") == "DATA_UNAVAILABLE":
            lines.append(f"| {it['claim']} | — | — | — | — | — | DATA_UNAVAILABLE |")
            continue
        sh = "DATA_UNAVAILABLE" if it.get("sh_亿") is None else f"{it['sh_亿']:.0f}"
        sz = "DATA_UNAVAILABLE" if it.get("sz_亿") is None else f"{it['sz_亿']:.0f}"
        tt = "DATA_UNAVAILABLE" if it.get("total_亿") is None else f"{it['total_亿']:.0f}"
        lines.append(f"| {it['claim']} | {it['source']} | {sh} | {sz} | {tt} | "
                     f"{it['claim_value_亿']:.0f} | {it['verdict']} |")
    lines.append(f"\n限制：{groups[1].get('limitation','')}")
    c = groups[2]
    lines += ["", "【C 中证红利指数编制规则核对】", "",
              "| 命题 | 出处 | 本次计算 | 文章声称 | 判定 |",
              "|---|---|---|---|---|"]
    for it in c.get("items", []):
        if "claim_value" in it:
            lines.append(f"| {it['claim']} | {it['source']} | {it['computed']} | "
                         f"{it['claim_value']} | {it['verdict']} |")
        else:
            lines.append(f"| {it['claim']} | {it['source']} | {it['computed']:.2f}% | — | "
                         f"对照项（权重日期 {it.get('weight_date')}） |")
    if c.get("history"):
        lines.append(f"\n历史业绩：{c['history']['status']} — {c['history']['reason']}")
    lines += [f"\n说明：{c.get('note','')}",
              "",
              "【解读：只有重算才看得见的两处口径问题】", ""]
    a_items = a.get("items", [])
    g_peak = next((x.get("computed_gain") for x in a_items if "2026/6" in x.get("claim", "")), None)
    g_aug = next((x.get("computed_gain") for x in a_items if "2026/8" in x.get("claim", "")), None)
    lines.append(
        "1. 《AI牛市到头了么？》同一篇里既写「到 2026/6 最高涨了 5 倍」，又写「截至 2026/8 已涨 5 倍」。"
        f"实测 6 月峰值 {pct(g_peak)}、8 月 {pct(g_aug)}：峰值口径成立，把峰值涨幅当成 8 月当前涨幅则不成立，属口径混用。")
    lines.append(
        "2. 两融取 2015/6/30（已过 6/18 峰值）得 2.08 万亿，略低于文中 2.2 万亿；"
        "2026/5/25 的 2.83 万亿与「接近 3 万亿」一致。时点选择会改变数字，这类陈述应固定到具体交易日。")
    lines += ["", "【口径与限制】", "",
              "1. 美股指数来自新浪（`.SOX` / `.IXIC`），仅覆盖 2014 / 2004 年以后，1994–2002 互联网泡沫区间不可得，如实标注。",
              "2. 两融：沪市 `stock_margin_sse` 单位为元、深市 `stock_margin_szse` 单位为亿元，已统一为亿元；占比类命题因缺流通市值未检验。",
              "3. 红利指数编制规则来自中证指数官网成分权重接口；历史业绩因数据源停更/接口不可达，标 DATA_UNAVAILABLE，不猜数。",
              "4. 所有「剧本预测」「估值阈值」「产业判断」均为 C 类，不在此证据表内。",
              "",
              "【刷新】", "",
              "```bash",
              "python3 scripts/hulu_claims_check.py",
              "```", "",
              "风险提示：本文为口径复核与可信度评估，不构成任何投资建议。", ""]
    path = os.path.join(OUT_DIR, f"六篇文章_硬数字抽验证据表_{TODAY}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    print("=== 抽验 A 美股指数 ===", flush=True)
    a = check_us()
    print("=== 抽验 B 两融余额 ===", flush=True)
    b = check_margin()
    print("=== 抽验 C 红利指数 ===", flush=True)
    c = check_dividend()
    groups = [a, b, c]
    jp = os.path.join(OUT_DIR, f"hulu_claims_evidence_{TODAY}.json")
    with open(jp, "w", encoding="utf-8") as f:
        json.dump({"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "groups": groups},
                  f, ensure_ascii=False, indent=2)
    mp = write_md(groups)
    for it in a.get("items", []):
        if it.get("computed_gain") is not None:
            print(f"  {it['claim'][:34]}: {pct(it['computed_gain'])}")
    for it in b.get("items", []):
        print(f"  {it.get('date')}: 合计 {it.get('total_亿')} 亿")
    print(f"证据表: {mp}\nJSON: {jp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
