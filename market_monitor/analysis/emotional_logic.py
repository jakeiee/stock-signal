"""
跨资产验证信号模块 — Emotional vs Logical Selloff Detection.

核心逻辑（源自股痴养心博主框架）：
  "每次出利空，先判断是情绪还是逻辑——
   情绪利空=可用其他资产证伪→逆向买入
   逻辑利空=有实质依据→区分个案/趋势"

博主三步判断法（6/29首次提出，7/2补充终极判据）：
  Step 1：判断类型（情绪/逻辑/流动性冲击）
  Step 2：如果是逻辑利空 → 个案还是趋势？
  Step 3：拉回终极判据（大厂AI财报+OpenAI融资）→ 没变=噪音

四场景跨资产判定：
  场景A：股市暴跌 + 美债没跌 → 情绪利空，逆向买入
  场景B：股市暴跌 + 美债也跌 → 逻辑利空，谨慎
  场景C：股市暴跌 + 黄金跌   → 流动性冲击，高度警惕
  场景D：股市暴跌 + 黄金涨   → 典型避险，非系统性风险

"不可能三角"证伪法（6/23博主独创）：
  ① 政治约束：白宫受不了加息
  ② 资产轮动：真加息先爆AI泡沫非金属
  ③ 债券定价：美债没跌=用真金白银投票反对

使用示例：
    from market_monitor.analysis.emotional_logic import EmotionalLogicDetector

    detector = EmotionalLogicDetector()
    result = detector.detect(market_drop=-2.5)
    print(f"卖压性质: {result['selloff_type']}")
    print(f"操作: {result['action']}")
"""

import os
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple

import pandas as pd
import numpy as np

# ── 路径配置 ─────────────────────────────────────────────────────────────────
_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

# ── 阈值配置 ─────────────────────────────────────────────────────────────────
MARKET_DROP_THRESHOLD = -2.0      # 股市跌幅超过此值才触发跨资产验证
BOND_PRICE_FLAT = 0.5             # 债券价格变动 < 0.5% 视为"没跌"
BOND_PRICE_DROP = -1.0            # 债券跌幅 > 1% 视为"真跌"
GOLD_DROP_THRESHOLD = -1.5        # 黄金跌超此值=流动性冲击
GOLD_RISE_THRESHOLD = 1.0         # 黄金涨超此值=避险模式
BOND_DURATION = 7.0               # 10年期美债近似久期

# ── 判定结果定义 ─────────────────────────────────────────────────────────────
SELLOFF_TYPES = {
    "EMOTIONAL": {
        "label": "情绪利空",
        "action": "逆向买入（低吸窗口）",
        "confidence": "高——可用其他资产证伪",
        "blogger_example": "6/23 美银加息论调→美债未跌→逆向加仓金属",
    },
    "LOGICAL": {
        "label": "逻辑利空",
        "action": "谨慎——区分个案还是趋势后决定",
        "confidence": "中——有实质产业依据",
        "blogger_example": "6/29 存储芯片需求减弱→个案非趋势→震荡但不改方向",
    },
    "LIQUIDITY_CRISIS": {
        "label": "流动性冲击",
        "action": "高度警惕——减仓观望",
        "confidence": "高——多资产同时抛售",
        "blogger_example": "股+债+金三杀→系统性风险信号",
    },
    "SAFE_HAVEN": {
        "label": "典型避险",
        "action": "正常轮动——持有核心仓位",
        "confidence": "中——黄金涨=正常避险",
        "blogger_example": "股市跌+黄金涨=资金换仓而非恐慌出逃",
    },
    "NO_SIGNAL": {
        "label": "无明确信号",
        "action": "维持现有仓位",
        "confidence": "低——跌幅不够或数据不足",
        "blogger_example": "—",
    },
}


# ── 辅助函数 ─────────────────────────────────────────────────────────────────

def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return default


# ═════════════════════════════════════════════════════════════════════════════
# 数据获取
# ═════════════════════════════════════════════════════════════════════════════

