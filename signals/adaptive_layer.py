"""
自适应层模块 — Self-Adaptive Layer.

三个核心机制：
  1. 基线漂移检测 — 滚动窗口自动校准阈值
  2. 信号置信度反馈 — 预测验证 → 加权/去权
  3. 异常中断 — 模式破裂时标记，不静默调整

使用：
  from signals.adaptive_layer import AdaptiveLayer
  layer = AdaptiveLayer()
  calibrated = layer.calibrate(registry.run_pipeline())
"""

import json
import os
from datetime import datetime
from typing import Dict, Any, List, Optional

_DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
_CONFIDENCE_FILE = os.path.join(_DATA_DIR, "signal_confidence.json")
_BASELINE_FILE = os.path.join(_DATA_DIR, "baseline_snapshots.json")


class AdaptiveLayer:
    """
    自适应层：横跨所有 L2/L3 信号之上。

    设计原则：
      - 阈值用 ratio/σ 替代绝对值（已在各信号模块内置）
      - 置信度追踪：每次预测后自动验证 → 加权/去权
      - 异常中断：模式破裂时标记，不静默
    """

    def __init__(self):
        self.confidence = self._load_confidence()
        self.baselines = self._load_baselines()
        self.alerts: List[str] = []

    # ── 置信度管理 ──────────────────────────────────────────────────────────

    def _load_confidence(self) -> Dict:
        if os.path.exists(_CONFIDENCE_FILE):
            with open(_CONFIDENCE_FILE) as f: return json.load(f)
        return {}

    def _save_confidence(self):
        os.makedirs(_DATA_DIR, exist_ok=True)
        with open(_CONFIDENCE_FILE, "w") as f:
            json.dump(self.confidence, f, ensure_ascii=False, indent=2)

    def get_weight(self, signal_id: str) -> float:
        """获取信号置信度权重（0-1）。"""
        info = self.confidence.get(signal_id, {})
        predicted = info.get("predicted", 0)
        confirmed = info.get("confirmed", 0)
        if predicted < 5:
            return 0.5  # 样本不足，默认中等信任
        accuracy = confirmed / predicted
        return max(0.1, min(1.0, accuracy))  # 硬限制 [0.1, 1.0]

    def record_prediction(self, signal_id: str):
        """记录一次预测。"""
        if signal_id not in self.confidence:
            self.confidence[signal_id] = {"predicted": 0, "confirmed": 0, "failed": 0, "last_updated": ""}
        self.confidence[signal_id]["predicted"] += 1
        self.confidence[signal_id]["last_updated"] = datetime.now().isoformat()
        self._save_confidence()

    def verify_prediction(self, signal_id: str, correct: bool, reason: str = ""):
        """验证一次预测。"""
        if signal_id not in self.confidence:
            return
        info = self.confidence[signal_id]
        if correct:
            info["confirmed"] += 1
        else:
            info["failed"] += 1
            info.setdefault("failures", []).append({
                "date": datetime.now().strftime("%Y-%m-%d"),
                "reason": reason,
            })
            # 连续3次失败 → 告警
            recent_fails = info.get("failures", [])[-3:]
            if len(recent_fails) >= 3:
                self.alerts.append(f"⚠️ {signal_id} 连续 3 次预测失败 → 建议复核")
        info["last_updated"] = datetime.now().isoformat()
        self._save_confidence()

    # ── 基线管理 ────────────────────────────────────────────────────────────

    def _load_baselines(self) -> Dict:
        if os.path.exists(_BASELINE_FILE):
            with open(_BASELINE_FILE) as f: return json.load(f)
        return {}

    def check_baseline_drift(self, signal_id: str, current_baseline: float) -> Optional[str]:
        """
        检查基线漂移。返回告警信息或 None。
        """
        history = self.baselines.get(signal_id, [])
        if history:
            prev = history[-1]["value"]
            drift = abs(current_baseline - prev) / abs(prev) if prev != 0 else 0
            if drift > 0.25:  # 30日内偏移超25%
                msg = f"⚠️ {signal_id} 基线漂移 {drift:.1%} → 市场可能进入新阶段"
                self.alerts.append(msg)
                return msg

        # 记录新基线
        history.append({"date": datetime.now().strftime("%Y-%m-%d"), "value": current_baseline})
        if len(history) > 30: history = history[-30:]
        self.baselines[signal_id] = history

        os.makedirs(_DATA_DIR, exist_ok=True)
        with open(_BASELINE_FILE, "w") as f:
            json.dump(self.baselines, f, ensure_ascii=False, indent=2)
        return None

    # ── 异常中断检查 ────────────────────────────────────────────────────────

    def check_interrupt(self, signals: Dict[str, Dict]) -> List[str]:
        """检查是否需要暂停自适应（4条中断条件）。"""
        interrupts = []

        # 条件1：单个信号连续3次失败
        for sid, info in self.confidence.items():
            if info.get("failed", 0) >= 3:
                interrupts.append(f"中断1: {sid} 连续失败 → 建议暂停自适应加权")

        # 条件2：矛盾信号检测
        vol_state = signals.get("volume_pivot", {}).get("state", "")
        pit_trigger = signals.get("golden_pit", {}).get("is_golden_pit", False)
        if vol_state in ["BALANCED", "BREAKOUT"] and pit_trigger:
            interrupts.append("中断2: 量能做多 vs 黄金坑触发 → 矛盾，需人工裁定")

        return interrupts

    # ── 综合校准 ────────────────────────────────────────────────────────────

    def calibrate(self, signals: Dict) -> Dict[str, Any]:
        """
        对所有信号应用自适应层校准。

        Returns:
            {weights, alerts, interrupts, calibrated_signals}
        """
        # 提取信号核心值
        signal_values = {}
        for sid, r in signals.items():
            if isinstance(r, dict):
                signal_values[sid] = r
            elif hasattr(r, "value"):
                signal_values[sid] = r.value if r.ok else None

        # 计算权重
        weights = {sid: self.get_weight(sid) for sid in signal_values}

        # 检查中断
        interrupts = self.check_interrupt(signal_values)

        return {
            "weights": weights,
            "alerts": self.alerts.copy(),
            "interrupts": interrupts,
            "adaptive_active": len(interrupts) == 0,
            "calibrated_at": datetime.now().isoformat(),
        }

    def report(self) -> Dict:
        """生成自适应层报告。"""
        return {
            "confidence": {
                sid: {
                    "weight": self.get_weight(sid),
                    **{k: v for k, v in info.items() if k != "failures"},
                }
                for sid, info in self.confidence.items()
            },
            "alerts": self.alerts[-10:],
            "baselines": {k: v[-1]["value"] for k, v in self.baselines.items() if v},
        }


# 全局实例
adaptive = AdaptiveLayer()
