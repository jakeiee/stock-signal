#!/usr/bin/env python3
"""数据源健康检查 —— 探测注册表各指标的运行期可用性。

背景：`data_access/source_registry.py` 提供静态元数据校验（状态、优先级、
覆盖范围是否自洽），但无法发现「注册表标 active、实际接口已失效」的情况。
2026-12-06 核查正是靠人工逐个实测才发现 Wind 结构变更、统计局 403、
北向资金停止披露等问题。本脚本把该核查自动化。

用法：
    # 探测全部指标（联网，约 1-2 分钟）
    PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck

    # 只看注册表静态状态，不联网
    PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck --offline

    # 只探测指定指标
    PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck -m cn_10y -m hsi_valuation

    # 输出 JSON 供 CI 消费
    PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck --json

退出码：
    0  全部指标可用
    1  存在指标与注册表状态不一致（需人工更新注册表或修复数据源）
    2  存在不可用指标但均已在 UNAVAILABLE_METRICS 登记（预期内）

注意：本脚本只做探测与报告，不修改注册表、不写任何数据文件。
状态变更必须由人工确认后更新 `verified_at` 与 `status`。
"""

from __future__ import annotations

import argparse
import json
import sys
import warnings
from typing import Callable, Dict, List, Optional, Tuple

warnings.filterwarnings("ignore")

from data_access.source_registry import (
    SourceStatus,
    UNAVAILABLE_METRICS,
    all_metrics,
    get_sources_for,
    sources_by_category,
)


# ── 探测实现 ──────────────────────────────────────────────────────────────────
# 每个指标对应一个无参探测函数，返回 (ok, detail)。
# 探测只验证「能否取到数据」，不做业务判断，不落盘。

def _probe_cn_10y() -> Tuple[bool, str]:
    from data_access.dividend import bond
    value, date_str = bond.fetch()
    if date_str == "fallback":
        return False, f"降级到保底值 {value}%"
    return True, f"{value}% @ {date_str}"


def _probe_market_turnover() -> Tuple[bool, str]:
    from data_access.market import capital
    r = capital.fetch_turnover()
    data = r.get("data") or {}
    if not data.get("turnover"):
        return False, r.get("error") or "无成交额"
    return True, f"{data['turnover']} 亿 @ {data.get('date')}"


def _probe_index_daily() -> Tuple[bool, str]:
    from data_access.market.market_index import get_index_daily
    r = get_index_daily("sh000300", days=5)
    if not r.available or r.payload.get("df") is None or r.payload["df"].empty:
        return False, r.error or "无数据"
    return True, f"{len(r.payload['df'])} 行 @ {r.data_date} ({r.source})"


def _probe_margin_balance() -> Tuple[bool, str]:
    from data_access.market import capital
    r = capital.fetch_margin()
    data = r.get("data") or {}
    if not data.get("total_bal"):
        return False, r.get("error") or "无两融余额"
    return True, f"{data['total_bal']:.0f} 亿 @ {data.get('date')}"


def _probe_new_accounts() -> Tuple[bool, str]:
    from data_access.market import capital
    r = capital.fetch_new_accounts()
    data = r.get("data") or {}
    if not data.get("new_accounts"):
        return False, r.get("error") or "无开户数据"
    return True, f"{data['new_accounts']} 万户 @ {data.get('period')}"


def _probe_etf_realtime() -> Tuple[bool, str]:
    from data_access.market.realtime import fetch_etf_realtime_prices
    r = fetch_etf_realtime_prices(["510300", "159915"])
    if not r.available or not r.payload.get("prices"):
        return False, r.error or "无报价"
    return True, f"{len(r.payload['prices'])} 只 @ {r.source}"


def _probe_sector_snapshot() -> Tuple[bool, str]:
    from data_access.market.sector_spot import fetch_board_change_snapshot
    r = fetch_board_change_snapshot()
    rows = r.payload.get("rows") or []
    if not r.available or not rows:
        return False, r.error or "无板块数据"
    return True, f"{len(rows)} 个板块 @ {r.data_date}"


