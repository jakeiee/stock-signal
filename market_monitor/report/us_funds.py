"""Separate the listed price series from OTC subscription terms."""
from collections import defaultdict
from datetime import date

from data_access.market.us_funds import ETFS


def terms(item):
    status, cap = item["status"], item["limit"]
    if status not in ("限大额", "开放申购"):
        return status
    if cap and item["minimum"] and item["minimum"] > cap:
        return f"{status} · 日限 {cap:g} 元低于起购额，待核实"
    return status + (f" · 日限 {cap:g} 元" if cap else " · 限额待核实")


def etf_line(code, result):
    fields = [f"{ETFS[code]} {code}"]
    if not result.available:
        return fields[0]+" · 行情待核实"
    if result.is_stale:
        fields.append("含超过 5 天的旧数据")
    if result.get("nav"):
        fields.append(f"{result['nav_date']} 单位净值 {result['nav']:.4f}")
        for key, label in (("r5", "5 期"), ("r20", "20 期"), ("dd", "近 250 期距高点")):
            if result.get(key) is not None:
                fields.append(f"{label} {(-result[key] if key == 'dd' else result[key]):+.2%}")
    else:
        fields.append("净值缺失")
    fields.append(f"{result['close_date']} 收盘 {result['close']:.3f}" if result.get("close") else "收盘缺失")
    fields.append(f"{result['nav_date']} 收盘 {result['paired_close']:.3f} 对净值 {result['gap']:+.2%}"
                  if result.get("gap") is not None else "同日价差待核实")
    return " · ".join(fields)


def previous_valid(previous, today):
    try:
        return (isinstance(previous, dict) and isinstance(previous.get("funds"), dict)
                and 0 <= (today-date.fromisoformat(previous["day"])).days <= 10)
    except (KeyError, TypeError, ValueError):
        return False


def report(today, names, etfs, purchase, previous):
    lines = [f"美股基金跟踪 · {today} 北京时间", *(etf_line(k, v) for k, v in etfs.items()),
             "东财披露净值与雅虎人民币收盘价按日期匹配。中美收盘有时差，历史价差不能当实时溢价。"]
    if not purchase.available:
        lines.append("场外申购表不可用或日期异常，本次不判断开放与限额。")
        return "\n".join(lines), "\n\n".join(lines), None

    funds = purchase["funds"]
    base = previous["funds"] if previous_valid(previous, today) else {}
    if base and previous.get("reference", "") > purchase.data_date:
        lines.append("场外申购表参考日早于上次记录，本次不更新。")
        return "\n".join(lines), "\n\n".join(lines), None
    changes = []
    snapshot = {}
    grouped = {"纳指100": defaultdict(list), "标普500": defaultdict(list)}
    detail = []
    for code, name in names.items():
        item = funds[code]
        label = terms(item)
        group = "标普500" if "标普500" in name else "纳指100"
        grouped[group][label].append(code)
        if item["status"] != "待核实":
            snapshot[code] = label
            old = base.get(code)
            if old and old != label:
                changes.append(f"{code} {old} → {label}")
        minimum = item["minimum"]
        floor = f"{minimum:g} 元" if minimum else "—"
        if minimum and item["limit"] and minimum > item["limit"]:
            floor += "（高于日限，请核实）"
        detail.append(f"|{group}|[{code}](https://fund.eastmoney.com/{code}.html)|{name}|"
                      f"{label}|{floor}|{item['source']}|")

    lines.append(f"场外人民币 QDII · 汇总表参考日 {purchase.data_date} · "
                 f"已识别 {len(snapshot)}/{len(names)} 份额")
    if base:
        lines.append(f"对比 {previous['day']} · 可比 {len(snapshot.keys() & base.keys())} 份额 · "
                     f"变化 {len(changes)} 项")
        lines.extend(changes[:5])
    else:
        lines.append("无近期基线，仅展示本次快照。")
    for group, buckets in grouped.items():
        lines.append(group)
        for label, codes in sorted(buckets.items()):
            lines.append(f"{label}（{len(codes)}） " + "、".join(codes))
    lines.append("限额为平台日累计口径，非剩余额度。不同份额可能共用额度，以基金公告和申购页为准。")
    full = lines + changes[5:] + ["明细按份额列出，限额缺失、零值或占位数均待核实。"]
    table = ["|指数|代码|基金份额|申购与日限|起购|来源|", "|---|---|---|---|---|---|", *detail]
    return ("\n".join(lines), "\n\n".join(full)+"\n\n"+"\n".join(table)+"\n",
            dict(day=str(today), reference=purchase.data_date, funds=snapshot) if snapshot else None)
