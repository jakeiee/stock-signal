"""RSS 2.0 / Atom 1.0 / RSS 1.0(RDF) 多源投研文章采集适配器。

契约约定：
- 仅使用标准库 `xml.etree.ElementTree` + `requests` + `bs4/lxml`（如环境已装 `feedparser` 则可选兜底）；
- 公开入口 `fetch_rss_source(...) -> DataResult` 严格遵循 `data_access.contracts.DataResult`；
- 网络或解析失败时 fail-closed，返回 `DataResult.failed(...)` 而不抛出未捕获异常。
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from data_access.content.dedup import canonicalize_url, enrich_article_fingerprints
from data_access.content.models import (
    CanonicalArticle,
    count_words,
    detect_language,
    utc_now_iso,
)
from data_access.contracts import DataResult

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe", "form", "nav", "header", "footer", "aside"})
_HEADING_PREFIX = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### ", "h5": "##### ", "h6": "###### "}
_BLOCK_TAGS = frozenset({"p", "div", "section", "article", "blockquote", "li", "tr", "pre", "h1", "h2", "h3", "h4", "h5", "h6"})


def _local_name(tag: str) -> str:
    if not tag:
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _normalize_date(raw: str) -> str:
    """将常见 RSS/Atom/ISO 日期规范为 UTC ISO-8601 字符串。"""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        pass
    iso_candidate = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        pass
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    return m.group(1) if m else text[:32]


def _html_to_markdown_and_text(html_content: str) -> Tuple[str, str, List[str]]:
    """将 HTML 片段清洗为干净 Markdown、纯文本与图片 URL 列表。"""
    if not html_content or not html_content.strip():
        return "", "", []

    soup = BeautifulSoup(html_content, "lxml")
    for bad in soup.find_all(_SKIP_TAGS):
        bad.decompose()

    root = soup.body if soup.body is not None else soup
    blocks: List[str] = []
    plain_parts: List[str] = []
    images: List[str] = []
    seen_imgs = set()

    def _collect_inline(node: Tag) -> str:
        parts: List[str] = []
        for ch in node.children:
            if isinstance(ch, NavigableString):
                s = re.sub(r"\s+", " ", str(ch))
                if s:
                    parts.append(s)
            elif isinstance(ch, Tag):
                nm = (ch.name or "").lower()
                if nm in _SKIP_TAGS:
                    continue
                if nm == "img":
                    src = unescape((ch.get("data-src") or ch.get("src") or "").strip())
                    if src.startswith("http") and src not in seen_imgs:
                        seen_imgs.add(src)
                        images.append(src)
                elif nm == "a":
                    label = re.sub(r"\s+", " ", ch.get_text(" ", strip=True)).strip()
                    href = (ch.get("href") or "").strip()
                    if label and href.startswith("http"):
                        parts.append(f"[{label}]({href})")
                    elif label:
                        parts.append(label)
                elif nm == "br":
                    parts.append("\n")
                else:
                    parts.append(_collect_inline(ch))
        return "".join(parts).strip()

    def _walk(node: Tag) -> None:
        for ch in node.children:
            if isinstance(ch, NavigableString):
                txt = re.sub(r"\s+", " ", str(ch)).strip()
                if txt:
                    blocks.append(txt)
                    plain_parts.append(txt)
            elif isinstance(ch, Tag):
                nm = (ch.name or "").lower()
                if nm in _SKIP_TAGS:
                    continue
                if nm == "img":
                    src = unescape((ch.get("data-src") or ch.get("src") or "").strip())
                    if src.startswith("http") and src not in seen_imgs:
                        seen_imgs.add(src)
                        images.append(src)
                        alt = (ch.get("alt") or "image").strip()
                        blocks.append(f"![{alt}]({src})")
                    continue
                if nm in _HEADING_PREFIX:
                    txt = re.sub(r"\s+", " ", ch.get_text(" ", strip=True)).strip()
                    if txt:
                        blocks.append(f"{_HEADING_PREFIX[nm]}{txt}")
                        plain_parts.append(txt)
                    continue
                if nm == "pre":
                    code_txt = ch.get_text("\n", strip=True)
                    if code_txt:
                        blocks.append(f"```\n{code_txt}\n```")
                        plain_parts.append(code_txt)
                    continue
                if nm == "blockquote":
                    txt = re.sub(r"\s+", " ", ch.get_text(" ", strip=True)).strip()
                    if txt:
                        blocks.append(f"> {txt}")
                        plain_parts.append(txt)
                    continue
                if nm == "li":
                    txt = _collect_inline(ch)
                    if txt:
                        blocks.append(f"- {txt}")
                        plain_parts.append(re.sub(r"\s+", " ", ch.get_text(" ", strip=True)).strip())
                    continue
                if nm == "p":
                    for img in ch.find_all("img"):
                        src = unescape((img.get("data-src") or img.get("src") or "").strip())
                        if src.startswith("http") and src not in seen_imgs:
                            seen_imgs.add(src)
                            images.append(src)
                    txt = _collect_inline(ch)
                    if txt:
                        blocks.append(txt)
                        plain_parts.append(re.sub(r"\s+", " ", ch.get_text(" ", strip=True)).strip())
                    continue
                if nm in ("ul", "ol", "table", "tbody", "thead", "div", "section", "article", "main"):
                    _walk(ch)
                    continue
                if nm == "tr":
                    cells = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)).strip() for c in ch.find_all(["th", "td"])]
                    cells = [c for c in cells if c]
                    if cells:
                        line = " | ".join(cells)
                        blocks.append(line)
                        plain_parts.append(line)
                    continue
                _walk(ch)

    _walk(root)

    dedup_blocks: List[str] = []
    for b in blocks:
        if not dedup_blocks or dedup_blocks[-1] != b:
            dedup_blocks.append(b)
    dedup_plain: List[str] = []
    for p in plain_parts:
        if not dedup_plain or dedup_plain[-1] != p:
            dedup_plain.append(p)

    clean_md = "\n\n".join(dedup_blocks).strip()
    plain_text = "\n".join(dedup_plain).strip()
    return clean_md, plain_text, images


def _extract_main_html(full_html: str) -> str:
    """从完整网页 HTML 中定位主正文区域。"""
    soup = BeautifulSoup(full_html, "lxml")
    for bad in soup.find_all(_SKIP_TAGS):
        bad.decompose()

    selectors = (
        "article",
        "main",
        "[role='main']",
        "#article",
        "#content",
        ".entry-content",
        ".post-content",
        ".article-content",
        ".main-content",
        ".col-xs-12.col-sm-8",
    )
    best_node = None
    best_len = 0
    for sel in selectors:
        for cand in soup.select(sel):
            text_len = len(cand.get_text(" ", strip=True))
            if text_len > best_len:
                best_len = text_len
                best_node = cand
        if best_len >= 600:
            break

    if best_node is None:
        best_node = soup.body if soup.body is not None else soup
    return str(best_node)


def _fetch_linked_body(url: str, timeout: int) -> Tuple[str, str, List[str], Optional[str]]:
    """拉取条目链接指向的完整正文页并清洗。"""
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": DEFAULT_UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return "", "", [], f"HTTP {resp.status_code}"
        if "pdf" in (resp.headers.get("content-type") or "").lower():
            return "", "", [], "linked target is PDF"
        resp.encoding = resp.apparent_encoding or "utf-8"
        main_html = _extract_main_html(resp.text)
        md, plain, imgs = _html_to_markdown_and_text(main_html)
        return md, plain, imgs, None
    except Exception as exc:
        return "", "", [], f"{type(exc).__name__}: {exc}"


def _parse_feed_entries_et(raw_bytes: bytes) -> Tuple[str, List[Dict[str, Any]]]:
    """用标准库 ElementTree 解析 RSS 2.0 / Atom 1.0 / RSS 1.0(RDF)。"""
    root = ET.fromstring(raw_bytes)
    root_tag = _local_name(root.tag)
    entries: List[Dict[str, Any]] = []

    if root_tag == "feed":
        # Atom 1.0
        for el in root:
            if _local_name(el.tag) != "entry":
                continue
            title = ""
            link = ""
            published = ""
            author = ""
            content_html = ""
            summary_html = ""
            categories: List[str] = []
            entry_id = ""
            for ch in el:
                lname = _local_name(ch.tag)
                if lname == "title" and ch.text:
                    title = unescape(ch.text).strip()
                elif lname == "id" and ch.text:
                    entry_id = ch.text.strip()
                elif lname == "link":
                    rel = (ch.attrib.get("rel") or "alternate").lower()
                    href = (ch.attrib.get("href") or "").strip()
                    if href and (rel == "alternate" or not link):
                        link = href
                elif lname in ("published", "updated") and ch.text:
                    if lname == "published" or not published:
                        published = ch.text.strip()
                elif lname == "author":
                    for sub in ch:
                        if _local_name(sub.tag) == "name" and sub.text:
                            author = sub.text.strip()
                            break
                elif lname == "content" and ch.text:
                    content_html = ch.text.strip()
                elif lname == "summary" and ch.text:
                    summary_html = ch.text.strip()
                elif lname == "category":
                    term = (ch.attrib.get("term") or ch.attrib.get("label") or (ch.text or "")).strip()
                    if term:
                        categories.append(term)
            entries.append(
                {
                    "guid": entry_id,
                    "title": title,
                    "link": link,
                    "published": published,
                    "author": author,
                    "content_html": content_html,
                    "summary_html": summary_html,
                    "categories": categories,
                }
            )
        return "atom", entries

    # RSS 2.0 or RSS 1.0 / RDF
    items = [el for el in root.iter() if _local_name(el.tag) == "item"]
    feed_kind = "rdf" if root_tag == "rdf" else "rss2"
    for item in items:
        title = ""
        link = ""
        published = ""
        author = ""
        content_html = ""
        summary_html = ""
        guid = ""
        categories = []
        for ch in item:
            lname = _local_name(ch.tag)
            txt = (ch.text or "").strip()
            if lname == "title" and txt:
                title = unescape(txt)
            elif lname == "link" and txt:
                link = txt
            elif lname == "guid" and txt:
                guid = txt
            elif lname in ("pubdate", "date", "issued", "published") and txt:
                if not published:
                    published = txt
            elif lname in ("creator", "author") and txt:
                if not author:
                    author = txt
            elif lname == "encoded" and txt:
                content_html = txt
            elif lname in ("description", "summary") and txt:
                if not summary_html:
                    summary_html = txt
            elif lname in ("category", "subject") and txt:
                categories.append(txt)
        entries.append(
            {
                "guid": guid,
                "title": title,
                "link": link,
                "published": published,
                "author": author,
                "content_html": content_html,
                "summary_html": summary_html,
                "categories": categories,
            }
        )
    return feed_kind, entries


def _parse_feed_entries_fallback(raw_bytes: bytes) -> Tuple[str, List[Dict[str, Any]]]:
    """当严格 XML 解析失败时，先尝试可选 `feedparser`，再回退 BeautifulSoup XML/HTML 解析。"""
    try:
        import feedparser  # type: ignore

        parsed = feedparser.parse(raw_bytes)
        entries: List[Dict[str, Any]] = []
        for e in parsed.entries or []:
            content_list = e.get("content") or []
            content_html = content_list[0].get("value", "") if content_list else ""
            entries.append(
                {
                    "guid": str(e.get("id") or e.get("guid") or ""),
                    "title": str(e.get("title") or ""),
                    "link": str(e.get("link") or ""),
                    "published": str(e.get("published") or e.get("updated") or ""),
                    "author": str(e.get("author") or ""),
                    "content_html": content_html,
                    "summary_html": str(e.get("summary") or e.get("description") or ""),
                    "categories": [t.get("term", "") for t in (e.get("tags") or []) if t.get("term")],
                }
            )
        if entries:
            return "feedparser", entries
    except Exception:
        pass

    soup = BeautifulSoup(raw_bytes, "lxml-xml")
    items = soup.find_all(["item", "entry"])
    entries = []
    for it in items:
        title_el = it.find("title")
        link_el = it.find("link")
        link = ""
        if link_el is not None:
            link = (link_el.get("href") or link_el.get_text(strip=True) or "").strip()
        pub_el = it.find(["pubDate", "published", "updated", "dc:date", "date"])
        author_el = it.find(["dc:creator", "author", "creator"])
        enc_el = it.find("content:encoded") or it.find("content")
        desc_el = it.find(["description", "summary"])
        entries.append(
            {
                "guid": (it.find("guid").get_text(strip=True) if it.find("guid") else ""),
                "title": unescape(title_el.get_text(strip=True)) if title_el else "",
                "link": link,
                "published": pub_el.get_text(strip=True) if pub_el else "",
                "author": author_el.get_text(strip=True) if author_el else "",
                "content_html": enc_el.get_text() if enc_el else "",
                "summary_html": desc_el.get_text() if desc_el else "",
                "categories": [c.get_text(strip=True) for c in it.find_all("category") if c.get_text(strip=True)],
            }
        )
    return "bs4_xml", entries


def fetch_rss_source(
    source_cfg: Dict[str, Any],
    timeout: int = 12,
    max_items: int = 10,
) -> DataResult:
    """采集单个 RSS 2.0 / Atom 1.0 / RDF 投研信源，返回统一 `DataResult`。

    Payload 字段：
    - `status`: `"OK"` / `"ERROR"` / `"UNAVAILABLE"`
    - `source_key`: 信源标识
    - `feed_format`: 实际解析格式（`rss2` / `atom` / `rdf` / `feedparser` / `bs4_xml`）
    - `articles`: `List[CanonicalArticle]`
    - `count`: 采集到的文章篇数
    - `errors`: 单篇抓取告警列表
    """
    source_key = str(source_cfg.get("source_key") or "unknown_rss")
    url = str(source_cfg.get("url") or "").strip()
    source_tier = str(source_cfg.get("source_tier") or "A")
    default_author = str(source_cfg.get("name") or source_key)
    default_lang = str(source_cfg.get("language") or "")
    limit = int(source_cfg.get("max_items") or max_items or 10)
    if max_items is not None:
        limit = min(limit, int(max_items)) if source_cfg.get("max_items") else int(max_items)
    limit = max(1, limit)
    fetch_full_body = source_cfg.get("fetch_full_body")

    if not url:
        return DataResult.failed(
            error=f"{source_key}: missing feed url",
            source=source_key,
            payload={"status": "UNAVAILABLE", "source_key": source_key, "articles": [], "count": 0, "errors": []},
        )

    resp = None
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        try:
            resp = requests.get(
                url,
                headers={
                    "User-Agent": DEFAULT_UA,
                    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
                },
                timeout=timeout,
            )
            last_exc = None
            break
        except requests.exceptions.Timeout as exc:
            last_exc = exc
            break
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectionError) as exc:
            last_exc = exc
            if attempt == 0:
                continue
        except Exception as exc:
            last_exc = exc
            break

    if last_exc is not None or resp is None:
        if isinstance(last_exc, requests.exceptions.Timeout):
            err_msg = f"{source_key}: timeout after {timeout}s ({last_exc})"
        else:
            err_msg = f"{source_key}: request failed ({type(last_exc).__name__}: {last_exc})"
        return DataResult.failed(
            error=err_msg,
            source=source_key,
            payload={"status": "UNAVAILABLE", "source_key": source_key, "articles": [], "count": 0, "errors": []},
        )

    if resp.status_code >= 400:
        return DataResult.failed(
            error=f"{source_key}: HTTP {resp.status_code}",
            source=source_key,
            payload={"status": "UNAVAILABLE", "source_key": source_key, "articles": [], "count": 0, "errors": []},
        )

    raw_bytes = resp.content or b""
    try:
        feed_format, entries = _parse_feed_entries_et(raw_bytes)
    except Exception as et_exc:
        try:
            feed_format, entries = _parse_feed_entries_fallback(raw_bytes)
        except Exception as fb_exc:
            return DataResult.failed(
                error=f"{source_key}: XML parse error ({et_exc}; fallback={fb_exc})",
                source=source_key,
                payload={"status": "ERROR", "source_key": source_key, "articles": [], "count": 0, "errors": []},
            )

    if not entries:
        return DataResult.failed(
            error=f"{source_key}: feed parsed ({feed_format}) but contained 0 entries",
            source=source_key,
            payload={"status": "ERROR", "source_key": source_key, "articles": [], "count": 0, "errors": []},
        )

    articles: List[CanonicalArticle] = []
    item_errors: List[str] = []
    fetched_at = utc_now_iso()

    for raw in entries[:limit]:
        title = (raw.get("title") or "").strip()
        link = canonicalize_url(raw.get("link") or "")
        if not title and not link:
            continue

        published_at = _normalize_date(raw.get("published") or "")
        inline_html = raw.get("content_html") or raw.get("summary_html") or ""
        clean_md, plain_text, images = _html_to_markdown_and_text(inline_html)
        body_origin = "feed_inline"

        should_fetch_body = False
        if link.startswith(("http://", "https://")):
            if fetch_full_body is True:
                should_fetch_body = len(plain_text) < 2500
            elif fetch_full_body is None:
                should_fetch_body = len(plain_text) < 300

        if should_fetch_body:
            web_md, web_plain, web_imgs, body_err = _fetch_linked_body(link, timeout=timeout)
            if web_plain and len(web_plain) > len(plain_text):
                clean_md, plain_text, images = web_md, web_plain, web_imgs
                body_origin = "linked_html"
            elif body_err:
                item_errors.append(f"{link}: {body_err}")

        if not plain_text and title:
            plain_text = title
            clean_md = title

        language = default_lang or detect_language(plain_text or title)
        article = CanonicalArticle(
            article_id="",
            source_key=source_key,
            channel_type="rss",
            source_tier=source_tier,
            author_name=(raw.get("author") or default_author).strip(),
            title=title or link,
            canonical_url=link,
            published_at=published_at,
            fetched_at=fetched_at,
            language=language,
            clean_markdown=clean_md,
            plain_text=plain_text,
            word_count=count_words(plain_text),
            image_count=len(images),
            assets=images,
            raw_meta={
                "feed_url": url,
                "feed_format": feed_format,
                "guid": raw.get("guid") or "",
                "categories": raw.get("categories") or [],
                "topics": source_cfg.get("topics") or [],
                "portfolio_tags": source_cfg.get("portfolio_tags") or [],
                "body_origin": body_origin,
            },
        )
        enrich_article_fingerprints(article)
        articles.append(article)

    latest_date = max((a.published_at[:10] for a in articles if len(a.published_at) >= 10), default=None)
    return DataResult.ok(
        payload={
            "status": "OK",
            "source_key": source_key,
            "feed_format": feed_format,
            "articles": articles,
            "count": len(articles),
            "errors": item_errors,
        },
        source=source_key,
        data_date=latest_date,
    )
