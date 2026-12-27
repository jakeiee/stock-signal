"""L0 官方公告与监管披露采集适配器（指数基金 / 债券 / 央行 / 指数公司）。

契约约定：
- 仅使用标准库 + `requests` + `bs4/lxml` + `pypdf`（可选 PDF 正文抽取）及 `data_access` 内部模块；
- 严禁导入任何业务包（decision_ops / market_monitor / dividend_monitor / signals / backtesting / research_loop）；
- 公开入口 `fetch_official_filings(source_cfg, timeout=12, max_items=10) -> DataResult` 严格遵循 `DataResult` 契约；
- 网络、鉴权或解析失败严格 fail-closed，返回 `DataResult.failed(...)`（`payload["status"]` 为 `ERROR`/`UNAVAILABLE`），绝不抛未捕获异常。

已实测支持并启用的 parser：
- `eastmoney_fund`: 沪深核心 ETF 官方公告（F10 公告列表 + 公告正文/官方 PDF，覆盖 510300/512890/513500/511010/511360/518880/510880）
- `cninfo_fund`: 巨潮资讯网公开基金公告 JSON 接口（深市宽基/红利/债基/黄金/标普 LOF 及关键词检索 + 官方 PDF）
- `hkex_news`: 港交所披露易（HKEXnews）公开标题检索接口（恒指/恒生科技/港股高股息 ETF 实质性 PDF 公告）
- `pbc_html`: 中国人民银行公开市场业务交易公告 / 货币政策新闻发布 HTML 页（完整 `#zoom` 正文）
- `chinamoney_html`: 中国货币网重点关注 / LPR 与银行间债市公告 HTML 页（完整 `.article-a-content` 正文）
- `csindex_json`: 中证指数官网公告列表与详情 JSON 接口（含编制方案/修订 PDF 附件，解决 R-003）
"""

from __future__ import annotations

import io
import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

