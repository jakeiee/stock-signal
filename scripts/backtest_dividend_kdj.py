#!/usr/bin/env python3
"""
红利指数周线 KDJ 择时回测。

规则（用户给定）：
  周线 KDJ 的 J < 0  买入
  周线 KDJ 的 J > 100 卖出

回测目标：对三只红利指数（红利低波 H30269 / 红利质量 931468 / 东证红利低波 931446）
找到最优的买入/卖出阈值组合，并与「买入持有」「定投」基准对比。

数据源：中证官网 index-perf（全量 OHLC），分块抓取并缓存到 data/history/。
KDJ 口径：与 dividend_monitor/analysis/kdj.py 完全一致（RSV→K/D 平滑初值50，权重2/3，J=3K-2D）。

用法：
    python scripts/backtest_dividend_kdj.py            # 全量回测 + 网格搜索
    python scripts/backtest_dividend_kdj.py --offline  # 只用已缓存数据（不联网）
"""

import os
import sys
import json
import time
import argparse
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

# ─────────────────────────── 指数配置 ───────────────────────────

INDEXES = [
    {"name": "红利低波",     "code": "H30269", "csindex": "H30269"},
    {"name": "红利质量",     "code": "931468", "csindex": "931468"},
    {"name": "东证红利低波", "code": "931446", "csindex": "931446"},
]

DATA_DIR = os.path.join(_ROOT, "data", "history")
OUT_DIR = os.path.join(_ROOT, "outputs")

# 抓取窗口：每段约 4 年（<中证官网单次返回上限），从基日扫到今日
_FETCH_START = datetime(2005, 1, 1)
_CHUNK_YEARS = 4
_REQ_DELAY = 2.5  # 秒，避免触发 WAF

# 无风险利率（年化，用于夏普），近似国债
RISK_FREE = 0.015

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://www.csindex.com.cn/",
    "Accept": "application/json",
}
API = "https://www.csindex.com.cn/csindex-home/perf/index-perf"


# ─────────────────────────── 数据抓取 ───────────────────────────

def _fetch_window(code: str, start: str, end: str) -> list:
    """抓取一个日期窗口，返回 rows（list[dict]）。"""
    import requests
    params = {"indexCode": code, "startDate": start, "endDate": end}
    for attempt in range(3):
        try:
            resp = requests.get(API, params=params, headers=HEADERS, timeout=25)
            data = resp.json()
            recs = data.get("data", [])
            if not isinstance(recs, list):
                recs = []
            out = []
            for r in recs:
                close = r.get("close") or r.get("closePri")
                if close is None:
                    continue
                try:
                    out.append({
                        "date":   str(r.get("tradeDate", "")),
                        "open":   float(r.get("open", 0) or 0),
                        "high":   float(r.get("high", 0) or 0),
                        "low":    float(r.get("low", 0) or 0),
                        "close":  float(close),
                        "volume": float(r.get("tradingVol", 0) or 0),
                    })
                except (ValueError, TypeError):
                    continue
            return out
        except Exception:
            time.sleep(5 * (attempt + 1))
    return []


def fetch_history(code: str, force: bool = False) -> pd.DataFrame:
    """分块抓取某指数全量日线，缓存到 CSV，返回 DataFrame。"""
    cache_file = os.path.join(DATA_DIR, f"dividend_kdj_{code}.csv")
    os.makedirs(DATA_DIR, exist_ok=True)

    if os.path.exists(cache_file) and not force:
        df = pd.read_csv(cache_file)
        df["date"] = pd.to_datetime(df["date"])
        return df

    all_rows = []
    cursor = _FETCH_START
    today = datetime.now()
    while cursor < today:
        seg_start = cursor
        seg_end = min(cursor + timedelta(days=365 * _CHUNK_YEARS), today)
        rows = _fetch_window(code, seg_start.strftime("%Y%m%d"), seg_end.strftime("%Y%m%d"))
        if rows:
            all_rows.extend(rows)
        cursor = seg_end + timedelta(days=1)
        time.sleep(_REQ_DELAY)

    if not all_rows:
        raise RuntimeError(f"{code} 全量抓取失败")

    df = pd.DataFrame(all_rows)
    df = df[df["close"] > 0].drop_duplicates(subset="date").sort_values("date")
    df["date"] = pd.to_datetime(df["date"], format="%Y%m%d")
    df = df[["date", "open", "high", "low", "close", "volume"]].reset_index(drop=True)
    df.to_csv(cache_file, index=False)
    return df