def _probe_industry_snapshot() -> Tuple[bool, str]:
    from data_access.market.sector_spot import fetch_sw_industry_snapshot
    r = fetch_sw_industry_snapshot()
    rows = r.payload.get("rows") or []
    if not r.available or not rows:
        return False, r.error or "无行业数据"
    return True, f"{len(rows)} 个行业 @ {r.data_date}"


def _probe_cn_us_10y() -> Tuple[bool, str]:
    from data_access.market.cross_asset import fetch_cn_us_10y
    r = fetch_cn_us_10y()
    # 返回 DataResult：可用性看 available，数值在 payload
    if not r.available:
        return False, r.error or "不可用"
    data = r.payload
    if not data.get("us") or not data.get("cn"):
        return False, "缺少中美收益率字段"
    return True, f"美 {data['us']['yield_pct']}% / 中 {data['cn']['yield_pct']}%"


def _probe_gold_daily() -> Tuple[bool, str]:
    from data_access.signal_history import BacktestData
    df = BacktestData().series("gold_etf")
    if df is None or df.empty:
        return False, "gold_etf 序列不可用"
    return True, f"{len(df)} 行 @ {df['date'].max()}"


def _probe_hsi_valuation() -> Tuple[bool, str]:
    from data_access.market.hk_valuation import fetch_hk_valuation
    r = fetch_hk_valuation()
    if "error" in r:
        return False, r["error"]
    return True, f"PE {r.get('pe')} @ {r.get('date')}"


def _probe_hstech_valuation() -> Tuple[bool, str]:
    from data_access.market.hk_tech_valuation import fetch_hk_tech_valuation
    r = fetch_hk_tech_valuation()
    if r.get("error"):
        return False, r["error"]
    return True, f"PE {r.get('pe')} @ {r.get('date')}"


def _probe_global_index_pe() -> Tuple[bool, str]:
    from data_access.market.worldperatio import fetch_worldperatio_valuation
    r = fetch_worldperatio_valuation()
    if not r or "error" in r:
        return False, (r or {}).get("error", "无数据")
    return True, f"{len(r)} 个指数"


def _probe_us_cape() -> Tuple[bool, str]:
    from data_access.market.shiller_api import fetch_us_cape_valuation
    r = fetch_us_cape_valuation()
    # 成功时 error 为 None；失败时才有 error 字符串
    if r.get("error") or r.get("cape") is None:
        return False, r.get("error") or "无 CAPE"
    return True, f"CAPE {r['cape']:.2f} @ {r.get('date')}"


def _probe_index_pe_pb_history() -> Tuple[bool, str]:
    from pathlib import Path
    from data_access.market.legulegu_history import LeguleguValuationHistory
    r = LeguleguValuationHistory(Path("cache_data/legulegu")).fetch("000300.SH")
    if r.frame is None or r.frame.empty:
        return False, "无估值历史"
    return True, f"{len(r.frame)} 行 @ {r.frame['date'].max()}"


def _probe_mags_valuation() -> Tuple[bool, str]:
    from data_access.market.global_mkt import fetch_mags_valuation
    r = fetch_mags_valuation()
    if "error" in r:
        return False, r["error"]
    return True, f"PE {r.get('pe')} @ {r.get('date')} ({r.get('history_rows')} 条历史)"


def _probe_techk_valuation() -> Tuple[bool, str]:
    from data_access.market.global_mkt import fetch_techk_valuation
    r = fetch_techk_valuation()
    if "error" in r:
        return False, r["error"]
    return True, f"PE {r.get('pe')} @ {r.get('date')} ({r.get('history_rows')} 条历史)"


