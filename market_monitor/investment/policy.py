import configparser
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, Iterable, List, Optional


class AssetRole(str, Enum):
    CORE = "core"
    THEME = "theme"
    DEFENSIVE = "defensive"


class DataGrade(str, Enum):
    A = "A"
    B = "B"
    C = "C"


@dataclass(frozen=True)
class InvestmentPolicy:
    objective: str
    drawdown_research_lower: float
    drawdown_research_upper: float
    drawdown_status: str
    horizon_years_min: int
    horizon_years_max: int
    monitor_frequency: str
    decision_frequency: str
    allocation_limit_status: str
    max_theme_weight: float
    max_single_theme_weight: float
    max_risk_group_weight: float
    role_loss_budget_status: str
    theme_loss_budget: Optional[float]
    core_loss_budget: Optional[float]
    defensive_loss_budget: Optional[float]
    registration_allowed: bool
    grade_multipliers: Dict[DataGrade, float]

    @classmethod
    def from_ini(cls, path: Path) -> "InvestmentPolicy":
        parser = configparser.ConfigParser()
        if not parser.read(str(path), encoding="utf-8"):
            raise FileNotFoundError(path)
        return cls(
            objective=parser.get("portfolio", "objective"),
            drawdown_research_lower=parser.getfloat(
                "portfolio", "drawdown_research_lower"
            ),
            drawdown_research_upper=parser.getfloat(
                "portfolio", "drawdown_research_upper"
            ),
            drawdown_status=parser.get("portfolio", "drawdown_status"),
            horizon_years_min=parser.getint("portfolio", "horizon_years_min"),
            horizon_years_max=parser.getint("portfolio", "horizon_years_max"),
            monitor_frequency=parser.get("portfolio", "monitor_frequency"),
            decision_frequency=parser.get("portfolio", "decision_frequency"),
            allocation_limit_status=parser.get(
                "limits", "allocation_limit_status"
            ),
            max_theme_weight=parser.getfloat("limits", "max_theme_weight"),
            max_single_theme_weight=parser.getfloat("limits", "max_single_theme_weight"),
            max_risk_group_weight=parser.getfloat("limits", "max_risk_group_weight"),
            role_loss_budget_status=parser.get(
                "limits", "role_loss_budget_status", fallback="enabled"
            ),
            theme_loss_budget=parser.getfloat(
                "limits", "theme_loss_budget", fallback=None
            ),
            core_loss_budget=parser.getfloat(
                "limits", "core_loss_budget", fallback=None
            ),
            defensive_loss_budget=parser.getfloat(
                "limits", "defensive_loss_budget", fallback=None
            ),
            registration_allowed=parser.getboolean("data", "registration_allowed"),
            grade_multipliers={
                DataGrade.A: parser.getfloat("data", "grade_a_multiplier"),
                DataGrade.B: parser.getfloat("data", "grade_b_multiplier"),
                DataGrade.C: parser.getfloat("data", "grade_c_multiplier"),
            },
        )


@dataclass(frozen=True)
class AssetEvidence:
    code: str
    role: AssetRole
    weight: float
    stress_loss: float
    data_grade: DataGrade
    risk_group: Optional[str] = None

    def __post_init__(self):
        if not 0 <= self.weight <= 1:
            raise ValueError("weight must be between 0 and 1")
        if not 0 < self.stress_loss <= 1:
            raise ValueError("stress_loss must be a positive loss fraction")
        if self.role == AssetRole.THEME and not self.risk_group:
            raise ValueError("theme assets require a risk_group")


def _loss_budget(policy: InvestmentPolicy, role: AssetRole) -> Optional[float]:
    if policy.role_loss_budget_status != "enabled":
        return None
    if role == AssetRole.THEME:
        return policy.theme_loss_budget
    if role == AssetRole.CORE:
        return policy.core_loss_budget
    return policy.defensive_loss_budget


def allowed_weight(
    policy: InvestmentPolicy, asset: AssetEvidence
) -> Optional[float]:
    loss_budget = _loss_budget(policy, asset.role)
    if loss_budget is None:
        return None
    loss_limited = loss_budget / asset.stress_loss
    if asset.role == AssetRole.THEME:
        role_limited = min(policy.max_single_theme_weight, loss_limited)
    else:
        role_limited = loss_limited
    return role_limited * policy.grade_multipliers[asset.data_grade]


def evaluate_portfolio(
    policy: InvestmentPolicy,
    assets: Iterable[AssetEvidence],
) -> Dict[str, object]:
    holdings = list(assets)
    total_weight = sum(asset.weight for asset in holdings)
    theme_weight = sum(
        asset.weight for asset in holdings if asset.role == AssetRole.THEME
    )
    stress_loss = sum(asset.weight * asset.stress_loss for asset in holdings)
    group_weights: Dict[str, float] = {}
    violations: List[Dict[str, object]] = []
    research_flags: List[Dict[str, object]] = []
    allocation_limits_enabled = policy.allocation_limit_status == "enabled"
    asset_results = []

    for asset in holdings:
        cap = allowed_weight(policy, asset)
        asset_results.append(
            {
                "code": asset.code,
                "role": asset.role.value,
                "weight": asset.weight,
                "allowed_weight": cap,
                "stress_loss_contribution": asset.weight * asset.stress_loss,
                "data_grade": asset.data_grade.value,
                "risk_group": asset.risk_group,
            }
        )
        if cap is not None and asset.weight > cap + 1e-12:
            violations.append(
                {
                    "type": "asset_weight",
                    "code": asset.code,
                    "actual": asset.weight,
                    "limit": cap,
                }
            )
        if asset.risk_group:
            group_weights[asset.risk_group] = (
                group_weights.get(asset.risk_group, 0.0) + asset.weight
            )

    if total_weight > 1 + 1e-12:
        violations.append(
            {"type": "total_weight", "actual": total_weight, "limit": 1.0}
        )
    limit_findings = violations if allocation_limits_enabled else research_flags
    if theme_weight > policy.max_theme_weight + 1e-12:
        limit_findings.append(
            {
                "type": "theme_weight",
                "actual": theme_weight,
                "limit": policy.max_theme_weight,
            }
        )
    for group, weight in group_weights.items():
        if weight > policy.max_risk_group_weight + 1e-12:
            limit_findings.append(
                {
                    "type": "risk_group_weight",
                    "risk_group": group,
                    "actual": weight,
                    "limit": policy.max_risk_group_weight,
                }
            )
    return {
        "compliant": not violations,
        "risk_status": (
            "above_research_range"
            if stress_loss > policy.drawdown_research_upper + 1e-12
            else "within_research_range"
            if stress_loss >= policy.drawdown_research_lower - 1e-12
            else "below_research_range"
        ),
        "drawdown_research_lower": policy.drawdown_research_lower,
        "drawdown_research_upper": policy.drawdown_research_upper,
        "drawdown_status": policy.drawdown_status,
        "total_weight": total_weight,
        "unallocated_weight": max(0.0, 1.0 - total_weight),
        "theme_weight": theme_weight,
        "conservative_stress_loss": stress_loss,
        "risk_group_weights": group_weights,
        "assets": asset_results,
        "violations": violations,
        "research_flags": research_flags,
        "allocation_limit_status": policy.allocation_limit_status,
        "role_loss_budget_status": policy.role_loss_budget_status,
        "note": "Conservative stress loss sums all asset stress losses and is not a covariance forecast.",
    }
