"""
知行趋势线指标计算模块。

基于通达信公式实现：
  - 短期趋势线：EMA(EMA(C,10),10) - 双重EMA平滑
  - 多空趋势线：(MA(C,14)+MA(C,28)+MA(C,57)+MA(C,114))/4 - 4周期均线平均

选股信号：
  - 买入信号（金叉）：短期趋势线上穿多空趋势线
  - 卖出信号（死叉）：短期趋势线下穿多空趋势线
  - 多头排列：短期 > 多空 且 价 > 短期

使用示例：
    from market_monitor.analysis.zhixing import (
        calculate_short_trend, calculate_long_trend, 
        generate_signal, analyze_stock
    )
    
    df = get_stock_history("000001")
    signal = generate_signal(df)
"""

import os
import sys
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Tuple

import pandas as pd
import numpy as np

# ── 知行趋势线参数 ─────────────────────────────────────────────────────────────

# 短期趋势线参数：双重EMA
SHORT_EMA_PERIOD = 10

# 多空趋势线参数：4周期均线平均
LONG_MA_PERIODS = [14, 28, 57, 114]

# KDJ参数
KDJ_N = 9       # RSV平滑周期
KDJ_M1 = 3      # K线平滑因子
KDJ_M2 = 3      # D线平滑因子

# 信号阈值
CROSSOVER_THRESHOLD = 0.001  # 金叉/死叉判定阈值（相对变化）
BULLISH_THRESHOLD = 0.01     # 多头排列阈值（短期至少高于长期1%）


# ── 数据获取 ─────────────────────────────────────────────────────────────────

def fetch_stock_history(
    code: str,
    period: str = "daily",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    adjust: str = "qfq",
) -> Optional[pd.DataFrame]:
    """
    获取个股历史数据。
    
    Args:
        code: 股票代码，如 "000001" 或 "000001.SZ"
        period: 数据周期，"daily"/"weekly"/"monthly"
        start_date: 开始日期 "YYYY-MM-DD"
        end_date: 结束日期 "YYYY-MM-DD"
        adjust: 复权方式，"qfq"(前复权)/"hfq"(后复权)/""(不复权)
    
    Returns:
        DataFrame，包含 date/open/high/low/close/vol 字段
    """
    try:
        import akshare as ak
        
        # 自动添加后缀
        if not code.endswith((".SH", ".SZ", ".BJ")):
            if code.startswith(("6", "9")):
                code = f"{code}.SH"
            elif code.startswith(("0", "3")):
                code = f"{code}.SZ"
            elif code.startswith(("4", "8")):
                code = f"{code}.BJ"
        
        # 计算默认日期范围（最近2年）
        if end_date is None:
            end_date = datetime.now().strftime("%Y%m%d")
        if start_date is None:
            start = datetime.now() - timedelta(days=730)
            start_date = start.strftime("%Y%m%d")
        
        df = ak.stock_zh_a_hist(
            symbol=code.replace(".SH", "").replace(".SZ", "").replace(".BJ", ""),
            period=period,
            start_date=start_date.replace("-", ""),
            end_date=end_date.replace("-", ""),
            adjust=adjust,
        )
        
        if df is None or df.empty:
            return None
        
        # 标准化列名
        df = df.rename(columns={
            "日期": "date",
            "开盘": "open",
            "收盘": "close",
            "最高": "high",
            "最低": "low",
            "成交量": "volume",
            "成交额": "turnover",
            "振幅": "amplitude",
            "涨跌幅": "change_pct",
            "涨跌额": "change",
            "换手率": "turnover_rate",
        })
        
        # 确保日期格式
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").reset_index(drop=True)
        
        return df
    
    except ImportError:
        print("[知行趋势线] AkShare 未安装，无法获取股票数据")
        return None
    except Exception as e:
        print(f"[知行趋势线] 获取股票 {code} 历史数据失败: {e}")
        return None


