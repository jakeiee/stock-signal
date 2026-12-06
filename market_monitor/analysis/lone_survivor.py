"""
独苗识别信号模块 — Lone Survivor Detection.

核心逻辑（源自股痴养心博主框架）：
  "通杀日"唯一逆势品种 → 有资金在刻意培养 → 持续观察确认 → 可能成为小主线

数据源（混合方案）：
  - 通杀日判定：东方财富行业板块（~86个），代表真实行业资金流向
  - 独苗识别：东方财富概念板块（~993个，过滤噪声后~200个），精确定位主题

信号流程：
  1. 用行业板块判断是否为通杀日（大面积杀跌）
  2. 如果是通杀日，在概念板块中筛选逆势上涨的"独苗"
  3. 对独苗进行四维打分（逆势力-位置力-持续力-催化力）
  4. 多日追踪确认真假信号

使用示例：
    from market_monitor.analysis.lone_survivor import LoneSurvivorTracker

    tracker = LoneSurvivorTracker()
    result = tracker.detect()
    if result["is_slaughter_day"]:
        for s in result["survivors"]:
            print(f"独苗: {s['name']}, 主线潜力分: {s['total_score']}")
"""

import os
import json
import re
import time
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple

import pandas as pd
import numpy as np

# ── 路径配置 ─────────────────────────────────────────────────────────────────
_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
_TRACKING_FILE = os.path.join(_DATA_DIR, "lone_survivor_tracking.json")

# ── 阈值配置 ─────────────────────────────────────────────────────────────────
# 通杀日判定（基于行业板块）
SLAUGHTER_UP_RATIO = 0.20        # 上涨行业占比 < 20%
SLAUGHTER_MARKET_DROP = -1.5     # 大盘跌幅 > 1.5%

# 独苗筛选（基于概念板块）
SURVIVOR_MIN_CHANGE = 0.5        # 逆势最小涨幅 0.5%

# 打分权重
SCORE_MOMENTUM_MAX = 30          # 逆势力满分
SCORE_POSITION_MAX = 25          # 位置力满分
SCORE_PERSISTENCE_MAX = 25       # 持续力满分
SCORE_CATALYST_MAX = 20          # 催化力满分

# 追踪确认
TRACKING_CONFIRM_DAYS = 5        # 追踪确认天数

# ── 概念板块噪声过滤关键词 ──────────────────────────────────────────────────
# 东方财富概念板块中有大量不是投资主题的标签
_CONCEPT_NOISE_PATTERNS = [
    # 交易机制/通道
    '融资融券', '深股通', '沪股通', '转融券', '转债标的',
    # 指数成分
    '富时罗素', 'MSCI', '标准普尔', '中证500', '沪深300', '上证50',
    '上证180', '深证100', '创业板指', '科创50', '中证1000', '国证2000',
    '深成500', '上证380', 'HS300', '央视50', '创业成份',
    # 机构/持仓标签
    'QFII', '机构重仓', '基金重仓', '社保', '信托重仓',
    '券商重仓', '保险重仓', '养老金', '国家队', '陆股通',
    '茅指数', '宁组合',
    # 风格/规模
    '百元股', '小盘', '大盘', '中盘', '微盘', '低价', '高价',
    '趋势股', '活跃股', '题材股', '专精特新',
    # 时间
    '昨日', '最近', '上周', '本周', '近日', '次新', '近端', '远端',
    # 地域（板块$ = 广东板块/江苏板块等）
    '板块$', '特区', '自贸', '西部大开发', '京津冀', '粤港澳',
    '长江三角', '海南自贸', '雄安新区', '东北振兴',
    # 综合/风格指数
    '创业板综', '中小综指', '全A等权', 'AH股', 'B股',
    'ST股', '破净', '破发', '破增',
    # 太宽泛
    '央国企改革', '国企改革', '一带一路',
    # 财务标签
    '预增', '预减', '预亏', '扭亏', '绩优', '高股息', '高送转', '送转',
    # 其他噪声
    '东方财富', '股权转让', '壳资源', '举牌', '数字孪生',
    # 申万二三级重复（Ⅱ$|Ⅲ$）
    'Ⅱ$', 'Ⅲ$',
]


