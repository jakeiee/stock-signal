"""仓位管理门面。

类型与默认配置拆分到 position_types / position_defaults，
配置读写拆分到 position_config_io；此处保留 PositionManager 与自测入口，
并统一导出，调用方导入方式不变。
"""
import json
import os
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field

from market_monitor.analysis.position_types import (
    AllocationSummary,
    Market,
    MarketConfig,
    PositionAllocation,
    StopLossRule,
    Style,
    StyleConfig,
    TrendDirection,
    ValuationLevel,
)
from market_monitor.analysis.position_coefficients import PositionCoefficientsMixin
from market_monitor.analysis.position_allocation import PositionAllocationMixin
from market_monitor.analysis.position_defaults import (
    CONFIG_FILE_PATH,
    DEFAULT_MARKET_CONFIGS,
    DEFAULT_STOP_LOSS_RULES,
    DEFAULT_STYLE_CONFIGS,
    LOSS_DOLLAR_COST_AVGING,
    PROJECT_ROOT,
)
from market_monitor.analysis.position_config_io import (
    load_config_from_json,
    save_config_to_json,
)


"""
仓位管理系统 - Position Management System

基于估值、趋势、止损的仓位配置引擎

核心功能：
1. 市场仓位配置（A股/港股/美股）
2. 风格仓位配置（高弹性/高分红/均衡）
3. 估值仓位算法（替代凯利公式）
4. 止损规则引擎
5. 动态调仓建议

使用示例：
    from market_monitor.analysis.position_manager import PositionManager, MarketAllocation, StyleAllocation

    # 初始化管理器
    pm = PositionManager()

    # 获取市场仓位建议
    market_alloc = pm.get_market_allocation()

    # 获取风格仓位建议
    style_alloc = pm.get_style_allocation()

    # 计算止损建议
    stop_loss = pm.calculate_stop_loss(current_loss_pct=0.08)

    # 生成调仓建议
    rebalance = pm.suggest_rebalance(positions, valuations)
"""

_config_cache: Dict = {}

