"""股痴养心「推荐板块」回测与仓位管理验证。

目标：把博主每日点评里的推荐板块还原成可回测组合，验证两层：
  L1 配置方向层：博主推荐的板块（等权持有看多板块，月初再平衡）相对全A是否真有效；
  L2 仓位层：在他的配置之上做仓位管理（博主原文立场 / 我们的 position_manager 信号）
             是否相对「配置买入持有」增厚收益——以此说明他的仓位管理能力。

可复用：ticker 时间线 JSON（data/blogger_reco_timeline.json）由点评总结抽取，
        新点评追加后即自动延长回测窗口。

运行：python market_monitor/blogger_backtest.py
"""
import json
import warnings
from pathlib import Path
import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
OUTPUTS_DIR = PROJECT_ROOT / "outputs"
CONFIG_DIR = PROJECT_ROOT / "config"

warnings.filterwarnings("ignore")

from market_monitor.backtest_data import BacktestData
from signals.replay import replay_signals

# ----------------------------------------------------------------------------
# 1. 板块 → 可回测标的 映射（资源/商品类用申万一级行业；黄金/科技用博主点名 ETF）
# ----------------------------------------------------------------------------
# 黄金贵金属专用 sentinel：不映射申万行业，改由 BacktestData.gold_etf_daily_returns()
# 直接用华安黄金ETF(518880)真实金价序列（跟踪 AU9999），比申万有色金属近似更纯。
# 用独立 sentinel 使其在组合层与「工业金属→有色金属」互不去重（是两个不同资产）。
_GOLD_ETF_SENTINEL = "__GOLD_ETF__"

# 科技主线 sentinel：不映射申万行业，改由 BacktestData.tech_etf_daily_returns()
# 用博主点名 ETF（机器人ETF 562500 + 中韩半导体ETF 513310）日收益等权合成。
_TECH_ETF_SENTINEL = "__TECH_ETF__"

SECTOR_TO_SW = {
    "科技": [_TECH_ETF_SENTINEL],          # 博主点名 ETF：机器人562500 + 中韩半导体513310（等权）
    "工业金属": ["有色金属"],
    "黄金": [_GOLD_ETF_SENTINEL],          # 旧标签兼容 → 黄金ETF(518880)纯金价代理
    "黄金贵金属": [_GOLD_ETF_SENTINEL],    # 直接用华安黄金ETF(518880)金价，独立于申万有色金属
    "能源": ["石油石化", "煤炭"],
    "新能源": ["电力设备"],
    "证券保险": ["非银金融"],
    "消费白酒": ["食品饮料"],
    "军工": ["国防军工"],
    "商业航天": ["国防军工", "通信"],
    "生育内需": ["食品饮料", "医药生物"],
    "养殖农业": ["农林牧渔"],
    "医药": ["医药生物"],
}

# 博主整体仓位立场 → 仓位缩放系数（假设："6成仓+做T"，中性≈0.6，谨慎≈0.4）
STANCE_SCALE = {
    "激进": 0.85,
    "中性偏多": 0.70,   # 2026-07-19 补充：原数据占28篇但未映射，曾静默fallback到0.40
    "中性": 0.60,
    "谨慎": 0.40,
    "防守": 0.20,
    "空仓": 0.00,
}


def resolve_sectors(favored):
    """去重叠：避免同一申万行业被多个板块重复计入权重。

    注：黄金现由独立黄金ETF(518880)代理，不再映射申万有色金属，故与「工业金属」
    互为独立资产，不再去重（此前的「黄金⊂工业金属」去重已移除）。
    """
    s = list(favored)
    if "商业航天" in s and ("军工" in s or "科技" in s):
        s.remove("商业航天")                  # 商业航天⊂军工/科技
    if "生育内需" in s and ("消费白酒" in s and "医药" in s):
        s.remove("生育内需")                  # 生育内需⊂消费白酒/医药
    return s


