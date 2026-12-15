"""Offline, integer-cent comparisons. No market, account or notification adapters."""
import csv
from datetime import date
from decimal import Decimal, InvalidOperation
import re

from market_monitor.investment.etf_tracker import ASSETS, CASH, MODELS, validate


def cents(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 <= amount <= 10**13 or amount * 100 != int(amount * 100):
            raise ValueError
        return int(amount * 100)
    except (ValueError, InvalidOperation):
        raise ValueError("金额应为非负人民币，最多两位小数") from None


def snapshot(path):
    """Use the last complete snapshot, with explicit zeros for closed positions."""
    days = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.DictReader(f)
        if not {"date", "code", "value"}.issubset(rows.fieldnames or []):
            raise ValueError("缺少 date、code 或 value 列")
        for row in rows:
            day = date.fromisoformat(row["date"])
            code = row["code"]
            values = days.setdefault(day, {})
            if code in values or not re.fullmatch(r"CASH|[0-9]{6}", code):
                raise ValueError("代码重复或无效")
            values[code] = cents(row["value"])
    if not days:
        raise ValueError("持仓表为空")
    latest = max(days)
    values = days[latest].copy()
    if "CASH" not in values or any(set(d) - set(values) for d in days.values()):
        raise ValueError("最新快照需列出 CASH 和全部历史代码，已清仓填零")
    values[CASH] = values.get(CASH, 0) + values.pop("CASH")
    return latest, values


def _split(total, weights):
    """Largest remainder method with stable code order for ties."""
    denominator = sum(weights.values())
    if not total:
        return dict.fromkeys(weights, 0)
    shares = {k: divmod(total * weight, denominator) for k, weight in weights.items()}
    result = {k: n for k, (n, _) in shares.items()}
    order = sorted(shares, key=lambda k: (-shares[k][1], k))
    for k in order[:total - sum(result.values())]:
        result[k] += 1
    return result


def compare(policy, amounts, deposit):
    validate(policy)
    if deposit < 0 or any(not isinstance(v, int) or v < 0 for v in [deposit, *amounts.values()]):
        raise ValueError("expected nonnegative integer cents")
    opening = sum(amounts.values())
    total = opening + deposit
    if total <= 0:
        raise ValueError("总资产和新增资金不能同时为零")
    codes = list(ASSETS) + sorted(set(amounts) - set(ASSETS))
    plans = {}
    for model, weights in policy["models"].items():
        units = {k: round(weights.get(k, 0) * 10**9) for k in codes}
        targets = _split(total, units)
        current = {k: amounts.get(k, 0) for k in codes}
        delta = {k: targets[k] - current[k] for k in codes}
        reserve = min(deposit, max(0, delta[CASH]))
        gaps = {k: max(0, delta[k]) if k != CASH else 0 for k in codes}
        adds = _split(deposit - reserve, gaps)
        adds[CASH] = reserve
        if sum(adds.values()) != deposit or sum(delta.values()) != deposit:
            raise ValueError("allocation did not reconcile")
        plans[model] = [
            dict(code=k, name="现金及货币基金" if k == CASH else ASSETS.get(k, "目标外持仓"),
                 current=current[k], weight=current[k] / opening if opening else 0,
                 target_weight=weights.get(k, 0), target=targets[k], add=adds[k],
                 after=current[k] + adds[k], change=delta[k], remaining=delta[k] - adds[k])
            for k in codes]
    return plans


def render(day, plans, deposit):
    def money(c):
        return f"{c/100:,.2f}"

    lines = ["# ETF 配置偏差与新增资金", "",
             f"持仓日 {day}，另有新增资金 {money(deposit)} 元。金额单位为人民币元。",
             "两种方案分别从原持仓出发。只用新增资金时先补现金目标，再按各项缺口比例分配。"
             "完整调整为目标市值减原市值，负数表示需减少。两列不可相加。", ""]
    for model, rows in plans.items():
        sales = sum(max(0, -r["change"]) for r in rows if r["code"] != CASH)
        lines += ["## " + MODELS[model], "",
                  f"只新增不卖出。完整调整需减少的非现金持仓合计 {money(sales)} 元。", "",
                  "|资产|原市值|原占比|目标占比|偏离（百分点）|只新增|新增后市值|完整调整|",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for r in rows:
            code = "" if r["code"] == CASH else " " + r["code"]
            lines.append(f"|{r['name']}{code}|{money(r['current'])}|{r['weight']:.2%}|"
                         f"{r['target_weight']:.2%}|{100*(r['weight']-r['target_weight']):+.2f}|"
                         f"{money(r['add'])}|{money(r['after'])}|{money(r['change'])}|")
        lines.append("")
    lines += ["目标外持仓在完整调整中按零目标列示，需单独确认用途。计算不含税费、价差、最小交易单位和限购，仅供复核。", ""]
    return "\n".join(lines)
