import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, Mapping, Optional


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "paper_portfolios.json"


@dataclass(frozen=True)
class AssetSpec:
    key: str
    code: str
    name: str
    role: str


@dataclass(frozen=True)
class PaperPortfolioSpec:
    key: str
    label: str
    purpose: str
    research_drawdown_band: Optional[float]
    weights: Mapping[str, float]


@dataclass(frozen=True)
class PaperPortfolioConfig:
    schema_version: int
    spec_id: str
    frozen_at: date
    effective_after: date
    status: str
    currency: str
    initial_nav: float
    source_cutoff: date
    transaction_cost_bps: float
    assets: Mapping[str, AssetSpec]
    portfolios: Mapping[str, PaperPortfolioSpec]
    raw: Mapping[str, object]


def load_paper_portfolio_config(
    path: Path = DEFAULT_CONFIG_PATH,
) -> PaperPortfolioConfig:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("schema_version") != 2:
        raise ValueError("paper portfolio schema_version must be 2")
    if raw.get("status") != "research_only_no_orders":
        raise ValueError("paper portfolios must remain research-only")

    assets: Dict[str, AssetSpec] = {}
    codes = set()
    for key, value in raw.get("assets", {}).items():
        code = str(value["code"])
        if code in codes:
            raise ValueError(f"duplicate paper portfolio asset code: {code}")
        codes.add(code)
        assets[key] = AssetSpec(
            key=key,
            code=code,
            name=str(value["name"]),
            role=str(value["role"]),
        )
    if not assets:
        raise ValueError("paper portfolio assets are empty")

    portfolios: Dict[str, PaperPortfolioSpec] = {}
    for key, value in raw.get("portfolios", {}).items():
        weights = {asset: float(weight) for asset, weight in value["weights"].items()}
        unknown = set(weights) - set(assets)
        if unknown:
            raise ValueError(f"unknown assets in {key}: {sorted(unknown)}")
        if any(weight <= 0 or weight > 1 for weight in weights.values()):
            raise ValueError(f"invalid weights in {key}")
        if abs(sum(weights.values()) - 1.0) > 1e-12:
            raise ValueError(f"weights in {key} must sum to one")
        band = value.get("research_drawdown_band")
        portfolios[key] = PaperPortfolioSpec(
            key=key,
            label=str(value["label"]),
            purpose=str(value["purpose"]),
            research_drawdown_band=None if band is None else float(band),
            weights=weights,
        )
    if set(portfolios) != {
        "research_15",
        "research_20",
        "research_25",
        "mechanical_50_50",
    }:
        raise ValueError("paper portfolio v2 must define the frozen four portfolios")

    execution = raw["execution"]
    if execution.get("rebalance_frequency") != "quarterly":
        raise ValueError("paper portfolios must rebalance quarterly")
    if execution.get("historical_backfill_allowed") is not False:
        raise ValueError("historical backfill must remain disabled")
    cost = float(execution["transaction_cost_bps"])
    if not 0 <= cost < 10000:
        raise ValueError("invalid transaction cost")

    frozen_at = date.fromisoformat(raw["frozen_at"])
    effective_after = date.fromisoformat(raw["effective_after"])
    if effective_after < frozen_at:
        raise ValueError("effective_after cannot precede frozen_at")

    return PaperPortfolioConfig(
        schema_version=2,
        spec_id=str(raw["spec_id"]),
        frozen_at=frozen_at,
        effective_after=effective_after,
        status=str(raw["status"]),
        currency=str(raw["currency"]),
        initial_nav=float(raw["initial_nav"]),
        source_cutoff=date.fromisoformat(raw["source_cutoff"]),
        transaction_cost_bps=cost,
        assets=assets,
        portfolios=portfolios,
        raw=raw,
    )