# ----------------------------------------------------------------------------
# 1.5 中长线板块识别（剔除阶段性打野）
# ----------------------------------------------------------------------------
def sector_coverage(timeline):
    """每个板块在回测窗口内被 favored 的覆盖率 = favored天数 / 总点评天数。"""
    from collections import Counter
    n = len(timeline)
    c = Counter()
    for e in timeline:
        c.update(e["favored"])
    return {sec: k / n for sec, k in c.items()}, n


def long_term_coverage(timeline):
    """每个板块被博主显式标注为「中线底仓/中长线」(long_term 字段) 的覆盖率。

    数据直接来自真原文逐篇抽取的 long_term 字段（博主原话「中线守X/底仓/越跌越买」），
    比 favored 覆盖率更准：阶段性打野不会污染中长线判断。
    """
    from collections import Counter
    n = len(timeline)
    c = Counter()
    for e in timeline:
        c.update(e.get("long_term", []))
    return {sec: k / n for sec, k in c.items()}, n


def identify_long_term_sectors(timeline, min_coverage=0.30):
    """中长线板块 = 真原文 long_term 标注覆盖率 ≥ 阈值。

    2026-07-19 起数据源切换为飞书「股痴养心原文」真原文，timeline 新增 long_term
    字段（博主显式中线/底仓/越跌越买标签）。双主线底仓（科技/工业金属）≈100%，
    黄金贵金属≈51%（原先因 favored 覆盖率算法被误剔，现已修复）。
    默认阈值 0.30 即精确得到 {科技, 工业金属, 黄金贵金属} 中长线集合。
    """
    cov, _ = long_term_coverage(timeline)
    return {sec for sec, v in cov.items() if v >= min_coverage}


# ----------------------------------------------------------------------------
# 2. 组合构建（月初再平衡，等权持有看多板块）
# ----------------------------------------------------------------------------
def favored_for_month(timeline, d):
    m = pd.Timestamp(d).to_period("M")
    in_month = [e for e in timeline if pd.Timestamp(e["date"]).to_period("M") == m]
    if in_month:
        return resolve_sectors(in_month[0]["favored"]), in_month[0].get("position_stance", "谨慎")
    prior = [e for e in timeline if pd.Timestamp(e["date"]) <= pd.Timestamp(d)]
    if prior:
        return resolve_sectors(prior[-1]["favored"]), prior[-1].get("position_stance", "谨慎")
    return [], "谨慎"


def long_term_for_month(timeline, d):
    """中长线组合专用的「当月最新点评的 long_term 集」（博主显式中线底仓）。

    与 favored_for_month 区别：返回的是博主原话标注的中线方向，不经过
    resolve_sectors 的「黄金⊂工业金属」去重叠，确保黄金贵金属作为独立中长线
    方向被保留（修复此前组合层黄金被静默剔除的问题）。
    """
    m = pd.Timestamp(d).to_period("M")
    in_month = [e for e in timeline if pd.Timestamp(e["date"]).to_period("M") == m]
    if in_month:
        return list(in_month[0].get("long_term", [])), in_month[0].get("position_stance", "谨慎")
    prior = [e for e in timeline if pd.Timestamp(e["date"]) <= pd.Timestamp(d)]
    if prior:
        return list(prior[-1].get("long_term", [])), prior[-1].get("position_stance", "谨慎")
    return [], "谨慎"


