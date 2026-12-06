"""仓位管理的默认配置：市场与风格系数、止损规则与亏损加仓规则。

从 market_monitor/analysis/position_manager.py 拆出。
"""
from pathlib import Path
from typing import Dict
from typing import List
from market_monitor.analysis.position_types import Market, MarketConfig, StopLossRule, Style, StyleConfig


PROJECT_ROOT = Path(__file__).resolve().parents[2]

CONFIG_FILE_PATH = PROJECT_ROOT / "config" / "position_config.json"

DEFAULT_MARKET_CONFIGS: Dict[Market, MarketConfig] = {
    Market.A_STOCK: MarketConfig(
        name="A股（万得全A除金融石油石化）",
        market=Market.A_STOCK,
        max_allocation=0.35,
        valuation_metric="wind_a_ex_fin_oil_pe_percentile",
        low_threshold=0.30,
        high_threshold=0.70,
    ),
    Market.HK_STOCK: MarketConfig(
        name="港股（恒生科技）",
        market=Market.HK_STOCK,
        max_allocation=0.35,
        valuation_metric="hst_tech_pe_percentile",
        low_threshold=0.30,
        high_threshold=0.70,
    ),
    Market.US_STOCK: MarketConfig(
        name="美股（标普500）",
        market=Market.US_STOCK,
        max_allocation=0.35,
        valuation_metric="cape",
        low_threshold=20.0,
        high_threshold=30.0,
    ),
}

DEFAULT_STYLE_CONFIGS: Dict[Style, StyleConfig] = {
    Style.HIGH_ELASTICITY: StyleConfig(
        name="高弹性（科技/成长）",
        style=Style.HIGH_ELASTICITY,
        max_allocation=0.40,
        volatility_level="high",
        description="包含科技、互联网、创新药、机器人等高增长赛道",
    ),
    Style.HIGH_DIVIDEND: StyleConfig(
        name="高分红（价值/红利）",
        style=Style.HIGH_DIVIDEND,
        max_allocation=0.30,
        volatility_level="low",
        description="包含红利ETF、金融、公用事业等稳健分红标的",
    ),
    Style.BALANCED: StyleConfig(
        name="均衡配置（宽基）",
        style=Style.BALANCED,
        max_allocation=0.50,
        volatility_level="medium",
        description="包含沪深300、标普500等宽基指数",
    ),
}

DEFAULT_STOP_LOSS_RULES: List[StopLossRule] = [
    StopLossRule(loss_pct=0.05, action="watch", description="预警观察"),
    StopLossRule(loss_pct=0.10, action="reduce", description="减仓50%", position_scale=0.50),
    StopLossRule(loss_pct=0.15, action="quit", description="强制止损"),
    StopLossRule(loss_pct=0.20, action="quit", description="完全离场"),
]

LOSS_DOLLAR_COST_AVGING: Dict[float, float] = {
    0.05: 0.20,   # 亏损5% → 加仓20%
    0.10: 0.33,   # 亏损10% → 加仓33%
    0.15: 0.50,   # 亏损15% → 加仓50%
    0.20: 1.00,   # 亏损20% → 翻倍补仓
    0.30: 1.50,   # 亏损30% → 谨慎加仓150%
}
