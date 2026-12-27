"""多源投研采集与闭环研究 SQLite 持久化层。

默认落盘路径：
- SQLite：`var/research_loop.db`
- 正文 Markdown：`cache_data/content_articles/<article_id>/article.md`

建表：
- `articles`：规范化文章元数据、三级去重指纹、门禁结果、飞书同步 ID 与正文路径；
- `theses`：Stage 1 提取的结构化论点与冲突标记；
- `research_briefs`：Stage 2 定量核验结果与 Spec；
- `action_proposals`：Stage 3 受控行动提案、三重硬约束状态与表 2 草案关联；
- `drift_alerts`：Stage 4 Narrative Drift 逻辑漂移预警与 72h 冷却记录；
- `source_runs`：各信源每次采集运行指标与错误摘要；
- `post_mortems`：Stage 5 结算复盘三轴归因与规则补丁关联；
- `srs_snapshots`：信源动态置信加权 SRS 月度快照与升降级提案；
- `canary_audits`：每月 5% Canary 门禁误杀盲抽审计记录。
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

from data_access.content.dedup import (
    DEFAULT_NEAR_DUP_WINDOW_DAYS,
    DEFAULT_SIMHASH_THRESHOLD,
    enrich_article_fingerprints,
    find_nearest_simhash,
)
from data_access.content.models import (
    DEFAULT_CONTENT_CACHE_DIR,
    DEFAULT_DB_PATH,
    CanonicalArticle,
    utc_now_iso,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS articles (
    article_id TEXT PRIMARY KEY,
    source_key TEXT NOT NULL,
    channel_type TEXT NOT NULL,
    source_tier TEXT NOT NULL,
    author_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    canonical_url TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'zh',
    word_count INTEGER NOT NULL DEFAULT 0,
    image_count INTEGER NOT NULL DEFAULT 0,
    assets_json TEXT NOT NULL DEFAULT '[]',
    url_hash TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    simhash_64 TEXT NOT NULL DEFAULT '',
    near_dup_of TEXT,
    content_path TEXT NOT NULL DEFAULT '',
    gate_verdict TEXT NOT NULL DEFAULT '',
    gate_score REAL,
    gate_reason TEXT NOT NULL DEFAULT '',
    feishu_record_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'NEW',
    raw_meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_articles_url_hash ON articles(url_hash);
CREATE INDEX IF NOT EXISTS idx_articles_content_sha256 ON articles(content_sha256);
CREATE INDEX IF NOT EXISTS idx_articles_simhash_64 ON articles(simhash_64);
CREATE INDEX IF NOT EXISTS idx_articles_source_key ON articles(source_key);
CREATE INDEX IF NOT EXISTS idx_articles_fetched_at ON articles(fetched_at);
CREATE INDEX IF NOT EXISTS idx_articles_published_at ON articles(published_at);
CREATE INDEX IF NOT EXISTS idx_articles_gate_verdict ON articles(gate_verdict);
CREATE INDEX IF NOT EXISTS idx_articles_feishu_record_id ON articles(feishu_record_id);

CREATE TABLE IF NOT EXISTS theses (
    thesis_id TEXT PRIMARY KEY,
    article_id TEXT NOT NULL,
    claim_text TEXT NOT NULL,
    asset_scope TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT '',
    horizon TEXT NOT NULL DEFAULT '',
    confidence REAL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    conflict_flag INTEGER NOT NULL DEFAULT 0,
    conflict_with_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'OPEN',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(article_id) REFERENCES articles(article_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_theses_article_id ON theses(article_id);
CREATE INDEX IF NOT EXISTS idx_theses_asset_scope ON theses(asset_scope);
CREATE INDEX IF NOT EXISTS idx_theses_conflict_flag ON theses(conflict_flag);

CREATE TABLE IF NOT EXISTS research_briefs (
    brief_id TEXT PRIMARY KEY,
    article_id TEXT NOT NULL,
    thesis_id TEXT NOT NULL DEFAULT '',
    brief_type TEXT NOT NULL DEFAULT 'quant_verify',
    verdict TEXT NOT NULL DEFAULT '',
    summary_md TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    eval_spec_json TEXT NOT NULL DEFAULT '{}',
    kill_spec_json TEXT NOT NULL DEFAULT '{}',
    feishu_record_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(article_id) REFERENCES articles(article_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_briefs_article_id ON research_briefs(article_id);
CREATE INDEX IF NOT EXISTS idx_briefs_thesis_id ON research_briefs(thesis_id);
CREATE INDEX IF NOT EXISTS idx_briefs_verdict ON research_briefs(verdict);

CREATE TABLE IF NOT EXISTS source_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL,
    channel_type TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    fetched_count INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    dedup_count INTEGER NOT NULL DEFAULT 0,
    error_summary TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_source_runs_key_time ON source_runs(source_key, started_at);

CREATE TABLE IF NOT EXISTS action_proposals (
    proposal_id TEXT PRIMARY KEY,
    brief_id TEXT NOT NULL DEFAULT '',
    article_id TEXT NOT NULL,
    thesis_id TEXT NOT NULL DEFAULT '',
    action_type TEXT NOT NULL,
    original_action_type TEXT NOT NULL DEFAULT '',
    risk_tier TEXT NOT NULL DEFAULT '',
    primary_asset TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PROPOSED',
    cooling_until TEXT NOT NULL DEFAULT '',
    violations_json TEXT NOT NULL DEFAULT '[]',
    eval_spec_json TEXT NOT NULL DEFAULT '{}',
    kill_spec_json TEXT NOT NULL DEFAULT '{}',
    payload_json TEXT NOT NULL DEFAULT '{}',
    feishu_record_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_action_proposals_article_id ON action_proposals(article_id);
CREATE INDEX IF NOT EXISTS idx_action_proposals_brief_id ON action_proposals(brief_id);
CREATE INDEX IF NOT EXISTS idx_action_proposals_status ON action_proposals(status);
CREATE INDEX IF NOT EXISTS idx_action_proposals_created_at ON action_proposals(created_at);

CREATE TABLE IF NOT EXISTS drift_alerts (
    alert_id TEXT PRIMARY KEY,
    watch_record_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    drift_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'P1_DIGEST',
    asset_id TEXT NOT NULL DEFAULT '',
    article_id TEXT NOT NULL DEFAULT '',
    thesis_id TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    signal_state TEXT NOT NULL DEFAULT '',
    suppressed INTEGER NOT NULL DEFAULT 0,
    sent INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_drift_alerts_watch_fp ON drift_alerts(watch_record_id, fingerprint, created_at);
CREATE INDEX IF NOT EXISTS idx_drift_alerts_severity ON drift_alerts(severity, created_at);

CREATE TABLE IF NOT EXISTS post_mortems (
    postmortem_id TEXT PRIMARY KEY,
    decision_record_id TEXT NOT NULL UNIQUE,
    article_id TEXT NOT NULL DEFAULT '',
    source_key TEXT NOT NULL DEFAULT '',
    settled_at TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    brier_score REAL,
    return_pct REAL,
    excess_pct REAL,
    paper_alpha REAL,
    quadrant TEXT NOT NULL DEFAULT '',
    primary_cause TEXT NOT NULL DEFAULT '',
    feishu_root_cause TEXT NOT NULL DEFAULT '',
    rule_patch_record_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'OPEN',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_post_mortems_source_key ON post_mortems(source_key);
CREATE INDEX IF NOT EXISTS idx_post_mortems_primary_cause ON post_mortems(primary_cause);
CREATE INDEX IF NOT EXISTS idx_post_mortems_settled_at ON post_mortems(settled_at);

CREATE TABLE IF NOT EXISTS srs_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    period_month TEXT NOT NULL,
    source_key TEXT NOT NULL,
    srs_process REAL,
    srs_outcome REAL,
    srs_composite REAL,
    outcome_certified INTEGER NOT NULL DEFAULT 0,
    current_tier TEXT NOT NULL DEFAULT '',
    proposed_tier TEXT NOT NULL DEFAULT '',
    proposal_action TEXT NOT NULL DEFAULT '',
    n_articles INTEGER NOT NULL DEFAULT 0,
    n_settled INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_srs_snapshots_period_source ON srs_snapshots(period_month, source_key);
CREATE INDEX IF NOT EXISTS idx_srs_snapshots_source_key ON srs_snapshots(source_key, period_month);

CREATE TABLE IF NOT EXISTS canary_audits (
    audit_id TEXT PRIMARY KEY,
    period_month TEXT NOT NULL,
    article_id TEXT NOT NULL,
    source_key TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    gate_verdict TEXT NOT NULL DEFAULT '',
    gate_score REAL,
    status TEXT NOT NULL DEFAULT 'PENDING_AUDIT',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_canary_audits_period_month ON canary_audits(period_month, created_at);
CREATE INDEX IF NOT EXISTS idx_canary_audits_article_id ON canary_audits(article_id);
"""