def build_portfolio_returns(bd, timeline, trading_days, allowed=None):
    """逐日组合收益：每月取最新点评的 favored 集 → 板块内等权 → 板块间等权。

    allowed: 若给定（中长线集合），favored 仅保留 allowed 内板块，剔除阶段性打野。
    """
    # 预计算每个涉及板块的等权日收益序列
    all_sectors = set()
    for e in timeline:
        all_sectors.update(e["favored"])
    sector_ret = {}
    for sec in all_sectors:
        names = SECTOR_TO_SW.get(sec)
        if not names:
            continue
        if names == [_GOLD_ETF_SENTINEL]:
            sector_ret[sec] = bd.gold_etf_daily_returns()   # 黄金ETF(518880)真实金价
        elif names == [_TECH_ETF_SENTINEL]:
            sector_ret[sec] = bd.tech_etf_daily_returns()    # 机器人562500+中韩半导体513310 等权
        else:
            sector_ret[sec] = bd.basket_daily_returns(names)

    out = {}
    for d in trading_days:
        if allowed is not None:
            # 中长线口径：直接用博主显式 long_term 标注（不过滤到 favored 后再筛，
            # 避免 resolve_sectors 把黄金⊂工业金属去重导致黄金中长线被静默剔除）
            fav, _ = long_term_for_month(timeline, d)
            fav = [s for s in fav if s in allowed]   # 仅保留识别出的中长线集合
        else:
            fav, _ = favored_for_month(timeline, d)
        if not fav:
            out[d] = 0.0
            continue
        vals = []
        covered = set()   # 按底层指数去重（同源板块避免双重加权；黄金ETF sentinel 独立不与有色金属去重）
        for sec in fav:
            r = sector_ret.get(sec)
            if r is None:
                continue
            names = SECTOR_TO_SW.get(sec, [])
            if covered & set(names):
                continue
            covered.update(names)
            v = r.get(pd.Timestamp(d), np.nan)
            if not np.isnan(v):
                vals.append(v)
        out[d] = float(np.nanmean(vals)) if vals else 0.0
    return pd.Series(out, index=trading_days).sort_index()


def blogger_scale_series(timeline, trading_days):
    """博主原文立场 → 每日仓位系数。"""
    out = {}
    for d in trading_days:
        _, stance = favored_for_month(timeline, d)
        out[d] = STANCE_SCALE.get(stance, 0.40)
    return pd.Series(out, index=trading_days).sort_index()


def our_signal_scale_series(bd, timeline, trading_days, opt_weights):
    """我们的 position_manager 加权合成仓位 → 每日仓位系数（复刻系统择时）。"""
    out = {}
    for d in trading_days:
        ds = pd.Timestamp(d).strftime("%Y-%m-%d")
        res = replay_signals(ds, bd)
        s = 0.5
        for sid, wt in opt_weights.items():
            r = res.get(sid, {})
            s += 0.3 * wt * r.get("tilt", 0.0) * r.get("conf", 0.0)
        out[d] = float(np.clip(s, 0.2, 0.8))
    return pd.Series(out, index=trading_days).sort_index()


# ----------------------------------------------------------------------------
# 3. 指标
# ----------------------------------------------------------------------------
def metrics(ret: pd.Series):
    ret = ret.dropna()
    if len(ret) < 2:
        return {}
    total = (1 + ret).prod() - 1
    n = len(ret)
    ann = (1 + total) ** (252 / n) - 1
    sd = ret.std()
    sharpe = ret.mean() / sd * np.sqrt(252) if sd and sd > 0 else 0.0
    cum = (1 + ret).cumprod()
    mdd = ((cum.cummax() - cum) / cum.cummax()).max()
    return {"total": total, "annualized": ann, "sharpe": sharpe, "mdd": mdd, "n_days": n}


def alloc_hit_rate(port_ret, all_a_ret, trading_days):
    """逐月：博主组合月收益是否跑赢全A（配置有效性粗指标）。"""
    df = pd.DataFrame({"port": port_ret, "aa": all_a_ret}).dropna()
    if df.empty:
        return None
    df["month"] = df.index.to_period("M")
    rows = []
    for m, g in df.groupby("month"):
        pr = (1 + g["port"]).prod() - 1
        ar = (1 + g["aa"]).prod() - 1
        rows.append((str(m), pr, ar, pr > ar))
    hit = np.mean([r[3] for r in rows]) if rows else None
    return {"monthly": rows, "hit_rate": hit}