def _probe_macro(metric: str) -> Tuple[bool, str]:
    from data_access.market import fundamental as f
    fn = {
        "gdp": f.fetch_gdp,
        "cpi_ppi": f.fetch_macro_supply_demand,
        "pmi": f.fetch_macro_supply_demand,
        "m1_m2": f.fetch_macro_liquidity,
        "disposable_income": f.fetch_disposable_income,
    }[metric]
    r = fn()
    data = r.get("data")
    if not data:
        return False, r.get("error") or "无数据"
    return True, f"period={data.get('period')} source={data.get('source')}"


def _probe_dividend_valuation() -> Tuple[bool, str]:
    from data_access.market.valuation import fetch_index_valuation
    r = fetch_index_valuation("H30269")
    data = r.get("data")
    if not data:
        return False, r.get("error") or "无数据"
    return True, f"PE {data.get('pe')} @ {data.get('date')}"


def _probe_dividend_kdj() -> Tuple[bool, str]:
    from data_access.dividend.csindex import fetch_daily_chg
    rows = fetch_daily_chg("H30269", days=30)
    if not rows:
        return False, "中证官网无 OHLCV"
    return True, f"{len(rows)} 行 @ {rows[-1].get('date')}"


def _probe_etf_screening() -> Tuple[bool, str]:
    from data_access.market.etf_selector import fetch_etf_screening
    r = fetch_etf_screening(etf_types=["宽基指数"], scale_min=10000)
    if not r.get("success"):
        return False, r.get("error") or "筛选失败"
    return True, f"{r.get('total')} 只"


def _probe_etf_shares() -> Tuple[bool, str]:
    from pathlib import Path
    from data_access.market.etf_shares import PublicEtfShareHistory
    r = PublicEtfShareHistory(Path("cache_data/etf_shares")).fetch_sse_monthly(
        ["510300"], "20261101", "20261130"
    )
    if r.frame is None or r.frame.empty:
        return False, "无份额数据"
    return True, f"{len(r.frame)} 行"


def _probe_index_ohlcv() -> Tuple[bool, str]:
    from data_access.market.ohlcv import fetch_index_ohlcv
    r = fetch_index_ohlcv("ZZ930601", start_date="20261101")
    if not r.available:
        return False, r.error or "不可用"
    return True, f"@ {r.data_date} ({r.source})"


def _probe_global_market(metric: str) -> Tuple[bool, str]:
    from data_access.market import global_mkt as g
    fn = {
        "global_index": g.fetch_us_market,
        "commodity": g.fetch_commodities,
        "forex": g.fetch_forex,
        "asia_index": g.fetch_asia_market,
    }[metric]
    r = fn()
    if "error" in r:
        return False, r["error"]
    return True, "ok"


def _probe_etf_stock_ohlcv(metric: str) -> Tuple[bool, str]:
    from data_access.market.ohlcv import fetch_etf_ohlcv, fetch_stock_ohlcv
    if metric == "etf_ohlcv":
        # 东财 push2his 不可用时新浪兜底源仅支持不复权，探针按不复权口径验证连通性
        r = fetch_etf_ohlcv("510300", start_date="20261101", adjust="")
    else:
        r = fetch_stock_ohlcv("600519", start_date="20261101")
    if not r.available:
        return False, r.error or "不可用"
    return True, f"@ {r.data_date} ({r.source})"


def _probe_danjuan_snapshot() -> Tuple[bool, str]:
    from data_access.market.live_valuation import fetch_danjuan_valuation_snapshot
    r = fetch_danjuan_valuation_snapshot(["SH000300", "CSIH30269", "NDX", "SP500"])
    if not r.available:
        return False, r.error or "不可用"
    return True, f"{r.payload.get('rows', 0)} 个指数 @ {r.data_date}"


def _probe_danjuan_history() -> Tuple[bool, str]:
    import tempfile
    from pathlib import Path
    from data_access.market.live_valuation import fetch_danjuan_valuation_history
    with tempfile.TemporaryDirectory() as tmp:
        r = fetch_danjuan_valuation_history("SH000300", cache_dir=Path(tmp), force=True)
    if not r.available:
        return False, r.error or "不可用"
    return True, f"{r.payload.get('rows', 0)} 周 @ {r.data_date}"


