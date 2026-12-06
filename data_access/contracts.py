"""data_access 统一返回契约。

背景：数据层曾并存三种返回形态——`market_index` 的
`{df, source, data_date, is_stale, error}`、`etf_history` 的 dataclass、
`signal_history` 的裸 DataFrame——调用方无法统一判断来源与时效。

约定：所有取数入口返回 `DataResult`。
  - `payload` 承载业务数据（df / rows / prices / us / cn ...）
  - 元数据字段统一为 `source` / `fetched_at` / `data_date` / `is_stale` /
    `from_cache` / `stale_cache` / `error` / `missing_fields`
  - `error is None` 即 `available`
  - 取数失败必须写 `error`，不得静默返回空数据冒充正常结果

为避免打断现有调用方，`DataResult` 提供 mapping 兼容访问
（`get` / `[]` / `in` / `keys`），payload 键优先，其次元数据字段。
"""

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Dict, Iterator, Optional, Tuple

METADATA_FIELDS: Tuple[str, ...] = (
    "source",
    "fetched_at",
    "data_date",
    "is_stale",
    "from_cache",
    "stale_cache",
    "error",
    "missing_fields",
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class DataResult:
    payload: Dict[str, Any] = field(default_factory=dict)
    source: str = "none"
    fetched_at: str = field(default_factory=_now)
    data_date: Optional[str] = None
    is_stale: bool = False
    from_cache: bool = False
    stale_cache: bool = False
    error: Optional[str] = None
    missing_fields: Tuple[str, ...] = ()

    # ── 语义 ────────────────────────────────────────────────────────────────
    @property
    def available(self) -> bool:
        return self.error is None

    # ── mapping 兼容 ─────────────────────────────────────────────────────────
    def get(self, key: str, default: Any = None) -> Any:
        if key in self.payload:
            return self.payload[key]
        if key == "available":
            return self.available
        if key in METADATA_FIELDS:
            return getattr(self, key)
        return default

    def __getitem__(self, key: str) -> Any:
        if key in self.payload:
            return self.payload[key]
        if key == "available":
            return self.available
        if key in METADATA_FIELDS:
            return getattr(self, key)
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return key in self.payload or key == "available" or key in METADATA_FIELDS

    def keys(self):
        return list(self.payload) + ["available"] + list(METADATA_FIELDS)

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def to_dict(self) -> Dict[str, Any]:
        return {**self.payload, "available": self.available,
                **{name: getattr(self, name) for name in METADATA_FIELDS}}

    def with_payload(self, **extra: Any) -> "DataResult":
        """返回补充了额外 payload 键的新结果（DataResult 不可变）。"""
        return replace(self, payload={**self.payload, **extra})

    # ── 构造 ────────────────────────────────────────────────────────────────
    @classmethod
    def ok(cls, payload: Optional[Dict[str, Any]] = None, source: str = "", **meta: Any) -> "DataResult":
        return cls(payload=dict(payload or {}), source=source or "none", **meta)

    @classmethod
    def failed(
        cls,
        error: str,
        source: str = "none",
        payload: Optional[Dict[str, Any]] = None,
        **meta: Any,
    ) -> "DataResult":
        meta.setdefault("is_stale", True)
        return cls(payload=dict(payload or {}), source=source, error=error, **meta)