_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_META_HEADER_PREFIXES = (
    "> article_id:",
    "> source_key:",
    "> author:",
    "> published_at:",
    "> fetched_at:",
    "> canonical_url:",
    "> word_count:",
    "> 公众号：",
    "> 公众号:",
    "> 发布时间：",
    "> 发布时间:",
    "> 来源链接：",
    "> 来源链接:",
)


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _to_optional_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _encode_payload_json(record: Dict[str, Any], known_columns: Tuple[str, ...]) -> str:
    """兼容 `payload`（dict）、`payload_json`（str/dict）或顶层附加字段。"""
    if "payload" in record and record["payload"] is not None:
        raw = record["payload"]
        if isinstance(raw, str):
            parsed = _safe_json_loads(raw, None)
            return json.dumps(parsed, ensure_ascii=False) if parsed is not None else raw
        return json.dumps(raw, ensure_ascii=False)
    if "payload_json" in record and record["payload_json"] is not None:
        raw = record["payload_json"]
        if isinstance(raw, str):
            return raw if raw.strip() else "{}"
        return json.dumps(raw, ensure_ascii=False)
    extras = {k: v for k, v in record.items() if k not in known_columns}
    return json.dumps(extras, ensure_ascii=False)


_POST_MORTEM_COLUMNS: Tuple[str, ...] = (
    "postmortem_id",
    "decision_record_id",
    "article_id",
    "source_key",
    "settled_at",
    "outcome",
    "brier_score",
    "return_pct",
    "excess_pct",
    "paper_alpha",
    "quadrant",
    "primary_cause",
    "feishu_root_cause",
    "rule_patch_record_id",
    "status",
    "payload_json",
    "payload",
    "created_at",
    "updated_at",
)

_SRS_SNAPSHOT_COLUMNS: Tuple[str, ...] = (
    "snapshot_id",
    "period_month",
    "source_key",
    "srs_process",
    "srs_outcome",
    "srs_composite",
    "outcome_certified",
    "current_tier",
    "proposed_tier",
    "proposal_action",
    "n_articles",
    "n_settled",
    "payload_json",
    "payload",
    "created_at",
)

_CANARY_AUDIT_COLUMNS: Tuple[str, ...] = (
    "audit_id",
    "period_month",
    "article_id",
    "source_key",
    "title",
    "gate_verdict",
    "gate_score",
    "status",
    "payload_json",
    "payload",
    "created_at",
)


def _extract_markdown_body(raw_md: str) -> str:
    """剥离 `article.md` 顶部 `---` 之前的元数据头，仅返回正文 Markdown。"""
    if not raw_md:
        return ""
    lines = raw_md.splitlines()
    has_meta = False
    for i, line in enumerate(lines[:30]):
        s = line.strip()
        if s.startswith(_META_HEADER_PREFIXES):
            has_meta = True
        elif s == "---" and has_meta:
            return "\n".join(lines[i + 1 :]).strip()
    return raw_md.strip()


