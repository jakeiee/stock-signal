"""
L3 衍生信号：仓位管理 — Position Manager.

双框架并行：
  A. 规则法（博主框架）：仓位 = MIN(成交量仓位, 宏观减仓, 底仓60%, 永不满仓80%)
  B. 回测法（经验加权合成）：position = clip(BASE + BETA·composite, FLOOR, CAP)
        composite = Σ wᵢ · tiltᵢ · confᵢ
        wᵢ 来自 walk-forward 回测最优权重（config/signal_weights.json）

默认以「回测法」作为最终仓位建议（用户确认：让 live 也走经验加权合成）；
规则法保留作交叉校验，两者偏离时一并提示。

成交量状态 → 仓位映射（规则法）
"""
from typing import Dict, Any, Optional
import os
import json
from datetime import datetime, timedelta
from pathlib import Path

from signals.base import Signal, SignalResult
from signals.registry import registry

# 成交量状态 → 仓位映射（规则法）
VOLUME_POSITION_MAP = {
    "BREAKOUT": 0.80, "BALANCED": 0.70, "SELECTIVE": 0.50,
    "DEFENSIVE": 0.30, "GARBAGE_TIME": 0.10, "UNKNOWN": 0.30,
}

# ── 回测法参数（与 backtest_engine 一致） ──────────────────────────────
BASE = 0.5      # 中性基准仓位
BETA = 0.3      # 合成倾斜 → 仓位弹性
FLOOR = 0.2     # 硬下限
CAP = 0.8       # 永不满仓

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_WEIGHTS_FILE = _PROJECT_ROOT / "config" / "signal_weights.json"

# 回退权重：若 signal_weights.json 缺失，使用最近一次回测平均权重
_FALLBACK_WEIGHTS = {
    "volume_pivot": 0.640, "emotional_logic": 0.348, "crash_diagnosis": 0.006,
    "acceleration_risk": 0.006,
}

# 复用 replay 的「状态→tilt/conf」映射（编码博主方法论，单一事实来源）
from signals.replay import _MAPS, SIGNAL_IDS, golden_pit_overlay  # noqa: E402


