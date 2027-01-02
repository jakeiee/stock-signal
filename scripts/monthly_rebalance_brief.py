#!/usr/bin/env python3
"""一键《月末调仓体检单》生成脚本（严格遵循双轨 75/25 终态与低频纪律）。

设计边界（符合 `.codebuddy/rules/04-PROJECT-ARCHITECTURE.md` 与 `02-DATA-SOURCES.md`）：
  - 只编排 `config/` 与 `data_access/`，不直接导入任何第三方行情库或 HTTP 客户端；
  - 缺失数据一律显式标注 `DATA_UNAVAILABLE`，绝不估算或用零值替代；
  - 仅产出只读体检报告与最多 2 笔月度窗口建议，绝不自动修改持仓或连接券商下单。

用法：
    PYTHONPATH=. .venv/bin/python scripts/monthly_rebalance_brief.py
    PYTHONPATH=. .venv/bin/python scripts/monthly_rebalance_brief.py --as-of 2027-01-31 --output outputs/monthly_brief_2027-01-31.md
    PYTHONPATH=. .venv/bin/python scripts/monthly_rebalance_brief.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from data_access.market.fred_macro import fetch_fred_series
from data_access.market.global_public import fetch_sina_dxy
from data_access.market.live_valuation import (
    fetch_csindex_official_valuation,
    fetch_live_index_valuation,
)
from data_access.market.settlement_series import SettlementSeriesProvider
from decision_ops.alert_card import send_webhook_card


DEFAULT_HOLDINGS_PATH = PROJECT_ROOT / "config" / "holdings.json"
DEFAULT_TARGET_PATH = PROJECT_ROOT / "config" / "target_portfolio.json"
DEFAULT_POSITION_CFG_PATH = PROJECT_ROOT / "config" / "position_config.json"


def load_holdings_config(
    holdings_path: Path = DEFAULT_HOLDINGS_PATH,
    *,
    env_json: Optional[str] = None,
) -> Tuple[Dict[str, Any], str]:
    """按优先级加载持仓快照：本地文件 > 环境变量 HOLDINGS_JSON > 空持仓降级模式。"""
    if holdings_path and holdings_path.exists():
        return json.loads(holdings_path.read_text(encoding="utf-8")), "local_file"

    raw_env = env_json if env_json is not None else os.getenv("HOLDINGS_JSON", "")
    raw_env = raw_env.strip()
    if raw_env:
        data = json.loads(raw_env)
        if isinstance(data, dict) and isinstance(data.get("holdings"), list):
            return data, "env_secret"
        raise ValueError("HOLDINGS_JSON 格式无效：必须为包含 holdings 数组的 JSON 对象")

    return {"updated": "N/A", "holdings": []}, "unavailable"


def _rolling_percentile_last(series: pd.Series, window: int = 60, min_periods: int = 24) -> Optional[float]:
    clean = pd.to_numeric(series, errors="coerce").dropna()
    if len(clean) < min_periods:
        return None
    tail = clean.tail(window)
    current = float(tail.iloc[-1])
    return round(float((tail <= current).mean() * 100.0), 1)


def compute_monthly_ma10_status(
    price_df: pd.DataFrame,
    *,
    as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """基于日频不复权价格序列计算最新价、10月均线与趋势状态（无前视）。"""
    if price_df is None or price_df.empty:
        return {"available": False, "error": "DATA_UNAVAILABLE"}
    df = price_df[["date", "value"]].copy()
    df["date"] = pd.to_datetime(df["date"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna().sort_values("date")
    if as_of:
        df = df[df["date"] <= pd.Timestamp(as_of)]
    if df.empty:
        return {"available": False, "error": "DATA_UNAVAILABLE"}

    s = df.set_index("date")["value"]
    latest_px = float(s.iloc[-1])
    latest_dt = str(s.index[-1].date())
    monthly = s.resample("ME").last().dropna()
    ma10 = float(monthly.tail(10).mean()) if len(monthly) >= 10 else None
    ma5 = float(monthly.tail(5).mean()) if len(monthly) >= 5 else None
    dist_ma10_pct = round((latest_px / ma10 - 1.0) * 100.0, 2) if ma10 and ma10 > 0 else None
    above_ma10 = bool(latest_px > ma10) if ma10 is not None else None
    return {
        "available": True,
        "date": latest_dt,
        "price": round(latest_px, 4),
        "ma10m": round(ma10, 4) if ma10 is not None else None,
        "ma5m": round(ma5, 4) if ma5 is not None else None,
        "dist_ma10m_pct": dist_ma10_pct,
        "above_ma10m": above_ma10,
        "months_available": int(len(monthly)),
    }


def compute_csi300_5y_valuation(
    val_df: pd.DataFrame,
    cn10y_df: Optional[pd.DataFrame],
    *,
    as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """计算沪深300 5年(60M)滚动 PB/PE/ERP 分位与 PB+ERP 综合贵度（遵守 R-007）。"""
    if val_df is None or val_df.empty:
        return {"available": False, "error": "DATA_UNAVAILABLE"}
    df = val_df.copy()
    df["date"] = pd.to_datetime(df["date"])
    if as_of:
        df = df[df["date"] <= pd.Timestamp(as_of)]
    if df.empty:
        return {"available": False, "error": "DATA_UNAVAILABLE"}

    m = df.set_index("date").resample("ME").last().dropna(subset=["pe", "pb"], how="all")
    if m.empty:
        return {"available": False, "error": "DATA_UNAVAILABLE"}

    # 计算月频 ERP (%) = 100/PE - CN10Y(%)
    erp_series = pd.Series(np.nan, index=m.index, dtype=float)
    if "erp" in m.columns and m["erp"].notna().sum() >= 24:
        erp_series = pd.to_numeric(m["erp"], errors="coerce")
    elif cn10y_df is not None and not cn10y_df.empty:
        b = cn10y_df[["date", "value"]].copy()
        b["date"] = pd.to_datetime(b["date"])
        if as_of:
            b = b[b["date"] <= pd.Timestamp(as_of)]
        bm = b.set_index("date")["value"].resample("ME").last()
        joined = pd.DataFrame({"pe": pd.to_numeric(m["pe"], errors="coerce"), "cn10y": bm}).dropna()
        if not joined.empty:
            erp_series = (100.0 / joined["pe"]) - joined["cn10y"]

    pe_latest = float(m["pe"].dropna().iloc[-1]) if m["pe"].notna().any() else None
    pb_latest = float(m["pb"].dropna().iloc[-1]) if m["pb"].notna().any() else None
    erp_latest = float(erp_series.dropna().iloc[-1]) if erp_series.notna().any() else None

    pe_r60 = _rolling_percentile_last(m["pe"], 60, 24)
    pb_r60 = _rolling_percentile_last(m["pb"], 60, 24)
    erp_r60 = _rolling_percentile_last(erp_series, 60, 24)
    erp_expv_r60 = round(100.0 - erp_r60, 1) if erp_r60 is not None else None
    pb_erp_expv = (
        round(0.5 * pb_r60 + 0.5 * erp_expv_r60, 1)
        if pb_r60 is not None and erp_expv_r60 is not None
        else None
    )

    if pb_erp_expv is None:
        zone = "DATA_UNAVAILABLE"
    elif pb_erp_expv <= 25.0:
        zone = "低估买区(<=25%)"
    elif pb_erp_expv >= 75.0:
        zone = "高估减仓区(>=75%)"
    else:
        zone = "中性观望带(25%~75%)"

    return {
        "available": True,
        "date": str(df["date"].max().date()),
        "pe": round(pe_latest, 2) if pe_latest is not None else None,
        "pb": round(pb_latest, 2) if pb_latest is not None else None,
        "erp_pct": round(erp_latest, 2) if erp_latest is not None else None,
        "pe_5y_pct": pe_r60,
        "pb_5y_pct": pb_r60,
        "erp_5y_pct": erp_r60,
        "pb_erp_5y_expensiveness": pb_erp_expv,
        "signal_zone": zone,
    }


def classify_bucket(code: str, position_cfg: Dict[str, Any]) -> str:
    caps = position_cfg.get("risk_cluster_caps") or {}
    if code in (caps.get("true_defensive_assets") or ["511360", "511010", "511020"]):
        return "track_1a_fixed_income"
    if code in (caps.get("core_perpetual_equity_assets") or ["510300", "512890", "510880", "513500"]):
        return "track_1b_core_equity"
    return "track_2_satellite"


def build_monthly_brief(
    holdings_cfg: Dict[str, Any],
    target_cfg: Dict[str, Any],
    position_cfg: Dict[str, Any],
    market_data: Dict[str, Any],
    *,
    as_of: str,
) -> Dict[str, Any]:
    """纯确定性体检计算：对比现状 vs 双轨 75/25 终态，输出最多 2 笔月度建议。"""
    obs = target_cfg.get("observation_window") or {}
    obs_start = obs.get("start") or ""
    obs_end = obs.get("end") or ""
    in_observation = bool(obs_start and obs_end and obs_start <= as_of <= obs_end)

    caps = position_cfg.get("risk_cluster_caps") or {}
    hk_codes = set(caps.get("hk_cluster_assets") or ["513180", "159217", "513090"])
    fixed_floor = float(caps.get("true_fixed_income_floor", 0.45))
    sat_max = float(caps.get("satellite_trend_max", 0.25))
    single_max = float(caps.get("single_sector_etf_max", 0.10))
    hk_max = float(caps.get("hk_cluster_max", 0.15))

    holdings = holdings_cfg.get("holdings") or []
    holdings_available = len(holdings) > 0
    total_invested = sum(float(h.get("weight_pct", 0.0)) for h in holdings)
    cash_weight = max(0.0, round(1.0 - total_invested, 4)) if holdings_available else 0.0

    bucket_weights = {
        "track_1a_fixed_income": cash_weight,
        "track_1b_core_equity": 0.0,
        "track_2_satellite": 0.0,
    }
    hk_weight = 0.0
    holding_rows: List[Dict[str, Any]] = []
    breaches: List[str] = []

    etf_trends: Dict[str, Dict[str, Any]] = market_data.get("etf_trends") or {}

    for h in holdings:
        code = str(h["code"])
        w = float(h.get("weight_pct", 0.0))
        cost = float(h.get("diluted_cost", 0.0))
        bucket = classify_bucket(code, position_cfg)
        bucket_weights[bucket] = round(bucket_weights[bucket] + w, 4)
        if code in hk_codes:
            hk_weight = round(hk_weight + w, 4)

        tr = etf_trends.get(code) or {"available": False}
        px = tr.get("price")
        pnl_pct = round((px / cost - 1.0) * 100.0, 2) if px and cost > 0 else None
        status_flags = []
        if bucket == "track_2_satellite" and w > single_max + 1e-6:
            status_flags.append(f"超单标上限({w*100:.1f}%>{single_max*100:.0f}%)")
        if bucket == "track_2_satellite" and tr.get("above_ma10m") is False:
            status_flags.append("破10M均线")
        elif bucket == "track_2_satellite" and tr.get("above_ma10m") is True:
            status_flags.append("站上10M均线")

        holding_rows.append(
            {
                "code": code,
                "name": h.get("name", code),
                "bucket": bucket,
                "weight_pct": round(w * 100.0, 2),
                "diluted_cost": cost,
                "price": px,
                "price_date": tr.get("date"),
                "pnl_pct": pnl_pct,
                "ma10m": tr.get("ma10m"),
                "dist_ma10m_pct": tr.get("dist_ma10m_pct"),
                "above_ma10m": tr.get("above_ma10m"),
                "flags": status_flags,
            }
        )

    if bucket_weights["track_1a_fixed_income"] < fixed_floor:
        breaches.append(
            f"真固收+现金底仓 {bucket_weights['track_1a_fixed_income']*100:.2f}% < {fixed_floor*100:.0f}% 硬下限 → 冻结一切高弹性左侧补仓"
        )
    if bucket_weights["track_2_satellite"] > sat_max:
        breaches.append(
            f"轨道2高弹性卫星 {bucket_weights['track_2_satellite']*100:.2f}% > {sat_max*100:.0f}% 硬上限"
        )
    if hk_weight > hk_max:
        breaches.append(f"港股风险簇 {hk_weight*100:.2f}% > {hk_max*100:.0f}% 硬上限")

    # 估值触发器体检
    csi300_val = market_data.get("csi300_val") or {"available": False}
    h20269_val = market_data.get("h20269_val") or {"available": False}
    macro = market_data.get("macro") or {}

    csi300_buy_triggered = bool(
        csi300_val.get("available")
        and (
            (csi300_val.get("pb_erp_5y_expensiveness") is not None and csi300_val["pb_erp_5y_expensiveness"] <= 25.0)
            or (csi300_val.get("pb") is not None and csi300_val["pb"] <= 1.25)
        )
    )
    h20269_px = (etf_trends.get("512890") or {}).get("price")
    h20269_buy_triggered = bool(
        (h20269_px is not None and h20269_px <= 1.213)
        or (
            h20269_val.get("available")
            and (
                (h20269_val.get("pe2") is not None and h20269_val["pe2"] <= 7.20)
                or (h20269_val.get("dy2") is not None and h20269_val["dy2"] >= 5.10)
            )
        )
    )
    h20269_zone = classify_h20269_zone(h20269_px, h20269_val, h20269_buy_triggered)

    # 生成本月最多 2 笔建议（遵循观察期与真固收下限红线）
    actions: List[str] = []
    forbid_list: List[str] = []

    if bucket_weights["track_1a_fixed_income"] < fixed_floor:
        forbid_list.append("严禁对任何高弹性仓位（机器人/有色/恒科/创新药/港证/创业板）做左侧加仓或摊平")
    if not h20269_buy_triggered:
        forbid_list.append("红利低波(512890)未触及回调买点（<=1.213 或 PE2<=7.20），严禁高位追买")
    if not csi300_buy_triggered:
        forbid_list.append("沪深300(510300)未进入 5Y PB+ERP <=25% 买区，严禁提前抢跑")

    if in_observation:
        actions.append(
            f"【观察期静默（至 {obs_end}）】本月实盘持仓不动（0 笔交易），仅核对飞书告警节奏与 10M 均线变化。"
        )
        actions.append(
            f"【观察期后预备动作】若 {obs_end} 复盘确认启动 Step 1，优先清出近乎平本的 159915 + 压降轻伤超配仓 + 闲置现金 → 停泊 511360 短融建出第一笔 ~20% 真固收底仓。"
        )
    else:
        # 非观察期：优先把真固收补向 45%（按轻伤/站上10M线排序，最多 2 笔）
        candidates_to_trim = sorted(
            [r for r in holding_rows if r["bucket"] == "track_2_satellite" and r["weight_pct"] > single_max * 100],
            key=lambda x: (x["pnl_pct"] if x["pnl_pct"] is not None else -999.0),
            reverse=True,
        )
        exit_codes = {"159915", "513090"}
        for r in holding_rows:
            if r["code"] in exit_codes and (r["pnl_pct"] is not None and r["pnl_pct"] >= -10.0) and len(actions) < 2:
                actions.append(
                    f"【减仓/清仓】清出 {r['code']} {r['name']}（现占 {r['weight_pct']:.2f}%，{_format_pnl_label(r['pnl_pct'])}）→ 资金转入 511360 短融。"
                )
        for r in candidates_to_trim:
            if len(actions) >= 2:
                break
            if r["code"] in exit_codes:
                continue
            if r["above_ma10m"] is True or (r["pnl_pct"] is not None and r["pnl_pct"] >= -15.0):
                actions.append(
                    f"【压降超配】将 {r['code']} {r['name']} 从 {r['weight_pct']:.2f}% 压降至 <=10%~15%（距10M线 {r['dist_ma10m_pct']}%）→ 资金转入 511360 短融。"
                )
        if bucket_weights["track_1a_fixed_income"] >= fixed_floor:
            if h20269_buy_triggered and len(actions) < 2:
                actions.append("【核心建仓】512890 红利低波已触发买点，从 511360 分批转入 5%（目标10%）。")
            if csi300_buy_triggered and len(actions) < 2:
                actions.append("【核心建仓】510300 沪深300已触发低估买点，从 511360 分批转入 5%（目标10%）。")
        if not actions:
            actions.append("【无触发静默】本月无满足条件的低频调仓窗口，保持现状不动（0 笔交易）。")

    return {
        "as_of": as_of,
        "holdings_available": holdings_available,
        "holdings_updated": holdings_cfg.get("updated"),
        "target_spec_id": target_cfg.get("spec_id"),
        "in_observation_window": in_observation,
        "observation_window": {"start": obs_start, "end": obs_end},
        "cash_weight_pct": round(cash_weight * 100.0, 2),
        "buckets": {
            "track_1a_fixed_income": {
                "current_pct": round(bucket_weights["track_1a_fixed_income"] * 100.0, 2),
                "target_pct": 45.0,
                "gap_pct": round((bucket_weights["track_1a_fixed_income"] - 0.45) * 100.0, 2),
            },
            "track_1b_core_equity": {
                "current_pct": round(bucket_weights["track_1b_core_equity"] * 100.0, 2),
                "target_pct": 30.0,
                "gap_pct": round((bucket_weights["track_1b_core_equity"] - 0.30) * 100.0, 2),
            },
            "track_2_satellite": {
                "current_pct": round(bucket_weights["track_2_satellite"] * 100.0, 2),
                "target_pct": 25.0,
                "gap_pct": round((bucket_weights["track_2_satellite"] - 0.25) * 100.0, 2),
            },
            "hk_cluster": {
                "current_pct": round(hk_weight * 100.0, 2),
                "cap_pct": round(hk_max * 100.0, 1),
            },
        },
        "breaches": breaches,
        "holdings": holding_rows,
        "core_buy_monitors": {
            "510300": {
                "price": (etf_trends.get("510300") or {}).get("price"),
                "valuation": csi300_val,
                "signal_zone": csi300_val.get("signal_zone", "DATA_UNAVAILABLE"),
                "buy_rule": "5Y贵度≤25% 或 PB≤1.25",
                "triggered": csi300_buy_triggered,
            },
            "512890": {
                "price": h20269_px,
                "valuation": h20269_val,
                "signal_zone": h20269_zone,
                "buy_rule": "价≤1.213 / PE2≤7.20 / 股息≥5.1%",
                "triggered": h20269_buy_triggered,
            },
            "511360": {"price": (etf_trends.get("511360") or {}).get("price")},
        },
        "macro": macro,
        "actions_max_2": actions[:2],
        "forbid_list": forbid_list,
    }


def render_brief_markdown(brief: Dict[str, Any]) -> str:
    b = brief["buckets"]
    obs = brief["observation_window"]
    lines: List[str] = [
        f"# 月末调仓体检单（截至 {brief['as_of']}）",
        "",
        f"> **终态基准**：`{brief['target_spec_id']}`（75%核心底仓 + 25%月频10M趋势卫星）｜**持仓快照**：`{brief['holdings_updated']}`",
    ]
    if brief["in_observation_window"]:
        lines.append(
            f"> **⚠️ 当前处于 1 个月静默观察期（`{obs['start']} ~ {obs['end']}`）**：本单仅做体检与信号校准，实盘暂不动。"
        )
    lines.append("")

    # 1. 三轨偏离总览
    if brief.get("holdings_available", True):
        lines.extend([
            "## 一、三轨偏离体检（现状 vs 75/25 终态）",
            "",
            "| 轨道 / 风险簇 | 当前占比 | 目标 / 上限 | 偏离度 | 状态 |",
            "|---|---:|---:|---:|---|",
            f"| **轨道 1A · 真固收+现金底仓** | `{b['track_1a_fixed_income']['current_pct']:.2f}%` | `≥ 45.0%` | `{b['track_1a_fixed_income']['gap_pct']:+.2f}%` | {'✅ 达标' if b['track_1a_fixed_income']['gap_pct'] >= 0 else '🔴 严重缺口'} |",
            f"| **轨道 1B · 永续宽基核心** | `{b['track_1b_core_equity']['current_pct']:.2f}%` | `30.0%` | `{b['track_1b_core_equity']['gap_pct']:+.2f}%` | {'✅ 达标' if abs(b['track_1b_core_equity']['gap_pct']) <= 5 else '🟡 待触发建仓'} |",
            f"| **轨道 2 · 高弹性趋势卫星** | `{b['track_2_satellite']['current_pct']:.2f}%` | `≤ 25.0%` | `{b['track_2_satellite']['gap_pct']:+.2f}%` | {'✅ 合规' if b['track_2_satellite']['gap_pct'] <= 0 else '🔴 严重超配'} |",
            f"| **港股风险簇合计** | `{b['hk_cluster']['current_pct']:.2f}%` | `≤ {b['hk_cluster']['cap_pct']:.0f}%` | `{b['hk_cluster']['current_pct'] - b['hk_cluster']['cap_pct']:+.2f}%` | {'✅ 合规' if b['hk_cluster']['current_pct'] <= b['hk_cluster']['cap_pct'] else '🔴 超限'} |",
            "",
        ])

        # 2. 现有持仓 10M 均线体检
        lines.extend([
            "## 二、持仓明细与月频 10M 均线体检",
            "",
            "| 代码 | 名称 | 占比 | 现价 (`日期`) | 摊薄浮盈亏 | 10M均线 | 距10M | 状态标记 |",
            "|---|---|---:|---:|---:|---:|---:|---|",
        ])
        for r in brief["holdings"]:
            px_s = f"{r['price']:.3f} ({r['price_date']})" if r["price"] is not None else "DATA_UNAVAILABLE"
            pnl_s = f"{r['pnl_pct']:+.1f}%" if r["pnl_pct"] is not None else "N/A"
            ma_s = f"{r['ma10m']:.3f}" if r["ma10m"] is not None else "N/A"
            dist_s = f"{r['dist_ma10m_pct']:+.1f}%" if r["dist_ma10m_pct"] is not None else "N/A"
            flags_s = " / ".join(r["flags"]) if r["flags"] else "正常"
            lines.append(f"| `{r['code']}` | {r['name']} | {r['weight_pct']:.2f}% | {px_s} | {pnl_s} | {ma_s} | {dist_s} | {flags_s} |")
        lines.append(f"| `CASH` | 闲置现金 | {brief['cash_weight_pct']:.2f}% | — | — | — | — | 待转入 511360 |")
        lines.append("")
    else:
        lines.extend([
            "## 一、持仓快照状态（云端脱敏降级模式）",
            "",
            "> 未检测到本地 `config/holdings.json` 或云端 Secret `HOLDINGS_JSON`，本次仅输出核心宽基买点与宏观锚体检。在 GitHub Environment `LARK_APP` 新增 `HOLDINGS_JSON` 后即可解锁完整三轨偏离与 10M 均线持仓体检。",
            "",
        ])

    # 3. 永续宽基买点与宏观背景
    c3 = brief["core_buy_monitors"]["510300"]
    c3v = c3["valuation"]
    hd = brief["core_buy_monitors"]["512890"]
    hdv = hd["valuation"]
    mc = brief["macro"]
    lines.extend([
        "## 三、永续宽基估值买点与宏观锚（严格 `R-004` / `R-007` 口径）",
        "",
        f"- **510300 沪深300**：现价 `{c3['price'] or 'DATA_UNAVAILABLE'}` ｜ PE=`{c3v.get('pe')}` PB=`{c3v.get('pb')}` ERP=`{c3v.get('erp_pct')}%` ｜ **5Y `PB+ERP` 贵度=`{c3v.get('pb_erp_5y_expensiveness')}%`**（{c3v.get('signal_zone')}）→ {'🟢 已触发买点' if c3['triggered'] else '⏸️ 未触发'}",
        f"- **512890 红利低波**：现价 `{hd['price'] or 'DATA_UNAVAILABLE'}` ｜ 中证官方调和 **PE2=`{hdv.get('pe2')}`** / **股息率2=`{hdv.get('dy2')}%`**（`{hdv.get('date') or 'N/A'}`，{hd.get('signal_zone', 'N/A')}；买点：`{hd.get('buy_rule', '')}`）→ {'🟢 已触发买点' if hd['triggered'] else '⏸️ 未触发（禁追高）'}",
        f"- **宏观参考锚**：美国 10Y 实际利率 `DFII10={mc.get('dfii10', 'DATA_UNAVAILABLE')}%`（`{mc.get('dfii10_date', 'N/A')}`）｜ 美元指数 `DXY={mc.get('dxy', 'DATA_UNAVAILABLE')}`（`{mc.get('dxy_date', 'N/A')}`）｜ 短融 `511360={brief['core_buy_monitors']['511360']['price']}`",
        "",
    ])

    # 4. 本月行动与禁令
    lines.append("## 四、本月交易指令单（最多 2 笔 + 硬禁令）")
    lines.append("")
    lines.append("### ✅ 本月建议动作")
    for idx, act in enumerate(brief["actions_max_2"], 1):
        lines.append(f"{idx}. {act}")
    lines.append("")
    lines.append("### 🚫 本月绝对禁止动作")
    for item in brief["forbid_list"]:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)


def _format_pnl_label(pnl_pct: Optional[float]) -> str:
    """将浮盈亏百分比转为自然中文（负值显式写作「浮亏」，避免「浮盈 -11.1%」歧义）。"""
    if pnl_pct is None:
        return "N/A"
    if pnl_pct < 0:
        return f"浮亏 {abs(pnl_pct):.1f}%"
    if pnl_pct > 0:
        return f"浮盈 {pnl_pct:.1f}%"
    return "平本 0.0%"


def classify_h20269_zone(
    price: Optional[float],
    h20269_val: Dict[str, Any],
    triggered: bool,
) -> str:
    """为 512890 红利低波计算当前所处估值/价格带（与沪深300中性观望带口径对称）。"""
    if triggered:
        return "低估买区(已触发)"
    pe2 = h20269_val.get("pe2") if h20269_val.get("available") else None
    dy2 = h20269_val.get("dy2") if h20269_val.get("available") else None
    if price is None and pe2 is None and dy2 is None:
        return "DATA_UNAVAILABLE"
    if (pe2 is not None and pe2 >= 8.0) or (dy2 is not None and dy2 < 4.5) or (price is not None and price >= 1.30):
        return "高位禁追区"
    if price is not None and price > 1.213:
        gap_pct = (price / 1.213 - 1.0) * 100.0
        return f"偏高观望带(距买点+{gap_pct:.1f}%)"
    return "偏高观望带"


def _short_etf_name(name: str) -> str:
    """压缩基金简称用于飞书表格单行显示。"""
    text = str(name or "").strip()
    if "ETF" in text:
        text = text.split("ETF", 1)[0]
    text = text.replace("港股通", "港股")
    return text or name


def _compact_flags(flags: List[str]) -> str:
    if not flags:
        return "正常"
    tags: List[str] = []
    for f in flags:
        if "超单标上限" in f:
            tags.append("超限")
        elif "破10M" in f:
            tags.append("破10M")
        elif "不可用" in f:
            tags.append("无行情")
        else:
            tags.append(f)
    return "/".join(tags)


def _feishu_table(
    columns: List[Dict[str, Any]],
    rows: List[Dict[str, str]],
    *,
    row_height: str = "middle",
) -> Dict[str, Any]:
    return {
        "tag": "table",
        "page_size": max(len(rows), 5),
        "row_height": row_height,
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": rows,
    }


def render_feishu_card(brief: Dict[str, Any]) -> Dict[str, Any]:
    """构造飞书原生表格交互卡片（清晰分栏、移动端不乱行，含浮亏自然文案与红利区间标签）。"""
    b = brief["buckets"]
    obs = brief["observation_window"]
    c3 = brief["core_buy_monitors"]["510300"]
    c3v = c3["valuation"]
    hd = brief["core_buy_monitors"]["512890"]
    hdv = hd["valuation"]
    mc = brief["macro"]
    holdings_ok = brief.get("holdings_available", True)

    elements: List[Dict[str, Any]] = []

    top_lines: List[str] = [
        f"**终态基准**：`{brief['target_spec_id']}` ｜ **持仓快照**：`{brief['holdings_updated']}`",
    ]
    if brief["in_observation_window"]:
        top_lines.append(
            f"⚠️ **静默观察期（`{obs['start']} ~ {obs['end']}`）**：仅体检与校准，实盘暂不动。"
        )
    elements.append({"tag": "markdown", "content": "\n".join(top_lines)})

    if holdings_ok:
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "**一、三轨偏离（现状 vs 75/25 终态）**"})
        t1a = b["track_1a_fixed_income"]
        t1b = b["track_1b_core_equity"]
        t2 = b["track_2_satellite"]
        hk = b["hk_cluster"]
        hk_gap = hk["current_pct"] - hk["cap_pct"]
        track_rows = [
            {
                "track": "1A 真固收+现金",
                "current": f"{t1a['current_pct']:.1f}%",
                "target": "≥45%",
                "status": "✅ 达标" if t1a["gap_pct"] >= 0 else f"🔴 缺口 {abs(t1a['gap_pct']):.1f}%",
            },
            {
                "track": "1B 永续宽基",
                "current": f"{t1b['current_pct']:.1f}%",
                "target": "30%",
                "status": "✅ 达标" if abs(t1b["gap_pct"]) <= 5 else f"🟡 待建 {abs(t1b['gap_pct']):.1f}%",
            },
            {
                "track": "2 趋势卫星",
                "current": f"{t2['current_pct']:.1f}%",
                "target": "≤25%",
                "status": "✅ 达标" if t2["gap_pct"] <= 0 else f"🔴 超配 {t2['gap_pct']:.1f}%",
            },
            {
                "track": "港股风险簇",
                "current": f"{hk['current_pct']:.1f}%",
                "target": f"≤{hk['cap_pct']:.0f}%",
                "status": "✅ 达标" if hk_gap <= 0 else f"🔴 超限 {hk_gap:.1f}%",
            },
        ]
        elements.append(
            _feishu_table(
                columns=[
                    {"name": "track", "display_name": "轨道", "width": "auto", "horizontal_align": "left", "data_type": "text"},
                    {"name": "current", "display_name": "当前", "width": "80px", "horizontal_align": "right", "data_type": "text"},
                    {"name": "target", "display_name": "目标", "width": "80px", "horizontal_align": "right", "data_type": "text"},
                    {"name": "status", "display_name": "状态", "width": "145px", "horizontal_align": "left", "data_type": "text"},
                ],
                rows=track_rows,
                row_height="middle",
            )
        )

        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "**二、持仓 10M 均线体检**（单标上限 ≤10%）"})
        holding_rows: List[Dict[str, str]] = []
        for r in brief["holdings"]:
            dist_s = f"{r['dist_ma10m_pct']:+.1f}%" if r["dist_ma10m_pct"] is not None else "N/A"
            holding_rows.append(
                {
                    "asset": f"{r['code']} {_short_etf_name(r['name'])}",
                    "weight": f"{r['weight_pct']:.1f}%",
                    "pnl": _format_pnl_label(r["pnl_pct"]),
                    "ma10": dist_s,
                    "flag": _compact_flags(r["flags"]),
                }
            )
        holding_rows.append(
            {
                "asset": "CASH 闲置现金",
                "weight": f"{brief['cash_weight_pct']:.1f}%",
                "pnl": "—",
                "ma10": "—",
                "flag": "待转511360",
            }
        )
        elements.append(
            _feishu_table(
                columns=[
                    {"name": "asset", "display_name": "标的", "width": "auto", "horizontal_align": "left", "data_type": "text"},
                    {"name": "weight", "display_name": "占比", "width": "80px", "horizontal_align": "right", "data_type": "text"},
                    {"name": "pnl", "display_name": "盈亏", "width": "100px", "horizontal_align": "right", "data_type": "text"},
                    {"name": "ma10", "display_name": "距10M", "width": "85px", "horizontal_align": "right", "data_type": "text"},
                    {"name": "flag", "display_name": "状态", "width": "105px", "horizontal_align": "left", "data_type": "text"},
                ],
                rows=holding_rows,
                row_height="middle",
            )
        )
    else:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "markdown",
                "content": (
                    "**一、持仓快照（云端脱敏模式）**\n"
                    "- 未配置 `HOLDINGS_JSON` Secret，本次仅推送核心宽基买点与宏观锚体检；"
                    "在 GitHub `LARK_APP` 添加 `HOLDINGS_JSON` 即可解锁完整持仓偏离与 10M 均线明细。"
                ),
            }
        )

    sec_buy = "三" if holdings_ok else "二"
    sec_act = "四" if holdings_ok else "三"

    elements.append({"tag": "hr"})
    elements.append({"tag": "markdown", "content": f"**{sec_buy}、永续宽基买点与宏观锚（R-004 / R-007）**"})
    c3_val_str = f"{c3['price'] or 'N/A'}｜贵度 {c3v.get('pb_erp_5y_expensiveness')}%"
    hd_val_str = f"{hd['price'] or 'N/A'}｜PE2={hdv.get('pe2')} / 股息{hdv.get('dy2')}%"
    buy_rows = [
        {
            "asset": "510300 沪深300",
            "metric": c3_val_str,
            "zone": str(c3.get("signal_zone") or c3v.get("signal_zone") or "N/A"),
            "rule": f"{'🟢触发' if c3['triggered'] else '⏸️观望'}（{c3.get('buy_rule', '贵度≤25%')}）",
        },
        {
            "asset": "512890 红利低波",
            "metric": hd_val_str,
            "zone": str(hd.get("signal_zone") or "N/A"),
            "rule": f"{'🟢触发' if hd['triggered'] else '⏸️观望'}（{hd.get('buy_rule', 'PE2≤7.20')}）",
        },
    ]
    elements.append(
        _feishu_table(
            columns=[
                {"name": "asset", "display_name": "标的", "width": "125px", "horizontal_align": "left", "data_type": "text"},
                {"name": "metric", "display_name": "现价 / 估值", "width": "auto", "horizontal_align": "left", "data_type": "text"},
                {"name": "zone", "display_name": "当前位置", "width": "auto", "horizontal_align": "left", "data_type": "text"},
                {"name": "rule", "display_name": "状态与买点", "width": "auto", "horizontal_align": "left", "data_type": "text"},
            ],
            rows=buy_rows,
            row_height="middle",
        )
    )
    elements.append(
        {
            "tag": "markdown",
            "content": (
                f"**宏观参考**：美10Y实利率 `DFII10={mc.get('dfii10', 'N/A')}%`（成长估值折现锚）｜"
                f"美元 `DXY={mc.get('dxy', 'N/A')}`（港股压制锚）｜"
                f"短融 `511360={brief['core_buy_monitors']['511360']['price']}`（现金停泊价）"
            ),
        }
    )

    elements.append({"tag": "hr"})
    act_lines: List[str] = [f"**{sec_act}、本月指令与红线（最多 2 笔）**"]
    for idx, act in enumerate(brief["actions_max_2"], 1):
        act_lines.append(f"{idx}. {act}")
    act_lines.append("")
    act_lines.append("**🚫 本月禁止**")
    for item in brief["forbid_list"]:
        act_lines.append(f"- {item}")
    elements.append({"tag": "markdown", "content": "\n".join(act_lines)})

    if not holdings_ok:
        template = "blue"
    elif brief["in_observation_window"] or brief["breaches"]:
        template = "orange"
    else:
        template = "green"

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"📋 月末调仓体检单 | {brief['as_of']}"},
                "template": template,
            },
            "elements": elements,
        },
    }


def push_monthly_brief_feishu(
    brief: Dict[str, Any],
    *,
    webhook_url: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """将月末调仓体检单作为飞书交互卡片推送到 FEISHU_WEBHOOK。"""
    card = render_feishu_card(brief)
    return send_webhook_card(card, webhook_url=webhook_url, dry_run=dry_run)


def collect_live_market_data(
    holdings_cfg: Dict[str, Any],
    *,
    as_of: str,
) -> Dict[str, Any]:
    """仅经 `data_access/` 拉取全部实时体检所需数据。"""
    sp = SettlementSeriesProvider()
    codes = {str(h["code"]) for h in (holdings_cfg.get("holdings") or [])}
    codes.update({"511360", "510300", "512890"})

    etf_trends: Dict[str, Dict[str, Any]] = {}
    for code in sorted(codes):
        res = sp.load_series(f"etf:{code}", adjust="none")
        if res.available:
            etf_trends[code] = compute_monthly_ma10_status(res["df"], as_of=as_of)
        else:
            etf_trends[code] = {"available": False, "error": res.error or "DATA_UNAVAILABLE"}

    # 沪深 300 5Y 滚动估值（蛋卷实时主源 → Choice 备用）
    v300 = fetch_live_index_valuation("H00300.CSI")
    cn10y = sp.load_series("macro:CN10Y")
    csi300_val = (
        compute_csi300_5y_valuation(v300["df"], cn10y["df"] if cn10y.available else None, as_of=as_of)
        if v300.available
        else {"available": False, "error": v300.error or "DATA_UNAVAILABLE"}
    )

    # 红利低波中证官方调和 PE2 / DY2
    vh = fetch_csindex_official_valuation("H30269")
    if vh.available:
        dfh = vh["df"]
        h20269_val = {
            "available": True,
            "date": vh.data_date,
            "pe1": round(float(dfh["pe1"].dropna().iloc[-1]), 2) if dfh["pe1"].notna().any() else None,
            "pe2": round(float(dfh["pe2"].dropna().iloc[-1]), 2) if dfh["pe2"].notna().any() else None,
            "dy2": round(float(dfh["dividend_yield2"].dropna().iloc[-1]), 2)
            if dfh["dividend_yield2"].notna().any()
            else None,
        }
    else:
        h20269_val = {"available": False, "error": vh.error or "DATA_UNAVAILABLE"}

    # 宏观参考锚（FRED 实际利率 + 新浪 DXY）
    dfii = fetch_fred_series("DFII10")
    dxy = fetch_sina_dxy()
    macro = {
        "dfii10": round(float(dfii["latest"]), 2) if dfii.available else "DATA_UNAVAILABLE",
        "dfii10_date": dfii.data_date if dfii.available else "N/A",
        "dxy": round(float(dxy["price"]), 2) if dxy.available else "DATA_UNAVAILABLE",
        "dxy_date": dxy.data_date if dxy.available else "N/A",
    }

    return {
        "etf_trends": etf_trends,
        "csi300_val": csi300_val,
        "h20269_val": h20269_val,
        "macro": macro,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="一键生成双轨 75/25 月末调仓体检单")
    parser.add_argument("--as-of", default=date.today().isoformat(), help="体检基准日 YYYY-MM-DD")
    parser.add_argument("--holdings", type=Path, default=DEFAULT_HOLDINGS_PATH)
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET_PATH)
    parser.add_argument("--position-config", type=Path, default=DEFAULT_POSITION_CFG_PATH)
    parser.add_argument("--output", type=Path, default=None, help="保存 Markdown 报告路径")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式")
    parser.add_argument("--push-feishu", action="store_true", help="通过 FEISHU_WEBHOOK 推送飞书交互卡片")
    parser.add_argument("--dry-run", action="store_true", help="干跑模式（构造卡片但不实际发 HTTP 请求）")
    args = parser.parse_args(argv)

    holdings_cfg, holdings_source = load_holdings_config(args.holdings)
    target_cfg = json.loads(args.target.read_text(encoding="utf-8"))
    position_cfg = json.loads(args.position_config.read_text(encoding="utf-8"))

    market_data = collect_live_market_data(holdings_cfg, as_of=args.as_of)
    brief = build_monthly_brief(holdings_cfg, target_cfg, position_cfg, market_data, as_of=args.as_of)
    brief["holdings_source"] = holdings_source

    push_result: Optional[Dict[str, Any]] = None
    if args.push_feishu:
        push_result = push_monthly_brief_feishu(brief, dry_run=args.dry_run)
        brief["feishu_push"] = push_result

    if args.json:
        text = json.dumps(brief, ensure_ascii=False, indent=2)
    else:
        text = render_brief_markdown(brief)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")

    print(text)
    if push_result is not None:
        print(f"\n[feishu_push] {json.dumps(push_result, ensure_ascii=False)}", file=sys.stderr)
        if not args.dry_run and not push_result.get("sent"):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