# ----------------------------------------------------------------------------
# 4. 主流程
# ----------------------------------------------------------------------------
def run(timeline_path=DATA_DIR / "blogger_reco_timeline.json",
        weights_path=CONFIG_DIR / "signal_weights.json",
        long_term_only=False):
    bd = BacktestData()
    with open(timeline_path) as f:
        data = json.load(f)
    timeline = data["timeline"]
    with open(weights_path) as f:
        opt_weights = json.load(f)

    # 中长线识别（仅 long_term_only 时剔除阶段性打野）
    lt = identify_long_term_sectors(timeline) if long_term_only else None
    cov, n_days = sector_coverage(timeline)

    # 回测区间 = 时间线日期范围，对齐到全A交易日
    all_a = bd.all_a_returns()
    if all_a is None or all_a.empty:
        raise RuntimeError("全A收益序列不可用")
    t0 = pd.Timestamp(timeline[0]["date"])
    t1 = pd.Timestamp(timeline[-1]["date"])
    trading_days = all_a.index[(all_a.index >= t0) & (all_a.index <= t1)]

    # 组合层（配置，无择时）
    port_ret = build_portfolio_returns(bd, timeline, trading_days, allowed=lt)

    # 仓位层两种缩放
    blog_scale = blogger_scale_series(timeline, trading_days)
    our_scale = our_signal_scale_series(bd, timeline, trading_days, opt_weights)

    port_100 = port_ret.reindex(trading_days).fillna(0.0)
    port_blog = (blog_scale * port_ret).reindex(trading_days).fillna(0.0)
    port_ours = (our_scale * port_ret).reindex(trading_days).fillna(0.0)
    aa = all_a.reindex(trading_days).fillna(0.0)

    # 指标
    m_aa = metrics(aa)
    m_p100 = metrics(port_100)
    m_pblog = metrics(port_blog)
    m_pours = metrics(port_ours)

    hit = alloc_hit_rate(port_100, aa, trading_days)

    # 增值拆解
    result = {
        "meta": {
            "period": f"{timeline[0]['date']} ~ {timeline[-1]['date']}",
            "n_dates": len(timeline),
            "long_term_only": long_term_only,
            "allowed_sectors": sorted(lt) if lt else "ALL_FAVORED",
            "sector_coverage": {k: round(v, 3) for k, v in sorted(cov.items(), key=lambda x: -x[1])},
            "stance_scale_map": STANCE_SCALE,
            "opt_weights": opt_weights,
        },
        "metrics": {
            "all_a_buyhold": m_aa,
            "blogger_alloc_100pct": m_p100,
            "blogger_alloc_plus_blogger_stance": m_pblog,
            "blogger_alloc_plus_our_signal": m_pours,
        },
        "value_add": {
            "allocation_alpha_vs_allA_total": m_p100["total"] - m_aa["total"],
            "allocation_alpha_vs_allA_sharpe": m_p100["sharpe"] - m_aa["sharpe"],
            "position_alpha_blogger_vs_alloc": m_pblog["total"] - m_p100["total"],
            "position_alpha_our_vs_alloc": m_pours["total"] - m_p100["total"],
            "our_vs_blogger_timing_total": m_pours["total"] - m_pblog["total"],
        },
        "alloc_hit_rate": hit,
    }
    return result, {
        "aa": aa, "port_100": port_100,
        "port_blog": port_blog, "port_ours": port_ours,
        "blog_scale": blog_scale, "our_scale": our_scale,
    }


def _print(result):
    m = result["metrics"]
    va = result["value_add"]
    print("=" * 70)
    lt = result["meta"].get("long_term_only")
    allowed = result["meta"].get("allowed_sectors")
    print("股痴养心 推荐板块回测  |  区间", result["meta"]["period"],
          f"| {result['meta']['n_dates']} 个点评日")
    print("口径:", "仅中长线主线" if lt else "全部 favored（含阶段性打野）",
          "| 板块:", allowed)
    print("=" * 70)
    hdr = f"{'情境':34s}{'总收益':>10s}{'年化':>10s}{'夏普':>8s}{'回撤':>9s}"
    print(hdr)
    print("-" * 70)
    labels = [
        ("全A 买入持有（基准）", "all_a_buyhold"),
        ("博主配置@100%（仅选板块）", "blogger_alloc_100pct"),
        ("博主配置+博主立场缩放", "blogger_alloc_plus_blogger_stance"),
        ("博主配置+我们信号缩放", "blogger_alloc_plus_our_signal"),
    ]
    for name, key in labels:
        x = m[key]
        print(f"{name:34s}{x['total']*100:>9.1f}%{x['annualized']*100:>10.1f}%"
              f"{x['sharpe']:>8.2f}{x['mdd']*100:>8.1f}%")
    print("-" * 70)
    print("【增值拆解】")
    print(f"  配置 alpha（配置@100% vs 全A）      总收益 +{va['allocation_alpha_vs_allA_total']*100:.1f}%"
          f"  夏普 {va['allocation_alpha_vs_allA_sharpe']:+.2f}")
    print(f"  仓位 alpha（博主立场 vs 配置@100%）  总收益 {va['position_alpha_blogger_vs_alloc']*100:+.1f}%")
    print(f"  仓位 alpha（我们信号 vs 配置@100%）  总收益 {va['position_alpha_our_vs_alloc']*100:+.1f}%")
    print(f"  择时对比（我们信号 vs 博主立场）      总收益 {va['our_vs_blogger_timing_total']*100:+.1f}%")
    ah = result["alloc_hit_rate"]
    if ah:
        print(f"  配置跑赢全A 的月度胜率：{ah['hit_rate']*100:.0f}%  （{len(ah['monthly'])} 个完整月）")
        for mm, pr, ar, win in ah["monthly"]:
            print(f"    {mm}: 组合 {pr*100:+.1f}%  vs 全A {ar*100:+.1f}%  {'✓' if win else '✗'}")


