"""独苗识别的数据获取（板块快照与历史，取数经 data_access）。

从 market_monitor/analysis/lone_survivor.py 拆出。
"""
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
import pandas as pd
from market_monitor.analysis.lone_survivor_config import _is_concept_noise


def _safe_float(val, default: float = 0.0) -> float:
    """安全转换为 float。"""
    try:
        return float(val)
    except (ValueError, TypeError):
        return default

def _ma(series: pd.Series, window: int) -> pd.Series:
    """移动平均。"""
    return series.rolling(window=window, min_periods=1).mean()

def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """计算 RSI。"""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1/period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))

def _count_consecutive(series: pd.Series, condition: str = "up") -> int:
    """统计连续涨/跌天数。"""
    if condition == "up":
        mask = series > 0
    elif condition == "down":
        mask = series < 0
    else:
        return 0

    count = 0
    for val in reversed(mask.values):
        if val:
            count += 1
        else:
            break
    return count

def fetch_sector_data(date: Optional[str] = None) -> List[Dict]:
    """
    获取板块当日行情数据（东方财富板块快照）。

    取数下沉到 data_access.market.sector_spot；本函数只保留非交易日提示。
    非交易日（全部涨跌幅为 0）由数据层以 all_zero 标记。

    Args:
        date: 日期（YYYYMMDD），默认最新交易日

    Returns:
        板块行情列表，每项包含: name, code, change_pct, net_inflow
    """
    from data_access.market.sector_spot import fetch_board_change_snapshot

    res = fetch_board_change_snapshot()
    sectors = res.get("rows") or []
    if not sectors:
        print(f"[独苗识别] 获取板块数据失败: {res.get('error')}")
        return []

    if res.get("all_zero"):
        print("[独苗识别] ⚠️ 所有板块涨跌幅为0，可能是非交易日")

    return sectors

def fetch_sector_history(sector_name: str, days: int = 60) -> pd.DataFrame:
    """
    获取板块历史行情（用于独苗追踪与位置力/持续力打分）。

    数据源：L1 适配层 get_sector_daily（优先映射到新浪「中证行业指数」，
    如 有色金属→sh000823；映射不到回东财行业历史）。
    """
    from data_access.market.market_index import get_sector_daily
    try:
        res = get_sector_daily(sector_name, days=days)
        df = res.get("df")
        if df is None or df.empty:
            print(f"[独苗识别] 板块 {sector_name} 无历史数据（源={res.get('source')}）")
            return pd.DataFrame()
        return df.reset_index(drop=True)
    except Exception as e:
        print(f"[独苗识别] 获取 {sector_name} 历史行情失败: {e}")
        return pd.DataFrame()

def _default_breadth() -> Dict:
    return {"up_count": 0, "down_count": 0, "total": 0, "surge_count": 0, "limit_up": 0, "limit_down": 0}

def fetch_industry_data() -> List[Dict]:
    """
    获取行业板块实时行情（用于通杀日判定）。

    数据源优先级（取数下沉 data_access.market.sector_spot）：
      1. 东方财富行业板块 spot（~86个，实时最快）—— 限流时 ConnectionError 则回落；
      2. 申万一级行业（31个，规范干净）—— 东财 spot 失败时的 fallback；
      3. 仍失败 → 返回 []，由 detect() 回落概念板块兜底。
    """
    from data_access.market.sector_spot import fetch_industry_snapshot

    res = fetch_industry_snapshot()
    sectors = res.get("rows") or []
    if not sectors:
        print(f"[独苗识别] 行业板块获取失败: {res.get('error')}")
        return []

    print(f"[独苗识别] 行业板块数据: {len(sectors)} 个（源={res.get('source')}）")
    return sectors

def fetch_concept_data() -> List[Dict]:
    """
    获取东方财富概念板块实时行情（用于独苗识别）。

    取数下沉到 data_access.market.sector_spot；噪声过滤属业务规则，保留在此。
    原始约 993 个概念，过滤噪声后约 200 个有效投资主题。
    返回结构：name, change_pct, net_inflow
    """
    from data_access.market.sector_spot import fetch_board_change_snapshot

    res = fetch_board_change_snapshot()
    rows = res.get("rows") or []
    if not rows:
        print(f"[独苗识别] 概念板块获取失败: {res.get('error')}")
        return []

    sectors = []
    noise_count = 0
    for row in rows:
        if _is_concept_noise(row["name"]):
            noise_count += 1
            continue
        sectors.append({
            "name": row["name"],
            "change_pct": row["change_pct"],
            "net_inflow": row["net_inflow"],
        })

    print(f"[独苗识别] 概念板块数据: {len(sectors)} 个（过滤 {noise_count} 个噪声）")
    return sectors

def fetch_market_breadth(sectors: List[Dict]) -> Dict[str, Any]:
    """
    从板块数据推断市场宽度。

    Args:
        sectors: 板块行情列表（行业或概念）

    Returns:
        {"up_count": 上涨数, "down_count": 下跌数, "total": 总数, "up_ratio": 上涨占比}
    """
    if not sectors:
        return {"up_count": 0, "down_count": 0, "total": 0, "up_ratio": 0.0}

    up_count = sum(1 for s in sectors if s.get("change_pct", 0) > 0)
    down_count = sum(1 for s in sectors if s.get("change_pct", 0) < 0)
    total = len(sectors)

    return {
        "up_count": up_count,
        "down_count": down_count,
        "total": total,
        "up_ratio": round(up_count / total, 4) if total > 0 else 0.0,
    }
