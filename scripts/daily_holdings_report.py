#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日持仓报告 —— 当前信号仓位 × 博主中长线板块，并附【回测就绪进度条】。

输出 outputs/daily_holdings_report.md（默认）；--text 仅打印到 stdout。
设计：零重依赖（仅标准库），从任意 cwd 可跑（基于脚本位置解析项目根）。

板块识别复用 blogger_backtest.identify_long_term_sectors 的逻辑（覆盖率≥0.30），
这里内联实现以避免引入 market_monitor 的重依赖，保证自动化运行稳定。

用法：
    python3 scripts/daily_holdings_report.py            # 生成 md
    python3 scripts/daily_holdings_report.py --text     # 打印
"""
import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TL_PATH = ROOT / "data" / "blogger_reco_timeline.json"
DASH_PATH = ROOT / "data" / "dashboard_latest.json"
OUT = ROOT / "outputs" / "daily_holdings_report.md"

# 板块 → 可交易 ETF（底层标的，与回测口径一致）
ETF_MAP = {
    "科技": [("562500", "机器人ETF"), ("513310", "中韩半导体ETF")],
    "工业金属": [("560860", "工业有色ETF")],
    "黄金贵金属": [("518880", "黄金ETF")],
}
LONG_TERM_THR = 0.30

sys.path.insert(0, os.path.join(ROOT, "scripts"))
from backtest_readiness import render_report as render_readiness  # noqa: E402


def _load_json(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def identify_long_term(arr, thr=LONG_TERM_THR):
    """覆盖率≥thr 的板块入选（与 blogger_backtest 同口径，保留黄金）。"""
    n = len(arr)
    cov = Counter()
    for e in arr:
        for s in e.get("long_term", []) or []:
            cov[s] += 1
    return {s: round(c / n, 3) for s, c in cov.items() if n > 0 and c / n >= thr}


def parse_position(p):
    if isinstance(p, str):
        return float(p.rstrip("%")) / 100.0
    if isinstance(p, (int, float)):
        return float(p) if p <= 1 else float(p) / 100.0
    return 0.0


def build_report():
    tl = _load_json(TL_PATH)
    arr = tl.get("timeline", []) if isinstance(tl, dict) else tl
    dash = _load_json(DASH_PATH)

    our_pos = parse_position(dash.get("position"))
    overall = dash.get("overall", {}) if isinstance(dash.get("overall"), dict) else {}
    bias = overall.get("bias") or dash.get("bias") or "未知"
    vol = overall.get("volume_state") or dash.get("volume_state") or "未知"
    pm = dash.get("position_meta", {}) if isinstance(dash.get("position_meta"), dict) else {}
    eff = pm.get("effective_date") or dash.get("effective_date") or "未知"
    nxt = pm.get("next_review_date") or "未知"

    lt = identify_long_term(arr)
    sectors = [s for s in ("科技", "工业金属", "黄金贵金属") if s in lt]
    # 若识别口径漂移，兜底用全集合
    if not sectors:
        sectors = sorted(lt.keys())

    n = len(sectors)
    lines = []
    lines.append("【每日持仓报告】")
    lines.append("")
    lines.append(f"生成日：{dash.get('timestamp', '未知')} ｜ 信号生效：{eff} ｜ 下次复核：{nxt}")
    lines.append(f"大盘门控：bias={bias} ｜ 量能={vol}")
    lines.append(f"**建议总权益仓位：{our_pos*100:.1f}%**（现金/机动 {100-our_pos*100:.1f}%）")
    lines.append("")
    lines.append("【应持仓板块与权重】")
    lines.append("")
    lines.append("| 板块 | 占总资产 | 占权益仓位 | 底层可交易标的 |")
    lines.append("|------|------|------|------|")

    total_equity = our_pos
    sec_weight_equity = total_equity / n if n else 0
    for s in sectors:
        etfs = ETF_MAP.get(s, [("(待定)", "")])
        etf_str = " + ".join(f"{name}({code})" for code, name in etfs)
        lines.append(
            f"| {s} | {sec_weight_equity*100:.1f}% | {100/n:.1f}% | {etf_str} |"
        )
    lines.append(
        f"| 现金/机动 | {(1-total_equity)*100:.1f}% | — | — |"
    )
    lines.append("")

    # 科技板块内 ETF 半分
    if "科技" in sectors:
        tech_etfs = ETF_MAP["科技"]
        each = sec_weight_equity / len(tech_etfs)
        lines.append(
            "科技板块内 ETF 等权："
            + "，".join(f"{name}={each*100:.2f}%" for _, name in tech_etfs)
            + "。"
        )
        lines.append("")

    lines.append("【剔除的打野方向】")
    lines.append("医药 / 证券保险 / 商业航天 —— 属博主 favored 阶段性方向，非中长线，不纳入应持仓组合。")
    lines.append("")
    lines.append(render_readiness())
    lines.append("")
    lines.append(
        "⚠️ 样本仅 73 天/3 个月，上述仓位为方向性参考；博主时间线累积≥6个月回测才稳。"
    )
    return "\n".join(lines)


def main():
    text = "--text" in sys.argv
    report = build_report()
    if text:
        print(report)
    else:
        with open(OUT, "w", encoding="utf-8") as f:
            f.write(report + "\n")
        print(f"[ok] 已写入 {OUT}")
        print(report)


if __name__ == "__main__":
    main()
