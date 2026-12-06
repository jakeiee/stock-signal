"""
L2 分析：油价 regime（oil_regime）.

博主方法论：油价 ≈ 110 是分水岭——原油供给收紧→资源/商品受益、
科技（成本敏感）受压；油价低迷→通胀缓和、成长占优。用油价 regime
在「科技 ↔ 资源」之间切换侧重。

量化代理：原油直连源（INE sc0）本环境常不可达，回退用申万
「石油石化」行业指数水平作为原油 regime 代理（油气开采+炼化与
原油价格高度相关）。以近 win 日累计涨跌衡量 regime：

  HIGH   近 win 日 > +15%  → 商品通胀升温，资源占优、科技受压
  LOW    近 win 日 < -10%  → 油价低迷，成长占优
  NORMAL 其余             → 中性

注：油价对整体「权益风险姿态」净效应偏弱（资源涨≈科技跌），故
对仓位%的 tilt 很小；其真正价值在「资源 vs 科技」的相对轮动，
由回测 sector IC（fwd_resource − fwd_tech）验证。
"""
from typing import Optional, Dict, Any


def classify_oil_regime(oil_level, win: int = 20) -> Dict[str, Any]:
    if oil_level is None or len(oil_level) < win + 1:
        return {"regime": "UNKNOWN", "ret20": None, "tilt": 0.0}

    if "close" in oil_level.columns:
        lvl = oil_level["close"].astype(float).reset_index(drop=True)
    else:
        lvl = oil_level.astype(float).reset_index(drop=True)

    if len(lvl) < win + 1:
        return {"regime": "UNKNOWN", "ret20": None, "tilt": 0.0}

    r = float(lvl.iloc[-1] / lvl.iloc[-win - 1] - 1)

    if r > 0.15:
        regime = "HIGH"
    elif r < -0.10:
        regime = "LOW"
    else:
        regime = "NORMAL"

    return {"regime": regime, "ret20": round(r, 4), "tilt": 0.0}
