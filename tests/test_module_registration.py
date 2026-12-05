import unittest

import dividend_monitor
import market_monitor
from tools.harness import dividend_harness, market_harness
from tools.harness.module_registry import get_module_registry


class ModuleRegistrationTest(unittest.TestCase):
    def test_packages_own_module_registration(self):
        registry = get_module_registry()

        self.assertIsInstance(
            registry.get_module("dividend_monitor"), dividend_monitor.DividendModule
        )
        self.assertIsInstance(
            registry.get_module("market_monitor"), market_monitor.MarketModule
        )
        self.assertFalse(hasattr(dividend_harness, "DividendModule"))
        self.assertFalse(hasattr(market_harness, "MarketModule"))

    def test_module_steps_come_from_harness_factories(self):
        dividend_steps = [step.name for step in dividend_monitor.DividendModule().get_steps()]
        dividend_factory_steps = [
            step.name for step in dividend_harness.create_dividend_harness().steps
        ]
        market_steps = [step.name for step in market_monitor.MarketModule().get_steps()]
        market_factory_steps = [
            step.name for step in market_harness.create_market_harness().steps
        ]

        self.assertEqual(dividend_steps, dividend_factory_steps)
        self.assertEqual(market_steps, market_factory_steps)


if __name__ == "__main__":
    unittest.main()