def _probe_csindex_official_valuation() -> Tuple[bool, str]:
    import tempfile
    from pathlib import Path
    from data_access.market.live_valuation import fetch_csindex_official_valuation
    with tempfile.TemporaryDirectory() as tmp:
        r = fetch_csindex_official_valuation("H30269", cache_dir=Path(tmp), force=True)
    if not r.available:
        return False, r.error or "不可用"
    return True, f"{r.payload.get('rows', 0)} 日 @ {r.data_date}"


def _probe_csindex_total_return_daily() -> Tuple[bool, str]:
    import tempfile
    from datetime import date, timedelta
    from pathlib import Path
    from data_access.market.live_valuation import fetch_csindex_total_return_history
    start = (date.today() - timedelta(days=30)).strftime("%Y%m%d")
    with tempfile.TemporaryDirectory() as tmp:
        r = fetch_csindex_total_return_history(
            "H20269", start_date=start, cache_dir=Path(tmp), force=True
        )
    if not r.available:
        return False, r.error or "不可用"
    return True, f"{r.payload.get('rows', 0)} 日 @ {r.data_date}"


def _probe_fund_purchase_status() -> Tuple[bool, str]:
    from data_access.market import qdii_screen as qs
    r = qs.fetch_purchase_status()
    if not r.available:
        return False, r.error or "不可用"
    df = r.payload.get("df")
    return True, f"{len(df) if df is not None else 0} 只 @ {r.data_date}"


def _probe_fund_realtime_quote() -> Tuple[bool, str]:
    from data_access.market import qdii_screen as qs
    r = qs.fetch_onshore_quotes(["513500", "513100"])
    if not r.available:
        return False, r.error or "不可用"
    return True, f"{len(r.payload.get('quotes', {}))} 只 ({r.source})"


def _probe_fund_nav() -> Tuple[bool, str]:
    from data_access.market import qdii_screen as qs
    r = qs.fetch_nav(["513500", "513100"], page_size=5)
    if not r.available:
        return False, r.error or "不可用"
    nav = r.payload.get("nav", {})
    dates = sorted(v["nav_date"] for v in nav.values())
    return True, f"{len(nav)} 只 @ {dates[-1] if dates else '?'}"


def _probe_index_futures() -> Tuple[bool, str]:
    from data_access.market import qdii_screen as qs
    r = qs.fetch_index_futures({"SPX": "hf_ES", "NDX": "hf_NQ"})
    if not r.available:
        return False, r.error or "不可用"
    stale_tag = "（休市快照）" if r.is_stale else ""
    return True, f"{len(r.payload.get('futures', {}))} 个期货 @ {r.data_date}{stale_tag}"


def _probe_usdcny_spot() -> Tuple[bool, str]:
    from data_access.market import qdii_screen as qs
    r = qs.fetch_usdcny()
    if not r.available:
        return False, r.error or "不可用"
    fx = r.payload.get("fx", {})
    stale_tag = "（休市快照）" if r.is_stale else ""
    return True, f"{fx.get('price')} @ {r.data_date}{stale_tag}"


def _probe_industry_history() -> Tuple[bool, str]:
    from data_access.signal_history import BacktestData
    df = BacktestData().series("sw_industries")
    if df is None or df.empty:
        return False, "申万行业序列不可用"
    return True, f"{len(df)} 行 @ {df['date'].max()}"


def _probe_active_market_cap() -> Tuple[bool, str]:
    from data_access.market import capital
    r = capital.fetch_znz_active_cap()
    data = r.get("data")
    if not data:
        return False, r.get("error") or "无数据"
    return True, f"{data.get('active_cap')} 亿 @ {data.get('date')}"