def fetch_etf_history(
    code: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Optional[pd.DataFrame]:
    """
    获取ETF历史数据。
    
    Args:
        code: ETF代码，如 "510300"
        start_date: 开始日期 "YYYY-MM-DD"
        end_date: 结束日期 "YYYY-MM-DD"
    
    Returns:
        DataFrame，包含 date/open/high/low/close/vol 字段
    """
    try:
        import akshare as ak
        
        if end_date is None:
            end_date = datetime.now().strftime("%Y%m%d")
        if start_date is None:
            start = datetime.now() - timedelta(days=730)
            start_date = start.strftime("%Y%m%d")
        
        df = ak.fund_etf_hist_em(
            symbol=code,
            period="daily",
            start_date=start_date.replace("-", ""),
            end_date=end_date.replace("-", ""),
            adjust="qfq",
        )
        
        if df is None or df.empty:
            return None
        
        # 标准化列名
        df = df.rename(columns={
            "日期": "date",
            "开盘": "open",
            "收盘": "close",
            "最高": "high",
            "最低": "low",
            "成交量": "volume",
            "成交额": "turnover",
            "涨跌幅": "change_pct",
            "涨跌额": "change",
            "换手率": "turnover_rate",
        })
        
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").reset_index(drop=True)
        
        return df
    
    except ImportError:
        return None
    except Exception as e:
        print(f"[知行趋势线] 获取ETF {code} 历史数据失败: {e}")
        return None


def fetch_index_history_xalpha(
    xa_code: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Optional[pd.DataFrame]:
    """
    通过 xalpha 获取指数历史数据（替代 ETF 历史数据，数据更完整）。
    
    xalpha 指数代码格式：
        A股中证: ZZ930601
        港股: HKHSTECH, HKHSIII
        深证: SZ399673
        上证: SH000688
        国证: GZ987018
    
    Args:
        xa_code: xalpha 指数代码
        start_date: 开始日期 "YYYYMMDD" 或 "YYYY-MM-DD"
        end_date: 结束日期
    
    Returns:
        DataFrame，包含 date/open/high/low/close/volume 字段
        与 fetch_etf_history 返回格式一致，可直接用于知行指标计算
    """
    try:
        import xalpha as xa
        
        # 设置默认日期范围（2年）
        if end_date is None:
            end_date = datetime.now().strftime("%Y%m%d")
        if start_date is None:
            start = datetime.now() - timedelta(days=730)
            start_date = start.strftime("%Y%m%d")
        
        # 创建指数对象并获取价格数据
        info = xa.indexinfo(code=xa_code)
        df = info.price
        
        if df is None or df.empty:
            return None
        
        # 标准化列名：xalpha 返回 date/open/close/high/low/volume/percent/...
        # 已经是标准格式，只需过滤日期范围并确保列名一致
        df = df.copy()
        
        # 确保 date 列是 datetime 类型
        if not pd.api.types.is_datetime64_any_dtype(df["date"]):
            df["date"] = pd.to_datetime(df["date"])
        
        # 过滤日期范围
        start_dt = pd.to_datetime(start_date.replace("-", "")[:8])
        end_dt = pd.to_datetime(end_date.replace("-", "")[:8])
        df = df[(df["date"] >= start_dt) & (df["date"] <= end_dt)]
        
        if df.empty:
            return None
        
        # 只保留需要的列
        needed_cols = ["date", "open", "high", "low", "close"]
        for col in needed_cols:
            if col not in df.columns:
                df[col] = np.nan
        
        if "volume" in df.columns:
            needed_cols.append("volume")
        
        df = df[needed_cols].sort_values("date").reset_index(drop=True)
        
        # 修复缺失的 OHLC 数据（新浪回退源可能只提供 close）
        # 用 close 填充缺失的 open/high/low，使 KDJ 计算可用（结果为中性 K=50 D=50 J=50）
        for col in ["open", "high", "low"]:
            if df[col].isna().all() or df[col].isna().sum() > len(df) * 0.5:
                df[col] = df["close"]
        
        return df
    
    except ImportError:
        print("[知行趋势线] xalpha 未安装，请执行: pip install xalpha")
        return None
    except Exception as e:
        print(f"[知行趋势线] 获取指数 {xa_code} 历史数据失败: {e}")
        return None


# ── 知行趋势线计算 ─────────────────────────────────────────────────────────────

def calculate_short_trend(close: pd.Series, period: int = SHORT_EMA_PERIOD) -> pd.Series:
    """
    计算短期趋势线：双重EMA
    
    Formula: EMA(EMA(C, period), period)
    
    Args:
        close: 收盘价序列
        period: EMA周期，默认10
    
    Returns:
        短期趋势线序列
    """
    # 第一层EMA
    ema1 = close.ewm(span=period, adjust=False).mean()
    # 第二层EMA
    ema2 = ema1.ewm(span=period, adjust=False).mean()
    return ema2


def calculate_long_trend(
    close: pd.Series,
    periods: List[int] = LONG_MA_PERIODS,
) -> pd.Series:
    """
    计算多空趋势线：4周期均线平均
    
    Formula: (MA(C,14) + MA(C,28) + MA(C,57) + MA(C,114)) / 4
    
    Args:
        close: 收盘价序列
        periods: 均线周期列表，默认 [14, 28, 57, 114]
    
    Returns:
        多空趋势线序列
    """
    ma_sum = pd.Series(0.0, index=close.index)
    
    for p in periods:
        ma_sum += close.rolling(window=p, min_periods=1).mean()
    
    return ma_sum / len(periods)


def calculate_kdj(high: pd.Series, low: pd.Series, close: pd.Series, 
                   n: int = KDJ_N, m1: int = KDJ_M1, m2: int = KDJ_M2) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """
    计算KDJ指标。
    
    Args:
        high: 最高价序列
        low: 最低价序列
        close: 收盘价序列
        n: RSV平滑周期
        m1: K线平滑因子
        m2: D线平滑因子
    
    Returns:
        (K, D, J) 三条线序列
    """
    # 计算RSV
    lowest_low = low.rolling(window=n, min_periods=1).min()
    highest_high = high.rolling(window=n, min_periods=1).max()
    
    rsv = (close - lowest_low) / (highest_high - lowest_low + 1e-10) * 100
    
    # 计算K、D、J
    k = rsv.ewm(alpha=1/m1, adjust=False).mean()
    d = k.ewm(alpha=1/m2, adjust=False).mean()
    j = 3 * k - 2 * d
    
    return k, d, j


def calculate_zhixing(df: pd.DataFrame) -> pd.DataFrame:
    """
    计算完整的知行趋势线指标。
    
    Args:
        df: 包含 high/low/close 列的DataFrame
    
    Returns:
        添加了知行趋势线指标的DataFrame
    """
    if df is None or df.empty:
        return df
    
    result = df.copy()
    
    # 计算短期趋势线（双重EMA）
    result["short_trend"] = calculate_short_trend(result["close"])
    
    # 计算多空趋势线（4周期MA平均）
    result["long_trend"] = calculate_long_trend(result["close"])
    
    # 计算KDJ
    k, d, j = calculate_kdj(result["high"], result["low"], result["close"])
    result["kdj_k"] = k
    result["kdj_d"] = d
    result["kdj_j"] = j
    
    # 计算趋势差值（短期 - 长期）
    result["trend_diff"] = result["short_trend"] - result["long_trend"]
    result["trend_diff_pct"] = result["trend_diff"] / result["long_trend"] * 100
    
    # 计算状态标志
    result["bullish"] = result["short_trend"] > result["long_trend"] * (1 + BULLISH_THRESHOLD)
    
    return result


def compute_all_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """
    一站式技术指标计算 — 唯一的统一入口。
    
    供 portfolio_professional.py 等模块调用，替代其内嵌的 calculate_technical()。
    整合了知行趋势线、全部均线、KDJ、MACD、RSI、成交量分析、价格位置等所有指标。
    
    Args:
        df: 包含 date/open/high/low/close/volume 的标准化DataFrame
    
    Returns:
        附加了全部技术指标列的DataFrame，字段包括:
        - 均线: ma5, ma10, ma14, ma20, ma28, ma57, ma60, ma114
        - 知行趋势线: zx_short, zx_long (等同于 short_trend/long_trend)
        - KDJ: kdj_k, kdj_d, kdj_j
        - MACD: macd_diff, macd_dea, macd_hist
        - RSI: rsi14
        - 成交量: ma_vol_5, ma_vol_60, vol_ratio, vol_match
        - 价格位置: price_pos_60d
        - 偏离比例: close_pct_short, close_pct_long, short_pct_long
        - 三线位置: line_position (收盘/白线/黄线关系描述)
        - 均线排列: ma_pattern
    """
    if df is None or len(df) < 60:
        return df
    
    result = df.copy()
    close = result["close"]
    
    # ── 均线 ────────────────────────────────────────────────
    for p in [5, 10, 14, 20, 28, 57, 60, 114]:
        result[f"ma{p}"] = close.rolling(window=p, min_periods=1).mean()
    
    # ── 知行趋势线 ──────────────────────────────────────────
    ema10 = close.ewm(span=10, adjust=False).mean()
    result["zx_short"] = ema10.ewm(span=10, adjust=False).mean()
    result["zx_long"] = (result["ma14"] + result["ma28"] + result["ma57"] + result["ma114"]) / 4
    
    # ── KDJ ─────────────────────────────────────────────────
    low14 = result["low"].rolling(window=9, min_periods=1).min()
    high14 = result["high"].rolling(window=9, min_periods=1).max()
    diff = (high14 - low14).replace(0, 0.001)
    rsv = ((close - low14) / diff * 100).fillna(50)
    result["kdj_k"] = rsv.ewm(alpha=1/3, adjust=False).mean()
    result["kdj_d"] = result["kdj_k"].ewm(alpha=1/3, adjust=False).mean()
    result["kdj_j"] = 3 * result["kdj_k"] - 2 * result["kdj_d"]
    
    # ── MACD ─────────────────────────────────────────────────
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    result["macd_diff"] = ema12 - ema26
    result["macd_dea"] = result["macd_diff"].ewm(span=9, adjust=False).mean()
    result["macd_hist"] = (result["macd_diff"] - result["macd_dea"]) * 2
    
    # ── RSI ──────────────────────────────────────────────────
    delta = close.diff()
    gain = delta.where(delta > 0, 0)
    loss = (-delta).where(delta < 0, 0)
    avg_gain = gain.rolling(window=14, min_periods=1).mean()
    avg_loss = loss.rolling(window=14, min_periods=1).mean()
    rs = avg_gain / avg_loss.replace(0, 0.001)
    result["rsi14"] = 100 - (100 / (1 + rs))
    
    # ── 成交量分析 ────────────────────────────────────────────
    result["ma_vol_5"] = result.get("volume", pd.Series(0, index=result.index)).rolling(window=5, min_periods=1).mean()
    result["ma_vol_60"] = result.get("volume", pd.Series(0, index=result.index)).rolling(window=60, min_periods=1).mean()
    result["vol_ratio"] = result.get("volume", pd.Series(0, index=result.index)) / result["ma_vol_5"].shift(1).replace(0, 1)
    result["price_change"] = close.pct_change()
    result["vol_match"] = (
        ((result["price_change"] > 0) & (result["vol_ratio"] > 1.0)) |
        ((result["price_change"] < 0) & (result["vol_ratio"] < 1.0))
    )
    
    # ── 价格位置 ──────────────────────────────────────────────
    rolling_high = close.rolling(window=60, min_periods=20).max()
    rolling_low = close.rolling(window=60, min_periods=20).min()
    result["price_pos_60d"] = (close - rolling_low) / (rolling_high - rolling_low).replace(0, 1) * 100
    
    # ── 偏离比例 ──────────────────────────────────────────────
    result["close_pct_short"] = ((close / result["zx_short"]) - 1) * 100
    result["close_pct_long"] = ((close / result["zx_long"]) - 1) * 100
    result["short_pct_long"] = ((result["zx_short"] / result["zx_long"]) - 1) * 100
    
    # ── 三线位置 ──────────────────────────────────────────────
    def _line_position(row):
        c = row["close"]; s = row["zx_short"]; l = row["zx_long"]
        if c > s > l: return "收盘>白线>黄线（三线多头）"
        elif s > c > l: return "白线>收盘>黄线（偏弱反弹）"
        elif c > l > s: return "收盘>黄线>白线（反弹整理）"
        elif l > s > c: return "黄线>白线>收盘（空头排列）"
        elif l > c > s: return "黄线>收盘>白线（弱势）"
        elif s > l > c: return "白线>黄线>收盘（偏弱）"
        else: return "三线纠缠"
    result["line_position"] = result.apply(_line_position, axis=1)
    
    # ── 均线排列 ──────────────────────────────────────────────
    def _ma_pattern(row):
        if row.get("ma5",0) > row.get("ma10",0) > row.get("ma20",0) > row.get("ma60",0):
            return "多头排列（强势上涨）"
        elif row.get("ma5",0) < row.get("ma10",0) < row.get("ma20",0) < row.get("ma60",0):
            return "空头排列（弱势下跌）"
        elif row.get("ma5",0) > row.get("ma20",0) and row.get("ma10",0) > row.get("ma20",0):
            return "偏多整理"
        elif row.get("ma5",0) < row.get("ma20",0) and row.get("ma10",0) < row.get("ma20",0):
            return "偏空整理"
        else:
            return "均线纠缠"
    result["ma_pattern"] = result.apply(_ma_pattern, axis=1)
    
    return result


# ── 信号生成 ─────────────────────────────────────────────────────────────────

def detect_crossover(
    short: pd.Series, 
    long: pd.Series,
) -> Tuple[pd.Series, pd.Series]:
    """
    检测金叉和死叉。
    
    Returns:
        (golden_cross, dead_cross) - bool Series
    """
    # 金叉：短期从下往上穿过长期
    golden_cross = (short > long) & (short.shift(1) <= long.shift(1))
    
    # 死叉：短期从上往下穿过长期
    dead_cross = (short < long) & (short.shift(1) >= long.shift(1))
    
    return golden_cross, dead_cross


def generate_signal(df: pd.DataFrame, threshold: float = CROSSOVER_THRESHOLD) -> str:
    """
    生成交易信号。
    
    Args:
        df: 包含知行趋势线指标的DataFrame
        threshold: 交叉判定阈值
    
    Returns:
        信号类型："BUY" / "SELL" / "HOLD"
    """
    if df is None or len(df) < 2:
        return "HOLD"
    
    result = calculate_zhixing(df)
    if result is None:
        return "HOLD"
    
    # 获取最近几天的数据
    recent = result.tail(5)
    
    # 检测金叉/死叉
    golden_cross, dead_cross = detect_crossover(recent["short_trend"], recent["long_trend"])
    
    # 获取最新状态
    latest = result.iloc[-1]
    prev = result.iloc[-2] if len(result) >= 2 else latest
    
    # 金叉信号
    if golden_cross.iloc[-1]:
        return "BUY"
    
    # 死叉信号
    if dead_cross.iloc[-1]:
        return "SELL"
    
    # 多头排列（持有信号）
    if latest["short_trend"] > latest["long_trend"] * (1 + threshold):
        if latest["close"] > latest["short_trend"]:
            return "HOLD_BULL"  # 多头排列，持有
    
    # 空头排列（观望）
    if latest["short_trend"] < latest["long_trend"] * (1 - threshold):
        return "HOLD_BEAR"  # 空头排列
    
    return "HOLD_NEUTRAL"


def get_trend_status(df: pd.DataFrame) -> Dict:
    """
    获取趋势状态详情。
    
    Returns:
        {
            "signal": str,           # 信号 BUY/SELL/HOLD_*
            "short_trend": float,     # 短期趋势线值
            "long_trend": float,      # 多空趋势线值
            "trend_diff_pct": float,  # 差值百分比
            "kdj_k": float,           # K值
            "kdj_d": float,           # D值
            "kdj_j": float,           # J值
            "position": str,           # 排列状态
            "trend_direction": str,    # 趋势方向
        }
    """
    if df is None or len(df) < 114:  # 需要足够的历史数据
        return {"error": "数据不足"}
    
    result = calculate_zhixing(df)
    if result is None:
        return {"error": "计算失败"}
    
    latest = result.iloc[-1]
    prev = result.iloc[-2] if len(result) >= 2 else latest
    
    # 判断排列状态
    if latest["short_trend"] > latest["long_trend"] * 1.01:
        position = "多头排列"
    elif latest["short_trend"] < latest["long_trend"] * 0.99:
        position = "空头排列"
    else:
        position = "纠缠整理"
    
    # 判断趋势方向
    short_slope = (latest["short_trend"] - result.iloc[-5]["short_trend"]) if len(result) >= 5 else 0
    long_slope = (latest["long_trend"] - result.iloc[-5]["long_trend"]) if len(result) >= 5 else 0
    
    if short_slope > 0 and long_slope > 0:
        trend_direction = "上升"
    elif short_slope < 0 and long_slope < 0:
        trend_direction = "下降"
    else:
        trend_direction = "震荡"
    
    return {
        "signal": generate_signal(df),
        "short_trend": round(latest["short_trend"], 3),
        "long_trend": round(latest["long_trend"], 3),
        "trend_diff_pct": round(latest["trend_diff_pct"], 2),
        "kdj_k": round(latest["kdj_k"], 2),
        "kdj_d": round(latest["kdj_d"], 2),
        "kdj_j": round(latest["kdj_j"], 2),
        "position": position,
        "trend_direction": trend_direction,
        "price": round(latest["close"], 2),
        "change_pct": round(latest.get("change_pct", 0), 2),
    }


# ── 个股/ETF分析 ─────────────────────────────────────────────────────────────

def analyze_stock(code: str, name: Optional[str] = None) -> Dict:
    """
    分析单只股票/ETF。
    
    Args:
        code: 股票/ETF代码
        name: 名称（可选）
    
    Returns:
        分析结果字典
    """
    # 判断是ETF还是股票
    is_etf = code.startswith(("51", "15", "16", "50", "56"))
    
    # 获取数据
    if is_etf:
        df = fetch_etf_history(code)
    else:
        df = fetch_stock_history(code)
    
    if df is None or df.empty:
        return {"code": code, "name": name or code, "error": "获取数据失败"}
    
    # 计算指标
    status = get_trend_status(df)
    status["code"] = code
    status["name"] = name or code
    status["is_etf"] = is_etf
    
    return status


def analyze_stocks(codes: List[str], names: Optional[List[str]] = None) -> List[Dict]:
    """
    批量分析多只股票/ETF。
    
    Args:
        codes: 代码列表
        names: 名称列表（可选）
    
    Returns:
        分析结果列表
    """
    results = []
    names = names or [None] * len(codes)
    
    for code, name in zip(codes, names):
        result = analyze_stock(code, name)
        results.append(result)
    
    return results


def screen_by_signal(results: List[Dict], signal: str) -> List[Dict]:
    """
    按信号筛选股票。
    
    Args:
        results: analyze_stocks 输出结果
        signal: 信号类型 "BUY"/"SELL"/"HOLD_*"
    
    Returns:
        符合条件的股票列表
    """
    return [r for r in results if r.get("signal") == signal]


def screen_bullish(results: List[Dict]) -> List[Dict]:
    """筛选多头排列的股票"""
    return [r for r in results if "多头排列" in r.get("position", "")]


# ── 持仓分析 ─────────────────────────────────────────────────────────────────

def analyze_positions(positions: List[Dict]) -> Dict:
    """
    分析持仓列表。
    
    Args:
        positions: 持仓列表，每项包含 code/name/amount/cost
    
    Returns:
        {
            "positions": List[Dict],  # 每只持仓的分析结果
            "summary": {
                "total": int,
                "bullish": int,
                "bearish": int,
                "buy_signals": int,
                "sell_signals": int,
            }
        }
    """
    codes = [p.get("code", p.get("stock_code", "")) for p in positions]
    names = [p.get("name", p.get("stock_name", "")) for p in positions]
    
    analyses = analyze_stocks(codes, names)
    
    # 合并持仓信息
    for analysis, position in zip(analyses, positions):
        analysis["amount"] = position.get("amount", position.get("shares", 0))
        analysis["cost"] = position.get("cost", position.get("avg_cost", 0))
        
        # 计算盈亏
        if analysis.get("price") and analysis.get("cost"):
            analysis["profit_pct"] = (analysis["price"] - analysis["cost"]) / analysis["cost"] * 100
        else:
            analysis["profit_pct"] = 0
    
    # 汇总统计
    summary = {
        "total": len(analyses),
        "bullish": sum(1 for a in analyses if "多头排列" in a.get("position", "")),
        "bearish": sum(1 for a in analyses if "空头排列" in a.get("position", "")),
        "buy_signals": sum(1 for a in analyses if a.get("signal") == "BUY"),
        "sell_signals": sum(1 for a in analyses if a.get("signal") == "SELL"),
    }
    
    return {
        "positions": analyses,
        "summary": summary,
    }


# ── 推荐生成 ─────────────────────────────────────────────────────────────────

def generate_recommendations(analysis_results: List[Dict], top_n: int = 10) -> Dict:
    """
    生成选股推荐。
    
    Args:
        analysis_results: 分析结果列表
        top_n: 返回推荐数量
    
    Returns:
        {
            "buy_recommendations": List[Dict],  # 买入推荐
            "hold_recommendations": List[Dict],  # 持有推荐
            "etf_recommendations": List[Dict],   # ETF推荐
        }
    """
    # 买入信号
    buy_recs = [
        r for r in analysis_results 
        if r.get("signal") in ["BUY", "HOLD_BULL"] 
        and r.get("trend_diff_pct", 0) > 1
    ]
    buy_recs.sort(key=lambda x: x.get("trend_diff_pct", 0), reverse=True)
    
    # 持有推荐（多头排列但暂无买入信号）
    hold_recs = [
        r for r in analysis_results
        if r.get("signal") == "HOLD_NEUTRAL"
        and "多头排列" in r.get("position", "")
    ]
    
    # ETF推荐
    etf_recs = [r for r in buy_recs if r.get("is_etf")]
    
    return {
        "buy_recommendations": buy_recs[:top_n],
        "hold_recommendations": hold_recs[:top_n],
        "etf_recommendations": etf_recs[:top_n],
    }


if __name__ == "__main__":
    # 测试代码
    print("[知行趋势线] 测试分析贵州茅台...")
    result = analyze_stock("600519", "贵州茅台")
    print(f"信号: {result.get('signal')}")
    print(f"短期趋势线: {result.get('short_trend')}")
    print(f"多空趋势线: {result.get('long_trend')}")
    print(f"排列状态: {result.get('position')}")
    print(f"KDJ: K={result.get('kdj_k')}, D={result.get('kdj_d')}, J={result.get('kdj_j')}")


# ── 综合评分系统 ─────────────────────────────────────────────────────────────

def comprehensive_score(df: pd.DataFrame) -> Dict:
    """
    计算持仓ETF综合评分（v2 重写）。
    
    评分维度：
    1. 趋势健康度（梯级化）：金叉/死叉 + trend_diff 梯级 → -25~+30
    2. 反转信号：KDJ超卖 + RSI超卖 + 底背离 + 缩量止跌 → 0~+40
    3. 趋势强度：trend_diff → -5~+10
    
    总分范围：-30（深度死叉无反转） ~ +80（金叉+超跌启动）
    
    Args:
        df: 包含知行趋势线指标的DataFrame
    
    Returns:
        {
            "total_score": int,           # 总分
            "rating": str,                # 描述性评估
            "trend_score": int,           # 趋势健康度
            "reversal_score": int,        # 反转信号强度
            "strength_score": int,        # 趋势强度
            "trend_detail": str,          # 趋势详情
            "reversal_detail": str,       # 反转信号详情
            "strength_detail": str,       # 强度详情
            "summary": str,               # 一句话评估
        }
    """
    if df is None or len(df) < 10:
        return {"total_score": 0, "rating": "数据不足", "error": "数据不足"}
    
    result = calculate_zhixing(df)
    if result is None:
        return {"total_score": 0, "rating": "计算失败", "error": "计算失败"}
    
    latest = result.iloc[-1]
    
    # ── 1. 趋势健康度（梯级化，取代一刀切 +20/-20/0）───────────────────
    golden_cross, dead_cross = detect_crossover(result["short_trend"], result["long_trend"])
    trend_diff_pct = latest["trend_diff_pct"]  # 白线-黄线 差异%
    
    trend_score = 0
    trend_detail = ""
    
    if golden_cross.iloc[-1]:
        trend_score = 30
        trend_detail = f"✅ 金叉买入（偏离{trend_diff_pct:+.2f}%）"
    elif dead_cross.iloc[-1]:
        trend_score = -25
        trend_detail = f"⚠️ 死叉卖出（偏离{trend_diff_pct:+.2f}%）"
    elif trend_diff_pct > 5:
        trend_score = 20
        trend_detail = f"📈 强势多头（偏离+{trend_diff_pct:.1f}%）"
    elif trend_diff_pct > 0:
        trend_score = 10
        trend_detail = f"↗ 温和多头（偏离+{trend_diff_pct:.1f}%）"
    elif trend_diff_pct > -3:
        trend_score = 0
        trend_detail = f"⚪ 纠缠整理（偏离{trend_diff_pct:+.1f}%）"
    elif trend_diff_pct > -7:
        trend_score = -10
        trend_detail = f"↘ 温和空头（偏离{trend_diff_pct:.1f}%）"
    elif trend_diff_pct > -15:
        trend_score = -20
        trend_detail = f"📉 中度空头（偏离{trend_diff_pct:.1f}%）"
    else:
        trend_score = -25
        trend_detail = f"🔻 深度空头（偏离{trend_diff_pct:.1f}%）"
    
    # ── 2. 反转信号强度（替代无用的回踩分）──────────────────────────────
    reversal_score = 0
    reversal_items = []
    
    # KDJ 极端超卖
    j_value = latest["kdj_j"]
    if j_value < -15:
        reversal_score += 15
        reversal_items.append(f"🔥 J={j_value:.0f} 极度超卖")
    elif j_value < -5:
        reversal_score += 8
        reversal_items.append(f"📉 J={j_value:.0f} 超卖")
    
    # RSI 超卖
    rsi = latest.get("rsi14", 50)
    if rsi < 25:
        reversal_score += 12
        reversal_items.append(f"🟢 RSI={rsi:.0f} 超卖")
    elif rsi < 35:
        reversal_score += 6
        reversal_items.append(f"🟠 RSI={rsi:.0f} 偏弱")
    
    # 量价背离（价跌量缩 = 抛压衰竭）
    vol_ratio = latest.get("vol_ratio", 1)
    price_change = latest.get("price_change", 0) or 0
    if price_change < 0 and vol_ratio < 0.8:
        reversal_score += 10
        reversal_items.append("📊 缩量下跌（抛压衰竭）")
    elif price_change < 0 and vol_ratio < 1.0:
        reversal_score += 5
        reversal_items.append("📊 缩量下跌")
    
    # MACD 底背离形态（柱状图缩窄 = 动能减弱）
    macd_hist = latest.get("macd_hist", 0)
    prev_hist = result.iloc[-2].get("macd_hist", 0) if len(result) >= 2 else 0
    if macd_hist < 0 and macd_hist > prev_hist:
        reversal_score += 8
        reversal_items.append("🔧 MACD绿柱缩窄（动能减弱中）")
    
    reversal_detail = " | ".join(reversal_items) if reversal_items else "暂无反转信号"
    
    # ── 3. 趋势强度（简化）──────────────────────────────────────────────
    strength_score = 0
    strength_detail = ""
    
    if trend_diff_pct > 8:
        strength_score = 10
        strength_detail = f"💪 极强势（{trend_diff_pct:.1f}%）"
    elif trend_diff_pct > 3:
        strength_score = 5
        strength_detail = f"📈 偏强（{trend_diff_pct:.1f}%）"
    elif trend_diff_pct < -12:
        strength_score = -5
        strength_detail = f"🔻 极弱势（{trend_diff_pct:.1f}%）"
    else:
        strength_score = 0
        strength_detail = f"⚪ 中性（{trend_diff_pct:.1f}%）"
    
    # ── 综合评分 ──────────────────────────────────────────────────────
    total_score = trend_score + reversal_score + strength_score
    total_score = max(-30, min(80, total_score))
    
    # ── 评估描述（替代数字评级）────────────────────────────────────────
    if trend_diff_pct > 0:
        if total_score >= 30:
            summary = "🟢 多头强势，可持有或加仓"
        elif reversal_score >= 10:
            summary = "🟡 多头但有超买风险"
        else:
            summary = "🟡 偏多，趋势温和"
    else:
        if reversal_score >= 15:
            summary = f"🔴 空头但底部信号强（J={j_value:.0f} RSI={rsi:.0f}），关注反转"
        elif reversal_score >= 8:
            summary = f"🔴 空头，出现部分底部信号，等待确认"
        elif trend_diff_pct < -10:
            summary = f"🔴 深度空头（偏离{trend_diff_pct:.1f}%），继续观望"
        else:
            summary = f"🔴 空头排列，暂无明确反转信号"
    
    return {
        "total_score": total_score,
        "summary": summary,
        "trend_score": trend_score,
        "reversal_score": reversal_score,
        "strength_score": strength_score,
        "trend_detail": trend_detail,
        "reversal_detail": reversal_detail,
        "strength_detail": strength_detail,
    }


def analyze_position_with_score(position: Dict) -> Dict:
    """
    分析单个持仓（包含综合评分）。
    
    Args:
        position: 持仓信息 {"code", "name", "amount", "cost", ...}
    
    Returns:
        包含评分信息的分析结果
    """
    code = position.get("code", position.get("stock_code", ""))
    name = position.get("name", position.get("stock_name", ""))
    
    # 获取基础分析
    base_analysis = analyze_stock(code, name)
    
    if "error" in base_analysis:
        return {**position, **base_analysis}
    
    # 获取原始数据用于评分
    is_etf = code.startswith(("51", "15", "16", "50", "56"))
    if is_etf:
        df = fetch_etf_history(code)
    else:
        df = fetch_stock_history(code)
    
    if df is not None and not df.empty:
        score = comprehensive_score(df)
        base_analysis.update(score)
    
    # 合并持仓信息
    base_analysis["amount"] = position.get("amount", position.get("shares", 0))
    base_analysis["cost"] = position.get("cost", position.get("avg_cost", 0))
    
    # 计算盈亏
    if base_analysis.get("price") and base_analysis.get("cost"):
        base_analysis["profit_pct"] = (base_analysis["price"] - base_analysis["cost"]) / base_analysis["cost"] * 100
    else:
        base_analysis["profit_pct"] = 0
    
    return base_analysis


def analyze_positions_with_scores(positions: List[Dict]) -> Dict:
    """
    分析持仓列表（包含综合评分）。
    
    Args:
        positions: 持仓列表
    
    Returns:
        {
            "positions": List[Dict],
            "summary": {...},
        }
    """
    analyses = [analyze_position_with_score(p) for p in positions]
    
    # 汇总统计
    summary = {
        "total": len(analyses),
        "buy_strong": sum(1 for a in analyses if a.get("rating_code") == "BUY_STRONG"),
        "buy": sum(1 for a in analyses if a.get("rating_code") == "BUY"),
        "hold": sum(1 for a in analyses if a.get("rating_code") == "HOLD"),
        "sell": sum(1 for a in analyses if a.get("rating_code") == "SELL"),
        "avg_score": sum(a.get("total_score", 0) for a in analyses) / len(analyses) if analyses else 0,
    }
    
    # 按评分排序
    analyses.sort(key=lambda x: x.get("total_score", 0), reverse=True)
    
    return {
        "positions": analyses,
        "summary": summary,
    }
