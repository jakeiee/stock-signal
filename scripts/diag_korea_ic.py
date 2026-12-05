"""korea_conduit 信号 IC 重测（数据源修复后）。

现状：
- 数据源已切到 中韩半导体ETF(513310) 新浪历史（ak.fund_etf_hist_sina），
  2026-07-13 从坏的东财 KOSPI 切换至今，实测 873 行完整（2022-12-22~2026-07-31）。
- 旧回测 IC = -0.014（弱反向），权重被优化器清零；"53.8% 可用"是因为
  513310 自身 2022-12 才上市，回测期前半段（2020~2022-11）无数据。
- 本脚本用完整 513310 历史重测，确认方向是否仍反向、翻转映射后是否变有效。

IC 口径（与 backtest_engine.per_signal_metrics 对齐）：
  IC = Pearson corr(信号_t, 国证A指未来5日累计收益%)
  另附 Spearman 鲁棒性 + 方向分桶 edge（看多日 vs 看空日未来均值差）

候选信号：
  korea_ret       : 513310 当日涨跌幅（连续，揭示真实方向）
  korea_ret5      : 513310 5日累计涨跌幅（平滑）
  korea_tilt_disc : 系统实际用的离散映射（DEEP_BUY→+0.6 反向低吸逻辑）

以及翻转测试：若 -korea_ret 的 IC 显著 > 原始，说明应翻转映射（与 weakest/accel 同例）。
"""
import sys, os, json
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from market_monitor.backtest_data import BacktestData

HORIZON = 5
START = "2022-12-22"   # 513310 上市日，保证全样本有数据
END = "2026-07-31"

# 内联 _map_korea（与 signals/replay.py 完全一致），避免重加载 replay 链
_MAP_KOREA = {
    "DEEP_BUY": (0.6, 0.6),
    "CAUTION": (0.3, 0.5),
    "BULLISH_BIAS": (0.3, 0.5),
    "NEUTRAL": (0.0, 0.3),
    "WAIT": (0.0, 0.3),
    "LOW_CONFIDENCE": (0.0, 0.3),
    "NO_DATA": (0.0, 0.0),
}

def _korea_signal_today(chg, consec):
    """复刻 analyze_korea_conduit 的离散决策（与 korea_conduit.py 一致）。"""
    if chg > 1.5:
        return "BULLISH_BIAS"
    elif chg < -5.0:
        return "WAIT"
    elif chg < -2.0 and consec >= 3:
        return "CAUTION"
    elif chg < -2.0:
        return "DEEP_BUY"
    else:
        return "NEUTRAL"


def fwd_ret_5d(bd, start, end):
    """国证A指未来5日累计收益(%)，不含当日（避免泄漏）。"""
    r = bd.target_returns(start, end)  # 国证A指日收益(%)
    r = r.dropna()
    s = pd.Series(r.values, index=pd.to_datetime(r.index))
    # cum[i] = 含 i 起的 HORIZON 日累计；shift(-1) → 不含当日，即 i+1..i+5
    cum = (1 + s / 100).rolling(HORIZON).apply(np.prod, raw=True) - 1
    cum = cum.shift(-1) * 100
    return cum.dropna()


def ic_stats(a, b):
    a = np.asarray(a, float)
    b = np.asarray(b, float)
    m = ~(np.isnan(a) | np.isnan(b))
    a, b = a[m], b[m]
    if len(a) < 30:
        return None
    pear = float(np.corrcoef(a, b)[0, 1])
    try:
        from scipy.stats import spearmanr
        spear = float(spearmanr(a, b).correlation)
    except Exception:
        # 备用：基于秩的 Pearson（近似）
        spear = float(np.corrcoef(a.argsort(), b.argsort())[0, 1])
    pos = b[a > 0]
    neg = b[a < 0]
    edge = float(pos.mean() - neg.mean()) if (len(pos) and len(neg)) else float("nan")
    return {"n": int(len(a)), "pearson": pear, "spearman": spear, "edge": edge}


def main():
    bd = BacktestData()
    ko = bd.series("kospi", force=True)
    if ko is None or ko.empty:
        print("FAIL: kospi 源为空（513310 新浪拉取失败）")
        return
    ko = ko.copy()
    if "change_pct" not in ko.columns:
        ko["change_pct"] = (ko["close"].astype(float).pct_change() * 100)
    ko["change_pct"] = ko["change_pct"].fillna(0.0)
    ko = ko[(ko["date"] >= pd.to_datetime(START)) & (ko["date"] <= pd.to_datetime(END))]
    ko = ko.sort_values("date").reset_index(drop=True)
    ko["date"] = pd.to_datetime(ko["date"])

    fwd = fwd_ret_5d(bd, START, END)

    df = pd.DataFrame({"date": ko["date"], "ret": ko["change_pct"].values})
    df = df.merge(fwd.rename("fwd5"), left_on="date", right_index=True, how="left")
    df = df.dropna(subset=["fwd5"]).reset_index(drop=True)
    df["ret5"] = df["ret"].rolling(5).sum()

    # 离散信号序列（系统实际用的）
    consec = 0
    consec_arr = []
    for c in df["ret"].values:
        consec = consec + 1 if c < 0 else 0
        consec_arr.append(consec)
    df["consec"] = consec_arr
    df["sig"] = [_korea_signal_today(c, cc) for c, cc in zip(df["ret"], df["consec"])]
    df["tilt_disc"] = df["sig"].map(lambda s: _MAP_KOREA.get(s, (0.0, 0.3))[0])

    cand = {
        "korea_ret (当日涨跌%)": df["ret"].values,
        "korea_ret5 (5日累计%)": df["ret5"].values,
        "korea_tilt_disc (系统离散映射)": df["tilt_disc"].values,
    }
    fwdv = df["fwd5"].values

    print(f"样本: {len(df)} 交易日, {df['date'].min().date()}~{df['date'].max().date()}")
    print(f"{'候选信号':32s} | {'IC':>7s} {'Spear':>7s} {'edge':>8s} {'n':>6s}  方向")
    results = {}
    for name, sig in cand.items():
        r = ic_stats(sig, fwdv)
        if r:
            direc = "正向" if r["pearson"] > 0 else "反向"
            print(f"{name:32s} | {r['pearson']:+.3f} {r['spearman']:+.3f} {r['edge']:+.2f}% {r['n']:6d}  {direc}")
            results[name] = r

    # 翻转测试
    print("\n翻转测试（若映射方向应翻转，看 -korea_ret）：")
    r_inv = ic_stats(-df["ret"].values, fwdv)
    print(f"  -korea_ret: IC={r_inv['pearson']:+.3f} edge={r_inv['edge']:+.2f}% (n={r_inv['n']})")

    # 按年拆解
    print("\n按自然年 IC (korea_ret 连续)：")
    yr = {}
    for y, g in df.groupby(df["date"].dt.year):
        r = ic_stats(g["ret"].values, g["fwd5"].values)
        if r:
            print(f"  {y}: IC={r['pearson']:+.3f} edge={r['edge']:+.2f}% (n={r['n']})")
            yr[int(y)] = r

    out = {
        "sample_start": str(df["date"].min().date()),
        "sample_end": str(df["date"].max().date()),
        "n": len(df),
        "data_source": "ak.fund_etf_hist_sina(sh513310) 中韩半导体ETF",
        "candidates": results,
        "flip_neg_korea_ret": r_inv,
        "by_year": yr,
    }
    with (ROOT / "data" / "korea_ic_feasibility.json").open("w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("\n→ 结果已写入 data/korea_ic_feasibility.json")


if __name__ == "__main__":
    main()