def _is_concept_noise(name: str) -> bool:
    """判断概念板块名称是否为噪声。"""
    if len(name) > 10:
        return True
    for pattern in _CONCEPT_NOISE_PATTERNS:
        if re.search(pattern, name):
            return True
    return False

# ── 已知催化剂字典（人工维护）─────────────────────────────────────────────────
# 当有大事件时（如宇树IPO、Optimus量产），手动添加到此字典
KNOWN_CATALYSTS: Dict[str, List[Dict]] = {}


def register_catalyst(sector_keyword: str, event: str, date: str, score: int = 20):
    """注册板块催化剂（供外部调用）。"""
    if sector_keyword not in KNOWN_CATALYSTS:
        KNOWN_CATALYSTS[sector_keyword] = []
    KNOWN_CATALYSTS[sector_keyword].append({
        "event": event,
        "date": date,
        "score": min(score, SCORE_CATALYST_MAX),
    })


# ═════════════════════════════════════════════════════════════════════════════
# Step 1: 判断通杀日（基于行业板块）
# ═════════════════════════════════════════════════════════════════════════════

def detect_slaughter_day(
    industry_sectors: List[Dict],
    market_change: float = 0.0,
) -> Dict[str, Any]:
    """
    基于行业板块判断是否为通杀日。

    两条判据（都满足才是通杀日）：
      1. 上涨行业占比 < SLAUGHTER_UP_RATIO（20%），即 80%+ 行业在跌
      2. 大盘跌幅 > SLAUGHTER_MARKET_DROP（1.5%）

    用行业板块（~86个）而非概念板块的原因是：行业代表真实的资金流向，
    不会被"瓷砖地板""食用菌"等噪声概念干扰。

    Args:
        industry_sectors: 行业板块行情列表
        market_change: 大盘涨跌幅（辅助判据）

    Returns:
        {
            "is_slaughter_day": bool,
            "reasons": [判据说明],
            "up_ratio": 上涨占比,
            "up_count/down_count/total": 计数,
        }
    """
    if not industry_sectors:
        return {
            "is_slaughter_day": False,
            "reasons": ["无行业板块数据"],
            "up_ratio": 0.0,
            "up_count": 0,
            "down_count": 0,
            "total": 0,
        }

    breadth = fetch_market_breadth(industry_sectors)
    up_ratio = breadth["up_ratio"]
    up_count = breadth["up_count"]
    down_count = breadth["down_count"]
    total = breadth["total"]

    reasons = []
    is_slaughter = True

    # 判据1：上涨行业占比
    if up_ratio < SLAUGHTER_UP_RATIO:
        reasons.append(f"上涨行业仅 {up_count}/{total}（{up_ratio:.1%}）→ 通杀 ✓")
    else:
        is_slaughter = False
        reasons.append(f"上涨行业 {up_count}/{total}（{up_ratio:.1%}）→ 未达 {SLAUGHTER_UP_RATIO:.0%} 阈值")

    # 判据2：大盘跌幅
    if abs(market_change) >= abs(SLAUGHTER_MARKET_DROP):
        reasons.append(f"大盘跌幅 {market_change:+.1f}% → 通杀 ✓")
    else:
        is_slaughter = False
        reasons.append(f"大盘跌幅 {market_change:+.1f}% → 未达 {SLAUGHTER_MARKET_DROP:+.0f}% 阈值")

    return {
        "is_slaughter_day": is_slaughter,
        "reasons": reasons,
        "up_ratio": up_ratio,
        "up_count": up_count,
        "down_count": down_count,
        "total": total,
    }