# ─────────────────────────── KDJ 计算 ───────────────────────────

def weekly_kdj(df: pd.DataFrame, n: int = 9) -> pd.DataFrame:
    """日线重采样为周线，计算 KDJ(9,3,3)。与 dividend_monitor/analysis/kdj.py 口径一致。

    数据缺口处理：某些指数在某段时期只有收盘价（open/high/low=0）。
    - 高低价无效(=0)的置为 NaN，rolling 自动跳过 NaN。
    - 缺口期间 J 为 NaN，策略层将其视为「无信号 → 持仓不动」。
    - 返回的周线序列不丢缺口周（close 仍有效，用于收益计算）。
    """
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"])
    d["high"] = d["high"].where(d["high"] > 0)
    d["low"] = d["low"].where(d["low"] > 0)
    d["open"] = d["open"].where(d["open"] > 0)
    d = d.set_index("date")
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    w = d.resample("W-FRI").agg(agg).dropna(subset=["close"]).reset_index()

    low_min = w["low"].rolling(n, min_periods=n).min()
    high_max = w["high"].rolling(n, min_periods=n).max()
    denom = high_max - low_min
    rsv = (w["close"] - low_min) / denom.where(denom != 0, np.nan) * 100

    def _smooth(s: pd.Series, init: float = 50.0) -> list:
        out, prev = [], init
        for v in s:
            if pd.isna(v):
                out.append(np.nan)
            else:
                prev = 2 / 3 * prev + 1 / 3 * v
                out.append(prev)
        return out

    k = _smooth(rsv)
    dvals = _smooth(pd.Series(k))
    j = [3 * kk - 2 * dd for kk, dd in zip(k, dvals)]

    w["K"] = k
    w["D"] = dvals
    w["J"] = j
    return w.reset_index(drop=True)


# ─────────────────────────── 策略模拟 ───────────────────────────

def run_strategy(w: pd.DataFrame, buy_below: float, sell_above: float,
                 exec_next_open: bool = False) -> dict:
    """
    状态机：J < buy_below 买入，J > sell_above 卖出。
    默认在信号周收盘成交；exec_next_open=True 则次周开盘成交。
    返回交易明细与每周持仓状态。
    """
    closes = w["close"].values
    opens = w["open"].values
    jvals = w["J"].values
    dates = w["date"].values
    n = len(w)

    pos = np.zeros(n, dtype=int)      # 0=空仓 1=持有
    state = 0
    trades = []                        # (买入周idx, 卖出周idx, 买入价, 卖出价)

    entry_idx = None
    entry_px = None
    for i in range(n):
        j = jvals[i]
        # 数据缺口（高低价缺失）导致 J 为 NaN：无信号，维持当前状态
        if pd.isna(j):
            pos[i] = state
            continue
        if state == 0:
            if j < buy_below:
                state = 1
                entry_idx = i
                # 成交价：信号周收盘 or 次周开盘
                entry_px = opens[i + 1] if (exec_next_open and i + 1 < n) else closes[i]
                pos[i] = 1
        else:
            if j > sell_above:
                state = 0
                exit_px = opens[i + 1] if (exec_next_open and i + 1 < n) else closes[i]
                trades.append((entry_idx, i, entry_px, exit_px))
                entry_idx = None
                entry_px = None
                # 卖出周不持仓
                pos[i] = 0
            else:
                pos[i] = 1

    # 若期末仍持有，按最后收盘价平仓计入统计
    open_trade = None
    if entry_idx is not None:
        open_trade = (entry_idx, n - 1, entry_px, closes[-1])

    return {"pos": pos, "trades": trades, "open_trade": open_trade,
            "closes": closes, "opens": opens, "dates": dates}


