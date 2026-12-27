"""飞书表 1 收件箱（人工投喂 URL / 微信公众号 / PDF）采集适配器。

架构红线：
- 本模块仅接收由上层从飞书表 1 读取并传入的 `inbox_rows: List[Dict[str, Any]]`，
  **严禁 import `decision_ops`** 或直接调用飞书业务同步模块；
- 公开入口 `fetch_inbox_articles(inbox_rows, timeout=15) -> DataResult` 遵循 `DataResult` 契约；
- 支持普通网页 HTML（`bs4/lxml`）、微信公众号 URL（`#js_content`/`#content_tpl`）、
  本地/远程 PDF（`pypdf`）及纯文本兜底抽取为 `CanonicalArticle`。
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

from data_access.content.dedup import (
    canonicalize_url,
    enrich_article_fingerprints,
    generate_article_id,
)
from data_access.content.models import (
    DEFAULT_CONTENT_CACHE_DIR,
    CanonicalArticle,
    count_words,
    detect_language,
    utc_now_iso,
)
from data_access.content.rss_adapter import (
    DEFAULT_UA,
    _extract_main_html,
    _html_to_markdown_and_text,
    _normalize_date,
)
from data_access.content.weread_adapter import _fetch_wechat_url_body
from data_access.contracts import DataResult

_URL_KEYS = ("url", "canonical_url", "link", "source_url", "article_url", "文章链接", "原文链接", "链接")
_PDF_KEYS = ("pdf_path", "file_path", "local_pdf", "pdf_url", "attachment_path", "本地PDF", "PDF路径")
_TITLE_KEYS = ("title", "article_title", "name", "文章标题", "标题")
_AUTHOR_KEYS = ("author", "author_name", "source_author", "作者", "来源", "公众号")
_DATE_KEYS = ("published_at", "publish_date", "date", "发布日期", "发布时间")
_BODY_KEYS = ("content", "markdown", "clean_markdown", "body", "text", "正文", "文章正文", "摘要")
_TIER_KEYS = ("source_tier", "tier", "信源等级")


def _extract_field_str(fields: Dict[str, Any], keys: Tuple[str, ...]) -> str:
    """兼容飞书多维表格文本/超链接/数组字段格式，提取字符串值。"""
    for k in keys:
        if k not in fields:
            continue
        val = fields.get(k)
        if val is None:
            continue
        if isinstance(val, str):
            s = val.strip()
            if s:
                return s
        elif isinstance(val, dict):
            # 飞书超链接字段形如 {"link": "https://...", "text": "..."}
            for sub in ("link", "url", "text", "name"):
                sv = val.get(sub)
                if isinstance(sv, str) and sv.strip():
                    return sv.strip()
        elif isinstance(val, list) and val:
            parts: List[str] = []
            for item in val:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                elif isinstance(item, dict):
                    s = item.get("link") or item.get("text") or item.get("name") or ""
                    if s:
                        parts.append(str(s).strip())
            if parts:
                return " ".join(parts)
        elif isinstance(val, (int, float)):
            # 飞书毫秒时间戳
            if val > 10_000_000_000:
                from datetime import datetime, timezone

                return datetime.fromtimestamp(val / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return str(val)
    return ""


def _extract_pdf_bytes(pdf_bytes: bytes, fallback_title: str = "") -> Dict[str, Any]:
    """用 `pypdf` 从 PDF 字节流抽取文本与元数据。"""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    meta = reader.metadata or {}
    pdf_title = str(getattr(meta, "title", "") or meta.get("/Title", "") or "").strip()
    pdf_author = str(getattr(meta, "author", "") or meta.get("/Author", "") or "").strip()

    page_blocks: List[str] = []
    plain_parts: List[str] = []
    for idx, page in enumerate(reader.pages, 1):
        try:
            raw_txt = (page.extract_text() or "").strip()
        except Exception:
            raw_txt = ""
        if raw_txt:
            cleaned = re.sub(r"[ \t]+\n", "\n", raw_txt)
            cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
            page_blocks.append(f"## Page {idx}\n\n{cleaned}")
            plain_parts.append(cleaned)

    return {
        "title": pdf_title or fallback_title,
        "author_name": pdf_author,
        "clean_markdown": "\n\n".join(page_blocks).strip(),
        "plain_text": "\n\n".join(plain_parts).strip(),
        "page_count": len(reader.pages),
        "image_count": 0,
        "assets": [],
    }


def _extract_web_html(html: str, url: str) -> Dict[str, Any]:
    """从普通网页 HTML 抽取标题、作者、发布时间与清洗后正文。"""
    soup = BeautifulSoup(html, "lxml")

    title = ""
    og_title = soup.find("meta", attrs={"property": "og:title"})
    if og_title and og_title.get("content"):
        title = str(og_title["content"]).strip()
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()
    if not title:
        h1 = soup.find("h1")
        if h1:
            title = h1.get_text(" ", strip=True)

    author = ""
    for attr in ({"name": "author"}, {"property": "article:author"}, {"name": "twitter:creator"}):
        tag = soup.find("meta", attrs=attr)
        if tag and tag.get("content"):
            author = str(tag["content"]).strip()
            break

    published_at = ""
    for attr in (
        {"property": "article:published_time"},
        {"name": "publish-date"},
        {"name": "pubdate"},
        {"name": "date"},
    ):
        tag = soup.find("meta", attrs=attr)
        if tag and tag.get("content"):
            published_at = _normalize_date(str(tag["content"]))
            break
    if not published_at:
        time_el = soup.find("time")
        if time_el:
            published_at = _normalize_date(str(time_el.get("datetime") or time_el.get_text(strip=True)))

    main_html = _extract_main_html(html)
    clean_md, plain_text, images = _html_to_markdown_and_text(main_html)
    return {
        "title": title or url,
        "author_name": author,
        "published_at": published_at,
        "clean_markdown": clean_md,
        "plain_text": plain_text,
        "image_count": len(images),
        "assets": images,
    }


def _process_single_inbox_row(
    row: Dict[str, Any],
    *,
    timeout: int,
    fetched_at: str,
) -> CanonicalArticle:
    """将单条飞书表 1 收件箱记录抽取为 `CanonicalArticle`。"""
    fields = row.get("fields") if isinstance(row.get("fields"), dict) else row
    record_id = str(row.get("record_id") or fields.get("record_id") or fields.get("feishu_record_id") or "").strip()

    raw_url = _extract_field_str(fields, _URL_KEYS)
    pdf_ref = _extract_field_str(fields, _PDF_KEYS)
    row_title = _extract_field_str(fields, _TITLE_KEYS)
    row_author = _extract_field_str(fields, _AUTHOR_KEYS)
    row_date = _normalize_date(_extract_field_str(fields, _DATE_KEYS))
    row_body = _extract_field_str(fields, _BODY_KEYS)
    source_tier = _extract_field_str(fields, _TIER_KEYS) or "S"

    canon_url = canonicalize_url(raw_url)
    article_id = generate_article_id(
        source_key="feishu_inbox",
        canonical_url=canon_url or pdf_ref or record_id,
        title=row_title,
        published_at=row_date,
    )

    extracted: Dict[str, Any] = {}
    extract_mode = "inline_text"
    assets: List[str] = []
    extra_meta: Dict[str, Any] = {"feishu_record_id": record_id}

    # 1) 本地 PDF 文件优先
    if pdf_ref and not pdf_ref.startswith(("http://", "https://")):
        pdf_path = Path(pdf_ref).expanduser()
        if not pdf_path.is_file():
            raise FileNotFoundError(f"local PDF not found: {pdf_path}")
        extracted = _extract_pdf_bytes(pdf_path.read_bytes(), fallback_title=row_title or pdf_path.stem)
        extract_mode = "local_pdf"
        assets = [str(pdf_path.resolve())]
        extra_meta["page_count"] = extracted.get("page_count", 0)
        if not canon_url:
            canon_url = pdf_path.resolve().as_uri()

    # 2) 微信公众号链接
    elif raw_url and "mp.weixin.qq.com" in raw_url.lower():
        extracted = _fetch_wechat_url_body(
            raw_url,
            article_id=article_id,
            cache_dir=DEFAULT_CONTENT_CACHE_DIR,
            download_images=True,
            timeout=timeout,
        )
        extract_mode = "wechat_html"
        assets = list(extracted.get("assets") or [])

    # 3) 远程 PDF 或普通网页 HTML
    elif raw_url and raw_url.startswith(("http://", "https://")):
        resp = requests.get(
            raw_url,
            headers={"User-Agent": DEFAULT_UA, "Accept": "text/html,application/pdf,*/*;q=0.8"},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} for {raw_url}")
        ct = (resp.headers.get("content-type") or "").lower()
        is_pdf = "application/pdf" in ct or raw_url.lower().split("?", 1)[0].endswith(".pdf") or resp.content[:4] == b"%PDF"
        if is_pdf:
            extracted = _extract_pdf_bytes(resp.content, fallback_title=row_title or Path(raw_url.split("?", 1)[0]).stem)
            extract_mode = "remote_pdf"
            extra_meta["page_count"] = extracted.get("page_count", 0)
        else:
            resp.encoding = resp.apparent_encoding or "utf-8"
            extracted = _extract_web_html(resp.text, raw_url)
            extract_mode = "web_html"
            assets = list(extracted.get("assets") or [])

    # 4) 远程 PDF 单独字段
    elif pdf_ref and pdf_ref.startswith(("http://", "https://")):
        resp = requests.get(pdf_ref, headers={"User-Agent": DEFAULT_UA}, timeout=timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} for {pdf_ref}")
        extracted = _extract_pdf_bytes(resp.content, fallback_title=row_title or "pdf_document")
        extract_mode = "remote_pdf"
        canon_url = canonicalize_url(pdf_ref)
        extra_meta["page_count"] = extracted.get("page_count", 0)

    # 5) 纯文本投喂兜底
    elif row_body:
        extracted = {
            "title": row_title or row_body[:40],
            "author_name": row_author,
            "published_at": row_date,
            "clean_markdown": row_body,
            "plain_text": row_body,
            "image_count": 0,
            "assets": [],
        }
        extract_mode = "inline_text"
    else:
        raise ValueError("inbox row missing url, pdf_path, and inline content")

    title = row_title or str(extracted.get("title") or "").strip() or canon_url or record_id or "未命名投喂文章"
    author_name = row_author or str(extracted.get("author_name") or "").strip() or "feishu_inbox"
    published_at = row_date or str(extracted.get("published_at") or "").strip()
    clean_md = str(extracted.get("clean_markdown") or "").strip() or row_body or title
    plain_text = str(extracted.get("plain_text") or "").strip() or row_body or title
    image_count = int(extracted.get("image_count") or len(assets))

    extra_meta["extract_mode"] = extract_mode
    extra_meta["raw_url"] = raw_url
    if pdf_ref:
        extra_meta["pdf_ref"] = pdf_ref

    art = CanonicalArticle(
        article_id=article_id,
        source_key="feishu_inbox",
        channel_type="feishu_inbox",
        source_tier=source_tier,
        author_name=author_name,
        title=title,
        canonical_url=canon_url,
        published_at=published_at,
        fetched_at=fetched_at,
        language=detect_language(plain_text or title),
        clean_markdown=clean_md,
        plain_text=plain_text,
        word_count=count_words(plain_text),
        image_count=image_count,
        assets=assets,
        raw_meta=extra_meta,
    )
    enrich_article_fingerprints(art)
    return art


def fetch_inbox_articles(
    inbox_rows: List[Dict[str, Any]],
    timeout: int = 15,
) -> DataResult:
    """批量抽取飞书表 1 收件箱人工投喂的 URL / 微信文章 / PDF，返回 `DataResult`。

    Payload 字段：
    - `status`: `"OK"` / `"PARTIAL"` / `"ERROR"`
    - `source_key`: `"feishu_inbox"`
    - `articles`: `List[CanonicalArticle]`
    - `count`: 成功抽取篇数
    - `failed_count`: 失败篇数
    - `errors`: 逐条失败原因列表
    """
    source_key = "feishu_inbox"
    if not inbox_rows:
        return DataResult.ok(
            payload={
                "status": "OK",
                "source_key": source_key,
                "articles": [],
                "count": 0,
                "failed_count": 0,
                "errors": [],
            },
            source=source_key,
        )

    articles: List[CanonicalArticle] = []
    errors: List[Dict[str, str]] = []
    fetched_at = utc_now_iso()

    for idx, row in enumerate(inbox_rows):
        if not isinstance(row, dict):
            errors.append({"index": str(idx), "record_id": "", "error": "row is not a dict"})
            continue
        rec_id = str(row.get("record_id") or (row.get("fields") or {}).get("record_id") or idx)
        try:
            art = _process_single_inbox_row(row, timeout=timeout, fetched_at=fetched_at)
            articles.append(art)
        except Exception as exc:
            errors.append({"index": str(idx), "record_id": rec_id, "error": f"{type(exc).__name__}: {exc}"})

    if not articles and errors:
        return DataResult.failed(
            error=f"feishu_inbox: all {len(errors)} inbox rows failed ({errors[0]['error']})",
            source=source_key,
            payload={
                "status": "ERROR",
                "source_key": source_key,
                "articles": [],
                "count": 0,
                "failed_count": len(errors),
                "errors": errors,
            },
        )

    status = "PARTIAL" if errors else "OK"
    latest_date = max((a.published_at[:10] for a in articles if len(a.published_at) >= 10), default=None)
    return DataResult.ok(
        payload={
            "status": status,
            "source_key": source_key,
            "articles": articles,
            "count": len(articles),
            "failed_count": len(errors),
            "errors": errors,
        },
        source=source_key,
        data_date=latest_date,
    )
