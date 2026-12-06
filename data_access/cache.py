"""data_access 通用缓存层。

收敛 etf_history / index_total_return / legulegu_history 中重复的
「目录 + history.csv + metadata.json + mtime 新鲜度 + 陈旧回退」实现，
使「使用陈旧缓存必须标记 stale_cache」这条规则只实现一次。

目录布局：
    <cache_dir>/<key>/history.csv
    <cache_dir>/<key>/metadata.json

降级顺序（与 02-DATA-SOURCES 规则一致）：
    新鲜缓存 → 主数据源 → 明确标记的陈旧缓存 → 抛错（绝不伪造数据）
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import pandas as pd

Validator = Callable[[pd.DataFrame], pd.DataFrame]
Fetcher = Callable[[], pd.DataFrame]


@dataclass(frozen=True)
class CacheEntry:
    """一次缓存读取的结果，携带来源与时效元数据。"""

    frame: pd.DataFrame
    source: str
    fetched_at: str
    from_cache: bool
    stale_cache: bool
    metadata: Dict[str, Any] = field(default_factory=dict)


def safe_key(value: str) -> str:
    """把任意标识转换为安全的目录名。"""
    cleaned = re.sub(r"[^0-9A-Za-z_.-]", "_", str(value))
    if not cleaned:
        raise ValueError("cache key is empty")
    return cleaned


class CachedSeries:
    """按 key 缓存单个 DataFrame 序列。"""

    def __init__(
        self,
        cache_dir,
        max_cache_age_days: int = 1,
        source: str = "",
        read_csv_kwargs: Optional[Dict[str, Any]] = None,
    ):
        self.cache_dir = Path(cache_dir)
        self.max_cache_age_days = max_cache_age_days
        self.source = source
        self.read_csv_kwargs = read_csv_kwargs or {}

    # ── 路径与读写 ──────────────────────────────────────────────────────────
    def paths(self, *key: str) -> Tuple[Path, Path, Path]:
        folder = self.cache_dir.joinpath(*[safe_key(part) for part in key])
        return folder, folder / "history.csv", folder / "metadata.json"

    def load(self, *key: str, validate: Validator) -> Optional[pd.DataFrame]:
        _, history_path, _ = self.paths(*key)
        if not history_path.exists():
            return None
        return validate(pd.read_csv(history_path, **self.read_csv_kwargs))

    def is_fresh(self, *key: str) -> bool:
        _, history_path, _ = self.paths(*key)
        if not history_path.exists():
            return False
        age = datetime.now(timezone.utc).timestamp() - history_path.stat().st_mtime
        return age <= self.max_cache_age_days * 86400

    def save(self, *key: str, frame: pd.DataFrame, metadata: Dict[str, Any]) -> None:
        folder, history_path, metadata_path = self.paths(*key)
        folder.mkdir(parents=True, exist_ok=True)
        frame.to_csv(history_path, index=False)
        payload: Dict[str, Any] = {
            "source": self.source,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "rows": len(frame),
        }
        if "date" in frame.columns and len(frame):
            dates = pd.to_datetime(frame["date"])
            payload["start"] = str(dates.iloc[0].date())
            payload["end"] = str(dates.iloc[-1].date())
        payload.update(metadata)
        metadata_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # ── 主流程 ──────────────────────────────────────────────────────────────
    def get(
        self,
        *key: str,
        fetch: Fetcher,
        validate: Validator,
        force: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> CacheEntry:
        """缓存优先取数；主源失败时回退到陈旧缓存并标记 stale_cache。"""
        meta = dict(metadata or {})
        fetched_at = datetime.now(timezone.utc).isoformat()
        cached = self.load(*key, validate=validate)

        if not force and cached is not None and self.is_fresh(*key):
            return CacheEntry(cached, self.source, fetched_at, True, False, meta)

        try:
            frame = validate(fetch())
        except Exception:
            if cached is None:
                raise
            return CacheEntry(cached, self.source, fetched_at, True, True, meta)

        self.save(*key, frame=frame, metadata=meta)
        return CacheEntry(frame, self.source, fetched_at, False, False, meta)