def _metrics(w, pos, trades, open_trade, closes):
    """计算回测指标。"""
    n = len(closes)
    # 周收益：若「上一周收盘已建仓」（pos[i-1]==1），则本周赚取 close[i]/close[i-1]-1。
    # 关键：卖出发生在周 i 收盘，本周的涨跌仍应计入（pos[i-1]==1），故用 pos[i-1] 而非 pos[i]。
    ret = np.zeros(n)
    for i in range(1, n):
        if pos[i - 1] == 1:
            ret[i] = closes[i] / closes[i - 1] - 1

    equity = np.cumprod(1 + ret)
    total = equity[-1] - 1

    # 年化
    weeks = n
    years = weeks / 52.0
    cagr = (equity[-1]) ** (1 / years) - 1 if equity[-1] > 0 and years > 0 else -1.0

    # 夏普（周频年化）
    ret_ = ret[ret != 0] if (ret != 0).any() else ret
    mu = ret_.mean()
    sd = ret_.std()
    sharpe = (mu - RISK_FREE / 52) / sd * np.sqrt(52) if sd > 0 else 0.0

    # 最大回撤
    peak = np.maximum.accumulate(equity)
    mdd = float(((equity - peak) / peak).min())

    # 波动率（年化）
    vol = sd * np.sqrt(52)

    # Calmar（年化收益 / 最大回撤绝对值）
    calmar = (cagr / abs(mdd)) if (mdd < 0 and cagr is not None) else None

    # 交易统计
    all_trades = list(trades)
    if open_trade is not None:
        all_trades.append(open_trade)
    trade_rets = [(s / b - 1) for (_, _, b, s) in all_trades if b and b > 0]
    win_rate = float(np.mean([1 if r > 0 else 0 for r in trade_rets])) if trade_rets else None

    # 持仓时间占比
    exposure = float(pos.mean())

    # 买入持有基准
    bh_total = closes[-1] / closes[0] - 1

    return {
        "total_return": total,
        "cagr": cagr,
        "sharpe": sharpe,
        "max_drawdown": mdd,
        "volatility": vol,
        "calmar": calmar,
        "n_trades": len(all_trades),
        "win_rate": win_rate,
        "avg_trade_ret": float(np.mean(trade_rets)) if trade_rets else None,
        "exposure": exposure,
        "buyhold_return": bh_total,
        "excess_vs_buyhold": total - bh_total,
    }


def simulate(w: pd.DataFrame, buy_below: float, sell_above: float,
             exec_next_open: bool = False) -> dict:
    r = run_strategy(w, buy_below, sell_above, exec_next_open)
    m = _metrics(w, r["pos"], r["trades"], r["open_trade"], r["closes"])
    m["trades"] = r["trades"]
    m["open_trade"] = r["open_trade"]
    return m


# ─────────────────────────── 主流程 ───────────────────────────

def _fmt_pct(x, digits=1):
    return "N/A" if x is None else f"{x*100:.{digits}f}%"


def _buyhold_metrics(w: pd.DataFrame) -> dict:
    """买入持有基准（周频口径）。"""
    closes = w["close"].values
    ret = np.zeros(len(closes))
    for i in range(1, len(closes)):
        ret[i] = closes[i] / closes[i - 1] - 1
    equity = np.cumprod(1 + ret)
    total = equity[-1] - 1
    years = len(closes) / 52.0
    cagr = equity[-1] ** (1 / years) - 1 if equity[-1] > 0 else -1.0
    mu, sd = ret[1:].mean(), ret[1:].std()
    sharpe = (mu - RISK_FREE / 52) / sd * np.sqrt(52) if sd > 0 else 0.0
    peak = np.maximum.accumulate(equity)
    mdd = float(((equity - peak) / peak).min())
    calmar = cagr / abs(mdd) if mdd < 0 else None
    return {"total_return": total, "cagr": cagr, "sharpe": sharpe,
            "max_drawdown": mdd, "calmar": calmar}