def fetch_bond_data(days: int = 5) -> Dict[str, Any]:
    """
    获取美债 10 年期 + 中债 10 年期收益率。

    美债(US10Y) 为全球定价锚，是博主「情绪利空 vs 逻辑利空」方法论的核心判据；
    中债仅作为辅助，用于观察中美10Y利差（资本流动压力）。
    数据源：akshare bond_zh_us_rate（同一接口同时返回中美两国国债收益率）。
    """
    try:
        import akshare as ak
        df = ak.bond_zh_us_rate()

        if df is None or df.empty:
            return {"available": False, "reason": "无数据"}

        latest = df.iloc[-1]
        prev = df.iloc[-2] if len(df) > 1 else latest

        # ── 美债（核心判据）──
        us_cur = _safe_float(latest.get("美国国债收益率10年", 0))
        us_prev = _safe_float(prev.get("美国国债收益率10年", 0))
        us_chg = us_cur - us_prev if us_prev != 0 else 0

        # ── 中债（辅助：中美利差）──
        cn_cur = _safe_float(latest.get("中国国债收益率10年", 0))
        cn_prev = _safe_float(prev.get("中国国债收益率10年", 0))
        cn_chg = cn_cur - cn_prev if cn_prev != 0 else 0

        # 中美10Y利差（美债-中债，单位%）；走阔=资本外流压力
        spread = us_cur - cn_cur

        return {
            "available": True,
            "source": "美债10Y(US10Y)+中债10Y",
            "us": {
                "current_yield_pct": round(us_cur, 4),
                "yield_change_bp": round(us_chg * 100, 1),
                "bond_price_change_pct": round(-us_chg * BOND_DURATION, 2),
            },
            "cn": {
                "current_yield_pct": round(cn_cur, 4),
                "yield_change_bp": round(cn_chg * 100, 1),
                "bond_price_change_pct": round(-cn_chg * BOND_DURATION, 2),
            },
            "spread_bp": round(spread * 100, 1),
            "data_date": str(latest.get("日期", "")) if "日期" in df.columns else "",
        }

    except ImportError:
        return {"available": False, "reason": "akshare 未安装"}
    except Exception as e:
        return {"available": False, "reason": str(e)[:100]}


def fetch_gold_data(days: int = 5) -> Dict[str, Any]:
    """
    获取 COMEX 黄金期货数据。

    Data source: akshare futures_foreign_hist
    """
    try:
        import akshare as ak
        df = ak.futures_foreign_hist(symbol="黄金")

        if df is None or df.empty:
            # 备用：尝试用中国黄金现货
            df = ak.spot_golden_benchmark_sge()

        if df is None or df.empty:
            return {"available": False, "reason": "无数据"}

        # 标准化
        if "收盘价" in df.columns:
            close_col = "收盘价"
        elif "close" in df.columns:
            close_col = "close"
        elif "latest_price" in df.columns:
            close_col = "latest_price"
        else:
            return {"available": False, "reason": "无法识别价格列"}

        latest_price = _safe_float(df[close_col].iloc[-1])
        prev_price = _safe_float(df[close_col].iloc[-2]) if len(df) > 1 else latest_price

        change_pct = ((latest_price - prev_price) / prev_price * 100) if prev_price > 0 else 0

        return {
            "available": True,
            "source": "COMEX黄金",
            "current_price": round(latest_price, 2),
            "change_pct": round(change_pct, 2),
        }

    except ImportError:
        return {"available": False, "reason": "akshare 未安装"}
    except Exception as e:
        return {"available": False, "reason": str(e)[:100]}


# ═════════════════════════════════════════════════════════════════════════════
# 跨资产判定
# ═════════════════════════════════════════════════════════════════════════════

