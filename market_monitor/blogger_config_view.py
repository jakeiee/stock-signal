"""博主板块 → 持仓 ETF 配置视图（live 面板）。

把「股痴养心」最新点评的推荐板块，映射到用户实际持有的 ETF，
暴露「看多板块 vs 我的持仓」的覆盖度与缺口，使配置方向层可落地到组合。

依赖：data/blogger_reco_timeline.json（点评抽取）+ config/holdings.json（用户持仓）。
防御式：任一文件缺失/异常时返回 None，由调用方跳过，不破坏每日报告。
"""
import os
import json
import warnings
from datetime import datetime, date

warnings.filterwarnings("ignore")

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_TIMELINE = os.path.join(_ROOT, "data", "blogger_reco_timeline.json")
_HOLDINGS = os.path.join(_ROOT, "config", "holdings.json")

from market_monitor.blogger_backtest import resolve_sectors  # noqa: E402


def load_holdings(path=_HOLDINGS):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg.get("holdings", [])


def load_timeline(path=_TIMELINE):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data["timeline"]


def latest_entry(timeline, as_of):
    """取 ≤ as_of 的最近一条点评。"""
    from pandas import Timestamp
    ao = Timestamp(as_of)
    prior = [e for e in timeline if Timestamp(e["date"]) <= ao]
    return prior[-1] if prior else None


def current_config_view(as_of_date=None, timeline_path=_TIMELINE, holdings_path=_HOLDINGS):
    """返回配置视图结构化 dict；异常时返回 None。"""
    try:
        if as_of_date is None:
            as_of_date = date.today().isoformat()
        timeline = load_timeline(timeline_path)
        holdings = load_holdings(holdings_path)
        entry = latest_entry(timeline, as_of_date)
        if entry is None:
            return None
        favored = resolve_sectors(entry.get("favored", []))
        stance = entry.get("position_stance", "谨慎")

        sectors = []
        covered = 0
        for sec in favored:
            matched = [h for h in holdings if sec in h.get("sector_tags", [])]
            is_gap = len(matched) == 0
            if not is_gap:
                covered += 1
            sectors.append({
                "sector": sec,
                "matched": [{"code": h["code"], "name": h["name"]} for h in matched],
                "gap": is_gap,
            })

        total = len(favored)
        pct = (covered / total) if total else 0.0

        # 持有但未被博主当前看多覆盖的 ETF（如红利低波）
        favored_set = set(favored)
        unmatched = [h for h in holdings
                     if not (set(h.get("sector_tags", [])) & favored_set)]

        return {
            "as_of": as_of_date,
            "source_date": entry["date"],
            "favored": favored,
            "stance": stance,
            "coverage": {"covered": covered, "total": total, "pct": pct},
            "sectors": sectors,
            "unmatched_holdings": [
                {"code": h["code"], "name": h["name"], "tags": h.get("sector_tags", [])}
                for h in unmatched
            ],
            "key_logic": entry.get("key_logic", ""),
        }
    except Exception as e:  # 防御：配置视图缺失不影响主报告
        return {"error": str(e)[:120]}


def format_view(view):
    """生成面板文本。"""
    if view is None:
        return "  （博主时间线/持仓配置缺失，跳过配置视图）"
    if view.get("error"):
        return f"  （配置视图异常：{view['error']}）"

    lines = []
    cov = view["coverage"]
    lines.append(
        f"  数据基准 {view['source_date']}  |  博主立场: {view['stance']}  |  "
        f"覆盖 {cov['covered']}/{cov['total']} 板块 ({cov['pct']*100:.0f}%)"
    )
    if view.get("key_logic"):
        lines.append(f"  逻辑: {view['key_logic']}")
    lines.append("  " + "─" * 52)
    for s in view["sectors"]:
        if s["gap"]:
            lines.append(f"  ❌ {s['sector']:<6s} → 未持仓（缺口）")
        else:
            etfs = " / ".join(f"{m['name']}({m['code']})" for m in s["matched"])
            lines.append(f"  ✅ {s['sector']:<6s} → {etfs}")
    if view["unmatched_holdings"]:
        extra = " / ".join(f"{h['name']}({h['code']})" for h in view["unmatched_holdings"])
        lines.append(f"  ℹ️ 持有但博主未看多: {extra}")
    return "\n".join(lines)


if __name__ == "__main__":
    v = current_config_view()
    print("【博主板块 → 持仓 ETF 配置视图】")
    print(format_view(v))