# 当有大事件时（如宇树IPO、Optimus量产），手动添加到此字典
# key: 板块名称关键词, value: {"event": 事件描述, "date": 事件日期, "score": 催化力得分}
KNOWN_CATALYSTS: Dict[str, List[Dict]] = {}


def register_catalyst(sector_keyword: str, event: str, date: str, score: int = 20):
    """注册板块催化剂（供外部调用，如从飞书机器人推送时自动填入）。"""
    if sector_keyword not in KNOWN_CATALYSTS:
        KNOWN_CATALYSTS[sector_keyword] = []
    KNOWN_CATALYSTS[sector_keyword].append({
        "event": event,
        "date": date,
        "score": min(score, SCORE_CATALYST_MAX),
    })


# ── 辅助函数 ─────────────────────────────────────────────────────────────────

def _safe_float(val, default: float = 0.0) -> float:
    """安全转换为 float。"""
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def _retry(fn, tries: int = 3, delay: float = 1.0):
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


# ── 数据获取 ──────────────────────────────────────────────────────────────────

def fetch_sector_data(date: Optional[str] = None) -> List[Dict]:
    """
    获取板块当日行情数据（东方财富概念板块实时行情）。

    使用 stock_board_change_em 获取带实时涨跌幅的板块数据。
    非交易日时自动标记。

    Args:
        date: 日期（YYYYMMDD），默认最新交易日

    Returns:
        板块行情列表，每项包含: name, change_pct, net_inflow
    """
    if date is None:
        date = datetime.now().strftime("%Y%m%d")

    try:
        import akshare as ak
        # 东方财富概念板块实时行情（含涨跌幅）
        df = ak.stock_board_change_em()

        if df is None or df.empty:
            return []

        sectors = []
        all_zero = True  # 检测是否为非交易日（全部涨跌幅为0）

        for _, row in df.iterrows():
            change = _safe_float(row.get("涨跌幅", 0))
            if abs(change) > 0.01:
                all_zero = False

            sectors.append({
                "name": str(row.get("板块名称", "")),
                "code": str(row.get("板块代码", "")),
                "change_pct": change,
                "net_inflow": _safe_float(row.get("主力净流入", 0)),
            })

        # 非交易日标记
        if all_zero and len(sectors) > 0:
            print(f"[独苗识别] ⚠️ 所有板块涨跌幅为0，可能是非交易日")

        return sectors
    except ImportError:
        print("[独苗识别] akshare 未安装")
        return []
    except Exception as e:
        print(f"[独苗识别] 获取板块数据失败: {e}")
        return []


def fetch_sector_history(sector_name: str, days: int = 60) -> pd.DataFrame:
    """
    获取板块历史行情（用于独苗追踪与位置力/持续力打分）。

    数据源：L1 适配层 get_sector_daily（优先映射到新浪「中证行业指数」，
    如 有色金属→sh000823；映射不到回东财行业历史）。
    """
    from market_monitor.data_sources.market_index import get_sector_daily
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


def fetch_market_breadth(sectors: Optional[List[Dict]] = None) -> Dict[str, Any]:
    """
    从板块数据推断市场宽度（上涨板块数、下跌板块数等）。

    由于 akshare 没有直接的涨跌家数 API，从板块涨跌幅数据推断。

    Args:
        sectors: 板块行情列表（可选，如未提供则单独获取）

    Returns:
        {"up_count": 上涨数, "down_count": 下跌数, "total": 总数}
    """
    if sectors is None:
        sectors = fetch_sector_data()

    if not sectors:
        return _default_breadth()

    up_count = sum(1 for s in sectors if s.get("change_pct", 0) > 0)
    down_count = sum(1 for s in sectors if s.get("change_pct", 0) < 0)
    total = len(sectors)

    # 涨停数：估算——涨幅超过 9% 的板块数 × 板块内的平均涨停数
    # 简洁起见，暂不精确计算涨停家数
    surge_count = sum(1 for s in sectors if s.get("change_pct", 0) > 5)

    return {
        "up_count": up_count,
        "down_count": down_count,
        "total": total,
        "surge_count": surge_count,  # 替代涨停数的近似值
        "limit_up": surge_count,      # 兼容旧代码
        "limit_down": sum(1 for s in sectors if s.get("change_pct", 0) < -5),
    }


