"""大类资产结构化投资决策同步、客观结算与指标聚合包（decision_ops）。

架构边界约束：
  - 本包属于业务层，严禁直接 import akshare / xalpha / tushare / baostock / WindPy；
    所有行情、宏观、估值与纸面组合数据必须经由 data_access.market.settlement_series 获取。
  - data_access 不得反向依赖本包。
"""

from decision_ops.spec_schema import RuleSpec, SpecV1, ValidationResult, parse_spec, validate_spec_json

__all__ = [
    "RuleSpec",
    "SpecV1",
    "ValidationResult",
    "parse_spec",
    "validate_spec_json",
]
