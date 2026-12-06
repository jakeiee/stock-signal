#!/usr/bin/env python3
"""
Dashboard — 统一仪表盘入口。

运行所有信号（L2 → L3），聚合输出，生成日报。

用法:
    python signals/dashboard.py
"""

import sys
import os
import json
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from signals.registry import registry
import signals  # noqa: F401 — triggers auto-registration

# 博主板块 → 持仓 ETF 配置视图（防御式，缺失不影响主报告）
from market_monitor.blogger_config_view import current_config_view, format_view  # noqa: E402

_OUTPUT_FILE = os.path.join(
    os.path.dirname(__file__), "..", "data", "dashboard_latest.json"
)


def format_table(headers: list, rows: list, col_widths: list = None) -> str:
    """Simple ASCII table formatter."""
    if col_widths is None:
        col_widths = [max(len(str(r[i])) for r in [headers] + rows) + 2 for i in range(len(headers))]
    sep = "+" + "+".join("-" * w for w in col_widths) + "+"
    header = "|" + "|".join(f" {h:<{w-1}}" for h, w in zip(headers, col_widths)) + "|"
    body = "\n".join(
        "|" + "|".join(f" {str(r[i]):<{w-1}}" for i, w in enumerate(col_widths)) + "|"
        for r in rows
    )
    return f"{sep}\n{header}\n{sep}\n{body}\n{sep}"


