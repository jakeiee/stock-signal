"""
韩股→A股半导体传导 — Korea Conduit Detection.

核心逻辑（源自股痴养心博主框架）：
  7/1 首次提出韩国股市=内盘半导体核心风向标
  三星+海力士=全球存储双寡头→韩国跌=半导体承压→深水低吸
  不连续暴跌+不触发熔断=无需恐慌

决策规则：
  KOSPI > +1.5%  → A股半导体可看持续性，不急于T出
  KOSPI < -2% + 非连续暴跌 → DEEP_BUY：深水=低吸
  KOSPI < -2% + 连续暴跌≥3 → CAUTION
  KOSPI < -5% 或熔断 → WAIT

自适应：先验证30日相关性，< 0.3 则信号不可靠
"""

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from typing import Dict, Any, Optional


def _safe_float(val, default: float = 0.0) -> float:
    try: return float(str(val).replace(",", ""))
    except: return default


def _retry(fn, tries: int = 3, delay: float = 1.5):
    """东财接口常间歇性限流(Connection aborted)，加重试提升稳定性。"""
    import time
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(delay)
    raise last


# ── KOSPI 数据源配置 ───────────────────────────────────────────────
# 用户要求复用项目已接入的 xalpha 包取 KOSPI。
# xalpha 通过 YH-^KS11（雅虎财经）或 indices/kospi（investing.com）取数，
# 但二者底层均为境外源，需部署环境可访问雅虎 / investing.com。
# 当前沙箱网络不可达 → 默认关闭 xalpha，走东财兜底；若部署环境有代理，
# 将 PREFER_XALPHA 置 True 即可让 korea_conduit 自动走 xalpha。
PREFER_XALPHA = False
LAST_KOSPI_SOURCE = "unknown"


def _fetch_xalpha_kospi(days: int = 30) -> pd.DataFrame:
    """xalpha 取 KOSPI（YH-^KS11 走雅虎财经），需网络可访问雅虎。

    取数已下沉到 data_access.market.ohlcv；本函数只做涨跌幅加工。
    """
    from data_access.market.ohlcv import fetch_index_ohlcv

    start = (datetime.today() - timedelta(days=days + 20)).strftime("%Y%m%d")
    res = fetch_index_ohlcv("YH-^KS11", start_date=start)
    df = res.get("df")
    if df is None or df.empty:
        return pd.DataFrame()
    out = pd.DataFrame({
        "date": pd.to_datetime(df["date"]),
        "close": pd.to_numeric(df["close"], errors="coerce"),
    })
    out["change_pct"] = out["close"].pct_change() * 100
    out = out.dropna().reset_index(drop=True)
    if len(out) > days:
        out = out.tail(days).reset_index(drop=True)
    return out


def fetch_kospi_data(days: int = 30, prefer_xalpha: bool = PREFER_XALPHA) -> pd.DataFrame:
    """获取「韩国半导体风向」代理数据。

    根因（2026-07-13 排查）：
      - 东财 stock_zh_index_daily_em("kospi") 返回**永久 EMPTY**（该 symbol 在东财日线不存在）
      - 东财 index_global_hist_em("韩国KOSPI") 频繁 ConnectionError（限流）
      - xalpha(YH-^KS11 雅虎) 与 investing.com 在当前网络**被墙**
      → 纯 KOSPI 指数在当前无代理环境**无解**。

    替代方案（更贴合博主逻辑）：
      博主原意「三星+海力士=全球存储双寡头→韩国半导体=内盘半导体风向标」。
      A股场内「中韩半导体ETF(513310, 华泰柏瑞中证韩交所中韩半导体ETF)」
      成分含三星/海力士等韩国半导体龙头，走**国内东财源、无墙无代理**，
      且与科创50(A股半导体代理)同市场同日交易 → 传导相关性更干净、无时差。
      故以该 ETF 日线涨跌幅作为 KOSPI 代理。

    优先级：xalpha(若 PREFER_XALPHA=True 且有代理) → 中韩半导体ETF(513310)。
    取数下沉到 data_access.market.ohlcv；本函数只保留选源策略与涨跌幅加工。
    """
    global LAST_KOSPI_SOURCE

    # 1) xalpha（需代理访问雅虎/投资）
    if prefer_xalpha:
        try:
            import concurrent.futures as cf
            with cf.ThreadPoolExecutor(max_workers=1) as ex:
                fut = ex.submit(_fetch_xalpha_kospi, days)
                df = fut.result(timeout=10)
            if df is not None and not df.empty:
                LAST_KOSPI_SOURCE = "xalpha(YH-^KS11)"
                print("[韩股传导] KOSPI 数据源: xalpha(YH-^KS11)")
                return df
        except Exception as e:
            print(f"[韩股传导] xalpha KOSPI 失败（网络可能不可达雅虎），回退 ETF 代理: {e}")

    # 2) 中韩半导体ETF(513310) 作为韩国半导体映射代理（国内源，无墙）
    try:
        from data_access.market.ohlcv import fetch_etf_ohlcv

        res = _retry(
            lambda: fetch_etf_ohlcv("513310", start_date="20050101", adjust=""),
            tries=3,
            delay=1.5,
        )
        df = res.get("df")
        if df is None or df.empty:
            LAST_KOSPI_SOURCE = "none"
            print(f"[韩股传导] ETF 代理获取失败: {res.get('error')}")
            return pd.DataFrame()
        result = pd.DataFrame({
            "date": pd.to_datetime(df["date"]),
            "close": pd.to_numeric(df["close"], errors="coerce"),
        })
        result["change_pct"] = result["close"].pct_change() * 100
        result = result.dropna().reset_index(drop=True)
        if len(result) > days:
            result = result.tail(days).reset_index(drop=True)
        LAST_KOSPI_SOURCE = "中韩半导体ETF(513310)"
        print("[韩股传导] KOSPI 数据源: 中韩半导体ETF(513310) 作为韩国半导体代理")
        return result
    except Exception as e:
        LAST_KOSPI_SOURCE = "none"
        print(f"[韩股传导] ETF 代理获取失败: {e}")
        return pd.DataFrame()


