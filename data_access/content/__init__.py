"""多源投研文章采集与持久化数据层（`data_access.content`）。

模块分类（供 `tests/test_data_access_contracts.py` 登记）：
- `INFRASTRUCTURE_MODULES`：`models`, `dedup`, `store`
- `MIGRATED_MODULES`：`rss_adapter`, `weread_adapter`, `feishu_inbox_adapter`, `official_filing_adapter`
"""

from data_access.content.dedup import (
    DEFAULT_NEAR_DUP_WINDOW_DAYS,
    DEFAULT_SIMHASH_THRESHOLD,
    canonicalize_url,
    compute_content_sha256,
    compute_simhash_64,
    compute_url_hash,
    enrich_article_fingerprints,
    find_nearest_simhash,
    generate_article_id,
    hamming_distance_64,
    is_near_duplicate,
    normalize_text_for_hash,
    strip_boilerplate_footers,
    tokenize_mixed,
)
from data_access.content.feishu_inbox_adapter import fetch_inbox_articles
from data_access.content.models import (
    DEFAULT_CONTENT_CACHE_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_SOURCES_CONFIG_PATH,
    DEFAULT_WEREAD_ARTICLES_PATH,
    CanonicalArticle,
    count_words,
    detect_language,
    load_content_sources,
    utc_now_iso,
)
from data_access.content.official_filing_adapter import fetch_official_filings
from data_access.content.rss_adapter import fetch_rss_source
from data_access.content.store import ResearchLoopStore
from data_access.content.weread_adapter import fetch_weread_articles

__all__ = [
    "CanonicalArticle",
    "DEFAULT_CONTENT_CACHE_DIR",
    "DEFAULT_DB_PATH",
    "DEFAULT_NEAR_DUP_WINDOW_DAYS",
    "DEFAULT_SIMHASH_THRESHOLD",
    "DEFAULT_SOURCES_CONFIG_PATH",
    "DEFAULT_WEREAD_ARTICLES_PATH",
    "ResearchLoopStore",
    "canonicalize_url",
    "compute_content_sha256",
    "compute_simhash_64",
    "compute_url_hash",
    "count_words",
    "detect_language",
    "enrich_article_fingerprints",
    "fetch_inbox_articles",
    "fetch_official_filings",
    "fetch_rss_source",
    "fetch_weread_articles",
    "find_nearest_simhash",
    "generate_article_id",
    "hamming_distance_64",
    "is_near_duplicate",
    "load_content_sources",
    "normalize_text_for_hash",
    "strip_boilerplate_footers",
    "tokenize_mixed",
    "utc_now_iso",
]
