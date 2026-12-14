"""ETF V3.2 research only. Generate matched allocation and withdrawal comparisons."""
import argparse
import json
from pathlib import Path
import sys

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backtesting.portfolio.etf_crisis import full_path, month_marks
from backtesting.portfolio.etf_resilience import (
    allocations, exchange_weights, five_year_pairs, paired_spending, risk_budget, spending_summary,
)
from data_access.market.dividend_total_return import BASE_DATE, LAUNCH, fetch_dividend_total_return
from data_access.market.etf_crisis import fetch_crisis_inputs
from data_access.market.etf_v3 import CASH


def histories(inputs, red):
    panel = inputs["long"].loc[BASE_DATE:].copy()
    panel["H20269"] = red.reindex(panel.index)
    if panel.isna().any().any():
        raise ValueError("missing dividend data on the domestic calendar")
    return {
        "history": (panel, "2005-12", "2026-11", "last"),
        "backfill": (panel.loc[:"2013-11"], "2005-12", "2013-11", "last"),
        "published": (panel.loc[LAUNCH:], "2013-12", "2026-11", "last"),
        "pre_2020": (panel.loc[LAUNCH:"2019-12"], "2013-12", "2019-12", "last"),
        "since_2020": (panel.loc["2019-12":], "2019-12", "2026-11", "last"),
        "exchange": (inputs["exchange"], "2019-03", "2026-11", "first"),
        "nav": (inputs["nav"], "2019-03", "2026-11", "first"),
    }


def paired_allocations(levels, weights, cfg, first, last, convention):
    panel = levels[weights.columns]
    marks = month_marks(panel, first, last, convention=convention)
    metrics, _, _ = full_path(panel, marks, weights, cfg)
    metrics["start"] = marks.index[0]
    metrics["end"] = marks.index[-1]
    metrics["equity_pct"] = metrics.index.str.extract(r"E(\d+)", expand=False).astype(int)
    metrics["gold_pct"] = metrics.index.str.extract(r"G(\d+)", expand=False).astype(int)
    metrics["red_share_pct"] = metrics.index.str.extract(r"D(\d+)", expand=False).astype(int)
    for key, ref in [("gold", metrics.index.str.replace(r"_G\d+", "_G0", regex=True)),
                     ("red", metrics.index.str.replace(r"_D\d+", "_D0", regex=True))]:
        for field in ("cagr", "dd", "real_ending"):
            metrics[f"{key}_delta_{field}"] = metrics[field] - metrics.loc[ref, field].to_numpy()
    return metrics, marks


def five_year_counts(paths):
    result = {}
    for (period, name), rows in paths.groupby(["period", "model"]):
        summary = {"n": len(rows)}
        for factor in ("red", "gold"):
            delta = rows[f"{factor}_delta_cagr"]
            summary[f"{factor}_up"] = int((delta > 1e-12).sum())
            summary[f"{factor}_down"] = int((rows[f"{factor}_delta_max_dd"] < -1e-12).sum())
            summary[f"{factor}_delta"] = delta.median()
        result.setdefault(period, {})[name] = summary
    return result


def interactive(weights, table, pairs, stats, risk):
    metrics = {}
    for period in pairs:
        df = table.loc[period, ["start", "end", "dd", "cagr", "days_to_recover", "balance_dd"]].copy()
        for col in ("start", "end"):
            df[col] = df[col].dt.strftime("%Y-%m-%d")
        metrics[period] = json.loads(df.to_json(orient="index", date_format="iso"))
    spending = {}
    for record in json.loads(stats.to_json(orient="records", date_format="iso")):
        equity = record["model"].split("_")[0][1:]
        key = f"{equity}_{record['years']}_{round(100 * record['rate'])}"
        for k in ("anchor_start", "anchor_end"):
            record[k] = record[k][:10]
        spending.setdefault(key, {})[record["rule"]] = record
    order = ["H00300", "H20269", "SPY_CNY", "GLD_CNY", "CGB_5_7", CASH]
    payload = dict(weights=weights[order].T.to_dict("list"), metrics=metrics, pairs=pairs,
                   risk=risk.to_dict("index"), spending=spending)
    template = Path(__file__).with_name("templates") / "etf_resilience.html"
    return template.read_text(encoding="utf-8").replace(
        "__V32_DATA__", json.dumps(payload, allow_nan=False).replace("<", r"\u003c"))