def fetch_semi_data(days: int = 30) -> pd.DataFrame:
    """获取 A 股半导体代理指数（科创50 sh000688）日线，经 L1 新浪源。"""
    from data_access.market.market_index import get_index_daily
    try:
        res = get_index_daily("sh000688", days=days + 10)
        df = res.get("df")
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.tail(days).reset_index(drop=True)
        return df
    except Exception as e:
        print(f"[韩股传导] 半导体数据获取失败: {e}")
        return pd.DataFrame()


def analyze_korea_conduit(
    kospi_df: pd.DataFrame,
    semi_df: pd.DataFrame,
) -> Dict[str, Any]:
    """
    韩股→半导体传导分析。

    Returns:
        {signal, confidence, kospi_change, consecutive_drops, suggestion}
    """
    if kospi_df.empty or semi_df.empty:
        return {"signal": "NO_DATA", "confidence": "NONE", "suggestion": "数据不足"}

    # 验证相关性
    combined = pd.merge(
        kospi_df[["date", "change_pct"]], semi_df[["date", "change_pct"]],
        on="date", how="inner", suffixes=("_ko", "_semi")
    )

    if len(combined) < 10:
        return {"signal": "LOW_CONFIDENCE", "confidence": "LOW", "suggestion": "数据不足"}

    correlation = combined["change_pct_ko"].corr(combined["change_pct_semi"])
    if correlation < 0.3:
        confidence = "LOW"
    elif correlation < 0.5:
        confidence = "MEDIUM"
    else:
        confidence = "HIGH"

    # KOSPI 今日
    kospi_change = float(kospi_df["change_pct"].iloc[-1])
    consecutive = 0
    for c in reversed(kospi_df["change_pct"].values):
        if c < 0: consecutive += 1
        else: break

    # 决策
    if kospi_change > 1.5:
        signal = "BULLISH_BIAS"
        suggestion = "韩国反弹→A股半导体可看持续性，不急于T出"
    elif kospi_change < -5.0:
        signal = "WAIT"
        suggestion = "韩国极端暴跌→先观望"
    elif kospi_change < -2.0 and consecutive >= 3:
        signal = "CAUTION"
        suggestion = "韩国连续暴跌→警惕更大回调"
    elif kospi_change < -2.0:
        signal = "DEEP_BUY"
        suggestion = "韩国单日暴跌→A股半导体深水=低吸窗口"
    else:
        signal = "NEUTRAL"
        suggestion = "韩国平稳→无额外信号"

    return {
        "signal": signal,
        "confidence": confidence,
        "correlation_30d": round(correlation, 4),
        "kospi_change_pct": round(kospi_change, 2),
        "kospi_consecutive_drops": consecutive,
        "suggestion": suggestion,
        "source": {"rule": "韩股传导", "date": "2026-07-01",
                    "quote": "三星+海力士=全球存储双寡头→韩股=内盘半导体风向标"},
    }


class KoreaConduitTracker:
    def detect(self) -> Dict[str, Any]:
        kospi = fetch_kospi_data()
        semi = fetch_semi_data()
        result = analyze_korea_conduit(kospi, semi)
        result["date"] = datetime.now().strftime("%Y-%m-%d")

        icons = {"DEEP_BUY": "📉", "CAUTION": "⚠️", "BULLISH_BIAS": "📈", "NEUTRAL": "➡️", "WAIT": "⏸️"}
        print(f"[韩股传导] {icons.get(result['signal'], '?')} {result['signal']} (corr={result.get('correlation_30d', 0):.2f})")
        return result


if __name__ == "__main__":
    t = KoreaConduitTracker()
    r = t.detect()
    print(f"\n韩股传导: {r['signal']} (KOSPI {r['kospi_change_pct']:+.1f}%)")
    print(f"相关性: {r['correlation_30d']:.3f} (置信度: {r['confidence']})")
    print(f"连续下跌: {r['kospi_consecutive_drops']}天")
    print(f"建议: {r['suggestion']}")