def _probe_wa_valuation() -> Tuple[bool, str]:
    from data_access.market.valuation import fetch_market_valuation
    r = fetch_market_valuation()
    data = r.get("data")
    if not data:
        return False, r.get("error") or "无数据"
    return True, f"PE {data.get('pe')} @ {data.get('date')}"


def _probe_fund_wealth_v3() -> Tuple[bool, str]:
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from data_access.market.etf_v3 import fetch_fund

    with TemporaryDirectory() as tmp:
        result = fetch_fund("510300", Path(tmp), refresh=True)
        return result.available, result.error or f"510300 @ {result.data_date}"


def _probe_crisis(name: str) -> Tuple[bool, str]:
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from data_access.market.etf_crisis import fetch_series

    with TemporaryDirectory() as tmp:
        result = fetch_series(name, Path(tmp), refresh=True)
        return result.available, result.error or f"{name} @ {result.data_date}"


def _probe_dividend_total_return() -> Tuple[bool, str]:
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from data_access.market.dividend_total_return import fetch_dividend_total_return

    with TemporaryDirectory() as tmp:
        result = fetch_dividend_total_return(Path(tmp), refresh=True)
        return result.available, result.error or f"H20269 @ {result.data_date}"


def _probe_us_real_yield_10y() -> Tuple[bool, str]:
    import tempfile
    from pathlib import Path
    from data_access.market.fred_macro import fetch_fred_series
    with tempfile.TemporaryDirectory() as tmp:
        r = fetch_fred_series("DFII10", cache_dir=Path(tmp), force=True)
    if not r.available:
        return False, r.error or "不可用"
    return True, f"DFII10 {r.payload.get('latest')}% @ {r.data_date}"


def _probe_us_macro_fred() -> Tuple[bool, str]:
    import tempfile
    from pathlib import Path
    from data_access.market.fred_macro import fetch_us_macro_snapshot
    with tempfile.TemporaryDirectory() as tmp:
        r = fetch_us_macro_snapshot(["DGS10", "T10YIE", "FEDFUNDS"], cache_dir=Path(tmp), force=True)
    if not r.available:
        return False, r.error or "不可用"
    return True, f"{r.payload.get('count', 0)} 序列 @ {r.data_date}"


def _probe_dxy_spot() -> Tuple[bool, str]:
    from data_access.market.global_public import fetch_sina_dxy
    r = fetch_sina_dxy()
    if not r.available:
        return False, r.error or "不可用"
    return True, f"DXY {r.payload.get('price')} @ {r.data_date}"


def _probe_global_futures_realtime() -> Tuple[bool, str]:
    from data_access.market.global_public import fetch_sina_global_futures
    r = fetch_sina_global_futures()
    if not r.available:
        return False, r.error or "不可用"
    return True, f"{r.payload.get('rows', 0)} 品种 @ {r.data_date}"


