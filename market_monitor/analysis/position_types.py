"""仓位管理的数据类型：市场/风格/估值/趋势枚举与配置、止损、分配结果结构。

从 market_monitor/analysis/position_manager.py 拆出。
"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple


class Market(Enum):
    """市场枚举"""
    A_STOCK = "a_stock"      # A股
    HK_STOCK = "hk_stock"     # 港股
    US_STOCK = "us_stock"     # 美股
    CASH = "cash"             # 现金/债券

class Style(Enum):
    """风格枚举"""
    HIGH_ELASTICITY = "high_elasticity"  # 高弹性（科技/成长）
    HIGH_DIVIDEND = "high_dividend"      # 高分红（价值/红利）
    BALANCED = "balanced"                # 均衡配置

class ValuationLevel(Enum):
    """估值水平枚举"""
    EXTREMELY_LOW = "extremely_low"   # 极度低估
    LOW = "low"                       # 低估
    FAIR = "fair"                     # 合理
    HIGH = "high"                     # 偏高
    EXTREMELY_HIGH = "extremely_high" # 极度偏高

class TrendDirection(Enum):
    """趋势方向枚举（基于知行信号）"""
    BULLISH = "bullish"      # 知行买入/知行持有
    BEARISH = "bearish"      # 知行卖出
    NEUTRAL = "neutral"      # 知行观望

@dataclass
class MarketConfig:
    """市场配置"""
    name: str
    market: Market
    max_allocation: float       # 最大仓位上限
    valuation_metric: str        # 估值指标 (PE/PB/CAPE)
    low_threshold: float         # 低估阈值
    high_threshold: float        # 高估阈值

    # 估值调整系数（基于估值百分位）
    coef_extremely_low: float = 1.5
    coef_low: float = 1.2
    coef_fair: float = 1.0
    coef_high: float = 0.7
    coef_extremely_high: float = 0.4

    # 趋势系数
    coef_bullish: float = 1.2
    coef_bearish: float = 0.7
    coef_neutral: float = 1.0

    # 活跃市值信号配置（仅A股使用）
    active_market_cap_signal: str = "neutral"  # bullish/neutral/bearish
    active_market_cap_csv_path: str = ""       # CSV文件路径

@dataclass
class StyleConfig:
    """风格配置"""
    name: str
    style: Style
    max_allocation: float       # 最大仓位上限
    volatility_level: str       # 波动等级 (high/medium/low)
    description: str = ""

@dataclass
class StopLossRule:
    """止损规则"""
    loss_pct: float             # 亏损比例
    action: str                 # 动作 (watch/reduce/quit/double_down)
    description: str = ""
    position_scale: float = 0   # 加仓比例（仅适用于加仓场景）

@dataclass
class PositionAllocation:
    """仓位配置结果"""
    code: str
    name: str
    market: Market
    style: Style

    current_weight: float       # 当前权重
    target_weight: float        # 目标权重
    adjustment: float           # 调整幅度 (+/-)

    valuation_level: ValuationLevel = ValuationLevel.FAIR
    valuation_percentile: float = 50.0
    trend: TrendDirection = TrendDirection.NEUTRAL

    current_loss_pct: float = 0.0
    stop_loss_action: str = ""

    # 估值仓位计算详情
    base_weight: float = 0.0     # 基础仓位
    valuation_coef: float = 1.0  # 估值系数
    trend_coef: float = 1.0     # 趋势系数

@dataclass
class AllocationSummary:
    """配置汇总"""
    generated_at: str
    total_value: float

    # 市场配置
    market_allocations: Dict[str, float] = field(default_factory=dict)
    market_targets: Dict[str, float] = field(default_factory=dict)

    # 风格配置
    style_allocations: Dict[str, float] = field(default_factory=dict)
    style_targets: Dict[str, float] = field(default_factory=dict)

    # 组合指标
    total_equity_ratio: float = 0.0   # 权益仓位占比
    cash_ratio: float = 0.0           # 现金仓位占比
    expected_volatility: float = 0.0   # 预期波动率
    risk_level: str = "medium"         # 风险等级

    # 调仓建议
    rebalance_needed: bool = False
    rebalance_items: List[Dict] = field(default_factory=list)
