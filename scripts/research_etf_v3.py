"""Run the stand-alone ETF research protocol. No credentials or production writes."""
import argparse
import hashlib
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backtesting.portfolio.etf_v3 import block_scenarios, daily_risk, portfolios, risk_table, rolling, summarize
from data_access.market.etf_v3 import fetch_funds, monthly_levels


def report_section(title, prices, stats, risks, cfg):
    lines = [f"## {title}", "",
             f"共同月末 {prices.index[0]:%Y-%m-%d} 至 {prices.index[-1]:%Y-%m-%d}。"
             "下表按季再平衡，每月提取初始本金的 3% / 12，初始本金按 100 元计。", ""]
    for years in cfg["horizons"]:
        rows = stats.query("rate == 0.03 and years == @years and rule == 'fixed'")
        if rows.empty:
            lines += [f"{years} 年没有完整历史窗口。", ""]
            continue
        r = rows.iloc[0]
        lines += [f"### 持有 {years} 年，共 {r.windows} 个重叠窗口，最多 {r.disjoint_max} 个互不重叠", "",
                  "|组合|年化中位数|期末余额中位数|最低余额（期末）|最低实际期末余额|最大月末回撤|最长水下月数|股债冲击|",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for row in rows.itertuples():
            if row.model.startswith(("grid", "mix", "v2_")):
                lines.append(f"|{row.model}|{row.median_cagr:.2%}|{100*row.median_end:.2f}|"
                             f"{100*row.worst_end:.2f}|{100*row.worst_real_end:.2f}|{row.worst_dd:.2%}|"
                             f"{row.longest_underwater}|{risks.loc[row.model, 'equity_crash']:.2%}|")
        lines.append("")
    lines += ["### 无提款对照的共同估值日回撤", "",
              "从样本起点一次建仓，无提款。与上表滚动、带提款的月末统计口径不同。",
              "仅按所有基金都有净值的日期观察，可能漏掉非共同交易日的低点。", "",
              "|组合|最大回撤|最低点|从前高到恢复（日）|水下时间占比|",
              "|---|---:|---|---:|---:|"]
    for model, row in risks.iterrows():
        if model.startswith(("grid", "mix", "v2_")):
            days = "未恢复" if pd.isna(row.days_to_recover) else str(int(row.days_to_recover))
            lines.append(f"|{model}|{row.max_drawdown:.2%}|{row.trough:%Y-%m-%d}|{days}|{row.underwater_share:.1%}|")
    lines += ["", "### grid60 的五年提款比较", "",
              "|初始年提款率|规则|累计提款中位数|平均削减|最差实际期末余额|实际本金缩水窗口占比|",
              "|---|---|---:|---:|---:|---:|"]
    for row in stats.query("model == 'grid60' and years == 5").itertuples():
        lines.append(f"|{row.rate:.0%}|{row.rule}|{row.median_spent*100:.2f}|{row.mean_cut*100:.2f}|"
                     f"{row.worst_real_end*100:.2f}|{row.real_loss_share:.1%}|")
    if (stats.years == 10).any():
        lines += ["", "### grid60 的十年提款敏感性", "",
                  "按初始本金固定金额提款，余额已扣除提款。最后一列只计算期末本金，不含已经消费的款项。", "",
                  "|年提款率|累计提款|期末余额中位数|最差实际期末余额|",
                  "|---|---:|---:|---:|"]
        for row in stats.query("model == 'grid60' and years == 10 and rule == 'fixed'").itertuples():
            lines.append(f"|{row.rate:.0%}|{row.median_spent*100:.2f}|{row.median_end*100:.2f}|"
                         f"{row.worst_real_end*100:.2f}|")
    return lines + [""]


def run(out, cache, refresh=False, samples=1000):
    policy = json.loads((ROOT / "config/investment_policy_v3.json").read_text())
    cfg = policy["assumptions"]
    v2_file = ROOT / "config/paper_portfolios.json"
    v2 = json.loads(v2_file.read_text())
    if samples < 0:
        raise ValueError("samples must be non-negative")
    if out.exists():
        raise FileExistsError(out)
    result = fetch_funds(cache, refresh)
    if not result.available:
        raise ValueError(result.error)
    funds, manifest = result["frames"], result["manifest"]
    sections = ["# ETF V3 提款与回撤研究", "",
                "研究结果不能直接作为个人仓位建议。两组样本的起点、国债品种不同，请在组内比较。",
                f"年化按扣费后单位净值计算，提款另扣余额。成本 {cfg['cost_bps']}bp，"
                f"实际余额按假设年通胀 {cfg['annual_inflation']:.1%} 折算。股债冲击假设股票跌 40%、国债跌 5%。",
                "净值按公开日涨幅估算，未模拟场内折溢价、披露延迟或成交限制。月末观测会低估部分日内和月内风险。",
                "grid 为中美各半的权益对照，mix 含红利，v2 为旧权重在同一模型下重算。详见 weights.csv。",
                "fixed 固定金额，flex 按回撤削减，inflation 随通胀调整，balance 按当月提款前余额提取。",
                "重叠窗口占比不能解释为未来概率。模拟路径取自同一批历史数据，不能覆盖样本之外的危机。", ""]
    out.mkdir(parents=True)
    for long, first, name, title in [(False, "2019-02", "full", "八只基金共同历史"),
                                      (True, "2014-01", "long", "较长宽基对照（仅 511010 国债）")]:
        folder = out / name
        folder.mkdir()
        models = portfolios(cfg, v2, long)
        prices = monthly_levels(funds, models.columns, first, "2026-11")
        prices.to_csv(folder / "levels.csv", index_label="date")
        models.to_csv(folder / "weights.csv", index_label="model")
        daily = pd.concat([funds[k] for k in models.columns], axis=1, join="inner").sort_index()
        daily = daily.loc[prices.index[0]:prices.index[-1]]
        risks = risk_table(prices, models, cfg).join(daily_risk(daily, models, cfg))
        risks.to_csv(folder / "risk.csv", index_label="model")
        for interval in (3, 12):
            paths = rolling(prices, models, cfg, interval)
            stats = summarize(paths)
            stats.to_csv(folder / f"summary_{interval}m.csv", index=False)
            paths.to_csv(folder / f"paths_{interval}m.csv.gz", index=False,
                         compression={"method": "gzip", "mtime": 0})
            if interval == 3:
                sections.extend(report_section(title, prices, stats, risks, cfg))
        if samples:
            scenarios = block_scenarios(prices, models.loc[["grid50", "grid60", "grid70"]], cfg, samples)
            scenarios.to_csv(folder / "simulations_only.csv", index=False)
    (out / "manifest.json").write_text(json.dumps(dict(
        policy=policy, v2_sha256=hashlib.sha256(v2_file.read_bytes()).hexdigest(),
        sources=manifest, cutoff="2026-11", samples=samples), indent=2))
    (out / "report.md").write_text("\n".join(sections), encoding="utf-8")
    print(out / "report.md")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=ROOT / "cache_data/etf_v3")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--samples", type=int, default=1000, help="0 disables simulation")
    options = parser.parse_args()
    run(options.output, options.cache, options.refresh, options.samples)
