"""
dividend_monitor 包初始化
自动注册 DividendModule 到 ModuleRegistry
"""

from pathlib import Path
from tools.harness.module_interface import BaseModule, ModuleMetadata, Step
from typing import List, Dict, Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class DividendModule(BaseModule):
    """股息指数监控模块 - 实现BaseModule接口"""

    def __init__(self, feishu: bool = False):
        self.feishu = feishu
        self.metadata = ModuleMetadata(
            name="dividend_monitor",
            version="1.0.0",
            description="股息指数监控：KDJ信号 + 流动性分析 + 仓位建议",
            author="CodeBuddy",
            dependencies=["dividend_monitor"],
            tags=["finance", "dividend", "monitoring"]
        )

    def get_metadata(self) -> ModuleMetadata:
        """获取模块元数据"""
        return self.metadata

    def get_steps(self) -> List[Step]:
        """获取模块步骤列表"""
        from tools.harness.dividend_harness import create_dividend_harness

        return create_dividend_harness().steps

    def validate_config(self) -> bool:
        """验证模块配置"""
        return True

    def run(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """运行模块"""
        from tools.harness.dividend_harness import create_dividend_harness
        harness = create_dividend_harness()
        return harness.execute()

    def health_check(self) -> bool:
        """健康检查"""
        try:
            from pathlib import Path
            cache_path = PROJECT_ROOT / "dividend_monitor" / "valuation_cache.json"
            return cache_path.exists()
        except Exception:
            return False


# 自注册
from tools.harness.module_registry import register_module
register_module(DividendModule())
