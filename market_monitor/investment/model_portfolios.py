from market_monitor.backtest import CASH


ASSETS = {
    "red_low_vol": "512890",
    "csi300": "510300",
    "sp500_cny": "513500",
    "nasdaq100": "513100",
    "dow_jones": "513400",
    "hang_seng": "159920",
    "gold": "518880",
    "government_bond": "511010",
    "chinext": "159915",
    "theme_proxy": "159915",
}

CORE_STYLES = {
    "red_low_vol_core": {
        "red_low_vol": 0.6363636364,
        "csi300": 0.1818181818,
        "sp500_cny": 0.0909090909,
        "hang_seng": 0.0909090909,
    },
    "global_broad_core": {
        "red_low_vol": 0.0909090909,
        "csi300": 0.3636363636,
        "sp500_cny": 0.3636363636,
        "hang_seng": 0.1818181818,
    },
    "balanced_core": {
        "red_low_vol": 0.3636363636,
        "csi300": 0.2727272727,
        "sp500_cny": 0.2727272727,
        "hang_seng": 0.0909090909,
    },
}
THEME_SCENARIOS = (0.10, 0.20, 0.30)
DEFENSIVE_WEIGHTS = {"gold": 0.05, "government_bond": 0.10, CASH: 0.10}


def build_portfolios():
    defensive_weight = sum(DEFENSIVE_WEIGHTS.values())
    portfolios = {}
    for style_name, core_shares in CORE_STYLES.items():
        for theme_weight in THEME_SCENARIOS:
            core_weight = 1.0 - defensive_weight - theme_weight
            weights = {
                asset: share * core_weight for asset, share in core_shares.items()
            }
            weights["theme_proxy"] = theme_weight
            weights.update(DEFENSIVE_WEIGHTS)
            portfolios["{}_theme{}".format(style_name, int(theme_weight * 100))] = weights
    return portfolios


def build_defense_theme_grid(
    theme_scenarios=(0.05, 0.10, 0.15),
    defense_scenarios=(0.30, 0.35, 0.40),
):
    portfolios = {}
    for style_name, core_shares in CORE_STYLES.items():
        for defense_weight in defense_scenarios:
            gold_weight = 0.05
            bond_weight = (defense_weight - gold_weight) / 2
            cash_weight = defense_weight - gold_weight - bond_weight
            for theme_weight in theme_scenarios:
                core_weight = 1.0 - defense_weight - theme_weight
                if core_weight <= 0:
                    raise ValueError("defense and theme weights leave no core allocation")
                weights = {
                    asset: share * core_weight for asset, share in core_shares.items()
                }
                weights.update(
                    {
                        "theme_proxy": theme_weight,
                        "gold": gold_weight,
                        "government_bond": bond_weight,
                        CASH: cash_weight,
                    }
                )
                name = "{}_defense{}_theme{}".format(
                    style_name,
                    int(defense_weight * 100),
                    int(theme_weight * 100),
                )
                portfolios[name] = weights
    return portfolios


def build_red_low_vol_sensitivity(
    red_core_shares=(0.10, 0.20, 0.30, 0.40, 0.50, 0.60),
    defense_weight=0.35,
    theme_weight=0.05,
):
    core_weight = 1.0 - defense_weight - theme_weight
    gold_weight = 0.05
    bond_weight = (defense_weight - gold_weight) / 2
    cash_weight = defense_weight - gold_weight - bond_weight
    portfolios = {}
    for red_share in red_core_shares:
        if not 0 <= red_share <= 1:
            raise ValueError("red_core_shares must be between zero and one")
        broad_share = 1.0 - red_share
        weights = {
            "red_low_vol": red_share * core_weight,
            "csi300": broad_share * 0.40 * core_weight,
            "sp500_cny": broad_share * 0.40 * core_weight,
            "hang_seng": broad_share * 0.20 * core_weight,
            "theme_proxy": theme_weight,
            "gold": gold_weight,
            "government_bond": bond_weight,
            CASH: cash_weight,
        }
        portfolios["red_core_share_{}pct".format(int(red_share * 100))] = weights
    return portfolios


RECOMMENDED_CANDIDATE = {
    "red_low_vol": 0.1500,
    "csi300": 0.1500,
    "sp500_cny": 0.2500,
    "nasdaq100": 0.0500,
    "chinext": 0.0500,
    "gold": 0.0500,
    "government_bond": 0.1250,
    CASH: 0.1750,
}


def build_us_core_mix(sp500_weights=(0.30, 0.25, 0.20, 0.15, 0.10, 0.05, 0.00)):
    portfolios = {}
    for sp500_weight in sp500_weights:
        if not 0 <= sp500_weight <= 0.30:
            raise ValueError("S&P500 weight must be between zero and 30%")
        weights = dict(RECOMMENDED_CANDIDATE)
        weights.pop("nasdaq100", None)
        weights["sp500_cny"] = sp500_weight
        nasdaq_weight = 0.30 - sp500_weight
        if nasdaq_weight > 0:
            weights["nasdaq100"] = nasdaq_weight
        portfolios[
            "sp500_{:02d}_nasdaq_{:02d}".format(
                int(round(sp500_weight * 100)),
                int(round(nasdaq_weight * 100)),
            )
        ] = weights
    return portfolios


def build_us_core_index_grid(total_weight=0.30, step=0.05):
    units = round(total_weight / step)
    if step <= 0 or not 0 < total_weight <= 1 or not abs(units * step - total_weight) < 1e-12:
        raise ValueError("US sleeve weight must be an exact positive multiple of step")
    portfolios = {}
    for sp500_units in range(units + 1):
        for nasdaq_units in range(units - sp500_units + 1):
            dow_units = units - sp500_units - nasdaq_units
            sp500_weight = sp500_units * step
            nasdaq_weight = nasdaq_units * step
            dow_weight = dow_units * step
            weights = dict(RECOMMENDED_CANDIDATE)
            for asset in ("sp500_cny", "nasdaq100", "dow_jones"):
                weights.pop(asset, None)
            for asset, weight in (
                ("sp500_cny", sp500_weight),
                ("nasdaq100", nasdaq_weight),
                ("dow_jones", dow_weight),
            ):
                if weight > 0:
                    weights[asset] = weight
            name = "sp500_{:02d}_nasdaq_{:02d}_dow_{:02d}".format(
                int(round(sp500_weight * 100)),
                int(round(nasdaq_weight * 100)),
                int(round(dow_weight * 100)),
            )
            portfolios[name] = weights
    return portfolios


PORTFOLIOS = build_portfolios()
BENCHMARKS = {
    "benchmark_csi300": {"csi300": 1.0},
    "benchmark_sp500_cny": {"sp500_cny": 1.0},
    "benchmark_cash_government_bond": {"government_bond": 0.5, CASH: 0.5},
}
