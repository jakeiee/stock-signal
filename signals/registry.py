"""
Signal Registry — singleton registry for auto-discovery and pipeline execution.

Usage:
    from signals.registry import registry

    # Get a signal instance
    signal = registry.get("volume_pivot")
    result = signal.run()

    # Run all L2 signals
    results = registry.run_layer(level=2)

    # Run full pipeline
    results = registry.run_pipeline()
"""

from typing import Dict, Type, List, Optional
from signals.base import Signal, SignalResult


class SignalRegistry:
    """
    Central registry for all signals.

    Pattern: Singleton — only one registry exists.
    Each signal class registers itself at import time via @registry.register.

    The registry supports:
      - Discovery: list all signals by level
      - Dependency resolution: validate that dependencies exist
      - Pipeline execution: run signals layer by layer
    """

    _instance: Optional["SignalRegistry"] = None
    _signal_timeout: int = 60  # 单信号执行墙钟超时（秒），防数据源限流永久挂起

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._signal_classes: Dict[str, Type[Signal]] = {}
            cls._instance._signal_instances: Dict[str, Signal] = {}
        return cls._instance

    def register(self, signal_cls: Type[Signal]) -> Type[Signal]:
        """
        Register a signal class. Used as a decorator.

        Example:
            @registry.register
            class VolumePivotSignal(Signal):
                ...
        """
        instance = signal_cls()
        sid = instance.signal_id
        if not sid:
            raise ValueError(f"Signal {signal_cls.__name__} has no signal_id")
        self._signal_classes[sid] = signal_cls
        return signal_cls

    def get(self, signal_id: str) -> Optional[Signal]:
        """
        Get a signal instance by ID. Returns cached instance if available,
        otherwise creates a new one.

        Args:
            signal_id: unique signal identifier

        Returns:
            Signal instance, or None if not registered
        """
        if signal_id in self._signal_instances:
            return self._signal_instances[signal_id]

        cls = self._signal_classes.get(signal_id)
        if cls:
            instance = cls()
            self._signal_instances[signal_id] = instance
            return instance
        return None

    def list_signals(self, level: Optional[int] = None) -> List[Dict]:
        """
        List all registered signals, optionally filtered by level.

        Returns:
            List of {"id", "name", "level", "deps"} dicts
        """
        result = []
        for sid, cls in self._signal_classes.items():
            instance = cls()
            if level is None or instance.signal_level == level:
                result.append({
                    "id": sid,
                    "name": instance.signal_name,
                    "level": instance.signal_level,
                    "deps": instance.dependencies,
                })
        return sorted(result, key=lambda x: (x["level"], x["id"]))

    def run_layer(self, level: int) -> Dict[str, SignalResult]:
        """
        Run all signals at a given level.

        Signals within the same level can be run independently (they don't
        depend on each other), making them candidates for parallel execution.

        Args:
            level: signal level (2/3/4)

        Returns:
            Dict of {signal_id: SignalResult}
        """
        results = {}
        for sid, cls in self._signal_classes.items():
            # 用 registry.get 获取实例并缓存，确保 L3/L4 信号能通过
            # registry.get(dep_id).last_result 读取到上游 L2 的真实结果，
            # 否则衍生层永远拿到全新实例（last_result=None）而静默走默认分支。
            instance = self.get(sid)
            if instance.signal_level == level:
                results[sid] = self._run_signal_safe(instance, timeout=self._signal_timeout)
        return results

    def _run_signal_safe(self, instance, timeout: int = 60) -> "SignalResult":
        """带墙钟超时的信号执行；超时/异常均返回 data_unavailable 结果，
        防止东财等源限流重试无上限导致 dashboard 永久挂起（2026-07-20 卡死 5h 修复）。

        超时线程为 daemon，主线程 join(timeout) 后继续；后台线程在解释器退出时回收，
        不阻塞后续信号。超时结果 value 标记 data_unavailable，供 _assess_overall 与
        position_manager 正确降级（不伪装成市场判断）。
        """
        import threading
        box, err = {}, {}
        def _t():
            try:
                box["r"] = instance.run()
            except Exception as e:  # noqa
                err["e"] = e
        th = threading.Thread(target=_t, daemon=True)
        th.start()
        th.join(timeout)
        if th.is_alive():
            return SignalResult(
                signal_id=instance.signal_id,
                signal_name=instance.signal_name,
                error=f"timeout>{timeout}s (数据源抓取挂起)",
                value={"data_unavailable": True},
            )
        if "e" in err:
            return SignalResult(
                signal_id=instance.signal_id,
                signal_name=instance.signal_name,
                error=f"{type(err['e']).__name__}: {err['e']}",
                value={"data_unavailable": True},
            )
        return box.get("r") or SignalResult(
            signal_id=instance.signal_id, signal_name=instance.signal_name, error="empty result")

    def run_pipeline(self, levels: Optional[List[int]] = None) -> Dict[str, SignalResult]:
        """
        Run the full signal pipeline layer by layer.

        Execution order: L1 data → L2 atomic → L3 composite → L4 model.
        Each layer depends on results from previous layers.

        Args:
            levels: which levels to run (default: [2, 3, 4])

        Returns:
            Dict of {signal_id: SignalResult} for all levels
        """
        if levels is None:
            levels = [2, 3, 4]

        all_results = {}
        for level in levels:
            layer_results = self.run_layer(level)
            all_results.update(layer_results)

        return all_results

    def validate_dependencies(self) -> List[str]:
        """
        Validate that all signal dependencies exist.

        Returns:
            List of error messages (empty = all good)
        """
        errors = []
        for sid, cls in self._signal_classes.items():
            instance = cls()
            for dep in instance.dependencies:
                if dep not in self._signal_classes:
                    errors.append(
                        f"{sid} depends on '{dep}' but it is not registered"
                    )
        return errors

    def count(self, level: Optional[int] = None) -> int:
        """Count registered signals, optionally by level."""
        if level is None:
            return len(self._signal_classes)
        return sum(
            1 for cls in self._signal_classes.values()
            if cls().signal_level == level
        )


# Global singleton — import this in all signal modules
registry = SignalRegistry()
