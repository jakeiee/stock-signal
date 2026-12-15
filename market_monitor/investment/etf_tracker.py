"""V3.3 paper accounting in CNY. No broker, real positions or signal inputs."""
import math
from datetime import date

from data_access.market.etf_v3 import CASH

ASSETS = {"510300": "沪深300", "512890": "红利低波", "513500": "标普500",
          "511010": "国债", "511020": "活跃国债", "518880": "黄金", CASH: "货币基金"}
MODELS = {"E30_G5_D50": "30% 权益", "E35_G5_D50": "35% 权益"}


def validate(policy):
    if (policy["spec"] != "v3.3-paper-only" or set(policy["models"]) != set(MODELS)
            or date.fromisoformat(policy["frozen_at"]) < date(2026, 12, 15)
            or not 0 < policy["initial_cny"] < math.inf
            or not 0 < policy["annual_withdrawal"] < 1
            or not 0 <= policy["cost_bps"] < 10000
            or policy["rebalance_months"] != 3
            or not 0 < policy["drift_alert"] < 1
            or not 0 < policy["cash_alert_years"] < math.inf):
        raise ValueError("invalid V3.3 policy")
    bands = policy["drawdown_alerts"]
    if not bands or bands != sorted(set(bands)) or not all(0 < v < 1 for v in bands):
        raise ValueError("invalid drawdown thresholds")
    for weights in policy["models"].values():
        if (set(weights) != set(ASSETS) or not all(0 < v < 1 for v in weights.values())
                or abs(sum(weights.values()) - 1) > 1e-12):
            raise ValueError("invalid paper weights")


def _month(day):
    return day.year * 12 + day.month - 1


def _month_name(number):
    year, month = divmod(number, 12)
    return f"{year:04}-{month + 1:02}"


def _withdraw(values, budget, rate):
    """Fund the shortfall pro rata including selling costs. Never borrow."""
    cash = min(values[CASH], budget)
    values[CASH] -= cash
    if cash >= budget:
        return 0.
    available = sum(values.values())
    sale = (budget - cash) / (1 - rate)
    if sale >= available:
        raise ValueError("insufficient funds for planned withdrawal")
    for code in values:
        values[code] *= 1 - sale / available
    return sale * rate


def step(policy, model, day, returns, previous):
    weights = policy["models"][model]
    capital = policy["initial_cny"]
    annual = capital * policy["annual_withdrawal"]
    rate = policy["cost_bps"] / 10000
    interval = policy["rebalance_months"]
    month = _month(day)
    paid = fee = turnover = market = 0.
    actions = []
    if previous is None:
        start = month
        prior_balance = prior_peak = capital
        prior_nav = nav_peak = 1.
        values = {k: (capital if k == CASH else 0.) for k in ASSETS}
        actions.append("按冻结权重模拟建仓")
        rebalance = True
    else:
        last = date.fromisoformat(previous["date"])
        if day <= last or month - _month(last) > 1:
            raise ValueError("out of sequence or skipped withdrawal month")
        start = previous["start_month"]
        prior_balance, prior_peak = previous["balance"], previous["peak_balance"]
        prior_nav, nav_peak = previous["nav"], previous["peak_nav"]
        values = {k: previous["values"][k] * returns[k] for k in ASSETS}
        market = sum(values.values()) - prior_balance
        new_month = month != _month(last)
        rebalance = new_month and (month - start) % interval == 0
        if new_month:
            paid = annual / 12
            shortfall = values[CASH] < paid
            fee = _withdraw(values, paid, rate)
            actions.append("月度固定提款" + ("，现金不足按比例变现" if shortfall else ""))
    before = sum(values.values())
    drift_before = max(abs(values[k] / before - weights[k]) for k in ASSETS)
    if rebalance:
        turnover = sum(abs(values[k] - before * weights[k]) for k in ASSETS) / 2
        fee += rate * turnover
        values = {k: (before - rate * turnover) * weights[k] for k in ASSETS}
        if previous:
            actions.append("满三个月，恢复目标权重")
    balance = sum(values.values())
    if (not math.isfinite(balance) or balance <= 0 or min(values.values()) < 0
            or abs(balance - (prior_balance + market - paid - fee)) > 1e-9 * capital):
        raise ValueError("paper balance reconciliation failed")
    nav = prior_nav * ((balance + paid) / prior_balance)
    nav_peak = max(nav_peak, nav)
    balance_peak = max(prior_peak, balance)
    dd = 1 - nav / nav_peak
    drift = max(abs(values[k] / balance - weights[k]) for k in ASSETS)
    years = values[CASH] / annual
    alerts = []
    band = max((x for x in policy["drawdown_alerts"] if dd + 1e-12 >= x), default=0)
    if band:
        alerts.append(f"净值回撤达到 {band:.0%}，复核风险承受力")
    if drift + 1e-12 >= policy["drift_alert"]:
        alerts.append("单项偏离达到提醒线，等待定期复核")
    if years < policy["cash_alert_years"]:
        alerts.append("现金覆盖偏低，复核提款预算")
    return dict(date=day.isoformat(), start_month=start, values=values, market=market,
                paid=paid, fee=fee, turnover=turnover, balance=balance, nav=nav,
                peak_nav=nav_peak, peak_balance=balance_peak, drawdown=dd,
                balance_drawdown=1 - balance / balance_peak, cash_years=years,
                drift=drift, drift_before=drift_before, rebalance=rebalance,
                next_review=_month_name(month + interval - (month-start) % interval),
                actions=actions or ["未到操作日，维持持有"], alerts=alerts)


def summarize(rows):
    """Aggregate from daily observations, retaining the last snapshot per month."""
    result = {}
    for model in MODELS:
        previous = 1.
        total = 0.
        for row in rows:
            state = row[model]
            key = state["date"][:7]
            month = result.setdefault(key, {}).setdefault(model, dict(
                start_nav=previous, paid=0., fee=0., market=0., max_dd=0.,
                actions=[], alerts=[]))
            for field in ("fee", "paid", "market"):
                month[field] += state[field]
            if state["paid"] or state["rebalance"]:
                month["actions"].append(state["date"] + " " + "、".join(state["actions"]))
            for alert in state["alerts"]:
                if alert not in month["alerts"]:
                    month["alerts"].append(alert)
            previous = state["nav"]
            total += state["paid"]
            month.update(last=state, withdrawn=total, change=previous / month["start_nav"] - 1,
                         max_dd=max(month["max_dd"], state["drawdown"]))
    return result