def _default_breadth() -> Dict:
    return {"up_count": 0, "down_count": 0, "total": 0, "surge_count": 0, "limit_up": 0, "limit_down": 0}


# ═════════════════════════════════════════════════════════════════════════════
# 数据获取（混合数据源）
# ═════════════════════════════════════════════════════════════════════════════

def fetch_industry_data() -> List[Dict]:
    """
    获取行业板块实时行情（用于通杀日判定）。

    数据源优先级（2026-07-13 排查后调整）：
      1. 东方财富行业板块 spot（stock_board_industry_spot_em，~86个，实时最快）
         —— 东财限流时 ConnectionError，则回落；
      2. 申万一级行业（sw_index_first_info + index_hist_sw，31个，规范干净）
         —— 东财 spot 失败时作为更优 fallback（比概念板块噪声小）；
      3. 仍失败 → 返回 []，由 detect() 回落概念板块兜底。

    申万一级行业虽需循环 31 次历史请求，但历史接口缓存好、通常稳定，
    且分类规范（无「瓷砖地板」类噪声），更适合通杀日判定。
    """
    # 1) 东财行业 spot（实时优先）
    try:
        import akshare as ak
        df = ak.stock_board_industry_spot_em()
        if df is not None and not df.empty:
            sectors = []
            for _, row in df.iterrows():
                sectors.append({
                    "name": str(row.get("板块名称", "")),
                    "change_pct": _safe_float(row.get("板块涨跌幅", 0)),
                })
            if sectors:
                print(f"[独苗识别] 行业板块数据: {len(sectors)} 个")
                return sectors
    except Exception as e:
        print(f"[独苗识别] 行业板块 spot 获取失败: {e}，回落申万一级行业")

    # 2) 申万一级行业（干净 fallback）
    try:
        import akshare as ak
        info = _retry(lambda: ak.sw_index_first_info())
        sectors = []
        for _, row in info.iterrows():
            code = str(row.get("行业代码", ""))
            name = str(row.get("行业名称", ""))
            try:
                h = _retry(lambda: ak.index_hist_sw(symbol=code, period="day"), tries=2, delay=1.0)
                if h is None or len(h) < 2:
                    continue
                closes = pd.to_numeric(h["收盘"], errors="coerce")
                c0, c1 = closes.iloc[-2], closes.iloc[-1]
                if pd.isna(c0) or pd.isna(c1) or c0 == 0:
                    continue
                sectors.append({"name": name, "change_pct": round((c1 / c0 - 1) * 100, 2)})
            except Exception:
                continue
        if sectors:
            print(f"[独苗识别] 行业板块数据(申万一级): {len(sectors)} 个")
            return sectors
    except Exception as e:
        print(f"[独苗识别] 申万一级行业获取失败: {e}")

    return []


def fetch_concept_data() -> List[Dict]:
    """
    获取东方财富概念板块实时行情（用于独苗识别）。

    数据源：stock_board_change_em
    原始约 993 个概念，过滤噪声后约 200 个有效投资主题。
    返回结构：name, change_pct, net_inflow

    该数据源在交易日和非交易日均可访问（返回最新交易日数据）。
    """
    try:
        import akshare as ak
        df = ak.stock_board_change_em()

        if df is None or df.empty:
            return []

        sectors = []
        noise_count = 0
        for _, row in df.iterrows():
            name = str(row.get("板块名称", ""))
            if _is_concept_noise(name):
                noise_count += 1
                continue

            sectors.append({
                "name": name,
                "change_pct": _safe_float(row.get("涨跌幅", 0)),
                "net_inflow": _safe_float(row.get("主力净流入", 0)),
            })

        if sectors:
            print(f"[独苗识别] 概念板块数据: {len(sectors)} 个（过滤 {noise_count} 个噪声）")
        return sectors
    except Exception as e:
        print(f"[独苗识别] 概念板块获取失败: {e}")
        return []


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


