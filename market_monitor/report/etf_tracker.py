"""Public paper summaries. Personal review notes never enter these files."""
import csv
import json
from pathlib import Path

from data_access.market.etf_v3 import CASH
from market_monitor.investment.etf_tracker import ASSETS, MODELS, summarize
from market_monitor.report.etf_dashboard import export_dashboard


def _csv(path, records):
    first = next(records)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(first))
        writer.writeheader()
        writer.writerow(first)
        writer.writerows(records)


def _daily(rows):
    for row in rows:
        for model, state in row.items():
            fields = {k: v for k, v in state.items() if k not in ("values", "actions", "alerts")}
            yield dict(model=model, **fields, **state["values"],
                       actions="、".join(state["actions"]), alerts="、".join(state["alerts"]))


def _monthly(months):
    for key, accounts in months.items():
        for model, stats in accounts.items():
            s = stats["last"]
            yield dict(month=key, model=model, date=s["date"], balance=s["balance"],
                       nav=s["nav"], change=stats["change"], market=stats["market"],
                       fee=stats["fee"], paid=stats["paid"], withdrawn=stats["withdrawn"],
                       drawdown=s["drawdown"], max_dd=stats["max_dd"],
                       balance_drawdown=s["balance_drawdown"], cash=s["values"][CASH],
                       cash_years=s["cash_years"], drift=s["drift"], next_review=s["next_review"],
                       actions="、".join(stats["actions"]), alerts="、".join(stats["alerts"]))


def export(dest, spec, rows):
    export_dashboard(dest, spec, rows)
    months = summarize(rows)
    policy = spec["policy"]
    title = "历史回放" if spec["mode"] == "replay" else "前向模拟"
    anchor = next(iter(MODELS))
    first, last = rows[0][anchor]["date"], rows[-1][anchor]["date"]
    _csv(dest / "daily.csv", _daily(rows))
    _csv(dest / "monthly.csv", _monthly(months))
    series = [[row[anchor]["date"], *[round(row[k]["drawdown"], 7) for k in MODELS]]
              for row in rows]
    payload = dict(title=title, months=months, policy=policy, names=MODELS, assets=ASSETS,
                   series=series, first=first, last=last)
    template = Path(__file__).with_name("templates") / "etf_tracker.html"
    html = template.read_text(encoding="utf-8").replace(
        "__PAYLOAD__", json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("<", r"\u003c"))
    (dest / "report.html").write_text(html, encoding="utf-8")
    lines = [f"# ETF 双组合月报 · {title}", "",
             f"{first} 至 {last}，共 {len(rows)} 个共同净值日。金额单位为人民币元。"
             f"每组模拟本金 {policy['initial_cny']:,.0f} 元，按初始本金的 {policy['annual_withdrawal']:.1%} 分月提款。",
             "", "|组合|期末余额|累计提款|本月收益|本月提款|现金余额|覆盖年数|当前净值回撤|全期最大净值回撤|全期最大余额回撤|",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    details = []
    for model, label in MODELS.items():
        stats = months[last[:7]][model]
        s = stats["last"]
        worst = max(row[model]["drawdown"] for row in rows)
        balance_dd = max(row[model]["balance_drawdown"] for row in rows)
        lines.append(f"|{label}|{s['balance']:,.2f}|{stats['withdrawn']:,.2f}|{stats['change']:.2%}|"
                     f"{stats['paid']:,.2f}|{s['values'][CASH]:,.2f}|{s['cash_years']:.2f}|"
                     f"{s['drawdown']:.2%}|{worst:.2%}|{balance_dd:.2%}|")
        details += [f"## {label}", "", *stats["actions"], "",
                    f"本月市场盈亏 {stats['market']:,.2f} 元，费用 {stats['fee']:,.2f} 元。"
                    f"单项最大偏离 {s['drift']*100:.2f} 个百分点，下次定期再平衡月 {s['next_review']}。",
                    "", "。".join(s["alerts"]) or "当前无提醒。", ""]
    lines += ["", *details, "净值回撤已剔除提款，余额回撤含提款。货币基金按现有余额覆盖固定提款测算，"
              "不计未来收益和通胀。净值可能滞后披露，模拟未反映场内溢价和真实成交。"]
    (dest / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
