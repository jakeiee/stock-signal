"""微信读书 / 微信公众号文章采集适配器（以葫芦军师 `MP_WXS_3235615385` 为默认核心源）。

功能：
1. 读取本地 `data/weread_articles.json` 记录；
2. 当 `include_cached_local=True` 时，自动关联本地 `outputs/*<mp_name>*_原文.md`、`downloads/**/*<mp_name>*_原文.md` 及 `cache_data/content_articles/*/article.md` 中的已有正文与图片资产；
3. 当 `fetch_remote_body=True` 时，按 `mp.weixin.qq.com` 抓取正文（兼容 `#js_content` 与 `#content_tpl`）并本地化图片至 `cache_data/content_articles/<article_id>/assets/`；
4. 公开入口 `fetch_weread_articles(...) -> DataResult` 遵循 `DataResult` 契约，fail-closed 不抛未捕获异常。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from data_access.content.dedup import (
    canonicalize_url,
    enrich_article_fingerprints,
    generate_article_id,
)
from data_access.content.models import (
    DEFAULT_CONTENT_CACHE_DIR,
    DEFAULT_WEREAD_ARTICLES_PATH,
    CanonicalArticle,
    count_words,
    detect_language,
    utc_now_iso,
)
from data_access.contracts import DataResult
from data_access.paths import PROJECT_ROOT

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_WX_BLOCK = frozenset(
    {"p", "section", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "table", "tr", "ul", "ol", "hr"}
)
_WX_SKIP = frozenset({"script", "style"})
_WX_PREFIX = {
    "h1": "## ",
    "h2": "## ",
    "h3": "## ",
    "h4": "## ",
    "h5": "## ",
    "h6": "## ",
    "li": "- ",
    "blockquote": "> ",
}
_IMG_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
}
_GH_NAME_MAP = {
    "gh_f46870445531": "养心解盘",
    "gh_0e10bfa37198": "葫芦军师",
}
_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")


def _extract_js_var(html: str, name: str) -> str:
    m = re.search(rf'var\s+{re.escape(name)}\s*=\s*["\']([^"\']*)["\']', html)
    return unescape(m.group(1)).strip() if m else ""


def _extract_wechat_items(node: Tag) -> List[Tuple[str, ...]]:
    """按 DOM 顺序抽取微信正文段落与图片，避免嵌套 section 重复。"""
    items: List[Tuple[str, ...]] = []
    buf: List[str] = []
    prefix = [""]

    def flush() -> None:
        txt = re.sub(r"\s+", " ", " ".join(buf)).strip()
        if txt:
            items.append(("text", prefix[0] + txt))
        buf.clear()

    def walk(el: Tag) -> None:
        for ch in el.children:
            if isinstance(ch, NavigableString):
                s = str(ch).strip()
                if s:
                    buf.append(s)
            elif isinstance(ch, Tag):
                nm = (ch.name or "").lower()
                if nm in _WX_SKIP:
                    continue
                if nm == "img":
                    flush()
                    src = unescape((ch.get("data-src") or ch.get("src") or "").strip())
                    if src.startswith("http"):
                        items.append(("img", src, (ch.get("alt") or "").strip()))
                elif nm in ("br", "hr"):
                    flush()
                elif nm in _WX_BLOCK:
                    flush()
                    old = prefix[0]
                    prefix[0] = _WX_PREFIX.get(nm, "")
                    walk(ch)
                    flush()
                    prefix[0] = old
                else:
                    walk(ch)

    walk(node)
    flush()

    clean: List[Tuple[str, ...]] = []
    for it in items:
        if it[0] == "text" and clean and clean[-1][0] == "text" and clean[-1][1] == it[1]:
            continue
        clean.append(it)
    return clean


def _localize_wechat_images(
    items: List[Tuple[str, ...]],
    asset_dir: Path,
    *,
    download: bool = True,
    timeout: int = 20,
) -> Tuple[Dict[str, str], List[str]]:
    """下载微信正文图片至 `cache_data/content_articles/<article_id>/assets/`。"""
    mapping: Dict[str, str] = {}
    asset_paths: List[str] = []
    imgs = [it for it in items if it[0] == "img"]
    if imgs and download:
        asset_dir.mkdir(parents=True, exist_ok=True)

    for idx, it in enumerate(imgs, 1):
        img_url = it[1]
        if img_url in mapping:
            continue
        if not download:
            mapping[img_url] = img_url
            asset_paths.append(img_url)
            continue
        try:
            r = requests.get(img_url, headers={"User-Agent": DEFAULT_UA}, timeout=timeout)
            ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            ext = _IMG_EXT.get(ct)
            if not ext:
                m = re.search(r"wx_fmt=([a-zA-Z0-9]+)", img_url)
                ext = "." + (m.group(1).lower() if m else "png")
                if ext == ".jpeg":
                    ext = ".jpg"
            if r.status_code == 200 and len(r.content) > 100:
                target = asset_dir / f"img_{idx:02d}{ext}"
                target.write_bytes(r.content)
                rel = f"assets/{target.name}"
                mapping[img_url] = rel
                asset_paths.append(str(target))
            else:
                mapping[img_url] = img_url
                asset_paths.append(img_url)
        except Exception:
            mapping[img_url] = img_url
            asset_paths.append(img_url)
    return mapping, asset_paths


def _fetch_wechat_url_body(
    url: str,
    *,
    article_id: str,
    cache_dir: Path = DEFAULT_CONTENT_CACHE_DIR,
    download_images: bool = True,
    timeout: int = 25,
) -> Dict[str, Any]:
    """抓取单篇 `mp.weixin.qq.com` 公众号文章正文（兼容 `#js_content` 与 `#content_tpl`）。"""
    resp = requests.get(
        url,
        headers={"User-Agent": DEFAULT_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}")
    resp.encoding = "utf-8"
    html = resp.text
    soup = BeautifulSoup(html, "lxml")

    title = _extract_js_var(html, "msg_title") or _extract_js_var(html, "title")
    if not title:
        act = soup.find(id="activity-name")
        if act is not None:
            title = act.get_text(strip=True)

    mp = ""
    js_name = soup.find(id="js_name")
    if js_name is not None:
        mp = js_name.get_text(strip=True)
    if not mp:
        mp = _extract_js_var(html, "nick_name") or _extract_js_var(html, "nickname") or _extract_js_var(html, "author")
    if not mp or mp.startswith("gh_"):
        mp = _GH_NAME_MAP.get(mp, "") or _extract_js_var(html, "user_name") or mp

    ct = _extract_js_var(html, "ct")
    published_at = ""
    if ct.isdigit():
        published_at = datetime.fromtimestamp(int(ct), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        published_at = _extract_js_var(html, "publish_time") or ct

    node = soup.find(id="js_content")
    items = _extract_wechat_items(node) if node is not None else []
    if not items:
        tpl = soup.find(id="content_tpl")
        if tpl is not None:
            inner = BeautifulSoup(tpl.string or tpl.get_text(), "lxml")
            items = _extract_wechat_items(inner)
    if not items:
        raise RuntimeError("微信正文为空（#js_content 与 #content_tpl 均无内容，可能触发风控验证）")

    asset_dir = cache_dir / article_id / "assets"
    img_map, asset_paths = _localize_wechat_images(items, asset_dir, download=download_images, timeout=timeout)

    md_parts: List[str] = []
    plain_parts: List[str] = []
    n_img = 0
    for it in items:
        if it[0] == "text":
            md_parts.append(it[1])
            plain_parts.append(re.sub(r"^[#>\-\s]+", "", it[1]).strip())
        else:
            n_img += 1
            alt = it[2] or f"图{n_img}"
            md_parts.append(f"![{alt}]({img_map.get(it[1], it[1])})")

    return {
        "title": title,
        "author_name": mp,
        "published_at": published_at,
        "clean_markdown": "\n\n".join(md_parts).strip(),
        "plain_text": "\n".join(p for p in plain_parts if p).strip(),
        "image_count": n_img,
        "assets": asset_paths,
    }


def _strip_md_to_plain(md: str) -> str:
    txt = _MD_IMG_RE.sub("", md or "")
    txt = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", txt)
    lines = []
    for raw in txt.splitlines():
        line = re.sub(r"^[#>\-\*\s]+", "", raw).strip()
        if line and line != "---":
            lines.append(line)
    return "\n".join(lines).strip()


def _extract_header_value(line: str, prefixes: Tuple[str, ...]) -> Optional[str]:
    """按前缀安全单次提取元数据值，兼容全角 `：` 与半角 `:`，避免误切时间或 URL 中的冒号。"""
    for prefix in prefixes:
        if line.startswith(prefix):
            rest = line[len(prefix) :].lstrip()
            if rest.startswith(("：", ":")):
                return rest[1:].strip()
    return None


def _parse_local_markdown_file(path: Path) -> Dict[str, Any]:
    """解析本地 `*_原文.md` 或 `cache_data/content_articles/*/article.md` 的头信息与正文。"""
    text = path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    title = ""
    article_id = ""
    source_key = ""
    author = ""
    published_at = ""
    source_url = ""
    body_start = 0

    for i, line in enumerate(lines[:30]):
        s = line.strip()
        if not title and s.startswith("# "):
            title = s[2:].strip()
            continue
        val = _extract_header_value(s, ("> article_id",))
        if val is not None:
            article_id = val
            continue
        val = _extract_header_value(s, ("> source_key",))
        if val is not None:
            source_key = val.split()[0] if val else ""
            continue
        val = _extract_header_value(s, ("> 公众号", "> author"))
        if val is not None:
            author = "" if val == "未知" else val
            continue
        val = _extract_header_value(s, ("> 发布时间", "> published_at"))
        if val is not None:
            published_at = "" if val == "未知" else val
            continue
        val = _extract_header_value(s, ("> 来源链接", "> canonical_url"))
        if val is not None:
            source_url = val
            continue
        if s == "---":
            body_start = i + 1
            break

    body_md = "\n".join(lines[body_start:]).strip() if body_start > 0 else text.strip()
    img_refs = _MD_IMG_RE.findall(body_md)
    resolved_assets: List[str] = []
    for ref in img_refs:
        if ref.startswith(("http://", "https://")):
            resolved_assets.append(ref)
        else:
            cand = (path.parent / ref).resolve()
            resolved_assets.append(str(cand) if cand.exists() else ref)

    return {
        "path": str(path),
        "article_id": article_id,
        "source_key": source_key,
        "title": title or path.stem,
        "author_name": author,
        "published_at": published_at,
        "canonical_url": canonicalize_url(source_url),
        "clean_markdown": body_md,
        "plain_text": _strip_md_to_plain(body_md),
        "image_count": len(img_refs),
        "assets": resolved_assets,
    }


def _norm_title_key(title: str) -> str:
    return re.sub(r"[\s\W_]+", "", (title or "").lower())


def _local_candidate_rank(parsed: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """比较同篇文章多份本地缓存的质量：优先正文更完整、非派生缓存、完整日期、本地资产可读。"""
    body_len = len((parsed.get("plain_text") or "").strip())
    non_cache = 0 if parsed.get("is_cache_store") else 1
    has_valid_date = 1 if re.match(r"^\d{4}-\d{2}-\d{2}", (parsed.get("published_at") or "").strip()) else 0
    existing_assets = sum(
        1
        for asset in (parsed.get("assets") or [])
        if not str(asset).startswith(("http://", "https://")) and Path(str(asset)).is_file()
    )
    return (body_len, non_cache, has_valid_date, existing_assets)


def _scan_local_cached_articles(
    mp_name: str,
    cache_dir: Path,
    source_key: str = "",
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """扫描 `outputs/`, `downloads/`, `cache_data/content_articles/` 下的本地正文文件并按 URL/article_id/标题去重。"""
    by_url: Dict[str, Dict[str, Any]] = {}
    by_title: Dict[str, Dict[str, Any]] = {}

    search_roots = [
        (PROJECT_ROOT / "outputs", False),
        (PROJECT_ROOT / "downloads", False),
        (cache_dir, True),
    ]
    seen_files = set()
    candidates: List[Tuple[Path, bool]] = []
    for root, is_cache_store in search_roots:
        if not root.is_dir():
            continue
        if is_cache_store:
            candidates.extend((p, True) for p in sorted(root.glob("*/article.md")))
        else:
            pattern = f"*{mp_name}*_原文.md" if mp_name else "*_原文.md"
            candidates.extend((p, False) for p in sorted(root.rglob(pattern)))

    deduped: List[Dict[str, Any]] = []
    url_to_idx: Dict[str, int] = {}
    aid_to_idx: Dict[str, int] = {}
    title_to_idx: Dict[str, int] = {}

    for p, is_cache_store in candidates:
        rp = str(p.resolve())
        if rp in seen_files or not p.is_file():
            continue
        seen_files.add(rp)
        try:
            parsed = _parse_local_markdown_file(p)
        except Exception:
            continue

        if is_cache_store:
            if source_key and parsed["source_key"] and parsed["source_key"] != source_key:
                continue
            plain_norm = _norm_title_key(parsed["plain_text"])
            title_norm = _norm_title_key(parsed["title"])
            if parsed["image_count"] == 0 and (not plain_norm or plain_norm == title_norm):
                continue

        if mp_name and parsed["author_name"] and mp_name not in parsed["author_name"] and mp_name not in p.name:
            continue
        if is_cache_store and mp_name and not parsed["author_name"]:
            if not source_key or parsed["source_key"] != source_key:
                continue

        parsed["is_cache_store"] = is_cache_store
        if not parsed["article_id"] and source_key:
            parsed["article_id"] = generate_article_id(
                source_key=source_key,
                canonical_url=parsed["canonical_url"],
                title=parsed["title"],
                published_at=parsed["published_at"],
            )

        url_key = parsed["canonical_url"]
        aid_key = parsed["article_id"]
        title_key = _norm_title_key(parsed["title"])

        existing_idx: Optional[int] = None
        if url_key and url_key in url_to_idx:
            existing_idx = url_to_idx[url_key]
        elif aid_key and aid_key in aid_to_idx:
            existing_idx = aid_to_idx[aid_key]
        elif title_key and title_key in title_to_idx:
            existing_idx = title_to_idx[title_key]

        if existing_idx is not None:
            current = deduped[existing_idx]
            if _local_candidate_rank(parsed) > _local_candidate_rank(current):
                winner, loser = parsed, current
                deduped[existing_idx] = winner
            else:
                winner, loser = current, parsed
            if not winner["published_at"] and loser["published_at"]:
                winner["published_at"] = loser["published_at"]
            if not winner["canonical_url"] and loser["canonical_url"]:
                winner["canonical_url"] = loser["canonical_url"]
            if not winner["article_id"] and loser["article_id"]:
                winner["article_id"] = loser["article_id"]
            idx = existing_idx
        else:
            idx = len(deduped)
            deduped.append(parsed)

        for k_url in (url_key, deduped[idx]["canonical_url"]):
            if k_url:
                url_to_idx[k_url] = idx
        for k_aid in (aid_key, deduped[idx]["article_id"]):
            if k_aid:
                aid_to_idx[k_aid] = idx
        for k_title in (title_key, _norm_title_key(deduped[idx]["title"])):
            if k_title:
                title_to_idx[k_title] = idx

    for item in deduped:
        if item["canonical_url"]:
            by_url[item["canonical_url"]] = item
        tkey = _norm_title_key(item["title"])
        if tkey:
            by_title[tkey] = item

    return by_url, by_title, deduped


def fetch_weread_articles(
    source_cfg: Dict[str, Any],
    include_cached_local: bool = True,
    fetch_remote_body: bool = False,
) -> DataResult:
    """采集微信读书 / 公众号文章（默认对齐 `weread_hulu` / `MP_WXS_3235615385`），返回 `DataResult`。

    Payload 字段：
    - `status`: `"OK"` / `"UNAVAILABLE"` / `"ERROR"`
    - `source_key`: 信源标识
    - `articles`: `List[CanonicalArticle]`
    - `count`: 文章总数
    - `local_body_hits`: 命中本地缓存正文篇数
    - `remote_body_hits`: 远程抓取正文篇数
    - `errors`: 单篇抓取告警列表
    """
    source_key = str(source_cfg.get("source_key") or "weread_hulu")
    source_tier = str(source_cfg.get("source_tier") or "A")
    book_id = str(source_cfg.get("book_id") or "").strip()
    mp_name = str(source_cfg.get("mp_name") or "").strip()
    max_items = int(source_cfg.get("max_items") or 50)
    timeout = int(source_cfg.get("timeout") or 25)
    download_images = bool(source_cfg.get("download_images", True))
    cache_dir = Path(source_cfg.get("content_cache_dir") or DEFAULT_CONTENT_CACHE_DIR)
    json_path = Path(source_cfg.get("weread_articles_path") or DEFAULT_WEREAD_ARTICLES_PATH)

    records: List[Dict[str, Any]] = []
    errors: List[str] = []

    if json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            raw_list = data.get("articles") or []
            for r in raw_list:
                if book_id and r.get("book_id") != book_id:
                    continue
                if mp_name and not book_id and r.get("mp_name") != mp_name:
                    continue
                records.append(r)
        except Exception as exc:
            errors.append(f"failed to parse {json_path.name}: {exc}")

    by_url: Dict[str, Dict[str, Any]] = {}
    by_title: Dict[str, Dict[str, Any]] = {}
    by_aid: Dict[str, Dict[str, Any]] = {}
    local_all: List[Dict[str, Any]] = []
    if include_cached_local:
        by_url, by_title, local_all = _scan_local_cached_articles(mp_name, cache_dir, source_key=source_key)
        by_aid = {loc["article_id"]: loc for loc in local_all if loc.get("article_id")}

    if not records and not local_all:
        return DataResult.failed(
            error=f"{source_key}: no matching records in {json_path.name} and no local cached markdown found",
            source=source_key,
            payload={
                "status": "UNAVAILABLE",
                "source_key": source_key,
                "articles": [],
                "count": 0,
                "local_body_hits": 0,
                "remote_body_hits": 0,
                "errors": errors,
            },
        )

    articles: List[CanonicalArticle] = []
    used_local_paths = set()
    seen_article_ids = set()
    seen_canonical_urls = set()
    seen_title_keys = set()
    local_body_hits = 0
    remote_body_hits = 0
    fetched_at = utc_now_iso()

    for rec in records[:max_items]:
        title = str(rec.get("title") or "").strip()
        raw_link = str(rec.get("link") or "").strip()
        canon_url = canonicalize_url(raw_link)
        author = str(rec.get("mp_name") or mp_name or source_key).strip()
        published_at = str(rec.get("date") or "").strip()
        if not published_at and rec.get("timestamp"):
            try:
                ts = int(rec["timestamp"])
                if ts > 0:
                    published_at = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                pass

        tkey = _norm_title_key(title)
        tentative_aid = generate_article_id(
            source_key=source_key,
            canonical_url=canon_url,
            title=title,
            published_at=published_at,
        )
        if (canon_url and canon_url in seen_canonical_urls) or tentative_aid in seen_article_ids:
            continue

        clean_md = ""
        plain_text = str(rec.get("digest") or "").strip()
        image_count = 0
        assets: List[str] = []
        body_origin = "metadata_only"

        local_hit = by_url.get(canon_url) or by_aid.get(tentative_aid) or by_title.get(tkey)
        if local_hit:
            used_local_paths.add(local_hit["path"])
            clean_md = local_hit["clean_markdown"]
            plain_text = local_hit["plain_text"]
            image_count = local_hit["image_count"]
            assets = list(local_hit["assets"])
            if not published_at and local_hit["published_at"]:
                published_at = local_hit["published_at"]
            body_origin = f"local_md:{Path(local_hit['path']).name}"
            local_body_hits += 1

        article_id = generate_article_id(
            source_key=source_key,
            canonical_url=canon_url,
            title=title,
            published_at=published_at,
        )
        if article_id in seen_article_ids:
            continue

        if fetch_remote_body and not clean_md and "mp.weixin.qq.com" in canon_url:
            try:
                fetched = _fetch_wechat_url_body(
                    raw_link,
                    article_id=article_id,
                    cache_dir=cache_dir,
                    download_images=download_images,
                    timeout=timeout,
                )
                clean_md = fetched["clean_markdown"]
                plain_text = fetched["plain_text"]
                image_count = fetched["image_count"]
                assets = fetched["assets"]
                if not published_at and fetched["published_at"]:
                    published_at = fetched["published_at"]
                if fetched["author_name"]:
                    author = fetched["author_name"]
                body_origin = "remote_wechat_html"
                remote_body_hits += 1
            except Exception as exc:
                errors.append(f"{raw_link}: {exc}")

        if not clean_md:
            clean_md = plain_text or title
        if not plain_text:
            plain_text = title

        art = CanonicalArticle(
            article_id=article_id,
            source_key=source_key,
            channel_type="wechat",
            source_tier=source_tier,
            author_name=author,
            title=title or canon_url,
            canonical_url=canon_url,
            published_at=published_at,
            fetched_at=fetched_at,
            language=detect_language(plain_text or title),
            clean_markdown=clean_md,
            plain_text=plain_text,
            word_count=count_words(plain_text),
            image_count=image_count,
            assets=assets,
            raw_meta={
                "weread_id": rec.get("id") or "",
                "book_id": rec.get("book_id") or book_id,
                "cover": rec.get("cover") or "",
                "topics": source_cfg.get("topics") or [],
                "portfolio_tags": source_cfg.get("portfolio_tags") or [],
                "body_origin": body_origin,
            },
        )
        enrich_article_fingerprints(art)
        articles.append(art)
        seen_article_ids.add(art.article_id)
        if art.canonical_url:
            seen_canonical_urls.add(art.canonical_url)
        if tkey:
            seen_title_keys.add(tkey)

    # 补充仅存在于本地磁盘缓存但未在 weread_articles.json 中出现的文章
    for loc in local_all:
        if len(articles) >= max_items:
            break
        loc_url = loc["canonical_url"]
        loc_tkey = _norm_title_key(loc["title"])
        loc_aid = loc.get("article_id") or generate_article_id(
            source_key=source_key,
            canonical_url=loc_url,
            title=loc["title"],
            published_at=loc["published_at"],
        )
        if (
            loc["path"] in used_local_paths
            or (loc_url and loc_url in seen_canonical_urls)
            or loc_aid in seen_article_ids
            or (loc_tkey and loc_tkey in seen_title_keys)
        ):
            continue
        art = CanonicalArticle(
            article_id="",
            source_key=source_key,
            channel_type="wechat",
            source_tier=source_tier,
            author_name=loc["author_name"] or mp_name or source_key,
            title=loc["title"],
            canonical_url=loc_url,
            published_at=loc["published_at"],
            fetched_at=fetched_at,
            language=detect_language(loc["plain_text"] or loc["title"]),
            clean_markdown=loc["clean_markdown"],
            plain_text=loc["plain_text"],
            word_count=count_words(loc["plain_text"]),
            image_count=loc["image_count"],
            assets=list(loc["assets"]),
            raw_meta={
                "book_id": book_id,
                "local_path": loc["path"],
                "topics": source_cfg.get("topics") or [],
                "portfolio_tags": source_cfg.get("portfolio_tags") or [],
                "body_origin": f"local_md_only:{Path(loc['path']).name}",
            },
        )
        enrich_article_fingerprints(art)
        if art.article_id in seen_article_ids or (art.canonical_url and art.canonical_url in seen_canonical_urls):
            continue
        articles.append(art)
        seen_article_ids.add(art.article_id)
        if art.canonical_url:
            seen_canonical_urls.add(art.canonical_url)
        if loc_tkey:
            seen_title_keys.add(loc_tkey)
        local_body_hits += 1

    latest_date = max((a.published_at[:10] for a in articles if len(a.published_at) >= 10), default=None)
    return DataResult.ok(
        payload={
            "status": "OK",
            "source_key": source_key,
            "articles": articles,
            "count": len(articles),
            "local_body_hits": local_body_hits,
            "remote_body_hits": remote_body_hits,
            "errors": errors,
        },
        source=source_key,
        from_cache=not fetch_remote_body,
        data_date=latest_date,
    )
