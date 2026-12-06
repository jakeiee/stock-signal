"""市场监控模块入口。"""

from pathlib import Path
from typing import Any, Dict, List

from tools.harness.module_interface import BaseModule, ModuleMetadata, Step
from tools.harness.module_registry import register_module


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class MarketModule(BaseModule):
    """市场监控模块。"""

    def __init__(self, feishu: bool = False, macro: bool = False):
        self.feishu = feishu
        self.macro = macro
        self.metadata = ModuleMetadata(
            name="market_monitor",
            version="1.0.0",
            description="市场监控：资金面 + 基本面 + 政策面 + 全球市场",
            author="CodeBuddy",
            dependencies=["market_monitor"],
            tags=["finance", "market", "monitoring"],
        )

    def get_metadata(self) -> ModuleMetadata:
        return self.metadata

    def get_steps(self) -> List[Step]:
        from tools.harness.market_harness import create_market_harness

        return create_market_harness(feishu=self.feishu, macro=self.macro).steps

    def validate_config(self) -> bool:
        return True

    def run(self, context: Dict[str, Any]) -> Dict[str, Any]:
        from tools.harness.market_harness import create_market_harness

        return create_market_harness(
            feishu=self.feishu,
            macro=self.macro,
        ).execute()

    def health_check(self) -> bool:
        return (PROJECT_ROOT / "market_monitor" / "data").exists()


register_module(MarketModule())