def _load_opt_weights() -> Dict[str, float]:
    """加载 walk-forward 回测最优权重（avg_weights），缺失则回退。"""
    try:
        with open(_WEIGHTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        aw = data.get("avg_weights") or data
        # 归一化（防御性，防存储异常）
        s = sum(v for v in aw.values() if v)
        if s <= 0:
            return dict(_FALLBACK_WEIGHTS)
        return {k: v / s for k, v in aw.items()}
    except Exception:
        return dict(_FALLBACK_WEIGHTS)


# 时效边界：经验有效窗口 = 回测验证窗口 HORIZON（与 backtest_engine.HORIZON 一致）
# 含义：该仓位建议作为"持有水平"在历史回测里每 5 交易日再平衡一次验证有效性。
REVIEW_HORIZON = 5  # 交易日


def _parse_date(d) -> Optional[Any]:
    """尽力把 data_date（str / Timestamp / date）解析为 date 对象。"""
    if d is None:
        return None
    if hasattr(d, "date") and callable(getattr(d, "date")):
        try:
            return d.date()
        except Exception:
            pass
    s = str(d)[:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            continue
    return None


def _resolve_data_date(deps: Dict[str, Any]):
    """优先取 volume_pivot 的数据日期，回退到任意带 data_date 的信号。"""
    v0 = (deps.get("volume_pivot") or {})
    d = _parse_date(v0.get("data_date"))
    if d:
        return d
    for v in deps.values():
        d = _parse_date((v or {}).get("data_date"))
        if d:
            return d
    return None


def _next_trading_day(d) -> Any:
    """返回 d 之后的下一个工作日（跳过周末）。"""
    nd = d + timedelta(days=1)
    while nd.weekday() >= 5:  # 5=Sat, 6=Sun
        nd += timedelta(days=1)
    return nd


def _add_trading_days(d, n: int):
    """从 d 起向后推进 n 个工作日（跳过周末，未计入 A 股节假日）。"""
    cur = d
    cnt = 0
    while cnt < n:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            cnt += 1
    return cur


def _validity_fields(deps: Dict[str, Any]) -> Dict[str, str]:
    """构建时效边界字段：数据基准日 / 建议生效日 / 下次复核日。"""
    dd = _resolve_data_date(deps)
    if dd is None:
        return {
            "data_date": "—",
            "effective_date": "—",
            "next_review_date": "—",
            "validity_note": "数据不足·观望，待数据源恢复后重判生效日与复核日",
        }
    eff = _next_trading_day(dd)
    rev = _add_trading_days(eff, REVIEW_HORIZON)
    return {
        "data_date": dd.strftime("%Y-%m-%d"),
        "effective_date": eff.strftime("%Y-%m-%d"),
        "next_review_date": rev.strftime("%Y-%m-%d"),
        "validity_note": (f"每个交易日收盘后自动重算；若市场状态切换（如放量/缩量）则立即更新，不硬等一周。"
                          f"经验有效窗口约 1 周（HORIZON={REVIEW_HORIZON} 交易日），属仓位风险姿态而非收益预测。"),
    }


@registry.register
class PositionManagerSignal(Signal):
    signal_id = "position_manager"
    signal_name = "仓位管理"
    signal_level = 3
    dependencies = list(SIGNAL_IDS)  # 需全部 9 个 L2 信号结果

    # ── 规则法（博主 MIN 硬规则） ─────────────────────────────────────
    def _rule_based(self, deps: Dict[str, Any]) -> Dict[str, Any]:
        vol = deps.get("volume_pivot", {}) or {}
        pit = deps.get("golden_pit", {}) or {}
        emo = deps.get("emotional_logic", {}) or {}

        # 0. 数据源缺失 → 不给出任何仓位建议
        if vol.get("data_unavailable") or vol.get("state") == "DATA_UNAVAILABLE":
            return {
                "position": None,
                "position_pct": "数据不足·观望",
                "components": {"volume_basis": "DATA_UNAVAILABLE",
                               "pit_override": pit.get("is_golden_pit", False),
                               "emotion_override": emo.get("selloff_type", "NO_SIGNAL")},
                "reasons": ["成交量数据不可用 → 无法判断量能状态，不给出仓位建议，观望"],
            }

        vol_state = vol.get("state", "UNKNOWN")
        position = VOLUME_POSITION_MAP.get(vol_state, 0.30)
        reasons = [f"成交量={vol.get('label', '?')} → 基础仓位 {position:.0%}"]

        pit_oversold = pit.get("oversold_score", 0) or 0
        pit_trigger = pit.get("is_golden_pit", False)
        pit_verdict = pit.get("verdict")
        if pit_trigger and pit_oversold >= 50:
            # 黄金坑=错误定价低吸机会（博主方法论），不应在规则法里减仓；
            # 加仓由「事件驱动层」在加权合成中完成，规则法仅作标记不额外降仓。
            reasons.append(
                f"黄金坑超卖({pit_oversold}/100) → 低吸机会，加仓由事件层处理（规则法不额外减仓）")
        elif pit_verdict == "PENDING_CONFIRMATION":
            reasons.append("有色金属超卖待确认 → 关注，不急于降仓")
        elif pit_verdict == "VALUE_TRAP":
            position = min(position, 0.30)
            reasons.append("价值陷阱（逻辑松动）→ 规则法仓位降至 30%")

        emo_type = emo.get("selloff_type", "NO_SIGNAL")
        if emo_type == "LIQUIDITY_CRISIS":
            position = min(position, 0.20)
            reasons.append("流动性冲击 → 仓位降至 20%")
        elif emo_type == "LOGICAL":
            position = min(position, 0.40)
            reasons.append("逻辑利空 → 仓位降至 40%")
        elif emo_type in ("EMOTIONAL", "SAFE_HAVEN"):
            reasons.append(f"情绪/避险利空({emo_type})→错误交易型，不减仓（可低吸）")

        position = min(position, 0.60)  # 底仓纪律
        position = min(position, 0.80)  # 永不满仓
        return {
            "position": round(position, 2),
            "position_pct": f"{position:.0%}",
            "components": {
                "volume_basis": VOLUME_POSITION_MAP.get(vol_state, 0.30),
                "pit_override": pit_trigger,
                "emotion_override": emo_type,
            },
            "reasons": reasons,
        }

    # ── 回测法（经验加权合成） ───────────────────────────────────────
    def _weighted_synthesis(self, deps: Dict[str, Any], weights: Dict[str, float]) -> Dict[str, Any]:
        # 大盘涨跌幅（用于情绪/崩盘信号的「仅下跌日适用」门控）
        emo_val = deps.get("emotional_logic", {}) or {}
        md = emo_val.get("market_drop", 0.0) or 0.0

        composite = 0.0
        per_signal = {}
        reasons = []
        for sid in SIGNAL_IDS:
            w = weights.get(sid, 0.0)
            if w == 0.0:
                per_signal[sid] = {"weight": 0.0, "tilt": 0.0, "conf": 0.0,
                                   "eff": 0.0, "used": False}
                continue
            val = deps.get(sid, {}) or {}
            if val.get("data_unavailable"):
                per_signal[sid] = {"weight": w, "tilt": 0.0, "conf": 0.0,
                                   "eff": 0.0, "used": False, "note": "data_unavailable"}
                continue
            mapper = _MAPS.get(sid)
            if mapper is None:
                continue
            tilt, conf = mapper(val)
            # 门控：情绪/逻辑利空、巨震诊断仅适用于下跌日（md>0 表示上涨）
            if sid in ("emotional_logic", "crash_diagnosis") and md > 0:
                tilt = 0.0
            eff = tilt * conf
            composite += w * eff
            per_signal[sid] = {"weight": round(w, 3), "tilt": round(tilt, 3),
                               "conf": round(conf, 3), "eff": round(eff, 4),
                               "used": True}

        # ── golden_pit 事件驱动层（保底权重）：触发时绕过优化器 0 权重 ──
        composite, overlay_applied = self._apply_golden_pit_overlay(
            deps, per_signal, composite, reasons)

        position = BASE + BETA * composite
        position = max(FLOOR, min(CAP, position))
        base_reasons = [
            f"合成倾斜 composite={composite:+.4f}（Σ wᵢ·tiltᵢ·confᵢ + 事件层）",
            f"仓位 = clip({BASE} + {BETA}×{composite:+.4f}, {FLOOR}, {CAP}) = {position:.0%}",
        ]
        return {
            "position": round(position, 2),
            "position_pct": f"{position:.0%}",
            "base": BASE, "beta": BETA, "floor": FLOOR, "cap": CAP,
            "composite": round(composite, 4),
            "market_drop": round(md, 2),
            "per_signal": per_signal,
            "golden_pit_overlay": overlay_applied,
            "reasons": base_reasons + reasons,
        }

    # ── golden_pit 事件层（保底权重） ─────────────────────────────────
    def _apply_golden_pit_overlay(self, deps, per_signal, composite, reasons):
        """golden_pit 触发时，绕过优化器 0 权重，直接给 composite 加保底加成。

        返回 (composite_new, position_overlay_applied: bool)。
        """
        gp = deps.get("golden_pit", {}) or {}
        if gp.get("data_unavailable"):
            return composite, False
        verdict = gp.get("verdict") or gp.get("state")
        ov = golden_pit_overlay(verdict, available=True)
        if ov == 0.0:
            return composite, False
        composite = composite + ov
        per_signal["golden_pit"] = {
            "weight": 0.0, "tilt": None, "conf": None,
            "eff": round(ov, 4), "used": True,
            "overlay": round(ov, 3), "verdict": verdict,
            "note": "事件驱动层·保底权重（绕过优化器0权重）",
        }
        label = {
            "GOLDEN_PIT": "确认黄金坑（超卖+逻辑未破）→ 强低吸",
            "PENDING_CONFIRMATION": "超卖待确认 → 温和低吸",
            "VALUE_TRAP": "逻辑已松动 → 反向（防接飞刀）",
        }.get(verdict, verdict)
        reasons.append(f"🟡 golden_pit 事件层: {label} → 合成倾斜 +{ov:+.2f}（保底权重）")
        return composite, True

    # ── 主入口 ─────────────────────────────────────────────────────
    def fetch_data(self):
        """从上游 L2 信号结果读取（registry 缓存实例）。"""
        deps = {}
        for dep_id in SIGNAL_IDS:
            signal = registry.get(dep_id)
            if signal and signal.last_result:
                deps[dep_id] = signal.last_result.value
            else:
                deps[dep_id] = None
        return deps

    def analyze(self, data):
        deps = data or {}
        vf = _validity_fields(deps)  # 时效边界：生效日 / 复核日

        # 成交量缺失 → 规则法直接观望（加权合成也无意义）
        vol = deps.get("volume_pivot", {}) or {}
        if vol.get("data_unavailable") or vol.get("state") == "DATA_UNAVAILABLE":
            rule = self._rule_based(deps)
            rule.update(vf)
            rule["method"] = "rule_based"
            return rule

        weights = _load_opt_weights()
        weighted = self._weighted_synthesis(deps, weights)
        rule = self._rule_based(deps)
        rule.update(vf)
        rule["method"] = "rule_based"

        # 最终建议：回测法为主
        final = dict(weighted)
        final.update(vf)
        final["method"] = "weighted_synthesis"
        final["rule_based"] = {
            "position": rule["position"],
            "position_pct": rule["position_pct"],
            "effective_date": rule.get("effective_date"),
            "next_review_date": rule.get("next_review_date"),
        }
        # 偏离提示
        gap = abs((weighted["position"] or 0) - (rule["position"] or 0))
        final["diverge"] = round(gap, 2)
        if gap >= 0.10:
            final["reasons"].append(
                f"⚠️ 两框架偏离 {gap:.0%}（规则法 {rule['position_pct']}），"
                f"建议结合博主纪律人工复核"
            )
        return final

    def _build_metadata(self):
        return {
            **super()._build_metadata(),
            "source": {"rule": "仓位管理·双框架", "date": "2026-07-13",
                        "quote": "6成底仓+2成做T，永不满仓；回测最优权重驱动加权合成"},
            "weights_file": _WEIGHTS_FILE,
        }
