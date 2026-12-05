"""
Signal Framework — base classes for the signal pipeline.

Layered architecture:
  L1: Data Source Adapters (data fetching, caching, fallback)
  L2: Atomic Signals (single judgment, independently verifiable)
  L3: Composite Signals (combine L2 signals, no new logic)
  L4: Model Signals (backtest-driven, optimal combinations)

Usage:
  from signals.base import Signal, SignalResult
  from signals.registry import registry
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, Any, Optional, List
from datetime import datetime


@dataclass
class SignalResult:
    """Unified output format for all signals."""

    signal_id: str                           # unique identifier (e.g. "volume_pivot")
    signal_name: str                         # human-readable name
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    value: Any = None                        # core output value (type varies by signal)
    metadata: Dict[str, Any] = field(default_factory=dict)
    dependencies: List[str] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def level(self) -> int:
        return self.metadata.get("level", 0)

    def to_dict(self) -> Dict:
        return {
            "signal_id": self.signal_id,
            "signal_name": self.signal_name,
            "timestamp": self.timestamp,
            "value": self.value,
            "metadata": self.metadata,
            "dependencies": self.dependencies,
            "error": self.error,
        }


class Signal(ABC):
    """
    Base class for all signals (L2/L3/L4).

    To add a new signal:
      1. Subclass Signal
      2. Set signal_id, signal_name, signal_level, dependencies
      3. Implement fetch_data() and analyze()
      4. Decorate with @registry.register

    The framework handles: discovery, pipeline execution, dependency resolution,
    backtest integration.
    """

    signal_id: str = ""          # override in subclass
    signal_name: str = ""        # override in subclass
    signal_level: int = 2        # 2=atomic, 3=composite, 4=model
    dependencies: List[str] = [] # signal IDs this signal depends on

    def __init__(self, config: Optional[Dict] = None):
        self.config = config or {}
        self._last_result: Optional[SignalResult] = None

    @abstractmethod
    def fetch_data(self) -> Dict[str, Any]:
        """
        Fetch raw data needed by this signal.
        L2 signals fetch from APIs/data files directly.
        L3 signals fetch from upstream SignalResults.
        Return a dict of data that analyze() will consume.
        """
        ...

    @abstractmethod
    def analyze(self, data: Dict[str, Any]) -> Any:
        """
        Analyze raw data and return the core signal value.
        The return type is signal-specific (dict, float, str, etc.).
        """
        ...

    def run(self) -> SignalResult:
        """
        Full pipeline: fetch → analyze → wrap.

        Returns:
            SignalResult with value, metadata, and optional error.
        """
        try:
            data = self.fetch_data()
            value = self.analyze(data)
            self._last_result = SignalResult(
                signal_id=self.signal_id,
                signal_name=self.signal_name,
                value=value,
                metadata=self._build_metadata(),
                dependencies=self.dependencies,
            )
            return self._last_result
        except Exception as e:
            self._last_result = SignalResult(
                signal_id=self.signal_id,
                signal_name=self.signal_name,
                error=f"{type(e).__name__}: {e}",
                metadata={"level": self.signal_level},
            )
            return self._last_result

    def _build_metadata(self) -> Dict[str, Any]:
        """Build traceability metadata. Override to add signal-specific info."""
        return {
            "level": self.signal_level,
            "dependencies": self.dependencies,
        }

    @property
    def last_result(self) -> Optional[SignalResult]:
        return self._last_result