# ═════════════════════════════════════════════════════════════════════════════
# Step 2: 筛选独苗
# ═════════════════════════════════════════════════════════════════════════════

def find_survivors(concept_sectors: List[Dict]) -> List[Dict]:
    """
    在概念板块中找到通杀日逆势上涨的品种。

    筛选条件：
      - 当日涨幅 > SURVIVOR_MIN_CHANGE（0.5%）
      - 独苗数量 ≤ 3（否则为普反，非独苗信号）

    Args:
        concept_sectors: 过滤后的概念板块行情列表

    Returns:
        独苗列表
    """
    if not concept_sectors:
        return []

    survivors = []
    for s in concept_sectors:
        change = s.get("change_pct", 0)
        if change < SURVIVOR_MIN_CHANGE:
            continue

        survivors.append({
            "name": s.get("name", ""),
            "code": s.get("code", ""),
            "change_pct": round(change, 2),
            "net_inflow": s.get("net_inflow", 0),
            "close": 0,
            "volume_ratio": 1.0,
        })

    # 独苗太多 → 普反，非独苗
    if len(survivors) > 3:
        return []

    return survivors


# ═════════════════════════════════════════════════════════════════════════════
# Step 3: 独苗打分
# ═════════════════════════════════════════════════════════════════════════════

def score_momentum(survivor: Dict, sector_history: Optional[pd.DataFrame] = None) -> Tuple[int, List[str]]:
    """
    逆势力评分（0-30分）。

    因子：
      - 当日涨幅（越大越好）
      - 资金净流入（stock_board_change_em 的主力净流入）
    """
    score = 0
    reasons = []

    change = survivor.get("change_pct", 0)

    # 子因子1：涨幅
    if change > 5:
        score += 20
        reasons.append(f"大涨 {change:.1f}%")
    elif change > 3:
        score += 15
        reasons.append(f"强劲 {change:.1f}%")
    elif change > 2:
        score += 10
        reasons.append(f"温和 {change:.1f}%")
    elif change > 0.5:
        score += 5

    # 子因子2：资金净流入（主力态度）
    net_inflow = survivor.get("net_inflow", 0)
    if net_inflow > 1e8:           # 净流入 > 1亿
        score += 10
        reasons.append(f"主力净流入 {net_inflow/1e8:.1f}亿")
    elif net_inflow > 1e7:         # > 1000万
        score += 5

    return min(score, SCORE_MOMENTUM_MAX), reasons


def score_position(survivor: Dict, sector_history: Optional[pd.DataFrame] = None) -> Tuple[int, List[str]]:
    """
    位置力评分（0-25分）。

    因子：
      - 距60日高点距离（越低越好，有爆发空间）
      - 距60日低点距离（离底部越近越安全）
    """
    score = 0
    reasons = []

    if sector_history is not None and len(sector_history) >= 60:
        recent = sector_history.tail(60)
        high_60 = recent["high"].max() if "high" in recent.columns else recent["close"].max()
        low_60 = recent["low"].min() if "low" in recent.columns else recent["close"].min()
        close = survivor.get("close", 0)

        if high_60 > 0:
            pct_from_high = (close - high_60) / high_60

            if pct_from_high < -0.15:
                score += 20
                reasons.append(f"距60日高点 {pct_from_high:.0%}，低位爆发空间大")
            elif pct_from_high < -0.10:
                score += 15
                reasons.append(f"距60日高点 {pct_from_high:.0%}")
            elif pct_from_high < -0.05:
                score += 10
            elif pct_from_high > 0:  # 已在高位
                reasons.append("已在60日高点附近，独苗可能是诱多")
                # 不加分
            else:
                score += 5

        # 距底部距离（越近越安全）
        if low_60 > 0:
            pct_from_low = (close - low_60) / low_60
            if pct_from_low < 0.10:
                score += 5
                reasons.append(f"距底部仅 {pct_from_low:.0%}，安全边际高")

    return min(score, SCORE_POSITION_MAX), reasons