PROBES: Dict[str, Callable[[], Tuple[bool, str]]] = {
    "etf_crisis_adjusted": lambda: _probe_crisis("SPY"),
    "etf_crisis_fx": lambda: _probe_crisis("fx"),
    "etf_crisis_bond": lambda: _probe_crisis("bond"),
    "dividend_low_vol_tr": _probe_dividend_total_return,
    "fund_wealth_v3": _probe_fund_wealth_v3,
    "cn_10y": _probe_cn_10y,
    "market_turnover": _probe_market_turnover,
    "index_daily": _probe_index_daily,
    "margin_balance": _probe_margin_balance,
    "new_accounts": _probe_new_accounts,
    "etf_realtime": _probe_etf_realtime,
    "sector_snapshot": _probe_sector_snapshot,
    "industry_snapshot": _probe_industry_snapshot,
    "cn_us_10y": _probe_cn_us_10y,
    "gold_daily": _probe_gold_daily,
    "hsi_valuation": _probe_hsi_valuation,
    "hstech_valuation": _probe_hstech_valuation,
    "global_index_pe": _probe_global_index_pe,
    "us_cape": _probe_us_cape,
    "index_pe_pb_history": _probe_index_pe_pb_history,
    "mags_valuation": _probe_mags_valuation,
    "techk_valuation": _probe_techk_valuation,
    "gdp": lambda: _probe_macro("gdp"),
    "cpi_ppi": lambda: _probe_macro("cpi_ppi"),
    "pmi": lambda: _probe_macro("pmi"),
    "m1_m2": lambda: _probe_macro("m1_m2"),
    "disposable_income": lambda: _probe_macro("disposable_income"),
    "dividend_index_valuation": _probe_dividend_valuation,
    "dividend_kdj": _probe_dividend_kdj,
    "etf_screening": _probe_etf_screening,
    "etf_shares": _probe_etf_shares,
    "index_ohlcv": _probe_index_ohlcv,
    "global_index": lambda: _probe_global_market("global_index"),
    "commodity": lambda: _probe_global_market("commodity"),
    "forex": lambda: _probe_global_market("forex"),
    "asia_index": lambda: _probe_global_market("asia_index"),
    "etf_ohlcv": lambda: _probe_etf_stock_ohlcv("etf_ohlcv"),
    "stock_ohlcv": lambda: _probe_etf_stock_ohlcv("stock_ohlcv"),
    "industry_history": _probe_industry_history,
    "active_market_cap": _probe_active_market_cap,
    "wa_valuation": _probe_wa_valuation,
    # 核心中长线数据源（雪球蛋卷实时估值 + 中证官方估值/全收益 + QDII 可买清单）
    "live_index_valuation_snapshot": _probe_danjuan_snapshot,
    "live_index_valuation_history": _probe_danjuan_history,
    "csindex_official_valuation": _probe_csindex_official_valuation,
    "csindex_total_return_daily": _probe_csindex_total_return_daily,
    "fund_purchase_status": _probe_fund_purchase_status,
    "fund_realtime_quote": _probe_fund_realtime_quote,
    "fund_nav": _probe_fund_nav,
    "index_futures": _probe_index_futures,
    "usdcny_spot": _probe_usdcny_spot,
    "us_real_yield_10y": _probe_us_real_yield_10y,
    "us_macro_fred": _probe_us_macro_fred,
    "dxy_spot": _probe_dxy_spot,
    "global_futures_realtime": _probe_global_futures_realtime,
}


# ── 检查逻辑 ──────────────────────────────────────────────────────────────────

def check_metric(metric: str) -> Dict[str, object]:
    """探测单个指标，返回结构化结果。"""
    sources = get_sources_for(metric)
    expected_usable = any(s.usable for s in sources)
    known_unavailable = metric in UNAVAILABLE_METRICS

    probe = PROBES.get(metric)
    if probe is None:
        return {
            "metric": metric,
            "probed": False,
            "ok": None,
            "detail": "未实现探测",
            "expected_usable": expected_usable,
            "known_unavailable": known_unavailable,
            "consistent": True,  # 未探测不判为不一致
        }

    try:
        ok, detail = probe()
    except Exception as exc:  # noqa: BLE001 - 探测需捕获全部异常
        ok, detail = False, f"{type(exc).__name__}: {exc}"

    # 一致性：注册表说可用但实测失败，或注册表说无源但实测成功
    consistent = (ok == expected_usable) or known_unavailable == (not ok)
    if known_unavailable and ok:
        consistent = False  # 已登记无源却突然可用，需更新注册表

    return {
        "metric": metric,
        "probed": True,
        "ok": ok,
        "detail": detail,
        "expected_usable": expected_usable,
        "known_unavailable": known_unavailable,
        "consistent": consistent,
        "sources": [(s.key, s.priority, s.status) for s in sources],
    }


