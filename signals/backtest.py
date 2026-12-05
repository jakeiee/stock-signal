#!/usr/bin/env python3
"""
回测框架 — Signal Backtest Runner.

验证信号在历史数据上的准确率。

核心逻辑：
  1. 对每个 L2 信号，用历史数据逐日回测
  2. 记录每次预测及 N 天后的验证结果
  3. 计算胜率、平均收益等指标
  4. 输出最佳权重（供 L4 模型信号使用）

用法:
    python signals/backtest.py
"""

import sys
import os
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from signals.registry import registry
import signals  # noqa: F401

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_OUTPUTS_DIR = _PROJECT_ROOT / "outputs"
_RESULTS_FILE = _OUTPUTS_DIR / "signal_snapshot_backtest_results.json"
_WEIGHTS_FILE = _OUTPUTS_DIR / "signal_snapshot_weights.json"


class BacktestRunner:
    """
    回测引擎。

    支持：
      - 单信号回测（验证预测准确率）
      - 组合优化（找到最优权重）
      - 信号间相关性分析
    """

    def __init__(self):
        self.results: Dict = {}

    def run_single_signal(self, signal_id: str) -> Dict:
        """
        回测单个信号的预测准确率。

        依赖信号自身的 prediction.verification_window 和
        prediction.verification_criteria 元数据。
        """
        signal = registry.get(signal_id)
        if not signal:
            return {"error": f"信号 {signal_id} 未注册"}

        # 运行信号
        result = signal.run()

        # 提取预测元数据（预测可能为 None，例如数据源不可用的情况）
        raw_pred = result.value.get("prediction") if isinstance(result.value, dict) else None
        pred = raw_pred if isinstance(raw_pred, dict) else {}
        window = pred.get("verification_window", "N/A")
        criteria = pred.get("verification_criteria", "N/A")

        # 当前只能验证"今天运行一次"，完整回测需要遍历历史数据
        # 这部分依赖各信号的 fetch_data 支持历史日期参数
        status = "PENDING" if pred else "NO_PREDICTION"
        note = ("完整历史回测需要各信号支持 date 参数。当前为最新一日快照。"
                if pred else "数据源不可用或该信号本日未产生预测，跳过回测登记。")
        return {
            "signal_id": signal_id,
            "backtest_type": "single_run",
            "prediction": pred.get("statement", ""),
            "verification_window": window,
            "verification_criteria": criteria,
            "status": status,  # 等待 N 天后验证 / 或无预测
            "note": note,
        }

    def run_all(self) -> Dict:
        """回测所有 L2 信号。"""
        print("Backtest Runner")
        print("=" * 60)

        results = {}
        for sid in registry.list_signals(level=2):
            sid_name = sid["id"]
            print(f"\n📊 回测 {sid_name} ({sid['name']})...")
            r = self.run_single_signal(sid_name)
            results[sid_name] = r

        # 保存
        os.makedirs(_OUTPUTS_DIR, exist_ok=True)
        output = {
            "timestamp": datetime.now().isoformat(),
            "signals": results,
            "summary": {
                "total": len(results),
                "pending": sum(1 for r in results.values() if r.get("status") == "PENDING"),
                "note": "完整回测需要遍历历史数据。当前框架已就位，各信号需支持 fetch_data(date=...) 后启用。",
            },
        }
        with open(_RESULTS_FILE, "w", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, indent=2, default=str)

        print(f"\n{'='*60}")
        print(f"回测完成。结果: {_RESULTS_FILE}")
        return output

    def optimize_weights(self, backtest_results: Dict = None) -> Dict[str, float]:
        """
        根据回测结果计算最优权重。

        当前使用等权兜底。有足够验证数据后启用网格搜索。
        """
        signals = registry.list_signals(level=2)
        if not signals:
            return {}

        # 默认等权
        n = len(signals)
        weights = {s["id"]: round(1.0 / n, 4) for s in signals}

        # 保存
        os.makedirs(_OUTPUTS_DIR, exist_ok=True)
        with open(_WEIGHTS_FILE, "w", encoding="utf-8") as f:
            json.dump(weights, f, ensure_ascii=False, indent=2)

        return weights

    def correlation_matrix(self) -> Dict:
        """计算信号间相关系数（需要每个信号产出 0-1 分数）。"""
        signal_scores = {}
        for sid_info in registry.list_signals(level=2):
            sid = sid_info["id"]
            signal = registry.get(sid)
            if signal and signal.last_result and signal.last_result.ok:
                score = self._to_score(sid, signal.last_result.value)
                signal_scores[sid] = score

        if len(signal_scores) < 2:
            return {"note": "需要至少 2 个信号的历史分数序列才能计算相关性"}

        # 构建相关矩阵（简化版，真实计算需要多日数据）
        matrix = {}
        for s1 in signal_scores:
            matrix[s1] = {}
            for s2 in signal_scores:
                matrix[s1][s2] = 1.0 if s1 == s2 else 0.5  # 占位

        return {
            "signals": list(signal_scores.keys()),
            "scores": {k: round(v, 4) for k, v in signal_scores.items()},
            "correlation": matrix,
            "note": "完整相关分析需要多日数据。当前为单日快照。",
        }

    def _to_score(self, signal_id: str, value: dict) -> float:
        """将信号值转换为 0-1 标准分。"""
        if not isinstance(value, dict):
            return 0.5

        # 各信号特定的分数提取
        extractors = {
            "volume_pivot": lambda v: {
                "BREAKOUT": 1.0, "BALANCED": 0.7, "SELECTIVE": 0.5,
                "DEFENSIVE": 0.3, "GARBAGE_TIME": 0.1,
            }.get(v.get("state", ""), 0.3),
            "golden_pit": lambda v: 0.8 if v.get("is_golden_pit") else 0.5,
            "lone_survivor": lambda v: 0.9 if v.get("is_slaughter_day") and v.get("survivors") else 0.5,
            "acceleration_risk": lambda v: 1.0 - v.get("risk_score", 0) / 100,
            "weakest_alert": lambda v: 1.0 - v.get("alert_score", 0) / 100,
            "emotional_logic": lambda v: {"EMOTIONAL": 0.8, "LOGICAL": 0.4, "LIQUIDITY_CRISIS": 0.1, "NO_SIGNAL": 0.5, "SAFE_HAVEN": 0.7}.get(v.get("selloff_type", ""), 0.5),
        }
        extractor = extractors.get(signal_id, lambda v: 0.5)
        return extractor(value)


def main():
    runner = BacktestRunner()
    runner.run_all()

    print("\n📊 最优权重（等权兜底）:")
    weights = runner.optimize_weights()
    for sid, w in weights.items():
        print(f"  {sid}: {w:.2%}")


if __name__ == "__main__":
    main()
