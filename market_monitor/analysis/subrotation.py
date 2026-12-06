"""
L2 分析：主线内轮动（subrotation）.

博主方法论：双主线（科技/资源）底仓不动，但在主线内部按
「水位差 / 涨幅差」做细分轮动——把仓位从已大涨的细分方向
撤出，接力到同主线内相对滞涨（但核心逻辑未破）的细分方向；
即「买绿不买红、深水低吸」在板块层面的应用（均值回归 / 接力）。

量化代理：取主线内各申万细分行业近 win 日动量，找出
  - laggard（动量最低）= 候选接力方向
  - leader （动量最高）= 候选减仓/回避方向
当 laggard 与 leader 的动量差（dispersion）足够大 → 存在清晰
接力机会（ROTATE）；否则无明确边缘（NO_EDGE）。

板块选择可追踪性验证：用「laggard 未来收益 − leader 未来收益」
的均值/胜率，检验该均值回归接力规则是否真有边缘（见回测报告）。
"""
from typing import Dict, Any, List, Optional


def recommend_subrotation(mom20: Dict[str, float],
                           mainline_names: List[str],
                           dispersion_thresh: float = 0.03) -> Dict[str, Any]:
    items = [(n, v) for n, v in mom20.items() if n in mainline_names]
    if len(items) < 2:
        return {"state": "NO_DATA", "laggard": None, "leader": None,
                "dispersion": None, "tilt": 0.0}

    items.sort(key=lambda x: x[1])
    laggard = items[0]
    leader = items[-1]
    dispersion = leader[1] - laggard[1]

    if dispersion >= dispersion_thresh:
        state = "ROTATE"   # 存在清晰接力机会
    else:
        state = "NO_EDGE"

    return {
        "state": state,
        "laggard": laggard[0],
        "leader": leader[0],
        "laggard_mom": round(laggard[1], 4),
        "leader_mom": round(leader[1], 4),
        "dispersion": round(dispersion, 4),
        "tilt": 0.0,  # 由 replay._map_subrotation 映射
    }