class PositionManager(PositionCoefficientsMixin, PositionAllocationMixin):
    """
    仓位管理器

    基于估值、趋势、止损的多维度仓位配置引擎

    算法说明：
    目标仓位 = 基础仓位 × 估值调整系数 × 趋势系数 × 活跃市值系数（A 股专用）

    估值调整系数：
    - PE/PB百分位 < 20%: 1.5 (极度低估)
    - PE/PB百分位 20-40%: 1.2 (低估)
    - PE/PB百分位 40-60%: 1.0 (合理)
    - PE/PB百分位 60-80%: 0.7 (偏高)
    - PE/PB百分位 > 80%: 0.4 (极度偏高)

    趋势系数（基于知行信号）：
    - 知行买入/知行持有: 1.2
    - 知行观望: 1.0
    - 知行卖出: 0.7

    活跃市值系数（仅 A 股，基于知行信号）：
    - 多头信号(bullish): 1.2 (大市值主导，流动性好)
    - 中性信号(neutral): 1.0
    - 空头信号(bearish): 0.7 (小市值主导)
    """

    def __init__(
        self,
        market_configs: Optional[Dict[Market, MarketConfig]] = None,
        style_configs: Optional[Dict[Style, StyleConfig]] = None,
        stop_loss_rules: Optional[List[StopLossRule]] = None,
    ):
        """
        初始化仓位管理器

        Args:
            market_configs: 市场配置字典，默认使用DEFAULT_MARKET_CONFIGS
            style_configs: 风格配置字典，默认使用DEFAULT_STYLE_CONFIGS
            stop_loss_rules: 止损规则列表，默认使用DEFAULT_STOP_LOSS_RULES
        """
        self.market_configs = market_configs or DEFAULT_MARKET_CONFIGS
        self.style_configs = style_configs or DEFAULT_STYLE_CONFIGS
        self.stop_loss_rules = stop_loss_rules or DEFAULT_STOP_LOSS_RULES

        # 加载配置文件中的系数
        self._load_coefficients()

    def _load_coefficients(self) -> None:
        """
        从配置文件加载系数，支持热更新
        """
        global _config_cache
        try:
            if os.path.exists(CONFIG_FILE_PATH):
                with open(CONFIG_FILE_PATH, "r", encoding="utf-8") as f:
                    _config_cache = json.load(f)
        except Exception as e:
            print(f"[仓位管理] 加载配置文件失败: {e}")

    def get_config_coefficients(self) -> Dict:
        """
        获取当前生效的系数配置

        Returns:
            包含所有系数配置的字典
        """
        # 重新加载以获取最新配置
        self._load_coefficients()
        return _config_cache


    def get_valuation_coef(self, percentile: float) -> float:
        """
        根据估值百分位获取调整系数

        Args:
            percentile: 估值百分位 (0-100)

        Returns:
            估值调整系数
        """
        # 从配置文件获取系数
        if "valuation_coefficients" in _config_cache:
            for level, data in _config_cache["valuation_coefficients"].items():
                threshold_max = data.get("threshold_max")
                threshold_min = data.get("threshold_min")

                if threshold_max is not None and percentile < threshold_max:
                    return data.get("coefficient", 1.0)
                elif threshold_min is not None and percentile >= threshold_min:
                    continue  # 需要检查下一个档位

            # 查找最后一个匹配的档位（用于 >= threshold_min 的情况）
            matched_coef = 1.0
            for level, data in _config_cache["valuation_coefficients"].items():
                threshold_min = data.get("threshold_min")
                if threshold_min is not None and percentile >= threshold_min:
                    matched_coef = data.get("coefficient", 1.0)
            return matched_coef

        # 回退到硬编码默认值
        if percentile < 20:
            return 1.5   # 极度低估
        elif percentile < 40:
            return 1.2   # 低估
        elif percentile < 60:
            return 1.0   # 合理
        elif percentile < 80:
            return 0.7   # 偏高
        else:
            return 0.4   # 极度偏高


    def get_trend_coef(self, trend: TrendDirection) -> float:
        """
        根据趋势方向获取趋势系数

        Args:
            trend: 趋势方向

        Returns:
            趋势系数
        """
        # 从配置文件获取系数
        if "trend_coefficients" in _config_cache:
            trend_key = trend.value
            if trend_key in _config_cache["trend_coefficients"]:
                return _config_cache["trend_coefficients"][trend_key].get("coefficient", 1.0)

        # 回退到硬编码默认值
        if trend == TrendDirection.BULLISH:
            return 1.2
        elif trend == TrendDirection.BEARISH:
            return 0.7
        else:
            return 1.0



    def get_active_market_cap_coef(self, signal: str) -> float:
        """
        根据活跃市值信号获取调整系数

        Args:
            signal: 活跃市值信号 (bullish/neutral/bearish)

        Returns:
            活跃市值调整系数
        """
        # 从配置文件获取系数
        if "market_configs" in _config_cache:
            a_stock = _config_cache.get("market_configs", {}).get("a_stock", {})
            active_coefs = a_stock.get("active_market_cap_coefficients", {})
            if signal in active_coefs:
                return active_coefs[signal].get("coefficient", 1.0)

        # 回退到硬编码默认值
        if signal == "bullish":
            return 1.2   # 多头区间（大市值主导，流动性好）
        elif signal == "neutral":
            return 1.0   # 中性区间
        else:
            return 0.7   # 空头区间（小市值主导）