def score_persistence(survivor: Dict, sector_history: Optional[pd.DataFrame] = None) -> Tuple[int, List[str]]:
    """
    持续力评分（0-25分）。

    回溯过去5个交易日（博主用的回溯窗口），统计逆势次数：
      - 3次以上 → "已形成独立走势"
      - 2次 → "在培养中"
      - 1次（仅今日）→ "可能偶然"
    """
    score = 0
    reasons = []

    if sector_history is not None and len(sector_history) >= 5:
        recent = sector_history.tail(5)

        # 统计过去5天中逆势上涨的天数
        if "change_pct" in recent.columns:
            up_days = sum(1 for v in recent["change_pct"] if v > 0)

            if up_days >= 3:
                score += 25
                reasons.append(f"过去5天 {up_days} 次逆势，已形成独立走势")
            elif up_days == 2:
                score += 15
                reasons.append(f"过去5天 {up_days} 次逆势，资金在培养中")
            elif up_days == 1:
                score += 5
                reasons.append("仅今日逆势，可能偶然，需继续观察")

    return min(score, SCORE_PERSISTENCE_MAX), reasons


def score_catalyst(survivor_name: str) -> Tuple[int, List[str]]:
    """
    催化力评分（0-20分）。

    从 KNOWN_CATALYSTS 字典中查找匹配的催化剂：
      - 有明确产业催化剂（IPO/量产/政策）→ 20分
      - 有模糊预期无时间表 → 10分
      - 无任何催化剂 → 0分（纯资金行为，不可靠）
    """
    score = 0
    reasons = []

    for keyword, events in KNOWN_CATALYSTS.items():
        if keyword in survivor_name:
            for event in events:
                score += event.get("score", 0)
                reasons.append(f"催化剂: {event.get('event', '')} ({event.get('date', '')})")

    return min(score, SCORE_CATALYST_MAX), reasons


