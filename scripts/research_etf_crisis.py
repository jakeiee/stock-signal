"""Long CNY proxy history, crisis starts, and matched Shanghai ETF quotes."""
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backtesting.portfolio.etf_crisis import delayed_marks, episodes, full_path, month_marks, strategic_weights
from backtesting.portfolio.etf_v3 import portfolios, rolling, summarize
from data_access.market.etf_crisis import CUTOFF, fetch_crisis_inputs
from data_access.market.etf_v3 import CASH

EVENTS = {"global_2008": "全球金融危机", "china_2015": "2015 年 A 股",
          "china_2018": "2018 年", "covid_2020": "2020 年疫情",
          "joint_2022": "2022 年", "tariffs_2025": "2025 年关税冲击"}


def comparison_models(v2):
    equities = [.20, .25, .30, .35, .40, .50, .60, .70, .80]
    base = strategic_weights(equities)
    tilt = strategic_weights(equities, domestic=.3, prefix="cn30_")
    for name, info in v2["portfolios"].items():
        if name.startswith("research_"):
            w = info["weights"]
            base.loc["v2_" + name] = {
                "H00300": w["china"], "SPY_CNY": w["us"], "GLD_CNY": 0.,
                "CGB_5_7": w["bond_sse5"] + w["bond_active_5_10"], CASH: 0.,
            }
    return pd.concat([base, tilt])


def interactive_report(nav, result, events, worst):
    drawdown = 1 - nav / nav.cummax().clip(lower=1)
    monthly = drawdown.groupby(drawdown.index.to_period("M")).max()
    keys = [k for k in result.index if not k.startswith("v2_")]
    metrics = result.loc[keys].copy()
    for date in ("trough", "recovery"):
        metrics[date] = pd.to_datetime(metrics[date]).dt.strftime("%Y-%m-%d")
    windows = {}
    for row in worst.itertuples():
        if row.model in keys and row.rule in ("fixed", "flex"):
            name = f"{row.model}_{row.years}_{round(row.rate * 100)}_{row.rule}"
            windows[name] = dict(start=str(row.start.date()), spent=row.spent, real_ending=row.real_ending)
    crises = []
    for event, name in EVENTS.items():
        group = events.query("event == @event and rule == 'fixed'").set_index("model")
        first = group.iloc[0]
        crises.append(dict(name=name, window=f"{first.start:%Y-%m} 至 {first.end:%Y-%m}",
                           **group.loc[keys, "dd"].to_dict()))
    payload = dict(stocks=[int(k[4:]) for k in keys if k.startswith("grid")],
                   dates=monthly.index.astype(str).tolist(), dd=monthly[keys].round(6).to_dict("list"),
                   metrics=json.loads(metrics.to_json(orient="index", date_format="iso")), worst=windows, events=crises)
    template = Path(__file__).with_name("templates") / "etf_crisis.html"
    return template.read_text(encoding="utf-8").replace(
        "__ETF_DATA__", json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("<", r"\u003c"))


