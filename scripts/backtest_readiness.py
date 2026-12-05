#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
回测就绪进度条 —— 基于博主时间线累计样本量，显示距离「可信回测」还差多少。

设计要点：
- 独立、零重依赖（仅标准库），可从任意 cwd 运行（基于脚本位置解析项目根）。
- 每次运行都会 **重算** 进度（不依赖可能过期的 meta），并写回
  data/blogger_reco_timeline.json -> meta.backtest_readiness，供其他消费者读取。
- 三档阈值（交易日样本量）：
    directional_min 120  (~6个月, 方向性最低可信)
    robust          250  (~1年,   较可靠)
    strong          500  (~2年/牛熊, 稳健)

用法：
    python3 scripts/backtest_readiness.py            # 打印进度条段落（含写回 meta）
    python3 scripts/backtest_readiness.py --no-write # 仅打印，不写回
"""
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TL_PATH = ROOT / "data" / "blogger_reco_timeline.json"

THRESHOLDS = {
    "directional_min": 120,
    "robust": 250,
    "strong": 500,
}
LABELS = {
    "directional_min": "方向性最低(≈6个月)",
    "robust": "较可靠(≈1年)",
    "strong": "稳健(≈2年/牛熊)",
}
FALLBACK_RATE = 21.5  # 交易日/月，样本不足时用于估算 ETA


def _load_timeline():
    with open(TL_PATH, encoding="utf-8") as f:
        return json.load(f)


def compute_readiness(tl=None):
    """从时间线重算回测就绪进度。返回 dict 或 None（无样本）。"""
    if tl is None:
        tl = _load_timeline()
    arr = tl.get("timeline", []) if isinstance(tl, dict) else tl
    dates = sorted({e["date"][:10] for e in arr if e.get("date")})
    if not dates:
        return None

    ds = [datetime.strptime(x, "%Y-%m-%d").date() for x in dates]
    trading_days = len(ds)
    first, last = ds[0], ds[-1]
    cal_days = (last - first).days

    today = date.today()
    span_months = max((last - first).days / 30.4, 1e-9)
    rate = trading_days / span_months if span_months > 0 else FALLBACK_RATE

    progress = {
        k: round(min(trading_days / v * 100, 100), 1) for k, v in THRESHOLDS.items()
    }

    eta = {}
    for k, v in THRESHOLDS.items():
        need = max(v - trading_days, 0)
        months_need = need / rate if rate > 0 else 0
        proj = today + timedelta(days=round(months_need * 30.4))
        eta[k] = {
            "need_more_trading_days": need,
            "approx_months": round(months_need, 1),
            "projected_date": proj.isoformat(),
        }

    if trading_days >= THRESHOLDS["robust"]:
        verdict = "VALID"
    elif trading_days >= THRESHOLDS["directional_min"]:
        verdict = "DIRECTIONAL_OK"
    else:
        verdict = "INVALID_NOW"

    return {
        "as_of": today.isoformat(),
        "data_first": first.isoformat(),
        "data_last": last.isoformat(),
        "trading_days": trading_days,
        "calendar_days": cal_days,
        "accumulation_rate_trading_days_per_month": round(rate, 1),
        "thresholds": THRESHOLDS,
        "progress": progress,
        "eta_to_threshold": eta,
        "verdict": verdict,
    }


def render_bar(pct, width=24):
    filled = int(round(pct / 100 * width))
    return "█" * filled + "░" * (width - filled)


def render_report(rd=None):
    """渲染进度条 markdown 段落。"""
    if rd is None:
        rd = compute_readiness()
    if rd is None:
        return "（无时间线数据，无法评估回测就绪度）"

    L = []
    L.append("【博主回测就绪进度】")
    L.append(
        f"样本：{rd['trading_days']} 交易日 / {rd['calendar_days']} 自然日"
        f"（{rd['data_first']} ~ {rd['data_last']}）"
    )
    L.append(
        f"累积速率：≈{rd['accumulation_rate_trading_days_per_month']} 交易日/月"
        f" ｜ 当前判定：{rd['verdict']}"
    )
    L.append("")
    for k in ("directional_min", "robust", "strong"):
        pct = rd["progress"][k]
        eta = rd["eta_to_threshold"][k]
        if eta["need_more_trading_days"] <= 0:
            L.append(
                f"  {LABELS[k]:<16} {render_bar(pct)} {pct:5.1f}%  ✅ 已达标"
            )
        else:
            L.append(
                f"  {LABELS[k]:<16} {render_bar(pct)} {pct:5.1f}%"
                f"  (缺{eta['need_more_trading_days']}天, ~{eta['approx_months']}个月→{eta['projected_date']})"
            )
    L.append("")
    L.append("⚠️ 当前样本不足，博主板块回测仅方向性参考；达标后重跑 walk-forward 结论才稳。")
    return "\n".join(L)


def persist(rd):
    """写回 meta.backtest_readiness（保留其他 meta 字段）。"""
    try:
        tl = _load_timeline()
        tl.setdefault("meta", {})["backtest_readiness"] = rd
        with open(TL_PATH, "w", encoding="utf-8") as f:
            json.dump(tl, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 写回 meta.backtest_readiness 失败: {e}", file=sys.stderr)
        return False


def main():
    no_write = "--no-write" in sys.argv
    rd = compute_readiness()
    print(render_report(rd))
    if not no_write:
        persist(rd)


if __name__ == "__main__":
    main()
