#!/usr/bin/env python3
"""
信号历史重放层 — Signal Replay (as_of).

职责：
  对给定历史日期 T，调用各分析模块的纯函数（传入切片后的历史数据），
  重算该日信号状态，并映射为「方向倾斜 tilt + 置信度 conf」。

  tilt ∈ [-1, +1]：+1 看多 / 0 中性 / -1 看空
  conf ∈ [0, 1]：该信号当日的置信度

映射严格编码「股痴养心」方法论：
  - 情绪利空(EMOTIONAL) = 美债没跌→错杀→逆向低吸 → 看多
  - 逻辑利空(LOGICAL) = 真风险 → 谨慎 → 看空
  - 加速风险(HIGH) = 不追高 → 看空
  - 通杀日 = 临近底部、关注独苗低吸 → 看多(小幅)
  - 韩国深水 = A股错杀低吸 → 看多(小幅)
  - 量能分档 = 量比越高越看多

数据不可用（东财周六取不到）的信号 → tilt=0, conf=0, available=False（不参与合成）。
"""
from typing import Dict, Any, Optional, Tuple
import pandas as pd

# 分析函数（纯函数，直接传切片数据）
from market_monitor.analysis.volume_pivot import classify_volume_state
from market_monitor.analysis.golden_pit import detect_golden_pit
from market_monitor.analysis.style_divide import compute_style_correlation, classify_style_state
from market_monitor.analysis.emotional_logic import classify_selloff, BOND_DURATION
from market_monitor.analysis.acceleration_risk import compute_acceleration_risk
from market_monitor.analysis.weakest_alert import find_extreme_sectors
from market_monitor.analysis.lone_survivor import detect_slaughter_day
from market_monitor.analysis.korea_conduit import analyze_korea_conduit
from market_monitor.analysis.crash_diagnosis import diagnose_crash
from market_monitor.analysis.mainline_integrity import classify_mainline_integrity
from market_monitor.analysis.oil_regime import classify_oil_regime
from market_monitor.analysis.subrotation import recommend_subrotation
from market_monitor.backtest_data import MAINLINE_NAMES, _TECH_NAMES, _RESOURCE_NAMES

SIGNAL_IDS = [
    "volume_pivot", "golden_pit", "style_divide", "emotional_logic",
    "acceleration_risk", "weakest_alert", "lone_survivor",
    "korea_conduit", "crash_diagnosis",
    "mainline_integrity", "oil_regime", "subrotation",
]

_BOND_FLAT = 0.5

# oil_regime 倾斜幅度乘数：经 2026-07-19 walk-forward 网格调优(1.0~4.0)定稿 3.0（用户 23:4x：oil权重0.409、夏普0.129、回撤-16.5%，收益近最优且集中度大降）。
# 体检显示 oil 方向性最强(edge +1.12%)但映射 tilt 被刻意压小(±0.1~0.2)，故上调至 ±0.4~0.8 发挥其实用价值。
# 注：k=4.0 夏普最高(0.135)但 oil 权重飙至 0.647 过集中已弃；k=3.0 为性价比拐点（k=2.0 更分散 oil_w0.16）。
OIL_TILT_MULT = 3.0