def research(folder, inputs, cfg, v2):
    folder.mkdir(parents=True, exist_ok=False)
    models = comparison_models(v2)
    long = inputs["long"]
    marks = month_marks(long, "2005-04")
    models.to_csv(folder / "strategic_weights.csv", index_label="model")
    result, nav, balance = full_path(long, marks, models, cfg)
    result.to_csv(folder / "daily_metrics.csv", index_label="model")
    nav.to_csv(folder / "unit_nav.csv", index_label="date")
    balance.to_csv(folder / "balances.csv", index_label="date")
    events = episodes(long, marks, models, cfg)
    events.to_csv(folder / "crises.csv", index=False)
    paths = rolling(marks, models, cfg)
    paths.to_csv(folder / "rolling.csv.gz", index=False,
                 compression={"method": "gzip", "mtime": 0})
    stats = summarize(paths)
    stats.to_csv(folder / "summary.csv", index=False)
    worst = paths.loc[paths.groupby(["model", "years", "rate", "rule"]).real_ending.idxmin()]
    worst.to_csv(folder / "worst_starts.csv", index=False)

    # Matched dates across all ETF models, with a high-cost and a delayed execution control.
    etfs = portfolios(cfg, v2)
    etfs = etfs.loc[etfs.index.str.startswith(("grid", "mix", "v2_"))]
    etfs.to_csv(folder / "etf_weights.csv", index_label="model")
    matched = {}
    for key, source, delay, fee in [("nav", "nav", 0, cfg["cost_bps"]),
                                    ("exchange", "exchange", 0, cfg["cost_bps"]),
                                    ("delayed", "exchange", 3, cfg["cost_bps"]),
                                    ("higher_cost", "exchange", 0, 100)]:
        panel = inputs[source]
        # Nth common positive-volume date, without rolling an order into a different month.
        first = month_marks(panel, "2019-03", convention="first")
        dates = delayed_marks(panel, first, delay)
        variant = dict(cfg, cost_bps=fee)
        metrics, _, _ = full_path(panel, dates, etfs, variant)
        metrics["start"], metrics["end"] = dates.index[0], dates.index[-1]
        matched[key] = metrics
    comparison = pd.concat(matched, names=["variant", "model"])
    comparison.to_csv(folder / "exchange_vs_nav.csv")
    manifest = dict(cutoff=CUTOFF, sources=inputs["manifest"], config=cfg,
                    sessions=len(long), matched_dates=len(inputs["exchange"]),
                    monthly_marks=len(marks), unit="CNY", initial_capital=1,
                    full_path_rule="fixed", full_path_rate=.03)
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    (folder / "compare.html").write_text(interactive_report(nav, result, events, worst), encoding="utf-8")
    (folder / "report.md").write_text(report(result, stats, events, comparison, cfg), encoding="utf-8")


