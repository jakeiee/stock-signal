"""三级内容去重模块（L1 规范 URL / L2 清洗文本 SHA-256 / L3 纯 Python 64-bit SimHash）。

纯标准库实现，不依赖第三方 `simhash` 扩展包。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from typing import Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from data_access.content.models import CanonicalArticle, count_words, detect_language

DEFAULT_SIMHASH_THRESHOLD = 3
DEFAULT_NEAR_DUP_WINDOW_DAYS = 14

TRACKING_QUERY_KEYS = frozenset(
    {
        "ref",
        "referer",
        "referrer",
        "spm",
        "chksm",
        "scene",
        "poc_token",
        "from",
        "isappinstalled",
        "nsukey",
        "subscene",
        "clicktime",
        "enterid",
        "fbclid",
        "gclid",
        "yclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "si",
        "share_token",
        "mpshare",
        "srcid",
        "sharer_sharetime",
        "sharer_shareid",
        "exportkey",
        "pass_ticket",
        "wx_header",
        "ascene",
        "devicetype",
        "version",
        "lang",
        "nettype",
        "abtest_cookie",
    }
)

_DISCLAIMER_LINE_PATTERNS = (
    re.compile(r"^\s*(?:风险提示|免责声明|特别声明|版权声明)\s*[:：]?.*$"),
    re.compile(r"^.*(?:不构成(?:任何)?投资建议|仅供参考[，,]?不构成投资|投资有风险[，,]?入市需谨慎).*$"),
    re.compile(r"^.*(?:点击阅读原文|长按(?:识别)?二维码|欢迎(?:点赞|转发|在看|分享)|关注公众号).*$"),
    re.compile(r"^\s*(?:disclaimer|important\s+information|disclosure)\s*[:\-]?.*$", re.IGNORECASE),
    re.compile(
        r"^.*(?:past\s+performance\s+is\s+not\s+(?:necessarily\s+)?indicative|not\s+investment\s+advice|for\s+informational\s+purposes\s+only|all\s+rights\s+reserved).*$",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*copyright\s*(?:©|\(c\))?.*$", re.IGNORECASE),
)

_TRAILING_BOILERPLATE_RE = re.compile(
    r"(?:[\s。！？!?.]*(?:风险提示|免责声明|特别声明)\s*[:：].*$|"
    r"[\s。！？!?.]*(?:点击阅读原文|长按(?:识别)?二维码|欢迎(?:点赞|转发|在看|分享)|关注公众号)[^。\n]*$)"
)

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_EN_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")


# ── L1: 规范 URL 去重 ────────────────────────────────────────────────────────


def canonicalize_url(url: str) -> str:
    """规范化 URL：scheme/host 小写、去默认端口、剥离跟踪参数、参数排序、去末尾斜杠与 fragment。"""
    raw = (url or "").strip()
    if not raw:
        return ""

    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    if not scheme and raw.startswith("//"):
        parts = urlsplit("https:" + raw)
        scheme = "https"

    hostname = (parts.hostname or "").lower()
    port = parts.port
    if hostname:
        if (scheme == "http" and port == 80) or (scheme == "https" and port == 443) or port is None:
            netloc = hostname
        else:
            netloc = f"{hostname}:{port}"
        if parts.username:
            auth = parts.username
            if parts.password:
                auth = f"{auth}:{parts.password}"
            netloc = f"{auth}@{netloc}"
    else:
        netloc = parts.netloc.lower()

    path = re.sub(r"/{2,}", "/", parts.path or "")
    if path.endswith("/") and path != "/":
        path = path.rstrip("/")
    elif path == "/":
        path = ""

    kept_params: List[Tuple[str, str]] = []
    for k, v in parse_qsl(parts.query, keep_blank_values=False):
        kl = k.strip().lower()
        if not kl or kl.startswith("utm_") or kl in TRACKING_QUERY_KEYS:
            continue
        kept_params.append((k, v))
    kept_params.sort(key=lambda pair: (pair[0].lower(), pair[1]))
    query = urlencode(kept_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def compute_url_hash(url: str) -> str:
    """基于规范 URL 计算 SHA-256 哈希。"""
    canon = canonicalize_url(url)
    if not canon:
        return ""
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


# ── L2: 文本哈希去重 ─────────────────────────────────────────────────────────


def strip_boilerplate_footers(text: str) -> str:
    """去除 Markdown 图片标记及常见免责声明/页脚套话行（避免误删长正文段落）。"""
    if not text:
        return ""
    cleaned = _MD_IMAGE_RE.sub(" ", text)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    lines: List[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if len(line) <= 180 and any(pat.match(line) for pat in _DISCLAIMER_LINE_PATTERNS):
            continue
        trimmed = _TRAILING_BOILERPLATE_RE.sub("", line).strip()
        if trimmed:
            lines.append(trimmed)
    result = "\n".join(lines)
    return result if result else cleaned.strip()


def normalize_text_for_hash(text: str) -> str:
    """去页脚、NFKC 归一化、转小写、去除所有空白与标点/符号。"""
    stripped = strip_boilerplate_footers(text)
    if not stripped:
        return ""
    nfkc = unicodedata.normalize("NFKC", stripped).lower()
    chars: List[str] = []
    for ch in nfkc:
        cat = unicodedata.category(ch)
        if cat[0] in ("Z", "P", "S", "C"):
            continue
        chars.append(ch)
    return "".join(chars)


def compute_content_sha256(text: str) -> str:
    """计算 L2 清洗后正文 SHA-256。"""
    norm = normalize_text_for_hash(text)
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


# ── L3: 纯 Python 64-bit SimHash 近似去重 ────────────────────────────────────


def tokenize_mixed(text: str) -> List[str]:
    """中英文混合分词：中文连续串切 2-gram（单字保留）+ 英文/数字 token（长度>=2）。"""
    cleaned = strip_boilerplate_footers(text)
    if not cleaned:
        return []
    nfkc = unicodedata.normalize("NFKC", cleaned).lower()
    tokens: List[str] = []

    for run in _CJK_RUN_RE.findall(nfkc):
        n = len(run)
        if n == 1:
            tokens.append(run)
        else:
            for i in range(n - 1):
                tokens.append(run[i : i + 2])

    tokens.extend(_EN_TOKEN_RE.findall(nfkc))
    return tokens


def _token_hash_64(token: str) -> int:
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=False)


def compute_simhash_64(text: str) -> str:
    """计算 64-bit SimHash，返回 16 位小写十六进制字符串（空文本返回空串）。"""
    tokens = tokenize_mixed(text)
    if not tokens:
        return ""

    weights = Counter(tokens)
    acc = [0] * 64
    for tok, w in weights.items():
        h = _token_hash_64(tok)
        for bit in range(64):
            if (h >> bit) & 1:
                acc[bit] += w
            else:
                acc[bit] -= w

    fingerprint = 0
    for bit in range(64):
        if acc[bit] >= 0:
            fingerprint |= 1 << bit
    return f"{fingerprint:016x}"


def hamming_distance_64(simhash_a: str, simhash_b: str) -> int:
    """计算两个 16 位十六进制 64-bit SimHash 的汉明距离；非法/空值返回 64。"""
    if not simhash_a or not simhash_b:
        return 64
    try:
        xor_val = int(simhash_a, 16) ^ int(simhash_b, 16)
    except ValueError:
        return 64
    if hasattr(int, "bit_count"):
        return xor_val.bit_count()
    return bin(xor_val).count("1")


def is_near_duplicate(
    simhash_a: str,
    simhash_b: str,
    threshold: int = DEFAULT_SIMHASH_THRESHOLD,
) -> bool:
    """判定两篇文本是否在 SimHash 汉明距离阈值内近重复（默认 <= 3）。"""
    if not simhash_a or not simhash_b:
        return False
    return hamming_distance_64(simhash_a, simhash_b) <= threshold


def find_nearest_simhash(
    target_simhash: str,
    candidates: Iterable[Tuple[str, str]],
    threshold: int = DEFAULT_SIMHASH_THRESHOLD,
    exclude_article_id: Optional[str] = None,
) -> Optional[Tuple[str, int]]:
    """在候选 `(article_id, simhash_64)` 序列中查找最近邻近重复文章。"""
    if not target_simhash:
        return None
    best: Optional[Tuple[str, int]] = None
    for cand_id, cand_hash in candidates:
        if exclude_article_id and cand_id == exclude_article_id:
            continue
        if not cand_hash:
            continue
        dist = hamming_distance_64(target_simhash, cand_hash)
        if dist <= threshold and (best is None or dist < best[1]):
            best = (cand_id, dist)
    return best


def generate_article_id(
    source_key: str,
    canonical_url: str = "",
    title: str = "",
    published_at: str = "",
    content_sha256: str = "",
) -> str:
    """生成稳定、可读、文件系统安全的 `article_id`。"""
    prefix = re.sub(r"[^a-zA-Z0-9_-]+", "_", (source_key or "src").strip()).strip("_")[:24] or "src"
    seed = canonical_url or f"{source_key}|{title}|{published_at}|{content_sha256}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def enrich_article_fingerprints(article: CanonicalArticle) -> CanonicalArticle:
    """补齐文章的规范 URL、L1/L2/L3 指纹、词数、语言与确定性 `article_id`。"""
    if article.canonical_url:
        article.canonical_url = canonicalize_url(article.canonical_url)
    if article.canonical_url and not article.url_hash:
        article.url_hash = compute_url_hash(article.canonical_url)

    body_text = article.plain_text or article.clean_markdown or article.title
    if body_text:
        if not article.content_sha256:
            article.content_sha256 = compute_content_sha256(body_text)
        if not article.simhash_64:
            article.simhash_64 = compute_simhash_64(body_text)
        if article.word_count <= 0:
            article.word_count = count_words(body_text)
        if not article.language:
            article.language = detect_language(body_text)

    if not article.article_id:
        article.article_id = generate_article_id(
            source_key=article.source_key,
            canonical_url=article.canonical_url,
            title=article.title,
            published_at=article.published_at,
            content_sha256=article.content_sha256,
        )
    return article
