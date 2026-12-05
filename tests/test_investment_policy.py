import unittest
from pathlib import Path

from market_monitor.investment.policy import (
    AssetEvidence,
    AssetRole,
    DataGrade,
    InvestmentPolicy,
    allowed_weight,
    evaluate_portfolio,
)


POLICY_PATH = Path(__file__).parents[1] / "config" / "investment_harness.ini"


class InvestmentPolicyTest(unittest.TestCase):
    def setUp(self):
        self.policy = InvestmentPolicy.from_ini(POLICY_PATH)

    def test_policy_marks_drawdown_range_as_provisional(self):
        self.assertEqual(self.policy.objective, "balanced_growth")
        self.assertEqual(self.policy.drawdown_research_lower, 0.25)
        self.assertEqual(self.policy.drawdown_research_upper, 0.30)
        self.assertEqual(
            self.policy.drawdown_status,
            "provisional_research_range_not_confirmed_limits",
        )
        self.assertEqual(self.policy.max_theme_weight, 0.10)
        self.assertEqual(
            self.policy.allocation_limit_status,
            "research_assumptions_not_user_constraints",
        )
        self.assertFalse(self.policy.registration_allowed)
        self.assertEqual(self.policy.monitor_frequency, "monthly")
        self.assertEqual(self.policy.decision_frequency, "quarterly")

    def test_unverified_role_loss_budget_is_not_enforced(self):
        asset = AssetEvidence(
            code="THEME",
            role=AssetRole.THEME,
            weight=0.03,
            stress_loss=0.65,
            data_grade=DataGrade.B,
            risk_group="high_beta_growth",
        )

        cap = allowed_weight(self.policy, asset)

        self.assertEqual(
            self.policy.role_loss_budget_status,
            "disabled_no_user_or_empirical_basis",
        )
        self.assertIsNone(cap)
        result = evaluate_portfolio(self.policy, [asset])
        self.assertTrue(result["compliant"])
        self.assertNotIn("asset_weight", {item["type"] for item in result["violations"]})

    def test_theme_total_and_risk_group_are_checked(self):
        assets = [
            AssetEvidence(
                code="T{}".format(index),
                role=AssetRole.THEME,
                weight=0.04,
                stress_loss=0.50,
                data_grade=DataGrade.A,
                risk_group="high_beta_growth",
            )
            for index in range(7)
        ]

        result = evaluate_portfolio(self.policy, assets)
        types = {item["type"] for item in result["research_flags"]}

        self.assertTrue(result["compliant"])
        self.assertIn("theme_weight", types)
        self.assertIn("risk_group_weight", types)
        self.assertAlmostEqual(result["theme_weight"], 0.28)

    def test_theme_requires_risk_group(self):
        with self.assertRaisesRegex(ValueError, "risk_group"):
            AssetEvidence(
                code="THEME",
                role=AssetRole.THEME,
                weight=0.01,
                stress_loss=0.50,
                data_grade=DataGrade.C,
            )


if __name__ == "__main__":
    unittest.main()