def report(result, stats, events, comparison, cfg):
    lines = ["# ETF V3.1 危机、提款和场内价格复核", "",
             "长期代理从 2005 年 4 月末至 2026 年 11 月末。起始本金记作 100 元，"
             "每月末提取 0.25 元，每三个月再平衡。年化和净值回撤已扣费并剔除外部提款。"
             "余额回撤还包括花掉的钱。回撤用正数列示。", "",
             "## 权益比例和国内外分配", "",
             "grid 股票端中美各半，cn30 股票端国内占三成，后缀为股票总比例。"
             "两组都持有 5% 黄金和 10% 现金，余款为国债。v2 三档按原股票权重和合并国债权重另算。"
             "长期代理用沪深300全收益、人民币折算的 SPY 和 GLD、中债 5–7 年国债财富指数及 003003。", "",
             "|组合|年化|最大净值回撤|余额回撤|净值低点|净值恢复|前高至恢复天数|",
             "|---|---:|---:|---:|---|---|---:|"]
    for name, row in result.iterrows():
        recovered = str(pd.Timestamp(row.recovery).date()) if pd.notna(row.recovery) else "未恢复"
        days = int(row.days_to_recover) if pd.notna(row.days_to_recover) else "—"
        lines.append(f"|{name}|{row.cagr:.2%}|{row.dd:.2%}|{row.balance_dd:.2%}|"
                     f"{pd.Timestamp(row.trough):%Y-%m-%d}|{recovered}|{days}|")
    lines += ["", "## 从危机前独立建仓", "",
              "每个窗口从表中起点重新建仓，提取金额按该次初始本金计算。"
              "先在危机内定位净值低点和前高，再跟踪到样本末，检查何时收复前高。", "",
              "|事件|持有窗口|30% 回撤|40% 回撤|50% 回撤|60% 回撤|70% 回撤|60% 最低余额|",
              "|---|---|---:|---:|---:|---:|---:|---:|"]
    for event, name in EVENTS.items():
        selected = events.query("event == @event and rule == 'fixed'").set_index("model")
        row = selected.loc["grid60"]
        cells = "".join(f"{selected.at['grid'+str(x), 'dd']:.2%}|" for x in (30, 40, 50, 60, 70))
        lines.append(f"|{name}|{row.start:%Y-%m} 至 {row.end:%Y-%m}|{cells}{100*row.min_balance:.2f}|")
    lines += ["", "## 从不同月份开始提款", "",
              f"实际本金按假设年通胀 {cfg['annual_inflation']:.0%} 折算，已扣提款。flex 在回撤时少提，"
              "需同时比较实际支出。下面每一行的最差窗口可能不同。", "",
              "|模型|年数|提款率|规则|窗口数 / 最多不重叠|累计提款中位数|最差实际期末本金|实际本金缩水窗口占比|",
              "|---|---:|---:|---|---:|---:|---:|---:|"]
    sample = stats[stats.model.isin(["grid30","grid40","grid50","grid60","grid70"])
                   & stats.rule.isin(["fixed","flex"]) & (stats.rate == .03)]
    for row in sample.itertuples():
        lines.append(f"|{row.model}|{row.years}|{row.rate:.0%}|{row.rule}|{row.windows} / "
                     f"{row.disjoint_max}|{100*row.median_spent:.2f}|{100*row.worst_real_end:.2f}|"
                     f"{row.real_loss_share:.1%}|")
    lines += ["", "## 提款率敏感性", "",
              "每种规则分别取最差的十年期末实际余额，单位为每 100 元初始本金剩余的购买力。"
              "末列为固定 3% 规则的最差五年期末实际余额。", "",
              "|模型|固定 2%|固定 3%|弹性 3%|固定 4%|最差五年（固定 3%）|",
              "|---|---:|---:|---:|---:|---:|"]
    table = stats.set_index(["model", "rule", "years", "rate"])["worst_real_end"]
    for model in ("grid30", "grid35", "grid40", "cn30_30", "cn30_35", "cn30_40",
                  "grid50", "grid60", "grid70", "v2_research_20"):
        cells = [table[model, rule, years, rate] for rule, years, rate in [
            ("fixed",10,.02), ("fixed",10,.03), ("flex",10,.03), ("fixed",10,.04), ("fixed",5,.03)]]
        lines.append("|" + model + "|" + "".join(f"{v * 100:.2f}|" for v in cells))
    lines += ["", "## 2019 年 3 月至 2026 年 11 月场内对照", "",
              "七只上交所 ETF 加货币基金。同日净值只用于事后对比。基准使用每月首个共同有成交和净值的日期，"
              "另比较推迟三个共同日期和成本升至 100bp。推迟组的首尾日期也相应后移。"
              "mix 含红利，部分档位还有纳指，不能按相同股票比例直接代替长期代理。", "",
              "|模型|净值年化|场内年化|场内最大回撤|延迟年化|高成本年化|",
              "|---|---:|---:|---:|---:|---:|"]
    for name in comparison.loc["exchange"].index:
        row = comparison.xs(name, level="model")
        lines.append(f"|{name}|{row.at['nav','cagr']:.2%}|{row.at['exchange','cagr']:.2%}|"
                     f"{row.at['exchange','dd']:.2%}|{row.at['delayed','cagr']:.2%}|"
                     f"{row.at['higher_cost','cagr']:.2%}|")
    lines += ["", "## 使用边界", "",
              "历史代理不代表当时可直接买到的国内 ETF。美国资产与汇率均按早于国内估值日的最近观测折算。"
              "历史指数和汇率存在发布滞后。共同交易日会遗漏部分低点。场内复权价没有模拟盘口、停限购、"
              "分红到账、整数手数及真实滑点。窗口高度重叠，频率不能当作未来概率。"
              "低权益对照在观察到 2008 年回撤后补充，属于探索性分析。未变更纸面账户或仓位。", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=ROOT / "cache_data")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("choose a new output directory")
    data = fetch_crisis_inputs(ROOT, args.cache, args.refresh)
    if not data.available:
        parser.error(data.error)
    cfg = json.loads((ROOT / "config/investment_policy_v3.json").read_text())["assumptions"]
    v2 = json.loads((ROOT / "config/paper_portfolios.json").read_text())
    research(args.output, data, cfg, v2)
    print(args.output / "report.md")