def run():
    print("=" * 60)
    print("  Stock-Signal Dashboard")
    print("  " + datetime.now().strftime("%Y-%m-%d %H:%M"))
    print("=" * 60)

    # 1. Run L2 signals
    print("\n📡 Running L2 atomic signals...")
    l2_results = registry.run_layer(level=2)

    # 2. Run L3 composite signals
    print("\n🔗 Running L3 composite signals...")
    l3_results = registry.run_layer(level=3)

    # 3. Build dashboard
    dashboard = build_dashboard(l2_results, l3_results)

    # 4. Print
    print_report(dashboard)

    # 5. Save
    os.makedirs(os.path.dirname(_OUTPUT_FILE), exist_ok=True)
    with open(_OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(dashboard, f, ensure_ascii=False, indent=2, default=str)
    print(f"\n💾 已保存: {_OUTPUT_FILE}")

    return dashboard


def build_dashboard(l2: dict, l3: dict) -> dict:
    """Aggregate all signals into unified dashboard."""

    # Extract key values
    vol = l2.get("volume_pivot")
    pit = l2.get("golden_pit")
    style = l2.get("style_divide")
    emo = l2.get("emotional_logic")
    sv = l2.get("lone_survivor")
    accel = l2.get("acceleration_risk")
    weak = l2.get("weakest_alert")
    korea = l2.get("korea_conduit")
    crash = l2.get("crash_diagnosis")
    pos = l3.get("position_manager")

    # 板块选择信号（2026-07-14 新增，权重=0 监控用）
    mainline = l2.get("mainline_integrity")
    oil = l2.get("oil_regime")
    subrot = l2.get("subrotation")

    # Signal status row
    def s(id, v): return {"signal": id, "value": _brief(v), "ok": v.ok if v else False}

    # Overall assessment
    overall = _assess_overall(vol, pit, emo, pos)

    # Data freshness (L1 适配层元数据) — 满足「可追踪可预测」
    freshness = {}
    for sid, r in l2.items():
        if not r or not r.ok:
            freshness[sid] = {"source": "—", "data_date": "—"}
            continue
        v = r.value if isinstance(r.value, dict) else {}
        freshness[sid] = {
            "source": v.get("data_source", v.get("resolved_code", "—")),
            "data_date": v.get("data_date", "—"),
        }

    # 仓位时效边界（建议生效日 / 下次复核日）
    position_meta = {}
    if pos and isinstance(pos.value, dict):
        position_meta = {
            "effective_date": pos.value.get("effective_date", "—"),
            "next_review_date": pos.value.get("next_review_date", "—"),
            "data_date": pos.value.get("data_date", "—"),
            "method": pos.value.get("method", "—"),
            "validity_note": pos.value.get("validity_note", ""),
        }

    # 博主板块 → 持仓 ETF 配置视图（防御式）
    try:
        blogger_view = current_config_view()
    except Exception:
        blogger_view = None

    return {
        "timestamp": datetime.now().isoformat(),
        "overall": overall,
        "position": _val(pos, "position_pct", "N/A") if pos else "N/A",
        "position_meta": position_meta,
        "blogger_config_view": blogger_view,
        "signals": {
            "volume": _brief(vol), "golden_pit": _brief(pit),
            "style": _brief(style), "emotion": _brief(emo),
            "lone_survivor": _brief(sv), "acceleration": _brief(accel),
            "weakest": _brief(weak), "korea": _brief(korea),
            "crash": _brief(crash),
            "mainline_integrity": _brief(mainline),
            "oil_regime": _brief(oil),
            "subrotation": _brief(subrot),
        },
        "data_freshness": freshness,
        "alerts": _collect_alerts(l2),
    }


def _brief(result) -> str:
    """Extract one-line summary from a SignalResult."""
    if not result or not result.ok: return "—"
    v = result.value
    if isinstance(v, dict):
        # 优先级顺序找到最语义化的字段
        for key in ["state_label", "label", "verdict_message", "verdict",
                     "state", "regime",
                     "level", "signal", "diagnosis", "selloff_type",
                     "is_slaughter_day", "risk_score", "alert_score"]:
            if key in v:
                val = v[key]
                if isinstance(val, bool):
                    return "YES" if val else "no"
                return str(val)[:60]
        # fallback
        return str(v.get("suggestion", str(list(v.keys())[:2])))[:60]
    return str(v)[:60]


def _val(result, key, default="—"):
    if not result or not result.ok: return default
    v = result.value
    return v.get(key, default) if isinstance(v, dict) else default


def _assess_overall(vol, pit, emo, pos) -> dict:
    """Overall market assessment."""
    vol_state = _val(vol, "label", "?")
    vol_data_ok = not _val(vol, "data_unavailable", False)
    pit_ok = not (_val(pit, "is_golden_pit", False))
    emo_type = _val(emo, "selloff_type", "NO_SIGNAL")

    # 数据源缺失 → 明确标注，绝不伪装成市场判断
    if not vol_data_ok:
        return {
            "bias": "数据不足",
            "volume_state": vol_state,
            "warnings": ["成交量数据源不可用，综合评估暂停，待数据恢复后重判"],
        }

    warnings = []
    if vol_state in ["弱平衡", "垃圾时间"]:
        warnings.append(f"量能不足（{vol_state}）")
    if not pit_ok:
        warnings.append("黄金坑触发→关注低吸")
    if emo_type in ["LOGICAL", "LIQUIDITY_CRISIS"]:
        warnings.append(f"宏观风险（{_val(emo, 'label', '?')}）")

    return {
        "bias": "谨慎" if warnings else "中性偏多",
        "volume_state": vol_state,
        "warnings": warnings,
    }


def _collect_alerts(l2: dict) -> list:
    """Collect actionable alerts from all signals."""
    alerts = []
    for sid, r in l2.items():
        if not r or not r.ok: continue
        v = r.value
        if not isinstance(v, dict): continue
        if v.get("level") in ["HIGH_RISK", "STRONG_ALERT"]:
            alerts.append(f"[{sid}] {v.get('level')} → {_brief(r)}")
        if v.get("selloff_type") in ["LIQUIDITY_CRISIS"]:
            alerts.append(f"[{sid}] 流动性冲击警报")
        if v.get("is_slaughter_day"):
            alerts.append(f"[{sid}] 通杀日！检查独苗")
    return alerts


def print_report(dashboard: dict):
    """Print formatted dashboard report."""
    d = dashboard

    # Overall
    o = d["overall"]
    print(f"\n{'─'*60}")
    print(f"  📊 综合评估: {o['bias']}  |  建议仓位: {d['position']}")
    print(f"  量能: {o['volume_state']}")
    if o["warnings"]:
        for w in o["warnings"]: print(f"  ⚠️ {w}")

    # 仓位时效边界
    m = d.get("position_meta") or {}
    if m:
        print(f"  📅 建议生效日: {m.get('effective_date','—')}  |  "
              f"下次复核日: {m.get('next_review_date','—')}  "
              f"(数据基准: {m.get('data_date','—')}, 框架: {m.get('method','—')})")
        if m.get("validity_note"):
            print(f"  ℹ️ {m['validity_note']}")

    # Signal table
    print(f"\n{'─'*60}")
    print("  📡 信号明细")
    rows = []
    for name, val in d["signals"].items():
        rows.append([name, str(val)])
    print(format_table(["信号", "值"], rows, [22, 38]))

    # Data freshness
    print(f"\n{'─'*60}")
    print("  🔌 数据来源 / 日期（L1 适配层）")
    frows = []
    for name, f in d.get("data_freshness", {}).items():
        frows.append([name, str(f.get("source", "—")), str(f.get("data_date", "—"))])
    print(format_table(["信号", "源", "数据日期"], frows, [22, 16, 14]))

    # 博主板块 → 持仓 ETF 配置视图
    print(f"\n{'─'*60}")
    print("  🗺️ 博主板块 → 持仓 ETF 配置视图")
    print(format_view(d.get("blogger_config_view")))

    # Alerts
    if d["alerts"]:
        print(f"\n{'─'*60}")
        print("  🚨 告警")
        for a in d["alerts"]: print(f"  {a}")


if __name__ == "__main__":
    run()