def classify_selloff(
    market_drop: float,
    bond_data: Dict[str, Any],
    gold_data: Dict[str, Any],
) -> Dict[str, Any]:
    """
    跨资产四场景判定。

    Args:
        market_drop: A股大盘跌幅（%）
        bond_data: 债券数据
        gold_data: 黄金数据

    Returns:
        判定结果
    """
    # 跌幅不够 → 不触发
    if abs(market_drop) < abs(MARKET_DROP_THRESHOLD):
        return {
            "selloff_type": "NO_SIGNAL",
            "label": SELLOFF_TYPES["NO_SIGNAL"]["label"],
            "action": SELLOFF_TYPES["NO_SIGNAL"]["action"],
            "reason": f"跌幅 {market_drop:+.1f}% 未达触发阈值 {MARKET_DROP_THRESHOLD:+.0f}%",
            "reasons": [f"跌幅 {market_drop:+.1f}% 未达触发阈值 {MARKET_DROP_THRESHOLD:+.0f}%"],
            "scenario": None,
            "confidence": "低",
            "data_summary": {
                "market_drop": round(market_drop, 2),
                "us_bond_change_pct": None,
                "cn_bond_change_pct": None,
                "spread_bp": None,
                "gold_change_pct": None,
            },
        }

    reasons = []
    scenario = None

    # 债券判断（美债 US10Y 为主判据，中债仅辅助看中美利差）
    bond_available = bond_data.get("available", False)
    us_bond = bond_data.get("us", {}) if bond_available else {}
    us_change = us_bond.get("bond_price_change_pct", 0)
    cn_bond = bond_data.get("cn", {}) if bond_available else {}
    cn_change = cn_bond.get("bond_price_change_pct", 0)
    spread_bp = bond_data.get("spread_bp", None)

    # 黄金判断
    gold_available = gold_data.get("available", False)
    gold_change = gold_data.get("change_pct", 0) if gold_available else 0

    # 四场景判定（美债为全球定价锚：没跌=情绪错杀，也跌=真实风险）
    if bond_available and abs(us_change) < BOND_PRICE_FLAT:
        # 场景A：股市暴跌 + 美债没跌 → 情绪利空
        scenario = "A"
        selloff_type = "EMOTIONAL"
        reasons.append(f'美债价格仅变动 {us_change:+.1f}%，"如果真有利空债券不可能不跌"（博主6/23方法论）')

    elif bond_available and us_change < BOND_PRICE_DROP:
        # 场景B：股市暴跌 + 美债也跌 → 逻辑利空
        scenario = "B"
        selloff_type = "LOGICAL"
        reasons.append(f"美债也跌（债券价格 {us_change:+.1f}%）→ 市场可能在计价真实风险")

    elif gold_available and gold_change < GOLD_DROP_THRESHOLD:
        # 场景C：股市暴跌 + 黄金跌 → 流动性冲击
        scenario = "C"
        selloff_type = "LIQUIDITY_CRISIS"
        reasons.append(f"黄金也在跌（{gold_change:+.1f}%）→ 可能是流动性冲击，所有资产被抛售")

    elif gold_available and gold_change > GOLD_RISE_THRESHOLD:
        # 场景D：股市暴跌 + 黄金涨 → 典型避险
        scenario = "D"
        selloff_type = "SAFE_HAVEN"
        reasons.append(f"黄金避险上涨（{gold_change:+.1f}%）→ 典型避险交易，非系统性风险")

    else:
        # 数据不足或中间状态
        selloff_type = "NO_SIGNAL"
        if not bond_available and not gold_available:
            reasons.append("债券和黄金数据均不可用，无法跨资产验证")
        else:
            reasons.append("资产表现处于模糊区间，无法判定")

    # 中美利差辅助注记（中债仅在美债模糊时作为补充证据）
    if bond_available and spread_bp is not None:
        direction = "走阔(资本外流压力)" if spread_bp > 0 else "收窄(利差缓冲)"
        reasons.append(f"中美10Y利差 {spread_bp:.0f}bp（{direction}）")

    info = SELLOFF_TYPES[selloff_type]

    return {
        "selloff_type": selloff_type,
        "label": info["label"],
        "action": info["action"],
        "confidence": info["confidence"],
        "blogger_example": info["blogger_example"],
        "scenario": scenario,
        "reasons": reasons,
        "data_summary": {
            "market_drop": round(market_drop, 2),
            "us_bond_change_pct": round(us_change, 2) if bond_available else None,
            "cn_bond_change_pct": round(cn_change, 2) if bond_available else None,
            "spread_bp": spread_bp,
            "gold_change_pct": round(gold_change, 2) if gold_available else None,
        },
    }