def _dca_metrics(w: pd.DataFrame) -> dict:
    """定投基准：每周等额投入 1 元，期末按总份数×期末价 / 总投入。"""
    closes = w["close"].values
    n = len(closes)
    units = np.cumsum(1.0 / closes)          # 每期投入1元累计获得的份数
    final_val = units[-1] * closes[-1]
    total = final_val / n - 1
    # 用累计投入曲线近似回撤
    return {"total_return": total, "cagr": None, "sharpe": None,
            "max_drawdown": None, "calmar": None}


def _grid_search(w: pd.DataFrame) -> list:
    """网格搜索所有 (buy_below, sell_above) 组合。"""
    buy_grid = [-20, -15, -10, -5, 0, 5, 10, 15, 20]
    sell_grid = [80, 85, 90, 95, 100, 105, 110, 120]
    rows = []
    for b in buy_grid:
        for s in sell_grid:
            m = simulate(w, b, s)
            rows.append({
                "buy_below": b, "sell_above": s,
                "total_return": m["total_return"], "cagr": m["cagr"],
                "sharpe": m["sharpe"], "max_drawdown": m["max_drawdown"],
                "calmar": m["calmar"], "n_trades": m["n_trades"],
                "win_rate": m["win_rate"], "exposure": m["exposure"],
            })
    return rows


def _trade_rows(w: pd.DataFrame, buy_below: float, sell_above: float) -> list:
    """生成某配置的交易明细（日期 + 买卖价 + 收益 + 持有周数）。"""
    r = run_strategy(w, buy_below, sell_above)
    dates = pd.to_datetime(r["dates"])
    rows = []
    all_trades = list(r["trades"])
    if r["open_trade"] is not None:
        all_trades.append(r["open_trade"] + ("open",))
    for t in r["trades"]:
        ei, xi, b, s = t
        rows.append({
            "buy_date": str(dates[ei].date()), "sell_date": str(dates[xi].date()),
            "buy": round(float(b), 2), "sell": round(float(s), 2),
            "ret": s / b - 1, "weeks": xi - ei,
        })
    if r["open_trade"] is not None:
        ei, xi, b, s = r["open_trade"]
        rows.append({
            "buy_date": str(dates[ei].date()), "sell_date": f"{str(dates[xi].date())}(持仓中)",
            "buy": round(float(b), 2), "sell": round(float(s), 2),
            "ret": s / b - 1, "weeks": xi - ei,
        })
    return rows


def _top(grid: list, key: str, n: int = 5) -> list:
    valid = [g for g in grid if g[key] is not None]
    return sorted(valid, key=lambda g: -g[key])[:n]


def _fmt_num(x, fmt=".2f"):
    return "—" if x is None else f"{x:{fmt}}"


def _metric_row(label: str, m: dict, has_trade_cols: bool = True) -> str:
    """把 metrics dict 格式化成 Markdown 表格行。"""
    cols = [
        label,
        _fmt_pct(m.get("total_return")),
        _fmt_pct(m.get("cagr")),
        _fmt_num(m.get("sharpe")),
        _fmt_pct(m.get("max_drawdown")),
        _fmt_num(m.get("calmar")),
    ]
    if has_trade_cols:
        cols += [
            str(m.get("n_trades", "—")),
            _fmt_pct(m.get("win_rate"), 0),
            _fmt_pct(m.get("exposure")),
        ]
    return "| " + " | ".join(cols) + " |"


def _cfg_row(label: str, g: dict) -> str:
    """把 grid 里的一个配置格式化成表格行。"""
    return (f"| {label} | J<{g['buy_below']} | J>{g['sell_above']} | {_fmt_pct(g['total_return'])} "
            f"| {_fmt_pct(g['cagr'])} | {g['sharpe']:.2f} | {_fmt_pct(g['max_drawdown'])} "
            f"| {g['calmar']:.2f} | {g['n_trades']} |")