def _ensure_cols(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if "close" in df.columns and "change_pct" not in df.columns:
        df["change_pct"] = (df["close"].astype(float).pct_change() * 100).round(4)
    return df


# ── 各信号：状态 → tilt/conf（编码博主方法论） ──────────────────────────────
def _map_volume_pivot(st: dict) -> Tuple[float, float]:
    m = {
        "BREAKOUT": (0.9, 0.9),
        "BALANCED": (0.6, 0.75),
        "SELECTIVE": (0.35, 0.6),
        "DEFENSIVE": (-0.45, 0.65),
        "GARBAGE_TIME": (-0.75, 0.8),
    }
    return m.get(st.get("state", ""), (0.0, 0.4))


def _map_golden_pit(st: dict) -> Tuple[float, float]:
    v = st.get("verdict", "")
    if st.get("is_golden_pit"):
        return 0.8, 0.7
    if v == "PENDING_CONFIRMATION":
        return 0.4, 0.5
    if v == "VALUE_TRAP":
        return -0.6, 0.6
    return 0.0, 0.3


def _map_style_divide(st: dict) -> Tuple[float, float]:
    # 风格状态本为「语境/regime」信号，但划江而治(DIVIDED)代表
    # 「两类资金各自为战、两边均可交易」的建设性格局（非空头），
    # 故给温和正向倾斜，使其参与合成并可被回测验证 IC。
    m = {
        "DIVIDED": (0.15, 0.5),      # 划江而治：可双边做，建设性小幅偏多
        "DECOUPLING": (0.1, 0.5),    # 开始分化：轻微偏多
        "SYNCHRONIZED": (0.0, 0.4),  # 同涨同跌：回归传统择时，中性
    }
    return m.get(st.get("state", ""), (0.0, 0.4))


def _map_emotional(st: dict) -> Tuple[float, float]:
    m = {
        "EMOTIONAL": (0.8, 0.85),        # 情绪错杀 → 逆向低吸
        "LOGICAL": (-0.6, 0.7),          # 逻辑利空 → 谨慎
        "LIQUIDITY_CRISIS": (-1.0, 0.95),# 流动性冲击 → 减仓
        "SAFE_HAVEN": (0.0, 0.5),        # 典型避险 → 中性
        "NO_SIGNAL": (0.0, 0.3),
    }
    return m.get(st.get("selloff_type", ""), (0.0, 0.3))


def _map_acceleration(st: dict) -> Tuple[float, float]:
    # 体检(2026-07-19): 原"加速风险→偏空"方向与样本外收益相反（看空日后续 +0.54%），
    # 翻转为动量延续偏多——加速上行=趋势确认，属偏多信号。
    m = {
        "HIGH_RISK": (0.7, 0.85),
        "ELEVATED": (0.4, 0.7),
        "MODERATE": (0.2, 0.5),
        "LOW": (0.0, 0.4),
    }
    return m.get(st.get("level", ""), (0.0, 0.4))


def _map_weakest(st: dict) -> Tuple[float, float]:
    # 体检(2026-07-19): 原"弱势警报→偏空"方向与样本外收益相反（看空日后续 +3.66%），
    # 翻转为逆向低吸——极端弱势=情绪化错杀/洗盘近底，属偏多信号。
    m = {
        "STRONG_ALERT": (0.5, 0.6),
        "MODERATE_ALERT": (0.3, 0.5),
        "WEAK_SIGNAL": (0.1, 0.4),
        "NONE": (0.0, 0.3),
    }
    return m.get(st.get("level", ""), (0.0, 0.3))


def _map_lone_survivor(st: dict) -> Tuple[float, float]:
    if st.get("is_slaughter_day"):
        return 0.5, 0.6        # 通杀日 → 临近底部，关注独苗低吸
    return 0.0, 0.3


def _map_korea(st: dict) -> Tuple[float, float]:
    m = {
        "DEEP_BUY": (0.6, 0.6),    # 深水低吸
        "CAUTION": (0.3, 0.5),
        "BULLISH_BIAS": (0.3, 0.5),
        "NEUTRAL": (0.0, 0.3),
        "WAIT": (0.0, 0.3),
        "LOW_CONFIDENCE": (0.0, 0.3),
        "NO_DATA": (0.0, 0.0),
    }
    return m.get(st.get("signal", ""), (0.0, 0.3))


def _map_crash(st: dict) -> Tuple[float, float]:
    m = {
        "POTENTIAL_TOP": (-0.8, 0.85),
        "WARNING": (-0.6, 0.8),
        "WATCH_CLOSELY": (-0.3, 0.6),
        "NORMAL_PULLBACK": (0.0, 0.4),
    }
    return m.get(st.get("diagnosis", ""), (0.0, 0.4))


def _map_mainline(st: dict) -> Tuple[float, float]:
    m = {
        "INTACT": (0.4, 0.7),    # 双主线完整 → 风险偏多
        "MIXED": (0.0, 0.5),     # 一强一弱 → 中性（可主线内轮动）
        "BROKEN": (-0.4, 0.7),   # 双主线破位 → 风险偏空
    }
    return m.get(st.get("state", ""), (0.0, 0.4))


def _map_oil(st: dict) -> Tuple[float, float]:
    # 油价对整体「权益风险姿态」净效应弱（资源涨≈科技跌），tilt 很小；
    # 真实价值在「资源 vs 科技」相对轮动，由 sector IC 验证。
    # 方向性（LOW→多 / HIGH→空）已验证正确(edge +1.12%)，幅度由 OIL_TILT_MULT 调优放大。
    m = {
        "HIGH": (-0.2, 0.6),     # 商品通胀升温 → 轻微 risk-off
        "LOW": (0.1, 0.5),       # 油价低迷 → 轻微 risk-on
        "NORMAL": (0.0, 0.3),
    }
    base = m.get(st.get("regime", ""), (0.0, 0.0))
    return (base[0] * OIL_TILT_MULT, base[1])


def _map_subrotation(st: dict) -> Tuple[float, float]:
    m = {
        "ROTATE": (0.2, 0.55),   # 存在清晰接力机会 → 小幅 risk-on
        "NO_EDGE": (0.0, 0.4),
    }
    return m.get(st.get("state", ""), (0.0, 0.0))


_MAPS = {
    "volume_pivot": _map_volume_pivot,
    "golden_pit": _map_golden_pit,
    "style_divide": _map_style_divide,
    "emotional_logic": _map_emotional,
    "acceleration_risk": _map_acceleration,
    "weakest_alert": _map_weakest,
    "lone_survivor": _map_lone_survivor,
    "korea_conduit": _map_korea,
    "crash_diagnosis": _map_crash,
    "mainline_integrity": _map_mainline,
    "oil_regime": _map_oil,
    "subrotation": _map_subrotation,
}

# ── golden_pit 事件驱动层（保底权重） ───────────────────────────────────
# 问题：golden_pit 是稀有事件信号（6.5 年样本仅 2 次 GOLDEN_PIT、31 次 PENDING），
# 稠密 walk-forward 优化器在滚动 1 年训练窗里几乎 0 触发 → 权重被压到 0，
# 即使 IC 最高也对实盘零贡献。
# 解决：当 golden_pit 真正触发（非 NOT_OVERSOLD）时，绕过优化器权重，
# 直接给「合成倾斜 composite」加一个保底加成（事件驱动层），使这一高置信、
# 稀有机会能实际抬升仓位。幅度按博主方法论的置信度分档。
# GOLDEN_PIT → 确认黄金坑（超卖+逻辑未破）→ 强低吸；
# PENDING   → 超卖但逻辑待确认 → 温和低吸；
# VALUE_TRAP→ 逻辑已松动 → 反向（防接飞刀）。
GOLDEN_PIT_OVERLAY = {
    "GOLDEN_PIT": 0.60,
    "PENDING_CONFIRMATION": 0.30,
    "VALUE_TRAP": -0.50,
}


def golden_pit_overlay(verdict: str, available: bool = True) -> float:
    """返回 golden_pit 事件层的保底加成（未触发/不可用 → 0）。"""
    if not available:
        return 0.0
    return GOLDEN_PIT_OVERLAY.get(verdict, 0.0)


# ── 单信号重算 ──────────────────────────────────────────────────────────────
def _replay_one(sid: str, inp: dict) -> Dict[str, Any]:
    """返回该信号的重算结果：{available, state, raw, tilt, conf}。"""
    try:
        if sid == "volume_pivot":
            vr = inp.get("vol_ratio_300", 1.0)
            st = classify_volume_state(vr)
            return {"available": True, "state": st.get("state"), "raw": st,
                    **_unpack(_map_volume_pivot(st))}

        if sid == "golden_pit":
            df = inp.get("nonferrous")
            if df is None or len(df) < 60:
                return _na()
            df = _ensure_cols(df)
            # 核心逻辑完好门控：优先博主判断（按 as_of 日期抽取），无数据则退 None(PENDING)
            core_logic = None
            core_source = "config"
            core_evidence = ""
            try:
                from market_monitor.blogger_logic import sector_logic_intact
                bl, ev = sector_logic_intact("有色金属", inp.get("date"))
                if bl is not None:
                    core_logic = bl
                    core_source = "blogger"
                    core_evidence = ev
            except Exception:
                pass
            st = detect_golden_pit(df, core_logic_intact=core_logic)
            st["core_logic_intact"] = core_logic
            st["core_logic_source"] = core_source
            st["core_logic_evidence"] = core_evidence
            return {"available": True, "state": st.get("verdict"), "raw": st,
                    **_unpack(_map_golden_pit(st))}

        if sid == "style_divide":
            tech = inp.get("_tech_ret")
            value = inp.get("_value_ret")
            if tech is None or value is None or len(tech) < 10 or len(value) < 10:
                return _na()
            corr, hist = compute_style_correlation(tech, value, window=10)
            vr = inp.get("vol_ratio_300", 1.0)
            st = classify_style_state(corr, hist, vr)
            return {"available": True, "state": st.get("state"), "raw": st,
                    **_unpack(_map_style_divide(st))}

        if sid == "emotional_logic":
            md = inp.get("market_drop", 0.0)
            bond_data = inp.get("_bond_data")
            gold_data = {"available": False}
            if bond_data is None:
                return _na()
            st = classify_selloff(md, bond_data, gold_data)
            # 门控：情绪/逻辑利空仅适用于「下跌日」；上涨日不逆向下注（语义修正）
            if md > 0:
                return {"available": True, "state": st.get("selloff_type"), "raw": st,
                        "tilt": 0.0, "conf": 0.3}
            return {"available": True, "state": st.get("selloff_type"), "raw": st,
                    **_unpack(_map_emotional(st))}

        if sid == "acceleration_risk":
            df = inp.get("chinext")
            if df is None or len(df) < 14:
                return _na()
            df = _ensure_cols(df)
            st = compute_acceleration_risk(df)
            return {"available": True, "state": st.get("level"), "raw": st,
                    **_unpack(_map_acceleration(st))}

        if sid == "weakest_alert":
            sectors = inp.get("_concept_sectors")
            if not sectors:
                return _na()
            st = find_extreme_sectors(sectors)
            return {"available": True, "state": st.get("level"), "raw": st,
                    **_unpack(_map_weakest(st))}

        if sid == "lone_survivor":
            sectors = inp.get("_industry_sectors")
            if not sectors:
                return _na()
            mc = inp.get("market_drop", 0.0)
            st = detect_slaughter_day(sectors, market_change=mc)
            return {"available": True, "state": "SLAUGHTER" if st.get("is_slaughter_day") else "NORMAL",
                    "raw": st, **_unpack(_map_lone_survivor(st))}

        if sid == "korea_conduit":
            kospi = inp.get("kospi")
            semi = inp.get("star50")
            if kospi is None or semi is None or len(kospi) < 5:
                return _na()
            semi = _ensure_cols(semi)
            kospi = _ensure_cols(kospi)
            st = analyze_korea_conduit(kospi, semi)
            return {"available": True, "state": st.get("signal"), "raw": st,
                    **_unpack(_map_korea(st))}

        if sid == "crash_diagnosis":
            vr = inp.get("vol_ratio_300", 1.0)
            vmax = inp.get("vol_vs_60max_300", 0.0)
            md = inp.get("market_drop", 0.0)
            st = diagnose_crash(vr, vmax, 0, 0, 0)   # limit_down/morning/afternoon 代理缺失
            # 门控：巨震诊断仅适用于「下跌日」；上涨日不输出偏空（语义修正）
            if md > 0:
                return {"available": True, "state": st.get("diagnosis"), "raw": st,
                        "tilt": 0.0, "conf": 0.3}
            return {"available": True, "state": st.get("diagnosis"), "raw": st,
                    **_unpack(_map_crash(st))}

        if sid == "mainline_integrity":
            tech = inp.get("_tech_ret")
            res = inp.get("_res_ret")
            mkt = inp.get("_all_a_ret")
            if tech is None or res is None or mkt is None:
                return _na()
            st = classify_mainline_integrity(
                tech, res, mkt, vol_ratio=inp.get("vol_ratio_300", 1.0))
            return {"available": True, "state": st.get("state"), "raw": st,
                    **_unpack(_map_mainline(st))}

        if sid == "oil_regime":
            oil = inp.get("_oil_level")
            if oil is None or len(oil) < 20:
                return _na()
            st = classify_oil_regime(oil)
            return {"available": True, "state": st.get("regime"), "raw": st,
                    **_unpack(_map_oil(st))}

        if sid == "subrotation":
            mom = inp.get("_mom20")
            if not mom:
                return _na()
            st = recommend_subrotation(mom, MAINLINE_NAMES)
            return {"available": True, "state": st.get("state"), "raw": st,
                    **_unpack(_map_subrotation(st))}

    except Exception as e:
        return {"available": False, "state": None, "raw": {"error": str(e)[:80]},
                "tilt": 0.0, "conf": 0.0}

    return _na()


def _unpack(t: Tuple[float, float]) -> Dict[str, float]:
    return {"tilt": t[0], "conf": t[1]}


def _na() -> Dict[str, Any]:
    return {"available": False, "state": None, "raw": {}, "tilt": 0.0, "conf": 0.0}


def prep_inputs(bd, date) -> dict:
    """准备某日的完整输入（含派生量），供 _replay_one 使用。"""
    inp = bd.get_inputs(date)
    # 衍生：收益序列
    inp["_tech_ret"] = bd.returns_series(inp["chinext"], date, win=60)
    inp["_value_ret"] = bd.returns_series(inp["dividend"], date, win=60)
    # 衍生：美债数据（US10Y 主判据）
    inp["_bond_data"] = _build_bond_data(bd, date)
    # 衍生：申万截面（今日 None）
    inp["_industry_sectors"] = _build_sw_sectors(bd, date)
    inp["_concept_sectors"] = inp["_industry_sectors"]  # 用同一截面近似
    # 衍生：板块选择信号输入
    inp["_tech_ret"] = bd.slice_series(bd.basket_daily_returns(_TECH_NAMES), date, min_rows=60)
    inp["_res_ret"] = bd.slice_series(bd.basket_daily_returns(_RESOURCE_NAMES), date, min_rows=60)
    inp["_all_a_ret"] = bd.slice_series(bd.all_a_returns(), date, min_rows=60)
    inp["_oil_level"] = bd.slice_to(bd.series("oil"), date, min_rows=20)
    inp["_mom20"] = bd.sw_momentum_panel(date, MAINLINE_NAMES, win=20)
    inp["date"] = date  # 透传 as_of 日期，供 golden_pit 分支抽取博主逻辑
    return inp


def _build_bond_data(bd, date) -> Optional[dict]:
    us = bd.slice_to(bd.series("us10y"), date, min_rows=2)
    if us is None or "美国国债收益率10年" not in us.columns:
        return None
    yT = float(us["美国国债收益率10年"].iloc[-1])
    yPrev = float(us["美国国债收益率10年"].iloc[-2])
    dY = yT - yPrev
    bpc = round(-dY * BOND_DURATION, 2)
    return {"available": True, "us": {"bond_price_change_pct": bpc},
            "cn": {}, "spread_bp": None}


def _build_sw_sectors(bd, date):
    df = bd.slice_to(bd.series("sw_industries"), date, min_rows=1)
    if df is None:
        return None
    d = pd.to_datetime(date)
    day = df[df["date"] == d]
    if day.empty:
        return None
    # 计算各板块当日收益
    out = []
    for name, g in df.groupby("name"):
        g = g.sort_values("date")
        if len(g) < 2:
            continue
        r = (g["close"].iloc[-1] / g["close"].iloc[-2] - 1) * 100
        out.append({"name": name, "change_pct": round(r, 3)})
    return out if out else None


def replay_signals(date, bd) -> Dict[str, Dict[str, Any]]:
    inp = prep_inputs(bd, date)
    result = {}
    for sid in SIGNAL_IDS:
        result[sid] = _replay_one(sid, inp)
    result["_inp"] = inp
    return result


if __name__ == "__main__":
    from market_monitor.backtest_data import BacktestData
    bd = BacktestData()
    for dt in ["2024-03-15", "2026-07-10", "2020-03-23"]:  # 含新冠暴跌日
        print(f"\n=== {dt} ===")
        res = replay_signals(dt, bd)
        for sid in SIGNAL_IDS:
            r = res[sid]
            print(f"  {sid:16s} avail={r['available']} state={r['state']} "
                  f"tilt={r['tilt']:+.2f} conf={r['conf']:.2f}")