from data_access.content.dedup import canonicalize_url, enrich_article_fingerprints
from data_access.content.models import (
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
from data_access.contracts import DataResult

_CN_TZ = timezone(timedelta(hours=8))
_CODE_6_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_DEFAULT_EM_EXCLUDE_KEYWORDS = (
    "诈骗",
    "冒用",
    "系统维护",
    "网络升级",
    "后台系统升级",
    "风险等级",
    "销售机构",
    "销售业务",
    "基金销售",
    "网上直销",
    "直销平台",
    "客服系统",
    "电话系统",
)

_DEFAULT_CNINFO_EXCLUDE_KEYWORDS = (
    "高级管理人员变更",
    "冒用",
    "诈骗",
)


def _strip_fragment(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _clean_text_inline(raw: str) -> str:
    text = unescape(str(raw or ""))
    text = _HTML_TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _ms_to_iso_utc(ts_ms: Any) -> str:
    try:
        val = int(ts_ms)
        if val <= 0:
            return ""
        if val > 10_000_000_000:
            dt = datetime.fromtimestamp(val / 1000.0, tz=timezone.utc)
        else:
            dt = datetime.fromtimestamp(val, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _parse_hkex_datetime(raw: str) -> str:
    """将港交所披露易时间 `DD/MM/YYYY HH:MM` 规范为 UTC ISO-8601。"""
    text = (raw or "").strip()
    if not text:
        return ""
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=_CN_TZ)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    return _normalize_date(text)


def _request_with_retry(
    method: str,
    url: str,
    *,
    timeout: int,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    data: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[requests.Response], Optional[str]]:
    """带单次网络/代理重试的 HTTP 请求封装，绝不向外抛异常。"""
    req_headers = {"User-Agent": DEFAULT_UA}
    if headers:
        req_headers.update(headers)

    last_exc: Optional[Exception] = None
    for attempt in range(2):
        try:
            resp = requests.request(
                method,
                url,
                headers=req_headers,
                params=params,
                data=data,
                json=json_body,
                timeout=timeout,
            )
            if resp.status_code >= 400:
                return resp, f"HTTP {resp.status_code}"
            return resp, None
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

    if isinstance(last_exc, requests.exceptions.Timeout):
        return None, f"timeout after {timeout}s ({last_exc})"
    return None, f"{type(last_exc).__name__}: {last_exc}"


def _extract_pdf_preview(pdf_url: str, timeout: int, max_pages: int = 2, max_bytes: int = 450_000) -> Tuple[str, Optional[str]]:
    """按需抽取小型 PDF 前若干页纯文本摘要，大文件或失败时安全跳过。"""
    try:
        from pypdf import PdfReader

        resp, err = _request_with_retry(
            "GET",
            pdf_url,
            timeout=timeout,
            headers={"Accept": "application/pdf,*/*;q=0.8"},
        )
        if err or resp is None:
            return "", err or "empty response"
        content = resp.content or b""
        if len(content) > max_bytes or content[:4] != b"%PDF":
            return "", None
        reader = PdfReader(io.BytesIO(content))
        parts: List[str] = []
        for page in reader.pages[:max_pages]:
            txt = (page.extract_text() or "").strip()
            if txt:
                parts.append(re.sub(r"\n{3,}", "\n\n", txt))
        return "\n\n".join(parts).strip(), None
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"


def _matches_filters(
    title: str,
    include_keywords: Sequence[str],
    exclude_keywords: Sequence[str],
) -> bool:
    if exclude_keywords and any(kw and kw in title for kw in exclude_keywords):
        return False
    if include_keywords and not any(kw and kw in title for kw in include_keywords):
        return False
    return True


def _build_article(
    *,
    source_cfg: Dict[str, Any],
    source_key: str,
    parser: str,
    title: str,
    canonical_url: str,
    published_at: str,
    fetched_at: str,
    author_name: str,
    clean_markdown: str,
    plain_text: str,
    assets: Optional[List[str]] = None,
    related_codes: Optional[List[str]] = None,
    extra_meta: Optional[Dict[str, Any]] = None,
) -> CanonicalArticle:
    source_tier = str(source_cfg.get("source_tier") or "S")
    default_lang = str(source_cfg.get("language") or "")
    body_md = (clean_markdown or "").strip() or title
    body_plain = (plain_text or "").strip() or title
    lang = default_lang or detect_language(body_plain or title)

    merged_codes: List[str] = []
    seen_codes = set()
    for c in related_codes or []:
        cs = str(c).strip()
        if cs and cs not in seen_codes:
            seen_codes.add(cs)
            merged_codes.append(cs)
    for m in _CODE_6_RE.findall(title):
        if m not in seen_codes:
            seen_codes.add(m)
            merged_codes.append(m)

    raw_meta: Dict[str, Any] = {
        "parser": parser,
        "related_codes": merged_codes,
        "topics": list(source_cfg.get("topics") or []),
        "portfolio_tags": list(source_cfg.get("portfolio_tags") or []),
    }
    if extra_meta:
        raw_meta.update(extra_meta)

    art = CanonicalArticle(
        article_id="",
        source_key=source_key,
        channel_type="official_filing",
        source_tier=source_tier,
        author_name=(author_name or str(source_cfg.get("name") or source_key)).strip(),
        title=title.strip() or canonical_url,
        canonical_url=canonicalize_url(canonical_url),
        published_at=published_at,
        fetched_at=fetched_at,
        language=lang,
        clean_markdown=body_md,
        plain_text=body_plain,
        word_count=count_words(body_plain),
        image_count=0,
        assets=list(assets or []),
        raw_meta=raw_meta,
    )
    enrich_article_fingerprints(art)
    return art


# ── Parser 1: 沪深核心 ETF 官方公告（东方财富 F10 公告 + 正文/PDF） ────────────


def _fetch_eastmoney_fund(
    source_cfg: Dict[str, Any],
    *,
    timeout: int,
    limit: int,
    fetched_at: str,
) -> Tuple[List[CanonicalArticle], List[str], Optional[str], str]:
    source_key = str(source_cfg.get("source_key") or "core_etf_filings")
    list_url = str(source_cfg.get("url") or "https://api.fund.eastmoney.com/f10/JJGG").strip()
    detail_url = str(
        source_cfg.get("detail_url") or "https://np-cnotice-stock.eastmoney.com/api/content/ann"
    ).strip()
    fund_codes = [str(c).strip() for c in (source_cfg.get("fund_codes") or []) if str(c).strip()]
    if not fund_codes:
        return [], [], f"{source_key}: missing fund_codes in source_cfg", "ERROR"

    notice_type = int(source_cfg.get("notice_type", 0))
    per_fund_size = max(3, int(source_cfg.get("per_fund_size") or 6))
    fetch_detail = bool(source_cfg.get("fetch_detail", True))
    include_kw = [str(k) for k in (source_cfg.get("include_keywords") or []) if str(k).strip()]
    exclude_kw = [
        str(k)
        for k in (
            source_cfg.get("exclude_keywords")
            if source_cfg.get("exclude_keywords") is not None
            else _DEFAULT_EM_EXCLUDE_KEYWORDS
        )
        if str(k).strip()
    ]

    headers = {"Referer": "https://fundf10.eastmoney.com/", "Accept": "application/json, text/plain, */*"}
    by_id: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []
    success_funds = 0

    for code in fund_codes:
        resp, err = _request_with_retry(
            "GET",
            list_url,
            timeout=timeout,
            headers=headers,
            params={"fundcode": code, "pageIndex": 1, "pageSize": per_fund_size, "type": notice_type},
        )
        if err or resp is None:
            errors.append(f"{code}: {err}")
            continue
        try:
            payload = resp.json()
        except Exception as exc:
            errors.append(f"{code}: invalid JSON ({exc})")
            continue
        rows = payload.get("Data") or []
        success_funds += 1
        for row in rows:
            art_id = str(row.get("ID") or "").strip()
            title = _clean_text_inline(row.get("TITLE") or "")
            if not art_id or not title:
                continue
            if not _matches_filters(title, include_kw, exclude_kw):
                continue
            pub_date = str(row.get("PUBLISHDATEDesc") or "").strip() or _normalize_date(
                str(row.get("PUBLISHDATE") or "")
            )
            if art_id in by_id:
                if code not in by_id[art_id]["codes"]:
                    by_id[art_id]["codes"].append(code)
                short_t = _clean_text_inline(row.get("ShortTitle") or "")
                if short_t and short_t not in by_id[art_id]["short_titles"]:
                    by_id[art_id]["short_titles"].append(short_t)
            else:
                short_t = _clean_text_inline(row.get("ShortTitle") or "")
                by_id[art_id] = {
                    "id": art_id,
                    "title": title,
                    "published_at": pub_date,
                    "category": str(row.get("NEWCATEGORY") or ""),
                    "codes": [code],
                    "short_titles": [short_t] if short_t else [],
                }

    if success_funds == 0:
        return [], errors, f"{source_key}: all fund code queries failed ({'; '.join(errors[:3])})", "UNAVAILABLE"

    ranked = sorted(by_id.values(), key=lambda x: (x["published_at"], x["id"]), reverse=True)[:limit]
    if not ranked:
        return [], errors, f"{source_key}: 0 announcements matched after filtering", "ERROR"

    articles: List[CanonicalArticle] = []
    for item in ranked:
        art_id = item["id"]
        title = item["title"]
        pub_date = item["published_at"]
        codes = item["codes"]
        pdf_url = f"https://pdf.dfcfw.com/pdf/H2_{art_id}_1.pdf"
        body_text = ""

        if fetch_detail:
            dresp, derr = _request_with_retry(
                "GET",
                detail_url,
                timeout=timeout,
                headers=headers,
                params={"art_code": art_id, "client_source": "web", "page_index": 1},
            )
            if derr or dresp is None:
                errors.append(f"{art_id}: detail {derr}")
            else:
                try:
                    ddata = (dresp.json() or {}).get("data") or {}
                    raw_attach = str(ddata.get("attach_url") or "").strip()
                    if raw_attach.startswith(("http://", "https://")):
                        pdf_url = raw_attach.split("?", 1)[0]
                    raw_content = str(ddata.get("notice_content") or "").strip()
                    if raw_content:
                        # 规整缩进空白，保留分段结构
                        lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in raw_content.splitlines()]
                        body_text = "\n".join(ln for ln in lines if ln).strip()
                except Exception as exc:
                    errors.append(f"{art_id}: detail parse {exc}")

        short_desc = " / ".join(item["short_titles"]) if item["short_titles"] else ", ".join(codes)
        header_md = (
            f"# {title}\n\n"
            f"- 基金代码：{', '.join(codes)}\n"
            f"- 基金简称：{short_desc}\n"
            f"- 公告日期：{pub_date}\n"
            f"- 官方 PDF：[{art_id}.pdf]({pdf_url})"
        )
        if body_text:
            clean_md = f"{header_md}\n\n---\n\n{body_text}"
            plain_text = f"{title}\n基金代码: {', '.join(codes)} | 公告日期: {pub_date}\n{body_text}"
        else:
            clean_md = header_md
            plain_text = f"{title}（基金代码: {', '.join(codes)}，公告日期: {pub_date}，PDF: {pdf_url}）"

        articles.append(
            _build_article(
                source_cfg=source_cfg,
                source_key=source_key,
                parser="eastmoney_fund",
                title=title,
                canonical_url=pdf_url,
                published_at=pub_date,
                fetched_at=fetched_at,
                author_name=short_desc or str(source_cfg.get("name") or source_key),
                clean_markdown=clean_md,
                plain_text=plain_text,
                assets=[pdf_url],
                related_codes=codes,
                extra_meta={
                    "art_code": art_id,
                    "notice_category": item["category"],
                    "pdf_url": pdf_url,
                    "body_origin": "eastmoney_ann_text" if body_text else "metadata_with_pdf",
                },
            )
        )

    return articles, errors, None, "OK"


# ── Parser 2: 巨潮资讯网（CNINFO）公开基金公告 JSON 接口 ──────────────────────


def _resolve_cninfo_fund_stocks(
    fund_codes: Sequence[str],
    timeout: int,
) -> Tuple[List[str], Optional[str]]:
    """当只提供 6 位基金代码时，从 CNINFO 公开 `fund_stock.json` 映射 `code,orgId`。"""
    resp, err = _request_with_retry(
        "GET",
        "http://www.cninfo.com.cn/new/data/fund_stock.json",
        timeout=timeout,
        headers={"Referer": "http://www.cninfo.com.cn/"},
    )
    if err or resp is None:
        return [], err or "fund_stock.json unavailable"
    try:
        stock_list = (resp.json() or {}).get("stockList") or []
    except Exception as exc:
        return [], f"invalid fund_stock.json: {exc}"
    wanted = {str(c).strip() for c in fund_codes if str(c).strip()}
    resolved = [
        f"{s['code']},{s['orgId']}"
        for s in stock_list
        if str(s.get("code") or "").strip() in wanted and s.get("orgId")
    ]
    return resolved, None


def _fetch_cninfo_fund(
    source_cfg: Dict[str, Any],
    *,
    timeout: int,
    limit: int,
    fetched_at: str,
) -> Tuple[List[CanonicalArticle], List[str], Optional[str], str]:
    source_key = str(source_cfg.get("source_key") or "cninfo_fund_filings")
    url = str(source_cfg.get("url") or "http://www.cninfo.com.cn/new/hisAnnouncement/query").strip()
    column = str(source_cfg.get("column") or "fund").strip()
    fund_stocks = [str(s).strip() for s in (source_cfg.get("fund_stocks") or []) if str(s).strip()]
    fund_codes = [str(c).strip() for c in (source_cfg.get("fund_codes") or []) if str(c).strip()]
    search_keywords = [str(k).strip() for k in (source_cfg.get("search_keywords") or []) if str(k).strip()]
    include_kw = [str(k) for k in (source_cfg.get("include_keywords") or []) if str(k).strip()]
    exclude_kw = [
        str(k)
        for k in (
            source_cfg.get("exclude_keywords")
            if source_cfg.get("exclude_keywords") is not None
            else _DEFAULT_CNINFO_EXCLUDE_KEYWORDS
        )
        if str(k).strip()
    ]
    fetch_pdf_text = bool(source_cfg.get("fetch_pdf_text", False))

    errors: List[str] = []
    if not fund_stocks and fund_codes:
        resolved, r_err = _resolve_cninfo_fund_stocks(fund_codes, timeout=timeout)
        if r_err:
            errors.append(f"resolve fund_stocks: {r_err}")
        fund_stocks = resolved

    queries: List[Tuple[str, Dict[str, Any]]] = []
    if fund_stocks:
        queries.append(
            (
                "stocks",
                {
                    "pageNum": 1,
                    "pageSize": max(15, limit * 2),
                    "column": column,
                    "tabName": "fulltext",
                    "plate": "",
                    "stock": ";".join(fund_stocks),
                    "searchkey": "",
                    "secid": "",
                    "category": "",
                    "trade": "",
                    "seDate": "",
                    "sortName": "",
                    "sortType": "",
                    "isHLtitle": "false",
                },
            )
        )
    for kw in search_keywords:
        queries.append(
            (
                f"kw:{kw}",
                {
                    "pageNum": 1,
                    "pageSize": max(10, limit),
                    "column": column,
                    "tabName": "fulltext",
                    "plate": "",
                    "stock": "",
                    "searchkey": kw,
                    "secid": "",
                    "category": "",
                    "trade": "",
                    "seDate": "",
                    "sortName": "",
                    "sortType": "",
                    "isHLtitle": "false",
                },
            )
        )
    if not queries:
        queries.append(
            (
                "latest",
                {
                    "pageNum": 1,
                    "pageSize": max(15, limit * 2),
                    "column": column,
                    "tabName": "fulltext",
                    "plate": "",
                    "stock": "",
                    "searchkey": "",
                    "secid": "",
                    "category": "",
                    "trade": "",
                    "seDate": "",
                    "sortName": "",
                    "sortType": "",
                    "isHLtitle": "false",
                },
            )
        )

    headers = {
        "Referer": "http://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }

    by_ann_id: Dict[str, Dict[str, Any]] = {}
    ok_queries = 0
    for qlabel, form in queries:
        resp, err = _request_with_retry("POST", url, timeout=timeout, headers=headers, data=form)
        if err or resp is None:
            errors.append(f"{qlabel}: {err}")
            continue
        try:
            payload = resp.json()
        except Exception as exc:
            errors.append(f"{qlabel}: invalid JSON ({exc})")
            continue
        ok_queries += 1
        for ann in payload.get("announcements") or []:
            ann_id = str(ann.get("announcementId") or "").strip()
            title = _clean_text_inline(ann.get("announcementTitle") or "")
            adjunct = str(ann.get("adjunctUrl") or "").strip().lstrip("/")
            if not ann_id or not title or not adjunct:
                continue
            if not _matches_filters(title, include_kw, exclude_kw):
                continue
            if ann_id not in by_ann_id:
                by_ann_id[ann_id] = {
                    "ann_id": ann_id,
                    "title": title,
                    "sec_code": str(ann.get("secCode") or "").strip(),
                    "sec_name": _clean_text_inline(ann.get("secName") or ""),
                    "org_id": str(ann.get("orgId") or "").strip(),
                    "ann_time": ann.get("announcementTime"),
                    "published_at": _ms_to_iso_utc(ann.get("announcementTime")),
                    "pdf_url": f"https://static.cninfo.com.cn/{adjunct}",
                    "adjunct_type": str(ann.get("adjunctType") or "PDF"),
                    "adjunct_size_kb": ann.get("adjunctSize"),
                    "query_tag": qlabel,
                }

    if ok_queries == 0:
        return [], errors, f"{source_key}: CNINFO requests failed ({'; '.join(errors[:3])})", "UNAVAILABLE"

    ranked = sorted(by_ann_id.values(), key=lambda x: (int(x.get("ann_time") or 0), x["ann_id"]), reverse=True)[:limit]
    if not ranked:
        return [], errors, f"{source_key}: 0 announcements returned after filtering", "ERROR"

    articles: List[CanonicalArticle] = []
    for item in ranked:
        title = item["title"]
        sec_code = item["sec_code"]
        sec_name = item["sec_name"]
        pub_at = item["published_at"]
        pdf_url = item["pdf_url"]
        size_kb = item.get("adjunct_size_kb")
        pdf_excerpt = ""

        if fetch_pdf_text and str(item.get("adjunct_type") or "").upper() == "PDF":
            if not size_kb or int(size_kb) <= 350:
                pdf_excerpt, p_err = _extract_pdf_preview(pdf_url, timeout=timeout)
                if p_err:
                    errors.append(f"{item['ann_id']}: pdf {p_err}")

        size_note = f"（{size_kb} KB）" if size_kb else ""
        header_md = (
            f"# {title}\n\n"
            f"- 基金代码：{sec_code}\n"
            f"- 基金简称：{sec_name}\n"
            f"- 发布时间：{pub_at}\n"
            f"- 官方公告 PDF：[{item['ann_id']}.{item['adjunct_type']}]({pdf_url}){size_note}"
        )
        if pdf_excerpt:
            clean_md = f"{header_md}\n\n---\n\n{pdf_excerpt}"
            plain_text = f"{title}\n基金: {sec_code} {sec_name} | 时间: {pub_at}\n{pdf_excerpt}"
        else:
            clean_md = header_md
            plain_text = f"{title}（基金: {sec_code} {sec_name}，发布时间: {pub_at}，官方PDF: {pdf_url}）"

        articles.append(
            _build_article(
                source_cfg=source_cfg,
                source_key=source_key,
                parser="cninfo_fund",
                title=title,
                canonical_url=pdf_url,
                published_at=pub_at,
                fetched_at=fetched_at,
                author_name=f"{sec_name}({sec_code})" if sec_name else "巨潮资讯网",
                clean_markdown=clean_md,
                plain_text=plain_text,
                assets=[pdf_url],
                related_codes=[sec_code] if sec_code else [],
                extra_meta={
                    "announcement_id": item["ann_id"],
                    "org_id": item["org_id"],
                    "adjunct_type": item["adjunct_type"],
                    "adjunct_size_kb": size_kb,
                    "pdf_url": pdf_url,
                    "query_tag": item["query_tag"],
                    "body_origin": "pdf_excerpt" if pdf_excerpt else "metadata_with_pdf",
                },
            )
        )

    return articles, errors, None, "OK"


# ── Parser 3: 港交所披露易（HKEXnews）公开标题检索接口 ────────────────────────


def _lookup_hkex_stock_id(stock_code: str, timeout: int) -> Tuple[Optional[int], Optional[str]]:
    resp, err = _request_with_retry(
        "GET",
        "https://www1.hkexnews.hk/search/prefix.do",
        timeout=timeout,
        headers={"Referer": "https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh"},
        params={
            "callback": "callback",
            "lang": "ZH",
            "type": "A",
            "name": stock_code.lstrip("0") or stock_code,
            "market": "SEHK",
        },
    )
    if err or resp is None:
        return None, err or "prefix.do failed"
    m = re.search(r"\((\{.*\})\)", resp.text or "", re.S)
    if not m:
        return None, "invalid JSONP response"
    try:
        info = json.loads(m.group(1)).get("stockInfo") or []
    except Exception as exc:
        return None, f"JSON decode error: {exc}"
    norm_target = stock_code.zfill(5)
    for entry in info:
        if str(entry.get("code") or "").zfill(5) == norm_target:
            return int(entry["stockId"]), None
    if info:
        return int(info[0]["stockId"]), None
    return None, f"stockId not found for {stock_code}"


def _fetch_hkex_news(
    source_cfg: Dict[str, Any],
    *,
    timeout: int,
    limit: int,
    fetched_at: str,
) -> Tuple[List[CanonicalArticle], List[str], Optional[str], str]:
    source_key = str(source_cfg.get("source_key") or "hkex_etf_filings")
    url = str(source_cfg.get("url") or "https://www1.hkexnews.hk/search/titleSearchServlet.do").strip()
    lang = str(source_cfg.get("hkex_lang") or "ZH").strip()
    lookback_days = max(7, int(source_cfg.get("lookback_days") or 90))
    pdf_only = bool(source_cfg.get("pdf_only", True))
    row_range = max(20, int(source_cfg.get("row_range") or 40))
    include_kw = [str(k) for k in (source_cfg.get("include_keywords") or []) if str(k).strip()]
    exclude_kw = [str(k) for k in (source_cfg.get("exclude_keywords") or []) if str(k).strip()]

    stock_targets: List[Tuple[str, Optional[int], str]] = []
    for entry in source_cfg.get("stocks") or []:
        if isinstance(entry, dict):
            code = str(entry.get("code") or "").strip().zfill(5)
            sid = int(entry["stock_id"]) if entry.get("stock_id") is not None else None
            name = str(entry.get("name") or "").strip()
            if code:
                stock_targets.append((code, sid, name))
        elif isinstance(entry, str) and entry.strip():
            stock_targets.append((entry.strip().zfill(5), None, ""))
    if not stock_targets:
        return [], [], f"{source_key}: missing stocks list in source_cfg", "ERROR"

    now_cn = datetime.now(_CN_TZ)
    from_date = (now_cn - timedelta(days=lookback_days)).strftime("%Y%m%d")
    to_date = (now_cn + timedelta(days=1)).strftime("%Y%m%d")
    headers = {
        "Referer": "https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }

    errors: List[str] = []
    by_news_id: Dict[str, Dict[str, Any]] = {}
    ok_stocks = 0

    for code, sid, label_name in stock_targets:
        if sid is None:
            sid, l_err = _lookup_hkex_stock_id(code, timeout=timeout)
            if l_err or sid is None:
                errors.append(f"{code}: lookup {l_err}")
                continue
        resp, err = _request_with_retry(
            "GET",
            url,
            timeout=timeout,
            headers=headers,
            params={
                "sortDir": "0",
                "sortByOptions": "DateTime",
                "category": "0",
                "market": "SEHK",
                "stockId": str(sid),
                "documentType": "-1",
                "fromDate": from_date,
                "toDate": to_date,
                "title": "",
                "searchType": "0",
                "t1code": "-2",
                "t2Gcode": "-2",
                "t2code": "-2",
                "rowRange": str(row_range),
                "lang": lang,
            },
        )
        if err or resp is None:
            errors.append(f"{code}: {err}")
            continue
        try:
            outer = resp.json()
            raw_res = outer.get("result")
            rows = json.loads(raw_res) if raw_res and raw_res != "null" else []
        except Exception as exc:
            errors.append(f"{code}: parse error ({exc})")
            continue
        ok_stocks += 1

        for row in rows:
            file_type = str(row.get("FILE_TYPE") or "").upper()
            if pdf_only and file_type != "PDF":
                continue
            news_id = str(row.get("NEWS_ID") or "").strip()
            file_link = str(row.get("FILE_LINK") or "").strip()
            raw_title = _clean_text_inline(row.get("TITLE") or "")
            if not news_id or not file_link or not raw_title:
                continue
            if not _matches_filters(raw_title, include_kw, exclude_kw):
                continue

            stock_codes = [c.strip() for c in _clean_text_inline(row.get("STOCK_CODE") or "").split() if c.strip()]
            if code not in stock_codes:
                stock_codes.insert(0, code)
            stock_name = _clean_text_inline(row.get("STOCK_NAME") or "") or label_name or code
            long_text = _clean_text_inline(row.get("LONG_TEXT") or row.get("SHORT_TEXT") or "")
            pub_iso = _parse_hkex_datetime(str(row.get("DATE_TIME") or ""))
            full_url = urljoin("https://www1.hkexnews.hk", file_link)
            display_title = f"[{code} {label_name or stock_name.split()[0]}] {raw_title}"

            if news_id not in by_news_id:
                by_news_id[news_id] = {
                    "news_id": news_id,
                    "title": display_title,
                    "raw_title": raw_title,
                    "stock_codes": stock_codes,
                    "stock_name": stock_name,
                    "category": long_text,
                    "file_type": file_type,
                    "file_info": str(row.get("FILE_INFO") or "").strip(),
                    "published_at": pub_iso,
                    "file_url": full_url,
                }

    if ok_stocks == 0:
        return [], errors, f"{source_key}: HKEXnews queries failed ({'; '.join(errors[:3])})", "UNAVAILABLE"

    ranked = sorted(by_news_id.values(), key=lambda x: (x["published_at"], x["news_id"]), reverse=True)[:limit]
    if not ranked:
        return [], errors, f"{source_key}: 0 filings matched in lookback window", "ERROR"

    articles: List[CanonicalArticle] = []
    for item in ranked:
        title = item["title"]
        file_url = item["file_url"]
        size_note = f"（{item['file_info']}）" if item["file_info"] else ""
        clean_md = (
            f"# {title}\n\n"
            f"- 港股代码：{', '.join(item['stock_codes'])}\n"
            f"- 证券名称：{item['stock_name']}\n"
            f"- 公告分类：{item['category'] or '官方披露'}\n"
            f"- 发布时间：{item['published_at']}\n"
            f"- 官方文件：[{item['raw_title']}.{item['file_type'].lower()}]({file_url}){size_note}"
        )
        plain_text = (
            f"{title}\n分类: {item['category']} | 发布时间: {item['published_at']} | 官方文件: {file_url}"
        )
        articles.append(
            _build_article(
                source_cfg=source_cfg,
                source_key=source_key,
                parser="hkex_news",
                title=title,
                canonical_url=file_url,
                published_at=item["published_at"],
                fetched_at=fetched_at,
                author_name=f"港交所披露易 / {item['stock_name']}",
                clean_markdown=clean_md,
                plain_text=plain_text,
                assets=[file_url],
                related_codes=item["stock_codes"],
                extra_meta={
                    "news_id": item["news_id"],
                    "category": item["category"],
                    "file_type": item["file_type"],
                    "file_info": item["file_info"],
                    "pdf_url": file_url,
                    "body_origin": "metadata_with_pdf",
                },
            )
        )

    return articles, errors, None, "OK"


# ── Parser 4: 中国人民银行公开市场业务 / 货币政策新闻 HTML ────────────────────


def _fetch_pbc_html(
    source_cfg: Dict[str, Any],
    *,
    timeout: int,
    limit: int,
    fetched_at: str,
) -> Tuple[List[CanonicalArticle], List[str], Optional[str], str]:
    source_key = str(source_cfg.get("source_key") or "pbc_html")
    url = str(source_cfg.get("url") or "").strip()
    if not url:
        return [], [], f"{source_key}: missing url", "UNAVAILABLE"

    link_pattern = re.compile(str(source_cfg.get("link_pattern") or r"/\d{12,}/index\.html$"))
    fetch_detail = bool(source_cfg.get("fetch_detail", True))
    include_kw = [str(k) for k in (source_cfg.get("include_keywords") or []) if str(k).strip()]
    exclude_kw = [str(k) for k in (source_cfg.get("exclude_keywords") or []) if str(k).strip()]

    resp, err = _request_with_retry(
        "GET",
        url,
        timeout=timeout,
        headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
    )
    if err or resp is None:
        return [], [], f"{source_key}: list page failed ({err})", "UNAVAILABLE"

    resp.encoding = "utf-8"
    soup = BeautifulSoup(resp.text, "lxml")

    candidates: List[Dict[str, str]] = []
    seen_urls = set()
    for a in soup.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if not link_pattern.search(href):
            continue
        title = _clean_text_inline(a.get("title") or a.get_text(" ", strip=True))
        if not title or len(title) < 4:
            continue
        if not _matches_filters(title, include_kw, exclude_kw):
            continue
        full_url = _strip_fragment(urljoin(url, href))
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        pub_date = ""
        parent = a.parent
        for _ in range(3):
            if parent is None:
                break
            m_date = re.search(r"(20\d{2}-\d{2}-\d{2})", parent.get_text(" ", strip=True))
            if m_date:
                pub_date = m_date.group(1)
                break
            parent = parent.parent
        if not pub_date:
            m_ts = re.search(r"/(20\d{2})(\d{2})(\d{2})\d+/", full_url)
            if m_ts:
                pub_date = f"{m_ts.group(1)}-{m_ts.group(2)}-{m_ts.group(3)}"

        candidates.append({"title": title, "url": full_url, "published_at": pub_date})

    if not candidates:
        return [], [], f"{source_key}: 0 announcements parsed from PBC list HTML", "ERROR"

    articles: List[CanonicalArticle] = []
    errors: List[str] = []
    for item in candidates[:limit]:
        title = item["title"]
        detail_url = item["url"]
        pub_date = item["published_at"]
        clean_md = ""
        plain_text = ""
        assets: List[str] = []

        if fetch_detail:
            dresp, derr = _request_with_retry(
                "GET",
                detail_url,
                timeout=timeout,
                headers={"Referer": url, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
            )
            if derr or dresp is None:
                errors.append(f"{detail_url}: {derr}")
            else:
                dresp.encoding = "utf-8"
                dsoup = BeautifulSoup(dresp.text, "lxml")
                zoom = dsoup.select_one("#zoom") or dsoup.select_one(".content")
                body_html = str(zoom) if zoom is not None else _extract_main_html(dresp.text)
                clean_md, plain_text, _ = _html_to_markdown_and_text(body_html)
                if zoom is not None:
                    for link in zoom.find_all("a", href=True):
                        lh = str(link.get("href") or "").strip()
                        if lh.lower().endswith((".pdf", ".doc", ".docx", ".xls", ".xlsx")):
                            assets.append(_strip_fragment(urljoin(detail_url, lh)))

        if not plain_text:
            clean_md = f"# {title}\n\n- 发布日期：{pub_date}\n- 原文链接：[{detail_url}]({detail_url})"
            plain_text = f"{title}（发布日期：{pub_date}）"

        articles.append(
            _build_article(
                source_cfg=source_cfg,
                source_key=source_key,
                parser="pbc_html",
                title=title,
                canonical_url=detail_url,
                published_at=pub_date,
                fetched_at=fetched_at,
                author_name=str(source_cfg.get("name") or "中国人民银行"),
                clean_markdown=clean_md,
                plain_text=plain_text,
                assets=assets,
                extra_meta={
                    "list_url": url,
                    "body_origin": "pbc_zoom_html" if len(plain_text) > len(title) + 20 else "list_metadata",
                },
            )
        )

    return articles, errors, None, "OK"


# ── Parser 5: 中国货币网（ChinaMoney）重点关注与 LPR/债市公告 HTML ────────────


def _fetch_chinamoney_html(
    source_cfg: Dict[str, Any],
    *,
    timeout: int,
    limit: int,
    fetched_at: str,
) -> Tuple[List[CanonicalArticle], List[str], Optional[str], str]:
    source_key = str(source_cfg.get("source_key") or "chinamoney_notices")
    url = str(source_cfg.get("url") or "https://www.chinamoney.com.cn/chinese/rdgz/").strip()
    fetch_detail = bool(source_cfg.get("fetch_detail", True))
    include_kw = [str(k) for k in (source_cfg.get("include_keywords") or []) if str(k).strip()]
    exclude_kw = [str(k) for k in (source_cfg.get("exclude_keywords") or []) if str(k).strip()]

    resp, err = _request_with_retry(
        "GET",
        url,
        timeout=timeout,
        headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
    )
    if err or resp is None:
        return [], [], f"{source_key}: list page failed ({err})", "UNAVAILABLE"

    resp.encoding = "utf-8"
    soup = BeautifulSoup(resp.text, "lxml")

    candidates: List[Dict[str, str]] = []
    seen_urls = set()
    for li in soup.select("#hp-rdgz-list li, li.li-item, li"):
        a = li.find("a", href=True)
        if a is None:
            continue
        href = str(a.get("href") or "").strip()
        if not href or href.startswith("javascript"):
            continue
        title = _clean_text_inline(a.get("title") or a.get_text(" ", strip=True))
        if not title or len(title) < 4:
            continue
        if not _matches_filters(title, include_kw, exclude_kw):
            continue
        full_url = _strip_fragment(urljoin(url, href))
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        m_date = re.search(r"(20\d{2}-\d{2}-\d{2})", li.get_text(" ", strip=True))
        pub_date = m_date.group(1) if m_date else ""
        if not pub_date:
            m_u = re.search(r"/(20\d{2})(\d{2})(\d{2})/", full_url)
            if m_u:
                pub_date = f"{m_u.group(1)}-{m_u.group(2)}-{m_u.group(3)}"
        candidates.append({"title": title, "url": full_url, "published_at": pub_date})

    if not candidates:
        return [], [], f"{source_key}: 0 announcements parsed from ChinaMoney HTML", "ERROR"

    articles: List[CanonicalArticle] = []
    errors: List[str] = []
    for item in candidates[:limit]:
        title = item["title"]
        detail_url = item["url"]
        pub_date = item["published_at"]
        clean_md = ""
        plain_text = ""
        assets: List[str] = []

        if fetch_detail:
            dresp, derr = _request_with_retry(
                "GET",
                detail_url,
                timeout=timeout,
                headers={"Referer": url, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
            )
            if derr or dresp is None:
                errors.append(f"{detail_url}: {derr}")
            else:
                dresp.encoding = "utf-8"
                dsoup = BeautifulSoup(dresp.text, "lxml")
                node = (
                    dsoup.select_one(".article-a-content")
                    or dsoup.select_one(".article-a-body")
                    or dsoup.select_one(".article-a")
                )
                body_html = str(node) if node is not None else _extract_main_html(dresp.text)
                clean_md, plain_text, _ = _html_to_markdown_and_text(body_html)
                if node is not None:
                    for link in node.find_all("a", href=True):
                        lh = str(link.get("href") or "").strip()
                        if lh.lower().endswith((".pdf", ".doc", ".docx", ".xls", ".xlsx")):
                            assets.append(_strip_fragment(urljoin(detail_url, lh)))

        if not plain_text:
            clean_md = f"# {title}\n\n- 发布日期：{pub_date}\n- 原文链接：[{detail_url}]({detail_url})"
            plain_text = f"{title}（发布日期：{pub_date}）"

        articles.append(
            _build_article(
                source_cfg=source_cfg,
                source_key=source_key,
                parser="chinamoney_html",
                title=title,
                canonical_url=detail_url,
                published_at=pub_date,
                fetched_at=fetched_at,
                author_name=str(source_cfg.get("name") or "中国货币网"),
                clean_markdown=clean_md,
                plain_text=plain_text,
                assets=assets,
                extra_meta={
                    "list_url": url,
                    "body_origin": "chinamoney_article_html" if len(plain_text) > len(title) + 20 else "list_metadata",
                },
            )
        )

    return articles, errors, None, "OK"


# ── Parser 6: 中证指数官网公告列表 + 详情 JSON 接口（R-003 解决） ─────────────


def _fetch_csindex_json(
    source_cfg: Dict[str, Any],
    *,
    timeout: int,
    limit: int,
    fetched_at: str,
) -> Tuple[List[CanonicalArticle], List[str], Optional[str], str]:
    source_key = str(source_cfg.get("source_key") or "csindex_announce")
    url = str(
        source_cfg.get("url") or "https://www.csindex.com.cn/csindex-home/announcement/queryAnnouncementByVo"
    ).strip()
    detail_base = str(
        source_cfg.get("detail_url") or "https://www.csindex.com.cn/csindex-home/announcement/queryAnnouncementById"
    ).strip()
    fetch_detail = bool(source_cfg.get("fetch_detail", True))
    notice_type_filter = str(source_cfg.get("notice_type") or "").strip().lower()
    include_kw = [str(k) for k in (source_cfg.get("include_keywords") or []) if str(k).strip()]
    exclude_kw = [str(k) for k in (source_cfg.get("exclude_keywords") or []) if str(k).strip()]

    fetch_rows = max(limit * 2, 20)
    headers = {
        "Referer": "https://www.csindex.com.cn/",
        "Content-Type": "application/json;charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
    }
    resp, err = _request_with_retry(
        "POST",
        url,
        timeout=timeout,
        headers=headers,
        json_body={"page": {"page": 1, "rows": fetch_rows}},
    )
    if err or resp is None:
        return [], [], f"{source_key}: CSIndex list request failed ({err})", "UNAVAILABLE"

    try:
        payload = resp.json()
    except Exception as exc:
        return [], [], f"{source_key}: CSIndex invalid JSON ({exc})", "ERROR"

    if str(payload.get("code") or "") != "200":
        return (
            [],
            [],
            f"{source_key}: CSIndex API error code={payload.get('code')} msg={payload.get('msg')}",
            "ERROR",
        )

    rows = payload.get("data") or []
    filtered: List[Dict[str, Any]] = []
    for row in rows:
        ann_id = row.get("id")
        title = _clean_text_inline(row.get("title") or "")
        if not ann_id or not title:
            continue
        if notice_type_filter and str(row.get("noticeType") or "").strip().lower() != notice_type_filter:
            continue
        if not _matches_filters(title, include_kw, exclude_kw):
            continue
        filtered.append(row)
        if len(filtered) >= limit:
            break

    if not filtered:
        return [], [], f"{source_key}: 0 CSIndex announcements matched", "ERROR"

    articles: List[CanonicalArticle] = []
    errors: List[str] = []
    for row in filtered:
        ann_id = str(row["id"]).strip()
        title = _clean_text_inline(row.get("title") or "")
        pub_date = str(row.get("publishDate") or "").strip()
        theme = _clean_text_inline(row.get("theme") or "")
        notice_type = str(row.get("noticeType") or "").strip()
        # 使用不含 fragment 的详情 API URL 作为 canonical_url，避免 #/about/newsDetail 被 L1 去重截断碰撞
        canon_url = f"{detail_base}?id={ann_id}"
        web_url = f"https://www.csindex.com.cn/#/about/newsDetail?id={ann_id}"

        body_md = ""
        plain_text = ""
        assets: List[str] = []
        enclosure_lines: List[str] = []

        if fetch_detail:
            dresp, derr = _request_with_retry(
                "GET",
                detail_base,
                timeout=timeout,
                headers={"Referer": "https://www.csindex.com.cn/", "Accept": "application/json"},
                params={"id": ann_id},
            )
            if derr or dresp is None:
                errors.append(f"{ann_id}: detail {derr}")
            else:
                try:
                    ddata = (dresp.json() or {}).get("data") or {}
                    content_html = str(ddata.get("content") or "").strip()
                    if content_html:
                        body_md, plain_text, _ = _html_to_markdown_and_text(content_html)
                    for enc in ddata.get("enclosureList") or []:
                        furl = str(enc.get("fileUrl") or "").strip()
                        fname = _clean_text_inline(enc.get("fileName") or "附件")
                        if furl.startswith(("http://", "https://")):
                            assets.append(furl)
                            enclosure_lines.append(f"- [{fname}]({furl})")
                except Exception as exc:
                    errors.append(f"{ann_id}: detail parse {exc}")

        header_md = (
            f"# {title}\n\n"
            f"- 公告主题：{theme or notice_type or '指数公告'}\n"
            f"- 发布日期：{pub_date}\n"
            f"- 官网链接：[{web_url}]({web_url})"
        )
        parts_md = [header_md]
        if body_md:
            parts_md.append(body_md)
        if enclosure_lines:
            parts_md.append("## 官方附件\n\n" + "\n".join(enclosure_lines))
        clean_md = "\n\n".join(parts_md).strip()
        if not plain_text:
            plain_text = f"{title}（主题：{theme}，发布日期：{pub_date}）"
        elif enclosure_lines:
            plain_text = f"{plain_text}\n附件数: {len(enclosure_lines)}"

        articles.append(
            _build_article(
                source_cfg=source_cfg,
                source_key=source_key,
                parser="csindex_json",
                title=title,
                canonical_url=canon_url,
                published_at=pub_date,
                fetched_at=fetched_at,
                author_name="中证指数有限公司",
                clean_markdown=clean_md,
                plain_text=plain_text,
                assets=assets,
                extra_meta={
                    "announcement_id": ann_id,
                    "theme": theme,
                    "notice_type": notice_type,
                    "web_url": web_url,
                    "enclosure_count": len(assets),
                    "body_origin": "csindex_detail_html" if body_md else "list_metadata",
                },
            )
        )

    return articles, errors, None, "OK"


_PARSER_REGISTRY = {
    "eastmoney_fund": _fetch_eastmoney_fund,
    "cninfo_fund": _fetch_cninfo_fund,
    "hkex_news": _fetch_hkex_news,
    "pbc_html": _fetch_pbc_html,
    "chinamoney_html": _fetch_chinamoney_html,
    "csindex_json": _fetch_csindex_json,
}


def fetch_official_filings(
    source_cfg: Dict[str, Any],
    timeout: int = 12,
    max_items: int = 10,
) -> DataResult:
    """采集单个 L0 官方公告/披露信源，返回统一 `DataResult`。

    Payload 字段：
    - `status`: `"OK"` / `"ERROR"` / `"UNAVAILABLE"`
    - `source_key`: 信源标识
    - `parser`: 实际使用的解析器名
    - `articles`: `List[CanonicalArticle]`
    - `count`: 成功采集到的公告篇数
    - `errors`: 单条详情抓取告警列表
    """
    if not isinstance(source_cfg, dict):
        return DataResult.failed(
            error="official_filing: source_cfg must be a dict",
            source="unknown_official_filing",
            payload={
                "status": "ERROR",
                "source_key": "unknown_official_filing",
                "parser": "",
                "articles": [],
                "count": 0,
                "errors": [],
            },
        )

    source_key = str(source_cfg.get("source_key") or "unknown_official_filing")
    parser = str(source_cfg.get("parser") or "").strip().lower()
    handler = _PARSER_REGISTRY.get(parser)
    if handler is None:
        return DataResult.failed(
            error=f"{source_key}: unsupported or missing parser={parser!r}",
            source=source_key,
            payload={
                "status": "ERROR",
                "source_key": source_key,
                "parser": parser,
                "articles": [],
                "count": 0,
                "errors": [],
            },
        )

    cfg_max = source_cfg.get("max_items")
    if cfg_max is not None and max_items is not None:
        limit = min(int(cfg_max), int(max_items))
    else:
        limit = int(max_items if max_items is not None else (cfg_max or 10))
    limit = max(1, limit)
    req_timeout = max(3, int(timeout or 12))
    fetched_at = utc_now_iso()

    try:
        articles, item_errors, fatal_error, status = handler(
            source_cfg,
            timeout=req_timeout,
            limit=limit,
            fetched_at=fetched_at,
        )
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(
            error=f"{source_key}: unhandled parser error ({type(exc).__name__}: {exc})",
            source=source_key,
            payload={
                "status": "ERROR",
                "source_key": source_key,
                "parser": parser,
                "articles": [],
                "count": 0,
                "errors": [f"{type(exc).__name__}: {exc}"],
            },
        )

    if fatal_error or not articles:
        fail_status = status if status in ("ERROR", "UNAVAILABLE") else "ERROR"
        return DataResult.failed(
            error=fatal_error or f"{source_key}: 0 official filings collected",
            source=source_key,
            payload={
                "status": fail_status,
                "source_key": source_key,
                "parser": parser,
                "articles": [],
                "count": 0,
                "errors": item_errors,
            },
        )

    latest_date = max((a.published_at[:10] for a in articles if len(a.published_at) >= 10), default=None)
    return DataResult.ok(
        payload={
            "status": "OK",
            "source_key": source_key,
            "parser": parser,
            "articles": articles,
            "count": len(articles),
            "errors": item_errors,
        },
        source=source_key,
        data_date=latest_date,
    )