def score_survivor(
    survivor: Dict,
    sector_history: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    对独苗品种进行四维综合打分。

    Args:
        survivor: 独苗基本信息
        sector_history: 板块历史行情 DataFrame（可选，提升精度）

    Returns:
        {
            "name": 板块名,
            "total_score": 总分 (0-100),
            "level": "POTENTIAL_MAINLINE"|"WATCH"|"WEAK_SIGNAL",
            "breakdown": { 各维度得分和原因 },
            "suggestion": 操作建议,
        }
    """
    # 四维打分
    m_score, m_reasons = score_momentum(survivor, sector_history)
    p_score, p_reasons = score_position(survivor, sector_history)
    s_score, s_reasons = score_persistence(survivor, sector_history)
    c_score, c_reasons = score_catalyst(survivor.get("name", ""))

    total = m_score + p_score + s_score + c_score

    # 等级判定
    if total >= 60:
        level = "POTENTIAL_MAINLINE"
        suggestion = "有主线培养潜力 → 小仓位试探，持续追踪"
    elif total >= 40:
        level = "WATCH"
        suggestion = "值得关注 → 加入观察列表，等二次确认"
    else:
        level = "WEAK_SIGNAL"
        suggestion = "信号不够强 → 可能是偶然或诱多，暂不参与"

    return {
        "name": survivor.get("name", ""),
        "code": survivor.get("code", ""),
        "change_pct": survivor.get("change_pct", 0),
        "close": survivor.get("close", 0),
        "volume_ratio": survivor.get("volume_ratio", 1.0),
        "total_score": total,
        "level": level,
        "suggestion": suggestion,
        "breakdown": {
            "momentum": {"score": m_score, "max": SCORE_MOMENTUM_MAX, "reasons": m_reasons},
            "position": {"score": p_score, "max": SCORE_POSITION_MAX, "reasons": p_reasons},
            "persistence": {"score": s_score, "max": SCORE_PERSISTENCE_MAX, "reasons": s_reasons},
            "catalyst": {"score": c_score, "max": SCORE_CATALYST_MAX, "reasons": c_reasons},
        },
    }


# ═════════════════════════════════════════════════════════════════════════════
# Step 4: 多日追踪
# ═════════════════════════════════════════════════════════════════════════════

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


# ═════════════════════════════════════════════════════════════════════════════
# 追踪文件管理
# ═════════════════════════════════════════════════════════════════════════════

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


# ═════════════════════════════════════════════════════════════════════════════
# 主入口：LoneSurvivorTracker
# ═════════════════════════════════════════════════════════════════════════════

class LoneSurvivorTracker:
    """
    独苗识别追踪器。

    封装完整的独苗识别流程：
      1. detect() — 单日检测
      2. track() — 多日追踪
      3. report() — 生成报告

    使用示例：
        tracker = LoneSurvivorTracker()
        result = tracker.detect()

        if result["is_slaughter_day"] and result["survivors"]:
            for s in result["survivors"]:
                print(f"⚡ 独苗: {s['name']} (主线潜力分: {s['total_score']})")

        # 第二天追踪
        track = tracker.track("机器人", days=3)
        print(f"追踪状态: {track['status']}")
    """

    def __init__(self, save_tracking: bool = True):
        """
        Args:
            save_tracking: 是否自动保存追踪记录到文件
        """
        self.save_tracking = save_tracking
        self.last_result: Optional[Dict] = None

    def detect(
        self,
        date: Optional[str] = None,
        market_change: float = 0.0,
    ) -> Dict[str, Any]:
        """
        单日独苗检测（混合数据源）。

        流程：
          1. 获取行业板块数据（~86个）→ 判断通杀日
          2. 获取概念板块数据（~200个有效）→ 找独苗并打分

        Args:
            date: 日期 YYYYMMDD
            market_change: 大盘涨跌幅

        Returns:
            完整检测结果
        """
        if date is None:
            date = datetime.now().strftime("%Y%m%d")

        print(f"[独苗识别] 开始检测 {date}...", flush=True)

        # 1. 获取行业板块 → 判断通杀日
        industries = fetch_industry_data()
        data_source = "industry"  # 行业板块

        if not industries:
            # 回落：用概念板块兜底（非交易日时行业API可能断连）
            print("[独苗识别] 行业板块不可用，回落使用概念板块")
            concepts = fetch_concept_data()
            industries = concepts
            data_source = "concept_fallback"  # 概念板块兜底，精度降低

        slaughter = detect_slaughter_day(industries, market_change)

        result = {
            "date": date,
            "is_slaughter_day": slaughter["is_slaughter_day"],
            "slaughter_detail": slaughter,
            "survivors": [],
            "total_industries": len(industries),
            "data_source": data_source,
        }

        # 2. 如果通杀日 → 在概念板块中找独苗
        if slaughter["is_slaughter_day"]:
            concepts = fetch_concept_data()

            if not concepts:
                print("[独苗识别] 概念板块不可用")
                self.last_result = result
                return result

            survivors = find_survivors(concepts)

            scored_survivors = []
            for s in survivors:
                scored = score_survivor(s, sector_history=None)
                scored_survivors.append(scored)

                if self.save_tracking and scored["total_score"] >= 40:
                    save_survivor_record(
                        name=scored["name"],
                        date=date,
                        change_pct=scored["change_pct"],
                        close=0,
                        low=0,
                        score=scored["total_score"],
                        level=scored["level"],
                    )

            scored_survivors.sort(key=lambda x: x["total_score"], reverse=True)
            result["survivors"] = scored_survivors

            if scored_survivors:
                names = [s["name"] for s in scored_survivors]
                scores = [s["total_score"] for s in scored_survivors]
                print(f"[独苗识别] 通杀日！发现 {len(scored_survivors)} 个独苗: {list(zip(names, scores))}")
            else:
                print(f"[独苗识别] 通杀日，但无独苗（普杀或普反）")
        else:
            print(f"[独苗识别] 非通杀日（上涨行业 {slaughter['up_ratio']:.1%}）")

        self.last_result = result
        return result

    def track(self, name: str, days: int = TRACKING_CONFIRM_DAYS) -> Dict[str, Any]:
        """
        追踪已识别的独苗。

        Args:
            name: 板块名称
            days: 追踪天数

        Returns:
            追踪结果
        """
        return track_survivor(name, days)

    def list_tracking(self) -> List[Dict]:
        """列出所有正在追踪的独苗。"""
        tracking = _load_tracking()
        return [
            {"name": name, **info}
            for name, info in tracking.items()
        ]

    def report(self) -> Dict[str, Any]:
        """生成信号报告。"""
        tracking = self.list_tracking()

        report = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "active_tracking": len(tracking),
            "survivors_by_level": {
                "potential_mainline": [],
                "watch": [],
                "weak": [],
            },
        }

        for t in tracking:
            level = t.get("level", "WEAK_SIGNAL")
            if level == "POTENTIAL_MAINLINE":
                report["survivors_by_level"]["potential_mainline"].append(t)
            elif level == "WATCH":
                report["survivors_by_level"]["watch"].append(t)
            else:
                report["survivors_by_level"]["weak"].append(t)

        return report

    def _empty_result(self, date: str) -> Dict:
        return {
            "date": date,
            "is_slaughter_day": False,
            "slaughter_detail": {"reasons": ["无板块数据"]},
            "survivors": [],
            "total_sectors": 0,
        }


# ═════════════════════════════════════════════════════════════════════════════
# 测试入口
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    # 注册测试催化剂
    register_catalyst("机器人", "宇树科技IPO", "2026-06-01", 15)
    register_catalyst("机器人", "特斯拉Optimus量产", "2026-Q3", 10)

    # 运行检测
    tracker = LoneSurvivorTracker()
    result = tracker.detect()

    print(f"\n{'='*60}")
    print(f"独苗识别报告 - {result['date']}")
    print(f"{'='*60}")
    ds = result.get('data_source', 'unknown')
    ds_label = "行业板块（精）" if ds == "industry" else "概念板块兜底（粗）"
    print(f"数据源: {ds_label}")
    print(f"通杀日: {'是 ✅' if result['is_slaughter_day'] else '否'}")
    print(f"检测板块: {result.get('total_industries', 0)} 个")
    sd = result.get('slaughter_detail', {})
    print(f"上涨占比: {sd.get('up_ratio', 0):.1%}")
    if sd.get('reasons'):
        print(f"判据详情:")
        for r in sd['reasons']:
            print(f"  • {r}")

    if result["survivors"]:
        print(f"\n📌 独苗品种:")
        for s in result["survivors"]:
            print(f"\n  [{s['level']}] {s['name']} ({s['change_pct']:+.2f}%)")
            print(f"  总分: {s['total_score']}/100")
            print(f"  建议: {s['suggestion']}")
            for dim, data in s["breakdown"].items():
                if data["reasons"]:
                    print(f"  {dim}: {data['score']}/{data['max']} → {'; '.join(data['reasons'])}")
    else:
        if result["is_slaughter_day"]:
            print(f"\n无独苗品种（可能是普杀或普反）")

    # 追踪
    if result["survivors"]:
        print(f"\n{'='*60}")
        print(f"追踪确认...")
        for s in result["survivors"][:2]:  # 只追踪前2个
            track = tracker.track(s["name"], days=5)
            print(f"\n  {s['name']}: {track['status']}")
            if track["confirm_signals"]:
                for sig in track["confirm_signals"]:
                    print(f"    {sig}")