def markdown(table, counts, stats, risk):
    lines = ["# ETF V3.2 低权益组合研究", "",
             "股票内部国内占三成，现金占总资产 10%，每季度再平衡，按 30bp 计成本。"
             "配置比较每月提取初始本金的 0.25%。净值回撤剔除外部提款，按正数列示。", "",
             "## 红利替换与黄金比例", "",
             "下表固定 35% 权益。红利比例以国内股票为分母，黄金以全部资产为分母。"
             "长期代理区间从 2005 年 12 月末至 2026 年 11 月末。发布后从 2013 年 12 月末开始。"
             "场内从 2019 年 3 月至 2026 年 11 月，按共同报价日估值，每月首个共同报价日操作。每格为年化收益 / 最大净值回撤。", "",
             "|红利替换|黄金|含回溯历史|发布后历史|场内复权收盘|场内成本 100bp|",
             "|---|---|---|---|---|---|"]
    for gold in (0, 5, 10, 15):
        for red in (0, 50, 100):
            model = f"E35_G{gold}_D{red}"
            rows = table.xs(model, level="model")
            cells = [f"{rows.at[p,'cagr']:.2%} / {rows.at[p,'dd']:.2%}"
                     for p in ("history", "published", "exchange", "high_cost")]
            lines.append(f"|{red}%|{gold}%|" + "|".join(cells) + "|")
    lines += ["", "## 相同起点的滚动五年检验", "",
              "两组都固定 35% 权益。第一组用红利替换一半国内股票，黄金 5%；"
              "第二组用黄金替换组合中 5 个百分点的国债，不配红利。", "",
              "|样本|变化|窗口数 / 最多不重叠|年化更高|月度回撤更小|年化差中位数（百分点）|",
              "|---|---|---:|---:|---:|---:|"]
    for p, label in [("history", "含回溯"), ("published", "发布后"), ("exchange", "场内")]:
        for k, name, model in [("red", "红利", "E35_G5_D50"), ("gold", "黄金", "E35_G5_D0")]:
            s = counts[p][model]
            lines.append(f"|{label}|{name}|{s['n']} / {(s['n']+59)//60}|{s[k+'_up']}|"
                         f"{s[k+'_down']}|{s[k+'_delta']*100:+.2f}|")
    lines += ["", "## 风险集中度", "",
              "按发布后代理序列，每月使用过去 36 个月收益测算股票对组合方差的贡献。"
              "压力测试假设股票下跌 40%、国债下跌 5%、黄金下跌 20%，现金不变。", "",
              "|股票|黄金|红利替换|年化|最大净值回撤|股票风险贡献中位数|假设压力损失|",
              "|---|---|---|---:|---:|---:|---:|"]
    for e in (30, 35, 40):
        for r in (0, 50):
            model = f"E{e}_G5_D{r}"
            x = table.loc[("published", model)]
            b = risk.loc[model]
            lines.append(f"|{e}%|5%|{r}%|{x.cagr:.2%}|{x.dd:.2%}|{b.median_equity_risk:.2%}|{b.stress_loss:.2%}|")
    lines += ["", "## 提款金额和时间分别影响多少", "",
              "每 100 元初始本金，黄金固定 5%，国内股票全部用沪深300。每种股票仓位选固定年提款 3% 的最差十年起点。"
              "累计提款为名义值，余额与两项贡献均按假设年通胀 2% 折算。少提贡献为等额分摊相同累计支出与原固定方案之差，"
              "时点贡献为动态规则与等额分摊之差。等额分摊使用事后信息，只用于归因。", "",
              "|权益|起点|规则|累计提款|原固定期末余额|动态期末余额|少提贡献|时点贡献|所有窗口时点贡献中位数|",
              "|---|---|---|---:|---:|---:|---:|---:|---:|"]
    for s in stats.query("rate == .03 and years == 10").itertuples():
        label = "温和" if s.rule == "gentle" else "原弹性"
        lines.append(f"|{s.model[1:3]}%|{s.anchor_start:%Y-%m}|{label}|{s.anchor_actual_spent*100:.2f}|"
                     f"{s.anchor_fixed_real*100:.2f}|{s.anchor_flex_real*100:.2f}|"
                     f"{s.anchor_amount_effect*100:.2f}|{s.anchor_timing_effect*100:.2f}|{s.median_timing*100:.3f}|")
    lines += ["", "红利指数发布前为回溯历史。各窗口有重叠，计数不代表未来概率。"
              "场内复权价不含盘口、停限购和真实成交假设。每次研究只比较预先列出的方案，未自动发布权重。", ""]
    return "\n".join(lines)