def quick_market_allocation(
    a_stock_pe: float,
    hk_pb: float,
    us_cape: float,
    trend: Optional[Dict[str, str]] = None,
) -> Dict:
    """
    快速获取市场配置建议

    Args:
        a_stock_pe: A股PE值
        hk_pb: 港股PB值
        us_cape: 美股CAPE值
        trend: 趋势方向 {'a_stock': 'bullish/bearish/neutral', ...}

    Returns:
        配置建议
    """
    # 简化的估值百分位估算（实际应使用历史数据）
    # 这里使用一个简化模型，实际使用时应该连接真实数据源
    a_stock_pct = min(100, max(0, (a_stock_pe - 8) / 30 * 100))  # 假设PE范围8-38
    hk_pb_pct = min(100, max(0, (hk_pb - 0.5) / 1.5 * 100))     # 假设PB范围0.5-2.0
    us_cape_pct = min(100, max(0, (us_cape - 10) / 30 * 100))   # 假设CAPE范围10-40

    pm = PositionManager()
    valuations = {
        Market.A_STOCK: a_stock_pct,
        Market.HK_STOCK: hk_pb_pct,
        Market.US_STOCK: us_cape_pct,
    }

    trends = {}
    if trend:
        for market_str, trend_str in trend.items():
            try:
                market = Market(market_str)
                trends[market] = TrendDirection(trend_str)
            except ValueError:
                pass

    return pm.get_market_allocation(valuations, trends)

if __name__ == "__main__":
    # 示例0: 打印当前系数配置
    print("=" * 80)
    print("示例0: 打印当前系数配置")
    print("=" * 80)
    pm = PositionManager()
    pm.print_coefficients()

    # 示例1: 快速市场配置
    print("=" * 80)
    print("示例1: 快速市场配置")
    print("=" * 80)
    result = quick_market_allocation(
        a_stock_pe=12.5,
        hk_pb=1.2,
        us_cape=28.0,
        trend={"a_stock": "bullish", "hk_stock": "neutral"},
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))

    # 示例2: 完整配置
    print("\n" + "=" * 80)
    print("示例2: 完整仓位管理器")
    print("=" * 80)
    pm = PositionManager()

    # 市场估值
    valuations = {
        Market.A_STOCK: 35.0,    # A股低估
        Market.HK_STOCK: 55.0,   # 港股合理
        Market.US_STOCK: 75.0,   # 美股偏高
    }
    trends = {
        Market.A_STOCK: TrendDirection.BULLISH,
        Market.HK_STOCK: TrendDirection.NEUTRAL,
        Market.US_STOCK: TrendDirection.BEARISH,
    }

    market_result = pm.get_market_allocation(valuations, trends)
    print(json.dumps(market_result, indent=2, ensure_ascii=False))

    # 示例3: 止损计算
    print("\n" + "=" * 80)
    print("示例3: 止损建议")
    print("=" * 80)
    stop_loss = pm.calculate_stop_loss(
        current_loss_pct=0.08,
        current_weight=0.15,
        total_value=100000,
    )
    print(json.dumps(stop_loss, indent=2, ensure_ascii=False))

    # 示例4: 模拟调仓
    print("\n" + "=" * 80)
    print("示例4: 调仓建议")
    print("=" * 80)
    positions = [
        {"code": "513180", "name": "恒生科技ETF", "market": "hk_stock", "style": "high_elasticity", "weight": 0.25, "loss_pct": 0.05, "value": 25000},
        {"code": "159202", "name": "恒生互联网ETF", "market": "hk_stock", "style": "high_elasticity", "weight": 0.15, "loss_pct": -0.03, "value": 15000},
        {"code": "562500", "name": "机器人ETF", "market": "a_stock", "style": "high_elasticity", "weight": 0.10, "loss_pct": 0.12, "value": 10000},
    ]
    valuations_data = {
        "513180": {"percentile": 40.0, "metric": "pb"},
        "159202": {"percentile": 50.0, "metric": "pb"},
        "562500": {"percentile": 65.0, "metric": "pe"},
    }
    trends_data = {
        "513180": TrendDirection.BULLISH,
        "159202": TrendDirection.NEUTRAL,
        "562500": TrendDirection.BEARISH,
    }

    summary = pm.suggest_rebalance(positions, valuations_data, trends_data)
    print(pm.generate_report(summary))

