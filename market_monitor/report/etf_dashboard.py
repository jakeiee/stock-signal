"""Render a self-contained dashboard from whitelisted public paper data."""
import json
from math import isclose
from pathlib import Path

from market_monitor.investment.etf_tracker import ASSETS, MODELS

TEMPLATES = Path(__file__).with_name("templates")
STRESS = Path(__file__).resolve().parents[2] / "config/etf_v32.json"


def cumulative_pnl(prices, rows, model):
    """Mark previous units before today's rebalance. Keep account costs separate."""
    if len(prices) != len(rows):
        raise ValueError("inconsistent mark history")
    totals = dict.fromkeys(ASSETS, 0.)
    result = []
    fees = 0.
    for i, row in enumerate(rows):
        state = row[model]
        if i:
            old = rows[i-1][model]["values"]
            changes = {k: old[k] * (prices[i][k] / prices[i-1][k] - 1) for k in ASSETS}
            if not isclose(sum(changes.values()), state["market"], abs_tol=1e-6):
                raise ValueError("paper attribution mismatch")
            for k, change in changes.items():
                totals[k] += change
        fees += state["fee"]
        result.append([round(fees * 100), *[round(x * 100) for x in totals.values()]])
    return result


def dashboard_data(spec, rows):
    policy = spec["policy"]
    shock = json.loads(STRESS.read_text())["joint_stress_pct"]
    groups = {"domestic": ["510300", "512890"], "us": ["513500"], "bond": ["511010", "511020"],
              "gold": ["518880"], "cash": ["003003"]}
    series = {}
    for model, title in MODELS.items():
        last = rows[-1][model]
        points = []
        for row in rows:
            s = row[model]
            points.append([s["date"], round(s["balance"], 2), round(s["nav"], 10), round(s["paid"], 2)])
        series[model] = dict(title=title, points=points, review=last["next_review"],
                             values={k: last["values"][k] for k in ASSETS})
        if "prices" in spec:
            series[model]["attribution"] = cumulative_pnl(spec["prices"], rows, model)
    holding = json.loads(Path(__file__).with_name("etf_v39_reference.json").read_text())
    return dict(holding=holding, assetOrder=list(ASSETS), initial=policy["initial_cny"], source="历史回放" if spec["mode"] == "replay" else "前向模拟",
                series=series, names=ASSETS, targets=policy["models"], groups=groups,
                shock=shock, annual=round(policy["initial_cny"] * policy["annual_withdrawal"], 2),
                costBps=policy["cost_bps"], drift=policy["drift_alert"], reserve=policy["cash_alert_years"])


def export_dashboard(dest, spec, rows):
    data = json.dumps(dashboard_data(spec, rows), ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).replace("<", r"\u003c")
    html = (TEMPLATES / "etf_dashboard.html").read_text(encoding="utf-8")
    for token, source in (("__HOLDING__", "etf_holding.html"),
                          ("__HOLDING_UI__", "etf_holding_ui.js"),
                          ("__GUARDRAILS__", "etf_guardrails.html"),
                          ("__GUARDRAILS_CORE__", "etf_guardrails.js"),
                          ("__GUARDRAILS_UI__", "etf_guardrails_ui.js"),
                          ("__DIAGNOSIS__", "etf_diagnosis.html"),
                          ("__DIAGNOSIS_CORE__", "etf_diagnosis.js"),
                          ("__DIAGNOSIS_UI__", "etf_diagnosis_ui.js"),
                          ("__PLAN__", "etf_transition.html"),
                          ("__ENGINE__", "etf_transition.js"),
                          ("__PLANNER__", "etf_transition_ui.js"),
                          ("__MATH__", "etf_dashboard_core.js"),
                          ("__UI__", "etf_dashboard_ui.js")):
        html = html.replace(token, (TEMPLATES / source).read_text(encoding="utf-8"))
    (dest / "dashboard.html").write_text(html.replace("__DATA__", data), encoding="utf-8")