def research(out, inputs, red, cfg, policy):
    out.mkdir(parents=True, exist_ok=False)
    w = allocations(policy)
    etfs = exchange_weights(w)
    w.to_csv(out / "long_weights.csv", index_label="model")
    etfs.to_csv(out / "etf_weights.csv", index_label="model")
    panels = histories(inputs, red["series"])
    all_results = {}
    pairs = {}
    for name, (levels, first, last, convention) in panels.items():
        weights = etfs if name in ("exchange", "nav") else w
        metrics, marks = paired_allocations(levels, weights, cfg, first, last, convention)
        all_results[name] = metrics
        if name in ("history", "published", "exchange"):
            pairs[name] = five_year_pairs(marks, weights, cfg)
        if name == "history":
            long_marks = marks
        if name in ("history", "published"):
            budgets, monthly = risk_budget(marks, weights, policy)
            if name == "published":
                published_risk = budgets
            budgets.to_csv(out / f"risk_{name}.csv", index_label="model")
            monthly.to_csv(out / f"risk_monthly_{name}.csv", index=False)
        if name == "exchange":
            all_results["high_cost"], _ = paired_allocations(
                levels, weights, dict(cfg, cost_bps=100), first, last, convention)
    paired = pd.concat(pairs, names=["period", "row"]).reset_index(level=0)
    paired.to_csv(out / "five_year_pairs.csv.gz", index=False,
                  compression={"method": "gzip", "mtime": 0})
    table = pd.concat(all_results, names=["period", "model"])
    table.to_csv(out / "allocations.csv")
    control = policy["withdrawal_control"]
    names = [f"E{e}_G{control['gold_pct']}_D{control['dividend_share_of_domestic_pct']}"
             for e in policy["equity_pct"]]
    paths = paired_spending(long_marks, w.loc[names], cfg, policy)
    paths.to_csv(out / "spending_paths.csv.gz", index=False,
                 compression={"method": "gzip", "mtime": 0})
    stats = spending_summary(paths)
    stats.to_csv(out / "spending.csv", index=False)
    manifest = dict(sources={**inputs["manifest"], "H20269": red["manifest"]},
                    policy=policy, assumptions=cfg, fixed_rate=.03, currency="CNY",
                    overlap_months=len(long_marks)-1)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    counts = five_year_counts(paired)
    (out / "compare.html").write_text(interactive(w, table, counts, stats, published_risk), encoding="utf-8")
    (out / "report.md").write_text(markdown(table, counts, stats, published_risk), encoding="utf-8")
    return table, stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=ROOT / "cache_data/v32")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("choose a new output directory")
    red = fetch_dividend_total_return(args.cache, args.refresh)
    if not red.available:
        parser.error(red.error)
    data = fetch_crisis_inputs(ROOT, args.cache, args.refresh)
    if not data.available:
        parser.error(data.error)
    cfg = json.loads((ROOT / "config/investment_policy_v3.json").read_text())["assumptions"]
    policy = json.loads((ROOT / "config/etf_v32.json").read_text())
    research(args.output, data, red, cfg, policy)
    print(args.output)


if __name__ == "__main__":
    main()