def _markdown_to_plain_text(md: str) -> str:
    """将正文 Markdown 转为纯文本，供回填 `plain_text`。"""
    if not md:
        return ""
    txt = _MD_IMG_RE.sub("", md)
    txt = _MD_LINK_RE.sub(r"\1", txt)
    out: List[str] = []
    for raw in txt.splitlines():
        line = re.sub(r"^[#>\-\*\s]+", "", raw).strip()
        if line and line != "---":
            out.append(line)
    return "\n".join(out).strip()


class ResearchLoopStore:
    """投研文章与闭环核验的统一 SQLite + Markdown 存储层。"""

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        content_cache_dir: Optional[Union[str, Path]] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.content_cache_dir = (
            Path(content_cache_dir) if content_cache_dir else DEFAULT_CONTENT_CACHE_DIR
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.content_cache_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    # ── 正文 Markdown 落盘 ────────────────────────────────────────────────────

    def article_dir(self, article_id: str) -> Path:
        return self.content_cache_dir / article_id

    def article_markdown_path(self, article_id: str) -> Path:
        return self.article_dir(article_id) / "article.md"

    def save_article_markdown(self, article: CanonicalArticle) -> Path:
        """将文章标准 Markdown 落盘至 `cache_data/content_articles/<article_id>/article.md`。"""
        path = self.article_markdown_path(article.article_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        header = (
            f"# {article.title or '未命名文章'}\n\n"
            f"> article_id: {article.article_id}\n"
            f"> source_key: {article.source_key} (Tier {article.source_tier} / {article.channel_type})\n"
            f"> author: {article.author_name or '未知'}\n"
            f"> published_at: {article.published_at or '未知'}\n"
            f"> fetched_at: {article.fetched_at}\n"
            f"> canonical_url: {article.canonical_url}\n"
            f"> word_count: {article.word_count} | image_count: {article.image_count}\n\n"
            f"---\n\n"
        )
        body = article.clean_markdown or article.plain_text or ""
        path.write_text(header + body.rstrip() + "\n", encoding="utf-8")
        return path

    def read_article_markdown(self, article_id: str) -> str:
        """读取已落盘的文章 Markdown，不存在则返回空串。"""
        path = self.article_markdown_path(article_id)
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")

    # ── L1 / L2 / L3 去重查询 ─────────────────────────────────────────────────

    def find_duplicate(
        self,
        article: CanonicalArticle,
        *,
        window_days: int = DEFAULT_NEAR_DUP_WINDOW_DAYS,
        simhash_threshold: int = DEFAULT_SIMHASH_THRESHOLD,
    ) -> Optional[Dict[str, Any]]:
        """按 L1 URL -> L2 正文 SHA-256 -> L3 14天滑窗 SimHash 顺序查询重复文章。"""
        enrich_article_fingerprints(article)
        with self._connect() as conn:
            if article.url_hash:
                row = conn.execute(
                    "SELECT article_id FROM articles WHERE url_hash = ? AND article_id != ? LIMIT 1",
                    (article.url_hash, article.article_id),
                ).fetchone()
                if row:
                    return {
                        "match_level": "L1_URL",
                        "article_id": row["article_id"],
                        "distance": 0,
                    }

            if article.content_sha256:
                row = conn.execute(
                    "SELECT article_id FROM articles WHERE content_sha256 = ? AND article_id != ? LIMIT 1",
                    (article.content_sha256, article.article_id),
                ).fetchone()
                if row:
                    return {
                        "match_level": "L2_CONTENT",
                        "article_id": row["article_id"],
                        "distance": 0,
                    }

            if article.simhash_64:
                cutoff = (
                    datetime.now(timezone.utc) - timedelta(days=max(1, window_days))
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                rows = conn.execute(
                    """
                    SELECT article_id, simhash_64
                    FROM articles
                    WHERE simhash_64 != ''
                      AND fetched_at >= ?
                      AND (near_dup_of IS NULL OR near_dup_of = '')
                    """,
                    (cutoff,),
                ).fetchall()
                candidates: List[Tuple[str, str]] = [
                    (r["article_id"], r["simhash_64"]) for r in rows
                ]
                nearest = find_nearest_simhash(
                    article.simhash_64,
                    candidates,
                    threshold=simhash_threshold,
                    exclude_article_id=article.article_id,
                )
                if nearest is not None:
                    return {
                        "match_level": "L3_SIMHASH",
                        "article_id": nearest[0],
                        "distance": nearest[1],
                    }
        return None

    # ── Articles 幂等写入与查询 ───────────────────────────────────────────────

    def upsert_article(
        self,
        article: CanonicalArticle,
        *,
        write_markdown: bool = True,
        dedup_window_days: int = DEFAULT_NEAR_DUP_WINDOW_DAYS,
        simhash_threshold: int = DEFAULT_SIMHASH_THRESHOLD,
        feishu_record_id: str = "",
    ) -> Dict[str, Any]:
        """幂等写入文章并执行三级去重。

        行为约定：
        - L1/L2 命中其它 `article_id`：视为精确重复，不插入新行，返回 `action="duplicate"`；
        - 命中相同 `article_id`：幂等更新元数据与更完整的正文，返回 `action="updated"`；
        - L3 SimHash 命中 14 天滑窗近重复：写入记录但标记 `near_dup_of` 与 `status="DUPLICATE"`，返回 `action="near_duplicate"`；
        - 全新文章：写入记录并落盘 Markdown，返回 `action="inserted"`。
        """
        enrich_article_fingerprints(article)
        now = utc_now_iso()

        with self._connect() as conn:
            existing_same = conn.execute(
                "SELECT article_id, content_path, word_count, status, feishu_record_id FROM articles WHERE article_id = ?",
                (article.article_id,),
            ).fetchone()

        if existing_same is not None:
            content_path = existing_same["content_path"]
            if write_markdown and (
                not content_path
                or not Path(content_path).is_file()
                or article.word_count >= int(existing_same["word_count"] or 0)
            ):
                content_path = str(self.save_article_markdown(article))
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE articles
                    SET author_name = COALESCE(NULLIF(?, ''), author_name),
                        title = COALESCE(NULLIF(?, ''), title),
                        published_at = COALESCE(NULLIF(?, ''), published_at),
                        fetched_at = ?,
                        language = ?,
                        word_count = CASE WHEN ? > word_count THEN ? ELSE word_count END,
                        image_count = CASE WHEN ? > image_count THEN ? ELSE image_count END,
                        assets_json = CASE WHEN ? != '[]' THEN ? ELSE assets_json END,
                        url_hash = COALESCE(NULLIF(?, ''), url_hash),
                        content_sha256 = COALESCE(NULLIF(?, ''), content_sha256),
                        simhash_64 = COALESCE(NULLIF(?, ''), simhash_64),
                        content_path = COALESCE(NULLIF(?, ''), content_path),
                        feishu_record_id = COALESCE(NULLIF(?, ''), feishu_record_id),
                        raw_meta_json = ?,
                        updated_at = ?
                    WHERE article_id = ?
                    """,
                    (
                        article.author_name,
                        article.title,
                        article.published_at,
                        article.fetched_at,
                        article.language,
                        article.word_count,
                        article.word_count,
                        article.image_count,
                        article.image_count,
                        json.dumps(article.assets, ensure_ascii=False),
                        json.dumps(article.assets, ensure_ascii=False),
                        article.url_hash,
                        article.content_sha256,
                        article.simhash_64,
                        content_path,
                        feishu_record_id,
                        json.dumps(article.raw_meta, ensure_ascii=False),
                        now,
                        article.article_id,
                    ),
                )
            return {
                "article_id": article.article_id,
                "action": "updated",
                "duplicate_of": None,
                "match_level": None,
                "content_path": content_path,
            }

        dup = self.find_duplicate(
            article,
            window_days=dedup_window_days,
            simhash_threshold=simhash_threshold,
        )
        if dup and dup["match_level"] in ("L1_URL", "L2_CONTENT"):
            return {
                "article_id": dup["article_id"],
                "action": "duplicate",
                "duplicate_of": dup["article_id"],
                "match_level": dup["match_level"],
                "distance": dup["distance"],
                "content_path": str(self.article_markdown_path(dup["article_id"])),
            }

        action = "inserted"
        status = "NEW"
        gate_verdict = ""
        gate_reason = ""
        if dup and dup["match_level"] == "L3_SIMHASH":
            article.near_dup_of = dup["article_id"]
            action = "near_duplicate"
            status = "DUPLICATE"
            gate_verdict = "DUPLICATE"
            gate_reason = f"L3 SimHash near-duplicate of {dup['article_id']} (hamming={dup['distance']})"

        content_path = str(self.save_article_markdown(article)) if write_markdown else ""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO articles (
                    article_id, source_key, channel_type, source_tier, author_name,
                    title, canonical_url, published_at, fetched_at, language,
                    word_count, image_count, assets_json, url_hash, content_sha256,
                    simhash_64, near_dup_of, content_path, gate_verdict, gate_score,
                    gate_reason, feishu_record_id, status, raw_meta_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    article.article_id,
                    article.source_key,
                    article.channel_type,
                    article.source_tier,
                    article.author_name,
                    article.title,
                    article.canonical_url,
                    article.published_at,
                    article.fetched_at,
                    article.language,
                    article.word_count,
                    article.image_count,
                    json.dumps(article.assets, ensure_ascii=False),
                    article.url_hash,
                    article.content_sha256,
                    article.simhash_64,
                    article.near_dup_of,
                    content_path,
                    gate_verdict,
                    None,
                    gate_reason,
                    feishu_record_id,
                    status,
                    json.dumps(article.raw_meta, ensure_ascii=False),
                    now,
                    now,
                ),
            )

        return {
            "article_id": article.article_id,
            "action": action,
            "duplicate_of": article.near_dup_of,
            "match_level": dup["match_level"] if dup else None,
            "distance": dup["distance"] if dup else None,
            "content_path": content_path,
        }

    def _row_to_article_dict(self, row: sqlite3.Row, include_body: bool = False) -> Dict[str, Any]:
        item = dict(row)
        item["assets"] = _safe_json_loads(item.pop("assets_json", "[]"), [])
        item["raw_meta"] = _safe_json_loads(item.pop("raw_meta_json", "{}"), {})
        if include_body:
            path = Path(item["content_path"]) if item.get("content_path") else self.article_markdown_path(item["article_id"])
            raw_md = path.read_text(encoding="utf-8") if path.is_file() else ""
            body_md = _extract_markdown_body(raw_md)
            item["clean_markdown"] = body_md
            item["plain_text"] = _markdown_to_plain_text(body_md)
        return item

    def load_article(self, article_id: str, *, include_body: bool = True) -> Optional[CanonicalArticle]:
        """按 `article_id` 读取 `CanonicalArticle` 对象。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM articles WHERE article_id = ?",
                (article_id,),
            ).fetchone()
        if row is None:
            return None
        data = self._row_to_article_dict(row, include_body=include_body)
        return CanonicalArticle.from_dict(data)

    def list_articles(
        self,
        *,
        source_key: Optional[str] = None,
        channel_type: Optional[str] = None,
        gate_verdict: Optional[str] = None,
        status: Optional[str] = None,
        since: Optional[str] = None,
        limit: int = 100,
        include_body: bool = False,
    ) -> List[Dict[str, Any]]:
        """按条件查询文章列表（按 fetched_at 倒序）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if source_key:
            clauses.append("source_key = ?")
            params.append(source_key)
        if channel_type:
            clauses.append("channel_type = ?")
            params.append(channel_type)
        if gate_verdict is not None:
            clauses.append("gate_verdict = ?")
            params.append(gate_verdict)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if since:
            clauses.append("fetched_at >= ?")
            params.append(since)

        sql = "SELECT * FROM articles"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY fetched_at DESC, created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_article_dict(r, include_body=include_body) for r in rows]

    def update_article_gate(
        self,
        article_id: str,
        *,
        gate_verdict: str,
        gate_score: Optional[float] = None,
        gate_reason: str = "",
        feishu_record_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> bool:
        """更新文章门禁结果、评分、飞书记录 ID 与状态。"""
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE articles
                SET gate_verdict = ?,
                    gate_score = COALESCE(?, gate_score),
                    gate_reason = ?,
                    feishu_record_id = COALESCE(?, feishu_record_id),
                    status = COALESCE(?, status),
                    updated_at = ?
                WHERE article_id = ?
                """,
                (
                    gate_verdict,
                    gate_score,
                    gate_reason,
                    feishu_record_id,
                    status,
                    now,
                    article_id,
                ),
            )
            return cur.rowcount > 0

    # ── Theses (Stage 1) ─────────────────────────────────────────────────────

    def upsert_thesis(self, thesis: Dict[str, Any]) -> str:
        """幂等写入 Stage 1 结构化论点。"""
        now = utc_now_iso()
        thesis_id = str(thesis["thesis_id"])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO theses (
                    thesis_id, article_id, claim_text, asset_scope, direction,
                    horizon, confidence, evidence_json, conflict_flag,
                    conflict_with_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thesis_id) DO UPDATE SET
                    claim_text = excluded.claim_text,
                    asset_scope = excluded.asset_scope,
                    direction = excluded.direction,
                    horizon = excluded.horizon,
                    confidence = excluded.confidence,
                    evidence_json = excluded.evidence_json,
                    conflict_flag = excluded.conflict_flag,
                    conflict_with_json = excluded.conflict_with_json,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    thesis_id,
                    str(thesis["article_id"]),
                    str(thesis.get("claim_text") or ""),
                    str(thesis.get("asset_scope") or ""),
                    str(thesis.get("direction") or ""),
                    str(thesis.get("horizon") or ""),
                    thesis.get("confidence"),
                    json.dumps(thesis.get("evidence") or {}, ensure_ascii=False),
                    1 if thesis.get("conflict_flag") else 0,
                    json.dumps(thesis.get("conflict_with") or [], ensure_ascii=False),
                    str(thesis.get("status") or "OPEN"),
                    str(thesis.get("created_at") or now),
                    now,
                ),
            )
        return thesis_id

    def list_theses(
        self,
        *,
        article_id: Optional[str] = None,
        conflict_only: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if article_id:
            clauses.append("article_id = ?")
            params.append(article_id)
        if conflict_only:
            clauses.append("conflict_flag = 1")
        sql = "SELECT * FROM theses"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["evidence"] = _safe_json_loads(d.pop("evidence_json", "{}"), {})
            d["conflict_with"] = _safe_json_loads(d.pop("conflict_with_json", "[]"), [])
            d["conflict_flag"] = bool(d.get("conflict_flag"))
            results.append(d)
        return results

    # ── Research Briefs (Stage 2) ────────────────────────────────────────────

    def upsert_research_brief(self, brief: Dict[str, Any]) -> str:
        """幂等写入 Stage 2 定量核验简报与 Spec。"""
        now = utc_now_iso()
        brief_id = str(brief["brief_id"])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO research_briefs (
                    brief_id, article_id, thesis_id, brief_type, verdict,
                    summary_md, metrics_json, eval_spec_json, kill_spec_json,
                    feishu_record_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(brief_id) DO UPDATE SET
                    thesis_id = excluded.thesis_id,
                    brief_type = excluded.brief_type,
                    verdict = excluded.verdict,
                    summary_md = excluded.summary_md,
                    metrics_json = excluded.metrics_json,
                    eval_spec_json = excluded.eval_spec_json,
                    kill_spec_json = excluded.kill_spec_json,
                    feishu_record_id = excluded.feishu_record_id,
                    updated_at = excluded.updated_at
                """,
                (
                    brief_id,
                    str(brief["article_id"]),
                    str(brief.get("thesis_id") or ""),
                    str(brief.get("brief_type") or "quant_verify"),
                    str(brief.get("verdict") or ""),
                    str(brief.get("summary_md") or ""),
                    json.dumps(brief.get("metrics") or {}, ensure_ascii=False),
                    json.dumps(brief.get("eval_spec") or {}, ensure_ascii=False),
                    json.dumps(brief.get("kill_spec") or {}, ensure_ascii=False),
                    str(brief.get("feishu_record_id") or ""),
                    str(brief.get("created_at") or now),
                    now,
                ),
            )
        return brief_id

    def list_research_briefs(
        self,
        *,
        article_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM research_briefs"
        params: List[Any] = []
        if article_id:
            sql += " WHERE article_id = ?"
            params.append(article_id)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["metrics"] = _safe_json_loads(d.pop("metrics_json", "{}"), {})
            d["eval_spec"] = _safe_json_loads(d.pop("eval_spec_json", "{}"), {})
            d["kill_spec"] = _safe_json_loads(d.pop("kill_spec_json", "{}"), {})
            results.append(d)
        return results

    # ── Source Runs (采集运行日志) ───────────────────────────────────────────

    def record_source_run(
        self,
        *,
        source_key: str,
        channel_type: str,
        status: str,
        started_at: str,
        finished_at: Optional[str] = None,
        duration_ms: int = 0,
        fetched_count: int = 0,
        inserted_count: int = 0,
        dedup_count: int = 0,
        error_summary: str = "",
        meta: Optional[Dict[str, Any]] = None,
    ) -> int:
        """记录单次信源采集运行状态。"""
        fin = finished_at or utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO source_runs (
                    source_key, channel_type, started_at, finished_at,
                    duration_ms, status, fetched_count, inserted_count,
                    dedup_count, error_summary, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_key,
                    channel_type,
                    started_at,
                    fin,
                    int(duration_ms),
                    status,
                    int(fetched_count),
                    int(inserted_count),
                    int(dedup_count),
                    (error_summary or "")[:1000],
                    json.dumps(meta or {}, ensure_ascii=False),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_source_runs(
        self,
        *,
        source_key: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM source_runs"
        params: List[Any] = []
        if source_key:
            sql += " WHERE source_key = ?"
            params.append(source_key)
        sql += " ORDER BY run_id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["meta"] = _safe_json_loads(d.pop("meta_json", "{}"), {})
            results.append(d)
        return results

    # ── Action Proposals (Stage 3) ───────────────────────────────────────────

    def upsert_action_proposal(self, proposal: Dict[str, Any]) -> str:
        """幂等写入 Stage 3 受控行动提案与三重约束状态。"""
        now = utc_now_iso()
        proposal_id = str(proposal["proposal_id"])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO action_proposals (
                    proposal_id, brief_id, article_id, thesis_id,
                    action_type, original_action_type, risk_tier, primary_asset,
                    direction, status, cooling_until, violations_json,
                    eval_spec_json, kill_spec_json, payload_json,
                    feishu_record_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(proposal_id) DO UPDATE SET
                    brief_id = excluded.brief_id,
                    thesis_id = excluded.thesis_id,
                    action_type = excluded.action_type,
                    original_action_type = excluded.original_action_type,
                    risk_tier = excluded.risk_tier,
                    primary_asset = excluded.primary_asset,
                    direction = excluded.direction,
                    status = excluded.status,
                    cooling_until = excluded.cooling_until,
                    violations_json = excluded.violations_json,
                    eval_spec_json = excluded.eval_spec_json,
                    kill_spec_json = excluded.kill_spec_json,
                    payload_json = excluded.payload_json,
                    feishu_record_id = COALESCE(NULLIF(excluded.feishu_record_id, ''), action_proposals.feishu_record_id),
                    updated_at = excluded.updated_at
                """,
                (
                    proposal_id,
                    str(proposal.get("brief_id") or ""),
                    str(proposal["article_id"]),
                    str(proposal.get("thesis_id") or ""),
                    str(proposal.get("action_type") or "WATCHLIST_UPDATE"),
                    str(proposal.get("original_action_type") or ""),
                    str(proposal.get("risk_tier") or ""),
                    str(proposal.get("primary_asset") or ""),
                    str(proposal.get("direction") or ""),
                    str(proposal.get("status") or "PROPOSED"),
                    str(proposal.get("cooling_until") or ""),
                    json.dumps(proposal.get("violations") or [], ensure_ascii=False),
                    json.dumps(proposal.get("eval_spec") or {}, ensure_ascii=False),
                    json.dumps(proposal.get("kill_spec") or {}, ensure_ascii=False),
                    json.dumps(proposal.get("payload") or {}, ensure_ascii=False),
                    str(proposal.get("feishu_record_id") or ""),
                    str(proposal.get("created_at") or now),
                    now,
                ),
            )
        return proposal_id

    def list_action_proposals(
        self,
        *,
        article_id: Optional[str] = None,
        brief_id: Optional[str] = None,
        status: Optional[str] = None,
        action_type: Optional[str] = None,
        since: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """按条件查询 Stage 3 行动提案列表（按 created_at 倒序）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if article_id:
            clauses.append("article_id = ?")
            params.append(article_id)
        if brief_id:
            clauses.append("brief_id = ?")
            params.append(brief_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if action_type:
            clauses.append("action_type = ?")
            params.append(action_type)
        if since:
            clauses.append("created_at >= ?")
            params.append(since)

        sql = "SELECT * FROM action_proposals"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["violations"] = _safe_json_loads(d.pop("violations_json", "[]"), [])
            d["eval_spec"] = _safe_json_loads(d.pop("eval_spec_json", "{}"), {})
            d["kill_spec"] = _safe_json_loads(d.pop("kill_spec_json", "{}"), {})
            d["payload"] = _safe_json_loads(d.pop("payload_json", "{}"), {})
            results.append(d)
        return results

    # ── Drift Alerts (Stage 4 + 72h Cooldown) ────────────────────────────────

    @staticmethod
    def _parse_iso_utc(raw: str) -> Optional[datetime]:
        text = (raw or "").strip()
        if not text:
            return None
        try:
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None

    def has_active_drift_cooldown(
        self,
        watch_record_id: str,
        fingerprint: str,
        now_iso: Optional[str] = None,
        *,
        cooldown_hours: int = 72,
    ) -> bool:
        """检查 `(watch_record_id, fingerprint)` 在最近 `cooldown_hours`（默认 72h）内是否已有活跃告警。"""
        now_dt = self._parse_iso_utc(now_iso or utc_now_iso()) or datetime.now(timezone.utc)
        cutoff_dt = now_dt - timedelta(hours=max(1, int(cooldown_hours)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT created_at, severity
                FROM drift_alerts
                WHERE watch_record_id = ?
                  AND fingerprint = ?
                  AND suppressed = 0
                ORDER BY created_at DESC
                LIMIT 20
                """,
                (str(watch_record_id), str(fingerprint)),
            ).fetchall()
        for row in rows:
            row_dt = self._parse_iso_utc(str(row["created_at"] or ""))
            if row_dt is not None and cutoff_dt <= row_dt <= now_dt:
                return True
        return False

    def record_drift_alert(self, alert: Dict[str, Any]) -> str:
        """幂等记录一条 Stage 4 Narrative Drift 告警（含抑制状态）。"""
        now = utc_now_iso()
        alert_id = str(alert["alert_id"])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO drift_alerts (
                    alert_id, watch_record_id, fingerprint, drift_type,
                    severity, asset_id, article_id, thesis_id,
                    summary, signal_state, suppressed, sent, meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(alert_id) DO UPDATE SET
                    severity = excluded.severity,
                    summary = excluded.summary,
                    signal_state = excluded.signal_state,
                    suppressed = CASE WHEN drift_alerts.suppressed = 0 THEN 0 ELSE excluded.suppressed END,
                    sent = CASE WHEN drift_alerts.sent = 1 THEN 1 ELSE excluded.sent END,
                    meta_json = excluded.meta_json
                """,
                (
                    alert_id,
                    str(alert["watch_record_id"]),
                    str(alert["fingerprint"]),
                    str(alert.get("drift_type") or ""),
                    str(alert.get("severity") or "P1_DIGEST"),
                    str(alert.get("asset_id") or ""),
                    str(alert.get("article_id") or ""),
                    str(alert.get("thesis_id") or ""),
                    str(alert.get("summary") or ""),
                    str(alert.get("signal_state") or ""),
                    1 if alert.get("suppressed") else 0,
                    1 if alert.get("sent") else 0,
                    json.dumps(alert.get("meta") or {}, ensure_ascii=False),
                    str(alert.get("created_at") or now),
                ),
            )
        return alert_id

    def list_drift_alerts(
        self,
        *,
        watch_record_id: Optional[str] = None,
        severity: Optional[str] = None,
        include_suppressed: bool = True,
        since: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """查询 Stage 4 Drift 预警记录（按 created_at 倒序）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if watch_record_id:
            clauses.append("watch_record_id = ?")
            params.append(watch_record_id)
        if severity:
            clauses.append("severity = ?")
            params.append(severity)
        if not include_suppressed:
            clauses.append("suppressed = 0")
        if since:
            clauses.append("created_at >= ?")
            params.append(since)

        sql = "SELECT * FROM drift_alerts"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["meta"] = _safe_json_loads(d.pop("meta_json", "{}"), {})
            d["suppressed"] = bool(d.get("suppressed"))
            d["sent"] = bool(d.get("sent"))
            results.append(d)
        return results

    # ── Post-Mortems (Stage 5 三轴归因复盘) ──────────────────────────────────

    def upsert_post_mortem(self, post_mortem: Dict[str, Any]) -> None:
        """幂等写入 Stage 5 复盘归因记录（按 `decision_record_id` 与 `postmortem_id` 双向幂等）。"""
        now = utc_now_iso()
        decision_record_id = str(post_mortem.get("decision_record_id") or "").strip()
        postmortem_id = str(post_mortem.get("postmortem_id") or "").strip()
        if not decision_record_id and not postmortem_id:
            raise ValueError("post_mortem must provide decision_record_id or postmortem_id")
        if not postmortem_id:
            postmortem_id = f"pm_{decision_record_id}"
        if not decision_record_id:
            decision_record_id = postmortem_id

        article_id = str(post_mortem.get("article_id") or "")
        source_key = str(post_mortem.get("source_key") or "")
        settled_at = str(post_mortem.get("settled_at") or "")
        outcome = str(post_mortem.get("outcome") or "")
        brier_score = _to_optional_float(post_mortem.get("brier_score"))
        return_pct = _to_optional_float(post_mortem.get("return_pct"))
        excess_pct = _to_optional_float(post_mortem.get("excess_pct"))
        paper_alpha = _to_optional_float(post_mortem.get("paper_alpha"))
        quadrant = str(post_mortem.get("quadrant") or "")
        primary_cause = str(post_mortem.get("primary_cause") or "")
        feishu_root_cause = str(post_mortem.get("feishu_root_cause") or "")
        rule_patch_record_id = str(post_mortem.get("rule_patch_record_id") or "")
        status = str(post_mortem.get("status") or "OPEN")
        payload_json = _encode_payload_json(post_mortem, _POST_MORTEM_COLUMNS)
        created_at = str(post_mortem.get("created_at") or now)

        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT postmortem_id
                FROM post_mortems
                WHERE decision_record_id = ? OR postmortem_id = ?
                LIMIT 1
                """,
                (decision_record_id, postmortem_id),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE post_mortems
                    SET article_id = COALESCE(NULLIF(?, ''), article_id),
                        source_key = COALESCE(NULLIF(?, ''), source_key),
                        settled_at = COALESCE(NULLIF(?, ''), settled_at),
                        outcome = COALESCE(NULLIF(?, ''), outcome),
                        brier_score = COALESCE(?, brier_score),
                        return_pct = COALESCE(?, return_pct),
                        excess_pct = COALESCE(?, excess_pct),
                        paper_alpha = COALESCE(?, paper_alpha),
                        quadrant = COALESCE(NULLIF(?, ''), quadrant),
                        primary_cause = COALESCE(NULLIF(?, ''), primary_cause),
                        feishu_root_cause = COALESCE(NULLIF(?, ''), feishu_root_cause),
                        rule_patch_record_id = COALESCE(NULLIF(?, ''), rule_patch_record_id),
                        status = ?,
                        payload_json = ?,
                        updated_at = ?
                    WHERE postmortem_id = ?
                    """,
                    (
                        article_id,
                        source_key,
                        settled_at,
                        outcome,
                        brier_score,
                        return_pct,
                        excess_pct,
                        paper_alpha,
                        quadrant,
                        primary_cause,
                        feishu_root_cause,
                        rule_patch_record_id,
                        status,
                        payload_json,
                        now,
                        existing["postmortem_id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO post_mortems (
                        postmortem_id, decision_record_id, article_id, source_key,
                        settled_at, outcome, brier_score, return_pct, excess_pct,
                        paper_alpha, quadrant, primary_cause, feishu_root_cause,
                        rule_patch_record_id, status, payload_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        postmortem_id,
                        decision_record_id,
                        article_id,
                        source_key,
                        settled_at,
                        outcome,
                        brier_score,
                        return_pct,
                        excess_pct,
                        paper_alpha,
                        quadrant,
                        primary_cause,
                        feishu_root_cause,
                        rule_patch_record_id,
                        status,
                        payload_json,
                        created_at,
                        now,
                    ),
                )

    def list_post_mortems(
        self,
        *,
        source_key: Optional[str] = None,
        primary_cause: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """按条件查询 Stage 5 复盘归因记录（按 settled_at/updated_at 倒序）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if source_key:
            clauses.append("source_key = ?")
            params.append(source_key)
        if primary_cause:
            clauses.append("primary_cause = ?")
            params.append(primary_cause)

        sql = "SELECT * FROM post_mortems"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY settled_at DESC, updated_at DESC, created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["payload"] = _safe_json_loads(d.pop("payload_json", "{}"), {})
            results.append(d)
        return results

    # ── SRS Snapshots (月度信源信誉快照) ─────────────────────────────────────

    def upsert_srs_snapshot(self, snapshot: Dict[str, Any]) -> None:
        """幂等写入月度信源 SRS 快照。"""
        now = utc_now_iso()
        period_month = str(snapshot.get("period_month") or "").strip()
        source_key = str(snapshot.get("source_key") or "").strip()
        snapshot_id = str(snapshot.get("snapshot_id") or "").strip()
        if not snapshot_id:
            if not period_month or not source_key:
                raise ValueError("snapshot must provide snapshot_id or (period_month, source_key)")
            snapshot_id = f"srs_{period_month}_{source_key}"

        payload_json = _encode_payload_json(snapshot, _SRS_SNAPSHOT_COLUMNS)
        created_at = str(snapshot.get("created_at") or now)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO srs_snapshots (
                    snapshot_id, period_month, source_key,
                    srs_process, srs_outcome, srs_composite, outcome_certified,
                    current_tier, proposed_tier, proposal_action,
                    n_articles, n_settled, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(snapshot_id) DO UPDATE SET
                    period_month = excluded.period_month,
                    source_key = excluded.source_key,
                    srs_process = excluded.srs_process,
                    srs_outcome = excluded.srs_outcome,
                    srs_composite = excluded.srs_composite,
                    outcome_certified = excluded.outcome_certified,
                    current_tier = excluded.current_tier,
                    proposed_tier = excluded.proposed_tier,
                    proposal_action = excluded.proposal_action,
                    n_articles = excluded.n_articles,
                    n_settled = excluded.n_settled,
                    payload_json = excluded.payload_json
                """,
                (
                    snapshot_id,
                    period_month,
                    source_key,
                    _to_optional_float(snapshot.get("srs_process")),
                    _to_optional_float(snapshot.get("srs_outcome")),
                    _to_optional_float(snapshot.get("srs_composite")),
                    1 if snapshot.get("outcome_certified") else 0,
                    str(snapshot.get("current_tier") or ""),
                    str(snapshot.get("proposed_tier") or ""),
                    str(snapshot.get("proposal_action") or ""),
                    int(snapshot.get("n_articles") or 0),
                    int(snapshot.get("n_settled") or 0),
                    payload_json,
                    created_at,
                ),
            )

    def list_srs_snapshots(
        self,
        *,
        source_key: Optional[str] = None,
        period_month: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """查询月度信源 SRS 快照（按 period_month 倒序）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if source_key:
            clauses.append("source_key = ?")
            params.append(source_key)
        if period_month:
            clauses.append("period_month = ?")
            params.append(period_month)

        sql = "SELECT * FROM srs_snapshots"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY period_month DESC, created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["outcome_certified"] = bool(d.get("outcome_certified"))
            d["payload"] = _safe_json_loads(d.pop("payload_json", "{}"), {})
            results.append(d)
        return results

    # ── Canary Audits (每月 5% 误杀抽检) ─────────────────────────────────────

    def record_canary_audit(self, audit: Dict[str, Any]) -> None:
        """幂等记录一条月度 Canary 门禁误杀盲抽审计（防同月同文章重复插入）。"""
        now = utc_now_iso()
        period_month = str(audit.get("period_month") or "").strip()
        article_id = str(audit.get("article_id") or "").strip()
        audit_id = str(audit.get("audit_id") or "").strip()
        if not audit_id:
            if not period_month or not article_id:
                raise ValueError("canary audit must provide audit_id or (period_month, article_id)")
            audit_id = f"canary_{period_month}_{article_id}"

        source_key = str(audit.get("source_key") or "")
        title = str(audit.get("title") or "")
        gate_verdict = str(audit.get("gate_verdict") or "")
        gate_score = _to_optional_float(audit.get("gate_score"))
        status = str(audit.get("status") or "PENDING_AUDIT")
        payload_json = _encode_payload_json(audit, _CANARY_AUDIT_COLUMNS)
        created_at = str(audit.get("created_at") or now)

        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT audit_id
                FROM canary_audits
                WHERE audit_id = ?
                   OR (period_month = ? AND article_id = ?)
                LIMIT 1
                """,
                (audit_id, period_month, article_id),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE canary_audits
                    SET source_key = COALESCE(NULLIF(?, ''), source_key),
                        title = COALESCE(NULLIF(?, ''), title),
                        gate_verdict = COALESCE(NULLIF(?, ''), gate_verdict),
                        gate_score = COALESCE(?, gate_score),
                        status = ?,
                        payload_json = ?
                    WHERE audit_id = ?
                    """,
                    (
                        source_key,
                        title,
                        gate_verdict,
                        gate_score,
                        status,
                        payload_json,
                        existing["audit_id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO canary_audits (
                        audit_id, period_month, article_id, source_key,
                        title, gate_verdict, gate_score, status,
                        payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        audit_id,
                        period_month,
                        article_id,
                        source_key,
                        title,
                        gate_verdict,
                        gate_score,
                        status,
                        payload_json,
                        created_at,
                    ),
                )

    def list_canary_audits(
        self,
        *,
        period_month: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """查询月度 Canary 门禁误杀抽检记录（按 period_month/created_at 倒序）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if period_month:
            clauses.append("period_month = ?")
            params.append(period_month)

        sql = "SELECT * FROM canary_audits"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY period_month DESC, created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["payload"] = _safe_json_loads(d.pop("payload_json", "{}"), {})
            results.append(d)
        return results