if __name__ == "__main__":
    # 全 favored（原口径，对照）
    res_all, _ = run(long_term_only=False)
    _print(res_all)
    OUTPUTS_DIR.mkdir(exist_ok=True)
    with (OUTPUTS_DIR / "blogger_backtest_results.json").open("w", encoding="utf-8") as f:
        json.dump(res_all, f, ensure_ascii=False, indent=2, default=str)

    # 中长线口径（剔除阶段性打野）
    res_lt, out_lt = run(long_term_only=True)
    _print(res_lt)
    with (OUTPUTS_DIR / "blogger_backtest_longterm.json").open("w", encoding="utf-8") as f:
        json.dump(res_lt, f, ensure_ascii=False, indent=2, default=str)

    # 对比
    print("\n【全 favored vs 中长线 配置@100% 对比】")
    a = res_all["metrics"]["blogger_alloc_100pct"]
    b = res_lt["metrics"]["blogger_alloc_100pct"]
    print(f"  总收益: 全favored {a['total']*100:+.1f}%  |  中长线 {b['total']*100:+.1f}%"
          f"  (差 {(b['total']-a['total'])*100:+.1f}%)")
    print(f"  夏普:   全favored {a['sharpe']:.2f}  |  中长线 {b['sharpe']:.2f}")
    print(f"  回撤:   全favored {a['mdd']*100:.1f}%  |  中长线 {b['mdd']*100:.1f}%")

    # 绘图（中长线四情境）
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        aa = (1 + out_lt["aa"]).cumprod()
        p100 = (1 + out_lt["port_100"]).cumprod()
        pb = (1 + out_lt["port_blog"]).cumprod()
        po = (1 + out_lt["port_ours"]).cumprod()
        fig, ax = plt.subplots(figsize=(9, 5))
        ax.plot(aa.index, aa.values, label="All-A Buy&Hold", color="#888888", lw=1.6)
        ax.plot(p100.index, p100.values, label="LT Alloc @100%", color="#1f77b4", lw=2.0)
        ax.plot(pb.index, pb.values, label="+ Blogger Stance", color="#d62728", lw=1.6)
        ax.plot(po.index, po.values, label="+ Our Signal", color="#2ca02c", lw=1.6)
        ax.set_title("Blogger Long-Term Mainline Backtest (2026-05 ~ 07-10)")
        ax.set_ylabel("Cumulative Growth")
        ax.legend(fontsize=8, loc="upper left")
        ax.grid(alpha=0.3)
        fig.tight_layout()
        output_path = OUTPUTS_DIR / "blogger_equity_curve_longterm.png"
        fig.savefig(output_path, dpi=130)
        print(f"\n已保存 {output_path.relative_to(PROJECT_ROOT)}")
    except Exception as e:
        print(f"\n绘图跳过: {e}")

    print("\n已保存 outputs/blogger_backtest_results.json / outputs/blogger_backtest_longterm.json")