def run_check(metrics: Optional[List[str]] = None,
              quiet: bool = False) -> List[Dict[str, object]]:
    """探测全部或指定指标。

    Args:
        metrics: 只探测这些指标；None 表示全部。
        quiet: 为 True 时把各模块的调试输出重定向到 stderr，
            保证 stdout 只有结构化结果（JSON 模式必需）。
    """
    targets = metrics or all_metrics()

    if not quiet:
        return [check_metric(m) for m in targets]

    # JSON 模式下，第三方库（xalpha 进度条、各模块 print）会污染 stdout，
    # 导致 CI 解析失败。此处把 stdout 临时指向 stderr。
    import contextlib
    import io

    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        return [check_metric(m) for m in targets]
    finally:
        sys.stdout = real_stdout


def _print_offline() -> None:
    from data_access.source_registry import freshness_report

    print("数据源注册表静态状态（未联网探测）\n")
    for category, srcs in sources_by_category().items():
        print(f"── {category} ──")
        for s in srcs:
            mark = "✓" if s.usable else "✗"
            print(f"  {mark} p{s.priority} {s.key:24s} [{s.status:10s}] "
                  f"{s.name} (实测 {s.verified_at})")
        print()
    print(f"已登记无源指标（{len(UNAVAILABLE_METRICS)}）:")
    for metric, reason in UNAVAILABLE_METRICS.items():
        print(f"  - {metric}: {reason}")
    print()
    print(freshness_report())


def _print_report(results: List[Dict[str, object]]) -> None:
    from data_access.source_registry import freshness_report

    ok = [r for r in results if r["ok"] is True]
    failed = [r for r in results if r["ok"] is False]
    unprobed = [r for r in results if not r["probed"]]
    inconsistent = [r for r in results if not r["consistent"]]

    print(f"数据源健康检查：{len(results)} 个指标\n")

    if ok:
        print(f"✓ 可用（{len(ok)}）")
        for r in ok:
            print(f"  {r['metric']:30s} {r['detail']}")
        print()

    if failed:
        print(f"✗ 不可用（{len(failed)}）")
        for r in failed:
            tag = "已知无源" if r["known_unavailable"] else "意外失败"
            print(f"  {r['metric']:30s} [{tag}] {r['detail']}")
        print()

    if unprobed:
        print(f"? 未实现探测（{len(unprobed)}）")
        for r in unprobed:
            print(f"  {r['metric']}")
        print()

    if inconsistent:
        print(f"⚠ 与注册表状态不一致（{len(inconsistent)}）—— 需人工更新注册表")
        for r in inconsistent:
            print(f"  {r['metric']:30s} 注册表可用={r['expected_usable']} "
                  f"实测={r['ok']} 已知无源={r['known_unavailable']}")
            print(f"      源: {r.get('sources')}")
        print()

    # 数据新鲜度：人工录入源过期不影响探测成功与否，但必须显式提示
    print(freshness_report())
    print()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="数据源健康检查")
    parser.add_argument("-m", "--metric", action="append",
                        help="只检查指定指标（可重复）")
    parser.add_argument("--offline", action="store_true",
                        help="只输出注册表静态状态，不联网")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    if args.offline:
        if args.json:
            print(json.dumps(
                [{"key": s.key, "status": s.status, "priority": s.priority,
                  "metrics": list(s.metrics), "verified_at": s.verified_at}
                 for s in sources_by_category_flat()],
                ensure_ascii=False, indent=2))
        else:
            _print_offline()
        return 0

    results = run_check(args.metric, quiet=args.json)

    if args.json:
        # 只向 stdout 输出纯 JSON，诊断信息已重定向到 stderr
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    else:
        _print_report(results)

    inconsistent = [r for r in results if not r["consistent"]]
    if inconsistent:
        return 1
    unexpected = [r for r in results
                  if r["ok"] is False and not r["known_unavailable"]]
    if unexpected:
        return 1
    if any(r["ok"] is False for r in results):
        return 2
    return 0


def sources_by_category_flat():
    from data_access.source_registry import SOURCES
    return list(SOURCES)


if __name__ == "__main__":
    sys.exit(main())