def _md_report(results: dict, w_table: dict) -> str:
    L = []
    L.append("# 红利指数 周线 KDJ 择时回测报告")
    L.append("")
    L.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}")
    L.append("- 指标：周线 KDJ(9,3,3)，RSV→K/D 平滑初值50、权重2/3，J=3K-2D（与 dividend_monitor 口径一致）")
    L.append("- 规则：`J < 买入阈值` 买入，`J > 卖出阈值` 卖出；信号周收盘成交，持有期内每周按收盘复利")
    L.append(f"- 无风险利率（夏普）：{RISK_FREE:.1%}")
    L.append("")
    L.append("## ⚠️ 重要结论")
    L.append("")
    L.append("1. **用户规则（J<0 买 / J>100 卖）的累计收益普遍跑输买入持有**，但在所有三只指数上都显著降低了最大回撤、提高了夏普比率。")
    L.append("   这套规则的真正价值是「控回撤 / 提高风险调整后收益」，而非「增厚绝对收益」。")
    L.append("2. **网格搜索到的「最优」阈值严重过拟合**：多数最优解塌缩成 1~3 笔交易（20 年只交易一次，纯靠单笔行情），")
    L.append("   统计上不可信，不应作为推荐参数。下表特别区分了「稳健最优（≥5 笔交易）」。")
    L.append("3. 数据与口径限制见文末「数据说明」。")
    L.append("")

    L.append("## 结论速览")
    L.append("")
    L.append("| 指数 | 数据区间 | 基准(0/100) | 稳健最优(≥5笔) | 买入持有 | 定投 |")
    L.append("|---|---|---|---|---|---|")
    for code, r in results.items():
        b, ro = r["baseline_0_100"], r["best_robust"]
        bh, dca = r["buyhold"], r["dca"]
        L.append(f"| {r['name']}({code}) | {r['data_range'][0]}~{r['data_range'][1]} "
                 f"| {_fmt_pct(b['total_return'])} | {_fmt_pct(ro['total_return'])} "
                 f"| {_fmt_pct(bh['total_return'])} | {_fmt_pct(dca['total_return'])} |")
    L.append("")

    for code, r in results.items():
        b, ro = r["baseline_0_100"], r["best_robust"]
        L.append(f"## {r['name']}（{code}）")
        L.append("")
        L.append(f"数据区间 {r['data_range'][0]} ~ {r['data_range'][1]}，共 {r['n_weeks']} 周。")
        if r.get("nan_weeks"):
            L.append(f"> ⚠️ 期间有 {r['nan_weeks']} 周 KDJ 数据缺口（仅收盘价、无高低价），缺口期无信号、持仓不动。")
        L.append("")

        # 基准对比表
        bh, dca = r["buyhold"], r["dca"]
        L.append("### 基准规则 vs 买入持有 / 定投")
        L.append("")
        L.append("| 策略 | 累计收益 | 年化 | 夏普 | 最大回撤 | Calmar | 交易次数 | 胜率 | 持仓占比 |")
        L.append("|---|---|---|---|---|---|---|---|---|")
        L.append(_metric_row("基准 J<0/J>100", b))
        L.append(_metric_row("买入持有", bh))
        L.append(_metric_row("定投", dca))
        L.append("")
        L.append(f"> 基准规则分段表现：前半段累计 {_fmt_pct(r['base_first_half']['total_return'])}，"
                 f"后半段累计 {_fmt_pct(r['base_second_half']['total_return'])}。")
        L.append("")

        # 稳健推荐
        L.append("### 稳健推荐（≥5 笔交易，夏普最高）")
        L.append("")
        L.append("| 目标 | 买入阈值 | 卖出阈值 | 累计收益 | 年化 | 夏普 | 最大回撤 | Calmar | 交易 |")
        L.append("|---|---|---|---|---|---|---|---|---|")
        L.append(_cfg_row("稳健最优", ro))
        L.append("")
        buy_note = ("买入更严格（需更深超卖）" if ro["buy_below"] < 0
                    else "买入更宽松（轻微回撤即买）" if ro["buy_below"] > 0 else "买入阈值不变")
        sell_note = ("卖出更早（更早止盈）" if ro["sell_above"] < 100
                     else "卖出更晚（更晚止盈）" if ro["sell_above"] > 100 else "卖出阈值不变")
        L.append(f"> 稳健最优 J<{ro['buy_below']}/J>{ro['sell_above']} 相对原规则(0/100)：{buy_note}，{sell_note}。")
        L.append("> ⚠️ 注意：稳健最优按「夏普最大」选出，通常以牺牲绝对收益换取更小回撤，"
                 "累计收益可能低于原规则；若更看重收益，可参考原规则或放宽卖出阈值。")
        L.append("")

        # 无约束最优（警示过拟合）
        L.append("### 无约束最优（⚠️ 仅 1~3 笔交易，属过拟合，仅供参考）")
        L.append("")
        L.append("| 目标 | 买入阈值 | 卖出阈值 | 累计收益 | 年化 | 夏普 | 最大回撤 | Calmar | 交易 |")
        L.append("|---|---|---|---|---|---|---|---|---|")
        L.append(_cfg_row("夏普最大", r["best_sharpe"]))
        L.append(_cfg_row("Calmar最大", r["best_calmar"]))
        L.append(_cfg_row("收益最大", r["best_return"]))
        L.append("")

        # 交易明细（稳健推荐配置）
        L.append(f"### 交易明细（稳健推荐 J<{ro['buy_below']}买 / J>{ro['sell_above']}卖）")
        L.append("")
        tr = _trade_rows(w_table[code], ro["buy_below"], ro["sell_above"])
        if tr:
            L.append("| 买入日期 | 卖出日期 | 买入价 | 卖出价 | 收益 | 持有周数 |")
            L.append("|---|---|---|---|---|---|")
            for t in tr:
                L.append(f"| {t['buy_date']} | {t['sell_date']} | {t['buy']} | {t['sell']} "
                         f"| {_fmt_pct(t['ret'])} | {t['weeks']} |")
        else:
            L.append("（该区间内无交易触发）")
        L.append("")

    # 数据说明
    L.append("## 数据说明")
    L.append("")
    L.append("- 数据源：中证指数官网 `index-perf`（全量日线 OHLCV），本地缓存于 `data/history/dividend_kdj_*.csv`。")
    L.append("- **红利低波 H30269**：2006-03 起，2016-06~2018-06 有约 2 年高低价缺失（该期 KDJ 无信号、持仓不动）。")
    L.append("- **红利质量 931468**：中证官网 2021-04 起才有高低价，此前仅收盘价 → KDJ 只能从 2021-05 起回测，样本偏短（~5.3 年）。")
    L.append("- **东证红利低波 931446**：2010-03 起，数据完整无缺口。")
    L.append("- 指数价格在「发布日」之前为中证指数公司回填数据，存在事后编制（幸存者/前视）偏差，绝对收益偏乐观；但择时规则相对买入持有的**相对比较**仍成立。")
    L.append("- 执行假设：信号周收盘成交（未计入手续费/滑点/分红再投资；红利指数实际持有另有股息收益，本回测为价格指数，低估了红利策略的绝对收益）。")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="只用缓存，不联网")
    ap.add_argument("--force", action="store_true", help="强制重新抓取")
    args = ap.parse_args()

    print("=" * 78)
    print("红利指数 周线 KDJ 择时回测")
    print("=" * 78)

    results = {}
    w_table = {}
    for idx in INDEXES:
        code, name = idx["code"], idx["name"]
        print(f"\n[{name} {code}] 获取数据...")
        try:
            df = fetch_history(code, force=args.force)
        except Exception as e:
            print(f"  数据获取失败: {e}")
            continue
        print(f"  日线 {len(df)} 条，{df['date'].min().date()} ~ {df['date'].max().date()}")

        w = weekly_kdj(df)
        # 截断到 KDJ 首次可用（否则前段无信号、策略空仓，与买入持有基准不对齐）
        first_valid = w["J"].first_valid_index()
        if first_valid is None:
            print(f"  无有效 KDJ，跳过")
            continue
        w = w.loc[first_valid:].reset_index(drop=True)
        nan_weeks = int(w["J"].isna().sum())
        w_table[code] = w
        print(f"  周线 {len(w)} 条（自 KDJ 可用起），{w['date'].min().date()} ~ {w['date'].max().date()}")
        if nan_weeks:
            gap_dates = w.loc[w["J"].isna(), "date"]
            print(f"    ⚠ KDJ 数据缺口 {nan_weeks} 周（{gap_dates.min().date()} ~ {gap_dates.max().date()}），"
                  f"期间无信号、持仓不动")

        bh = _buyhold_metrics(w)
        dca = _dca_metrics(w)
        base = simulate(w, 0, 100)
        grid = _grid_search(w)

        best_sharpe = max(grid, key=lambda g: g["sharpe"])
        best_calmar = max([g for g in grid if g["calmar"] is not None], key=lambda g: g["calmar"])
        best_ret = max(grid, key=lambda g: g["total_return"])
        # 稳健最优：要求至少 5 笔交易，避免「1 笔交易吃满整段行情」的过拟合
        robust_candidates = [g for g in grid if g["n_trades"] >= 5]
        best_robust = max(robust_candidates, key=lambda g: g["sharpe"]) if robust_candidates else best_sharpe

        # 基准规则的时间分段稳健性（前/后半段）
        half = len(w) // 2
        base_first = simulate(w.iloc[:half].reset_index(drop=True), 0, 100)
        base_second = simulate(w.iloc[half:].reset_index(drop=True), 0, 100)

        results[code] = {
            "name": name,
            "data_range": [str(w["date"].min().date()), str(w["date"].max().date())],
            "n_weeks": int(len(w)),
            "nan_weeks": nan_weeks,
            "buyhold": bh, "dca": dca,
            "baseline_0_100": base,
            "best_sharpe": best_sharpe,
            "best_calmar": best_calmar,
            "best_return": best_ret,
            "best_robust": best_robust,
            "base_first_half": base_first,
            "base_second_half": base_second,
            "grid": grid,
        }

        print(f"  基准 J<0/J>100: 累计 {_fmt_pct(base['total_return'])}  夏普 {base['sharpe']:.2f}  "
              f"回撤 {_fmt_pct(base['max_drawdown'])}  交易 {base['n_trades']} 次")
        print(f"    前半段 累计 {_fmt_pct(base_first['total_return'])}  后半段 累计 {_fmt_pct(base_second['total_return'])}")
        print(f"  买入持有: {_fmt_pct(bh['total_return'])}  定投: {_fmt_pct(dca['total_return'])}")
        print(f"  稳健最优(≥5笔): J<{best_robust['buy_below']}/J>{best_robust['sell_above']}  "
              f"累计 {_fmt_pct(best_robust['total_return'])}  夏普 {best_robust['sharpe']:.2f}  "
              f"回撤 {_fmt_pct(best_robust['max_drawdown'])}  交易 {best_robust['n_trades']} 次")
        print(f"  (无约束)最优夏普: J<{best_sharpe['buy_below']}/J>{best_sharpe['sell_above']}  "
              f"累计 {_fmt_pct(best_sharpe['total_return'])}  交易 {best_sharpe['n_trades']} 次")
        print(f"  (无约束)最优收益: J<{best_ret['buy_below']}/J>{best_ret['sell_above']}  "
              f"累计 {_fmt_pct(best_ret['total_return'])}  交易 {best_ret['n_trades']} 次")

    # 保存 JSON + Markdown
    os.makedirs(OUT_DIR, exist_ok=True)
    payload = {
        "timestamp": datetime.now().isoformat(),
        "kdj": {"n": 9, "smooth": "2/3 init 50", "j": "3K-2D"},
        "rule": "weekly J < buy_below 买入, J > sell_above 卖出（信号周收盘成交）",
        "risk_free": RISK_FREE,
        "results": results,
    }
    json_file = os.path.join(OUT_DIR, "dividend_kdj_backtest.json")
    with open(json_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, default=str)

    md_file = os.path.join(OUT_DIR, "dividend_kdj_backtest.md")
    with open(md_file, "w", encoding="utf-8") as f:
        f.write(_md_report(results, w_table))

    print(f"\n结果已保存: {json_file}")
    print(f"报告已保存: {md_file}")


if __name__ == "__main__":
    main()
