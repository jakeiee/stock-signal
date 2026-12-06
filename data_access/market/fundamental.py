"""基本面数据源门面。

按指标拆分到独立模块（GDP / 可支配收入 / 社融 / 宏观供需 / 宏观流动性），
此处统一导出，调用方仍可 `from data_access.market import fundamental` 后直接使用。
"""

from data_access.market.fundamental_common import _DATA_DIR  # noqa: F401 供测试与兼容
from data_access.market.fundamental_gdp import fetch_gdp
from data_access.market.fundamental_income import fetch_disposable_income
from data_access.market.fundamental_liquidity import fetch_macro_liquidity
from data_access.market.fundamental_social_finance import fetch_social_finance
from data_access.market.fundamental_supply_demand import fetch_macro_supply_demand

__all__ = [
    "fetch_gdp",
    "fetch_disposable_income",
    "fetch_social_finance",
    "fetch_macro_supply_demand",
    "fetch_macro_liquidity",
]
