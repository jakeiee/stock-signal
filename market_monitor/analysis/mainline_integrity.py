"""
L2 分析：双主线完整性（mainline_integrity）.

博主方法论：守住「科技 + 资源」双主线底仓（≈6 成），只有双主线
同时走弱（核心逻辑破）才减仓；单线走弱可在主线内轮动，不算破。

量化代理：
  - 科技篮子 = 申万 电子/计算机/通信/传媒 等权
  - 资源篮子 = 申万 有色金属/石油石化/煤炭 等权
  - 市场基准 = 国证A指（全A）
  - 科技/资源相对强度(RS) = 近 win 日累计收益 − 全A同期累计收益

状态：
  INTACT  双主线 RS 均 > 0 → 主线完整，风险偏多
  MIXED   一强一弱          → 中性（可在主线内轮动）
  BROKEN  双主线 RS 均 < 0 → 主线破位，风险偏空

输出 integrity ∈ [0,1]（双主线相对强度均值映射），供回测 IC 评估。
"""
from typing import Optional, Dict, Any


def classify_mainline_integrity(tech_ret, res_ret, market_ret,
                                 vol_ratio: float = 1.0,
                                 win: int = 20) -> Dict[str, Any]:
    def _cum(s) -> Optional[float]:
        if s is None:
            return None
        s = s.dropna().tail(win)
        if len(s) < win:
            return None
        return float((1 + s).prod() - 1)

    tech_cum = _cum(tech_ret)
    res_cum = _cum(res_ret)
    mkt_cum = _cum(market_ret)
    if tech_cum is None or res_cum is None or mkt_cum is None:
        return {"state": "NO_DATA", "integrity": 0.5, "tech_rs": None,
                "res_rs": None, "tilt": 0.0, "vol_ratio": vol_ratio}

    tech_rs = tech_cum - mkt_cum
    res_rs = res_cum - mkt_cum

    if tech_rs > 0 and res_rs > 0:
        state = "INTACT"
    elif tech_rs < 0 and res_rs < 0:
        state = "BROKEN"
    else:
        state = "MIXED"

    # integrity：双主线相对强度均值 → [0,1]，0.5 为中性
    integrity = 0.5 + (tech_rs + res_rs) / 2.0 * 2.0
    integrity = max(0.0, min(1.0, integrity))

    return {
        "state": state,
        "integrity": round(integrity, 3),
        "tech_rs": round(tech_rs, 4),
        "res_rs": round(res_rs, 4),
        "tech_cum": round(tech_cum, 4),
        "res_cum": round(res_cum, 4),
        "mkt_cum": round(mkt_cum, 4),
        "tilt": 0.0,  # 由 replay._map_mainline 映射
        "vol_ratio": vol_ratio,
    }
