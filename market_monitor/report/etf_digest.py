"""Notification rules for public simulated portfolios only."""
from market_monitor.investment.etf_tracker import MODELS, summarize


def _conditions(policy, state):
    band = max((b for b in policy["drawdown_alerts"] if state["drawdown"]+1e-12 >= b), default=0)
    return (band, state["cash_years"] < policy["cash_alert_years"],
            state["drift"] + 1e-12 >= policy["drift_alert"])


def digest(policy, rows, cursor):
    """Emit newly closed months and upward risk crossings since the last processed date."""
    anchor = next(iter(MODELS))
    dates = [row[anchor]["date"] for row in rows]
    start = 0 if cursor is None else dates.index(cursor) + 1
    if start == len(rows):
        return ""
    months = summarize(rows)
    lines = []
    for i in range(start, len(rows)):
        day = dates[i]
        if i and dates[i-1][:7] != day[:7]:
            key = dates[i-1][:7]
            lines.append(f"【{key} 月报】共同净值截至 {dates[i-1]}")
            for model, label in MODELS.items():
                m = months[key][model]
                s = m["last"]
                lines.append(f"{label}　收益 {m['change']:+.2%}，余额 {s['balance']:,.2f} 元，"
                             f"提款 {m['paid']:,.2f} 元，现金覆盖 {s['cash_years']:.2f} 年，"
                             f"月内最大净值回撤 {m['max_dd']:.2%}，下次再平衡 {s['next_review']}")
        for model, label in MODELS.items():
            s = rows[i][model]
            prev = _conditions(policy, rows[i-1][model]) if i else (0, False, False)
            band, low, drift = _conditions(policy, s)
            triggers = []
            if band > prev[0]:
                triggers.append(f"净值回撤 {s['drawdown']:.2%}，达到 {band:.0%} 提醒线")
            if low and not prev[1]:
                triggers.append(f"现金覆盖降至 {s['cash_years']:.2f} 年")
            if drift and not prev[2]:
                triggers.append(f"单项偏离达到 {s['drift']*100:.2f} 个百分点")
            if triggers:
                lines.append(f"【风险复核】{day} {label}　" + "，".join(triggers))
    if not lines:
        return ""
    return "\n".join(["ETF 长期模拟组合", *lines,
                      f"最新共同净值日 {dates[-1]}。仅供复核，不触发临时调仓。"])


def send_digest(message, webhook):
    """A single Feishu request. Never include URLs, credentials or response bodies in logs."""
    import requests
    if not webhook or not message:
        return False
    try:
        result = requests.post(webhook, json={"msg_type": "text", "content": {"text": message}},
                               timeout=15, allow_redirects=False)
        if result.status_code != 200:
            return False
        data = result.json()
        return isinstance(data, dict) and data.get("code", data.get("StatusCode")) == 0
    except (ValueError, requests.RequestException):
        return False
