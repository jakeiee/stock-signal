"""独苗多日追踪与追踪记录持久化。

从 market_monitor/analysis/lone_survivor.py 拆出。
"""
from datetime import datetime
from typing import Any
from typing import Dict
import json
import numpy as np
import os
import pandas as pd
from market_monitor.analysis.lone_survivor_config import TRACKING_CONFIRM_DAYS, _TRACKING_FILE
from market_monitor.analysis.lone_survivor_data import _count_consecutive, _safe_float, fetch_sector_history


def track_survivor(
    survivor_name: str,
    days: int = TRACKING_CONFIRM_DAYS,
) -> Dict[str, Any]:
    """
    追踪独苗接下来 N 天的表现，确认是否为真信号。

    确认信号（出现任意2个即确认）：
      1. 缩量回踩不破逆势日低点
      2. 再次通杀时继续逆势（最强确认）
      3. 板块内二线龙头开始跟涨

    Args:
        survivor_name: 独苗板块名称
        days: 追踪天数

    Returns:
        {
            "name": 板块名,
            "status": "CONFIRMED_MAINLINE"|"CULTIVATING"|"FALSE_SIGNAL",
            "confirm_signals": [确认信号列表],
            "tracking_history": [每日追踪记录],
        }
    """
    history = fetch_sector_history(survivor_name, days=days + 10)

    if history.empty:
        return {
            "name": survivor_name,
            "status": "INSUFFICIENT_DATA",
            "confirm_signals": [],
            "tracking_history": [],
        }

    # 逆势日数据：最近一次独苗出现日
    # 从追踪文件中读取
    tracking = _load_tracking()
    survivor_record = tracking.get(survivor_name)

    if not survivor_record:
        return {
            "name": survivor_name,
            "status": "NO_RECORD",
            "confirm_signals": [],
            "tracking_history": [],
        }

    survivor_low = survivor_record.get("low", 0)
    survivor_date = survivor_record.get("date", "")

    confirm_signals = []
    tracking_history = []

    recent = history.tail(days)

    for i, (_, row) in enumerate(recent.iterrows()):
        day_info = {
            "date": str(row.get("date", "")),
            "close": _safe_float(row.get("close", 0)),
            "change_pct": _safe_float(row.get("change_pct", 0)),
            "volume": _safe_float(row.get("volume", 0)),
        }
        tracking_history.append(day_info)

    # 确认信号1：缩量回踩不破逆势日低点
    recent_changes = recent["change_pct"].values if "change_pct" in recent.columns else []
    recent_volumes = recent["volume"].values if "volume" in recent.columns else []
    recent_lows = recent["low"].values if "low" in recent.columns else recent["close"].values

    if len(recent_changes) >= 3:
        avg_vol = np.mean(recent_volumes) if len(recent_volumes) > 0 else 0
        last_vol = recent_volumes[-1] if len(recent_volumes) > 0 else 0

        # 最近几日缩量
        if avg_vol > 0 and last_vol < avg_vol * 0.8:
            # 且价格没有跌破独苗日低点
            if survivor_low > 0 and min(recent_lows) >= survivor_low * 0.98:
                confirm_signals.append("缩量回踩不破逆势日低点 ✅")

    # 确认信号2：继续逆势（需要实时数据对比大盘）
    # 注：此信号需要当天同时获取市场宽度，暂标记为"需实时检测"
    consecutive_up = _count_consecutive(
        pd.Series(recent_changes), condition="up"
    ) if len(recent_changes) > 0 else 0
    if consecutive_up >= 2:
        confirm_signals.append(f"追踪期连续 {consecutive_up} 日收涨，走势独立 ✅")

    # 确认信号3：二线龙头跟涨（需要获取板块内成分股数据）
    # 注：暂标记为"需成分股数据"

    # 等级判定
    if len(confirm_signals) >= 3:
        status = "CONFIRMED_MAINLINE"
    elif len(confirm_signals) >= 1:
        status = "CULTIVATING"
    else:
        status = "FALSE_SIGNAL"

    return {
        "name": survivor_name,
        "status": status,
        "survivor_date": survivor_date,
        "survivor_low": survivor_low,
        "confirm_signals": confirm_signals,
        "tracking_history": tracking_history,
    }

def _load_tracking() -> Dict[str, Any]:
    """加载追踪文件。"""
    if not os.path.exists(_TRACKING_FILE):
        return {}
    try:
        with open(_TRACKING_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_tracking(tracking: Dict[str, Any]):
    """保存追踪文件。"""
    os.makedirs(os.path.dirname(_TRACKING_FILE), exist_ok=True)
    with open(_TRACKING_FILE, "w", encoding="utf-8") as f:
        json.dump(tracking, f, ensure_ascii=False, indent=2)

def save_survivor_record(
    name: str,
    date: str,
    change_pct: float,
    close: float,
    low: float,
    score: int,
    level: str,
):
    """保存独苗记录到追踪文件（供持续追踪使用）。"""
    tracking = _load_tracking()
    tracking[name] = {
        "date": date,
        "change_pct": change_pct,
        "close": close,
        "low": low,
        "score": score,
        "level": level,
        "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    _save_tracking(tracking)

def clear_tracking():
    """清空追踪文件。"""
    if os.path.exists(_TRACKING_FILE):
        os.remove(_TRACKING_FILE)
