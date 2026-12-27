"""多源投研文章采集层的核心数据模型与配置加载工具。

架构红线：
- 仅依赖 Python 标准库与 `data_access.paths`；
- 严禁导入任何业务包（decision_ops / market_monitor / dividend_monitor / signals / backtesting / research_loop）。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from data_access.paths import CACHE_DIR, DATA_DIR, PROJECT_ROOT

DEFAULT_DB_PATH: Path = PROJECT_ROOT / "var" / "research_loop.db"
DEFAULT_CONTENT_CACHE_DIR: Path = CACHE_DIR / "content_articles"
DEFAULT_SOURCES_CONFIG_PATH: Path = PROJECT_ROOT / "config" / "content_sources.json"
DEFAULT_WEREAD_ARTICLES_PATH: Path = DATA_DIR / "weread_articles.json"

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")


def utc_now_iso() -> str:
    """返回当前 UTC 时间（ISO-8601 秒级字符串）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detect_language(text: str) -> str:
    """粗粒度语言识别：返回 `zh` / `en` / `mixed`。"""
    if not text:
        return "zh"
    cjk_count = len(_CJK_RE.findall(text))
    latin_words = len(_LATIN_WORD_RE.findall(text))
    if cjk_count >= 20 and latin_words >= 40 and cjk_count < latin_words * 3:
        return "mixed"
    if cjk_count >= 10 and cjk_count >= latin_words // 2:
        return "zh"
    if latin_words > 0:
        return "en"
    return "zh"


def count_words(text: str) -> int:
    """中英文混合词数统计：每个汉字计 1 词，每个英文/数字 token 计 1 词。"""
    if not text:
        return 0
    return len(_CJK_RE.findall(text)) + len(_LATIN_WORD_RE.findall(text))


@dataclass
class CanonicalArticle:
    """跨信源统一文章标准模型。"""

    article_id: str
    source_key: str
    channel_type: str
    source_tier: str
    author_name: str = ""
    title: str = ""
    canonical_url: str = ""
    published_at: str = ""
    fetched_at: str = field(default_factory=utc_now_iso)
    language: str = "zh"
    clean_markdown: str = ""
    plain_text: str = ""
    word_count: int = 0
    image_count: int = 0
    assets: List[str] = field(default_factory=list)
    url_hash: str = ""
    content_sha256: str = ""
    simhash_64: str = ""
    near_dup_of: Optional[str] = None
    raw_meta: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.fetched_at:
            self.fetched_at = utc_now_iso()
        if self.assets is None:
            self.assets = []
        if self.raw_meta is None:
            self.raw_meta = {}
        basis = self.plain_text or self.clean_markdown or self.title
        if self.word_count <= 0 and basis:
            self.word_count = count_words(basis)
        if not self.language and basis:
            self.language = detect_language(basis)

    def to_dict(self, include_body: bool = True) -> Dict[str, Any]:
        """序列化为可 JSON 化字典。"""
        data = asdict(self)
        if not include_body:
            data.pop("clean_markdown", None)
            data.pop("plain_text", None)
        return data

    def to_json(self, include_body: bool = True) -> str:
        """序列化为 JSON 字符串。"""
        return json.dumps(self.to_dict(include_body=include_body), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CanonicalArticle":
        """从字典反序列化，忽略未知键并容错缺失字段。"""
        assets = data.get("assets")
        if isinstance(assets, str):
            try:
                assets = json.loads(assets)
            except Exception:
                assets = []
        raw_meta = data.get("raw_meta")
        if isinstance(raw_meta, str):
            try:
                raw_meta = json.loads(raw_meta)
            except Exception:
                raw_meta = {}
        return cls(
            article_id=str(data.get("article_id") or ""),
            source_key=str(data.get("source_key") or ""),
            channel_type=str(data.get("channel_type") or ""),
            source_tier=str(data.get("source_tier") or "B"),
            author_name=str(data.get("author_name") or ""),
            title=str(data.get("title") or ""),
            canonical_url=str(data.get("canonical_url") or ""),
            published_at=str(data.get("published_at") or ""),
            fetched_at=str(data.get("fetched_at") or utc_now_iso()),
            language=str(data.get("language") or ""),
            clean_markdown=str(data.get("clean_markdown") or ""),
            plain_text=str(data.get("plain_text") or ""),
            word_count=int(data.get("word_count") or 0),
            image_count=int(data.get("image_count") or 0),
            assets=list(assets or []),
            url_hash=str(data.get("url_hash") or ""),
            content_sha256=str(data.get("content_sha256") or ""),
            simhash_64=str(data.get("simhash_64") or ""),
            near_dup_of=data.get("near_dup_of") or None,
            raw_meta=dict(raw_meta or {}),
        )

    @classmethod
    def from_json(cls, raw: str) -> "CanonicalArticle":
        """从 JSON 字符串反序列化。"""
        return cls.from_dict(json.loads(raw))


def load_content_sources(
    config_path: Optional[Union[str, Path]] = None,
    *,
    enabled_only: bool = False,
    channel_type: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """读取 `config/content_sources.json` 中的信源配置列表。"""
    path = Path(config_path) if config_path else DEFAULT_SOURCES_CONFIG_PATH
    if not path.is_file():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    sources = list(payload.get("sources") or [])
    if enabled_only:
        sources = [s for s in sources if s.get("enabled")]
    if channel_type:
        sources = [s for s in sources if s.get("channel_type") == channel_type]
    return sources