def impossible_trinity_check(
    narrative: str,
    political_constraint: Optional[bool] = None,
    asset_rotation: Optional[bool] = None,
    bond_pricing: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    "不可能三角"证伪法（6/23博主独创）。

    三步交叉验证市场叙事是否合理：
      ① 政治约束
      ② 资产轮动
      ③ 债券定价
    → 两层以上违反 = "有人在说谎"

    Args:
        narrative: 当前市场叙事（如"美联储加息三次"）
        political_constraint: 政治约束是否成立
        asset_rotation: 资产轮动是否符合逻辑
        bond_pricing: 债券定价是否支持

    Returns:
        {"narrative_valid": bool, "violations": [...]}
    """
    violations = []

    if political_constraint is not None and not political_constraint:
        violations.append("① 政治约束违反")
    if asset_rotation is not None and not asset_rotation:
        violations.append("② 资产轮动不匹配")
    if bond_pricing is not None and not bond_pricing:
        violations.append("③ 债券定价不一致")

    if len(violations) >= 2:
        valid = False
        verdict = f"⚠️ {len(violations)}/3 约束违反 → '{narrative}' 可能是谎言"
    elif len(violations) == 1:
        valid = True  # 一层违反可能是巧合
        verdict = f"仅 1/3 约束违反 → '{narrative}' 暂可接受，继续观察"
    else:
        valid = True
        verdict = f"三层约束均通过 → '{narrative}' 有坚实证据支撑"

    return {
        "narrative": narrative,
        "narrative_valid": valid,
        "verdict": verdict,
        "violations": violations,
        "violation_count": len(violations),
        "source": {
            "blogger_rule": "不可能三角证伪法",
            "blogger_date": "2026-06-23",
            "blogger_quote": "三层交叉验证：政治约束+资产轮动+债券定价",
        },
    }


# ═════════════════════════════════════════════════════════════════════════════
# AI 辅助验证流水线设计
# ═════════════════════════════════════════════════════════════════════════════

def generate_ai_verification_prompt(
    blogger_claim: str,
    market_drop: float,
    bond_data: Dict,
    gold_data: Dict,
    oil_data: Optional[Dict] = None,
    kospi_data: Optional[Dict] = None,
) -> str:
    """
    生成 AI 交叉验证提示词（供外部 LLM 调用）。

    将博主的宏观判断 + 实际数据打包成 LLM 可理解的格式，
    由 AI 输出 CONFIRMED / QUESTIONED / INSUFFICIENT。
    """
    prompt = f"""你是一个宏观数据验证助手。请根据以下数据判断博主判断是否有支撑。

## 博主判断
{blogger_claim}

## 实际数据
- A股大盘跌幅：{market_drop:+.2f}%
- 债券（10Y国债）：{'可用' if bond_data.get('available') else '不可用'}
  {'  收益率变动：' + str(bond_data.get('yield_change_bp', 'N/A')) + 'bp' if bond_data.get('available') else ''}
  {'  近似债券价格变动：' + str(bond_data.get('bond_price_change_pct', 'N/A')) + '%' if bond_data.get('available') else ''}
- 黄金：{'可用' if gold_data.get('available') else '不可用'}
  {'  价格变动：' + str(gold_data.get('change_pct', 'N/A')) + '%' if gold_data.get('available') else ''}

## 请输出
1. 判定：CONFIRMED（数据支持博主） / QUESTIONED（数据不支持） / INSUFFICIENT（数据不足以判断）
2. 理由（一句话）
3. 风险提示（如有）

格式：{{"verdict": "...", "reason": "...", "risk": "..."}}
"""
    return prompt


# ═════════════════════════════════════════════════════════════════════════════
# 主入口类
# ═════════════════════════════════════════════════════════════════════════════

class EmotionalLogicDetector:
    """
    情绪利空 vs 逻辑利空检测器。

    使用示例：
        detector = EmotionalLogicDetector()
        result = detector.detect(market_drop=-2.5)

        if result['selloff_type'] == 'EMOTIONAL':
            print("情绪利空 → 低吸窗口")
        elif result['selloff_type'] == 'LIQUIDITY_CRISIS':
            print("流动性冲击 → 减仓观望")
    """

    def __init__(self):
        self.history: List[Dict] = []

    def detect(self, market_drop: float = 0.0) -> Dict[str, Any]:
        """
        跨资产卖压判定。

        Args:
            market_drop: A股大盘跌幅（%），负数表示下跌

        Returns:
            完整判定结果
        """
        date = datetime.now().strftime("%Y%m%d")
        print(f"[跨资产] 检测 {date} (大盘 {market_drop:+.1f}%)...", end=" ", flush=True)

        # 获取跨资产数据
        bond_data = fetch_bond_data()
        gold_data = fetch_gold_data()

        # 四场景判定
        selloff = classify_selloff(market_drop, bond_data, gold_data)

        # 构建结果
        result = {
            "date": date,
            "market_drop": market_drop,
            "selloff_type": selloff["selloff_type"],
            "label": selloff["label"],
            "action": selloff["action"],
            "confidence": selloff["confidence"],
            "scenario": selloff["scenario"],
            "reasons": selloff["reasons"],
            "data_summary": selloff["data_summary"],
            "bond_available": bond_data.get("available", False),
            "gold_available": gold_data.get("available", False),
            "source": {
                "blogger_rule": "情绪利空 vs 逻辑利空",
                "blogger_date": "2026-06-29",
                "blogger_quote": "用美债验证'错误交易'——债券是最诚实的定价工具",
                "blogger_file": "养心解盘_6月29日收盘点评_深度总结",
            },
            "prediction": {
                "statement": f"当前卖压={selloff['label']} → {selloff['action']}",
                "verification_window": "3-5个交易日",
                "verification_criteria": "A股是否按预期方向修复",
                "verified": None,
            },
        }

        self.history.append(result)
        status_icon = {"EMOTIONAL": "🟢", "LOGICAL": "🟡", "LIQUIDITY_CRISIS": "🔴", "SAFE_HAVEN": "🟢", "NO_SIGNAL": "⚪"}
        print(f"{status_icon.get(selloff['selloff_type'], '?')} {selloff['label']}")

        return result

    def verify_with_ai(
        self,
        blogger_claim: str,
        market_drop: float,
    ) -> Dict[str, Any]:
        """
        生成 AI 验证提示词（不调用 LLM，返回 prompt 供外部使用）。

        用途：把博主今日的宏观判断 + 跨资产数据打包，交给 LLM 验证。
        """
        bond_data = fetch_bond_data()
        gold_data = fetch_gold_data()

        prompt = generate_ai_verification_prompt(
            blogger_claim=blogger_claim,
            market_drop=market_drop,
            bond_data=bond_data,
            gold_data=gold_data,
        )

        return {
            "prompt": prompt,
            "intended_use": "将此 prompt 发送给 LLM 获取 CONFIRMED/QUESTIONED/INSUFFICIENT 判定",
            "data_timestamp": datetime.now().isoformat(),
        }

    def report(self) -> Dict[str, Any]:
        """生成信号报告。"""
        if not self.history:
            return {"status": "无历史数据"}

        latest = self.history[-1]
        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "selloff_type": latest["selloff_type"],
            "label": latest["label"],
            "action": latest["action"],
            "market_drop": latest["market_drop"],
            "scenario": latest["scenario"],
        }


# ═════════════════════════════════════════════════════════════════════════════
# 测试入口
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    detector = EmotionalLogicDetector()

    # 测试1：模拟大跌场景
    print("=== 测试1: 模拟大跌 (-2.5%) ===")
    result1 = detector.detect(market_drop=-2.5)
    print(f"\n判定: {result1['label']}")
    print(f"操作: {result1['action']}")
    print(f"置信度: {result1['confidence']}")
    print(f"场景: {result1['scenario']}")
    for r in result1["reasons"]:
        print(f"  → {r}")

    print(f"\n=== 四场景速查 ===")
    for key, info in SELLOFF_TYPES.items():
        if key != "NO_SIGNAL":
            print(f"\n场景: {key}")
            print(f"  {info['label']} → {info['action']}")
            print(f"  案例: {info['blogger_example']}")

    # 测试2：不可能三角证伪
    print(f"\n=== 不可能三角证伪法（博主6/23） ===")
    trinity = impossible_trinity_check(
        narrative="美联储加息三次",
        political_constraint=False,  # 白宫受不了
        asset_rotation=False,        # 真加息先爆AI
        bond_pricing=True,           # 美债没跌
    )
    print(f"叙事: {trinity['narrative']}")
    print(f"判定: {trinity['verdict']}")
    for v in trinity['violations']:
        print(f"  {v}")
    print(f"\n  \"{trinity['source']['blogger_quote']}\"")
