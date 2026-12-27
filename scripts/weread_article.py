#!/usr/bin/env python3
"""把微信公众号文章链接抓取为 Markdown 原文文件（含正文图片本地化）。

配合 weread_fetch.py 使用：cover 返回 reviewId → mp.weixin.qq.com 短链
→ 本脚本抓正文 + 下载图片 → outputs/<公众号>_<标题>_原文.md
                            outputs/assets/<同名>/img_NN.png

用法：
  python3 scripts/weread_article.py <文章URL>
  python3 scripts/weread_article.py <文章URL> --mp 葫芦军师
  python3 scripts/weread_article.py --latest 养心解盘   # 抓 data/weread_articles.json 里该号最新篇
  python3 scripts/weread_article.py <文章URL> --no-images  # 只存纯文本
"""
import argparse
import json
import os
import re
import sys
import time
from html import unescape

import requests

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import DATA_DIR, OUTPUTS_DIR, PROJECT_ROOT

ROOT = str(PROJECT_ROOT)
OUT_DIR = str(OUTPUTS_DIR)
ARTICLES = str(DATA_DIR / "weread_articles.json")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

BLOCK = {"p", "section", "div", "h1", "h2", "h3", "h4", "h5", "h6",
         "li", "blockquote", "table", "tr", "ul", "ol", "hr"}
SKIP = {"script", "style"}
PREFIX = {"h1": "## ", "h2": "## ", "h3": "## ", "h4": "## ",
          "h5": "## ", "h6": "## ", "li": "- ", "blockquote": "> "}
EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg",
       "image/gif": ".gif", "image/webp": ".webp", "image/svg+xml": ".svg",
       "image/bmp": ".bmp"}


def _bs4():
    try:
        from bs4 import BeautifulSoup, NavigableString, Tag
        return BeautifulSoup, NavigableString, Tag
    except ImportError:
        import subprocess
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "beautifulsoup4"],
                       check=False)
        from bs4 import BeautifulSoup, NavigableString, Tag
        return BeautifulSoup, NavigableString, Tag


def _var(html, name):
    m = re.search(rf'var\s+{re.escape(name)}\s*=\s*["\']([^"\']*)["\']', html)
    return unescape(m.group(1)).strip() if m else ""


def extract_items(node, NavigableString, Tag):
    """按 DOM 文档顺序抽取文本段落与图片，避免嵌套 section 造成重复。"""
    items = []          # ("text", str) | ("img", url, alt)
    buf = []
    prefix = [""]

    def flush():
        txt = re.sub(r"\s+", " ", " ".join(buf)).strip()
        if txt:
            items.append(("text", prefix[0] + txt))
        buf.clear()

    def walk(el):
        for ch in el.children:
            if isinstance(ch, NavigableString):
                s = str(ch).strip()
                if s:
                    buf.append(s)
            elif isinstance(ch, Tag):
                name = (ch.name or "").lower()
                if name in SKIP:
                    continue
                if name == "img":
                    flush()
                    src = ch.get("data-src") or ch.get("src") or ""
                    src = unescape(src).strip()
                    if src.startswith("http"):
                        items.append(("img", src, ch.get("alt") or ""))
                elif name in ("br", "hr"):
                    flush()
                elif name in BLOCK:
                    flush()
                    old = prefix[0]
                    prefix[0] = PREFIX.get(name, "")
                    walk(ch)
                    flush()
                    prefix[0] = old
                else:
                    walk(ch)

    walk(node)
    flush()

    # 清掉相邻重复段落
    clean = []
    for it in items:
        if it[0] == "text" and clean and clean[-1][0] == "text" and clean[-1][1] == it[1]:
            continue
        clean.append(it)
    return clean


def download_images(items, stem, enabled=True):
    """下载图片到本地 assets 目录，返回 {url: 相对路径或远程URL} 与统计。"""
    asset_dir = os.path.join(OUT_DIR, "assets", stem)
    mapping, ok, fail = {}, 0, 0
    imgs = [it for it in items if it[0] == "img"]
    if imgs and enabled:
        os.makedirs(asset_dir, exist_ok=True)
    for i, it in enumerate(imgs, 1):
        url = it[1]
        if url in mapping:
            continue
        if not enabled:
            mapping[url] = url
            continue
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=25)
            ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            ext = EXT.get(ct)
            if not ext:
                m = re.search(r"wx_fmt=([a-zA-Z0-9]+)", url)
                ext = "." + (m.group(1) if m else "png")
                if ext == ".jpeg":
                    ext = ".jpg"
            if r.status_code == 200 and len(r.content) > 100:
                fn = f"img_{i:02d}{ext}"
                with open(os.path.join(asset_dir, fn), "wb") as f:
                    f.write(r.content)
                mapping[url] = f"assets/{stem}/{fn}"
                ok += 1
            else:
                raise RuntimeError(f"HTTP {r.status_code} / {len(r.content)} bytes")
        except Exception as e:
            mapping[url] = url          # 失败时至少保留远程链接
            fail += 1
            print(f"    [warn] 图片 {i} 下载失败，保留远程链接: {e}")
    return mapping, ok, fail


def fetch(url):
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                     timeout=30)
    r.encoding = "utf-8"
    html = r.text
    BeautifulSoup, NavigableString, Tag = _bs4()
    soup = BeautifulSoup(html, "html.parser")

    title = _var(html, "msg_title") or _var(html, "title")
    if not title and soup.find(id="activity-name"):
        title = soup.find(id="activity-name").get_text(strip=True)
    # 公众号显示名优先级：#js_name DOM > nick_name 变量 > nickname > user_name(gh_ 技术ID)
    # 实测 mp.weixin 页面里真实昵称在 nick_name / #js_name，user_name 是 gh_xxx 不能当文件名。
    mp = ""
    if soup.find(id="js_name"):
        mp = soup.find(id="js_name").get_text(strip=True)
    if not mp:
        mp = (_var(html, "nick_name") or _var(html, "nickname")
              or _var(html, "author") or "")
    if not mp or mp.startswith("gh_"):
        gh_map = {"gh_f46870445531": "养心解盘", "gh_0e10bfa37198": "葫芦军师"}
        mp = gh_map.get(mp, "") or _var(html, "user_name") or mp

    ct = _var(html, "ct")
    published = ""
    if ct.isdigit():
        published = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ct)))
    else:
        published = _var(html, "publish_time") or ct

    # 微信有多种页面模板：
    #   A. 常规文章：正文在 <div id="js_content">
    #   B. 分享/转载卡片页：#js_content 是空的原创面板占位，真实正文在
    #      <script id="content_tpl" type="text/html"> 里（HTML 原文，未渲染）
    # 先走 A，取不到内容再回退 B，否则会把正常文章误判为「正文为空」。
    node = soup.find(id="js_content")
    items = extract_items(node, NavigableString, Tag) if node is not None else []
    if not items:
        tpl = soup.find(id="content_tpl")
        if tpl is not None:
            inner = BeautifulSoup(tpl.string or tpl.get_text(), "html.parser")
            items = extract_items(inner, NavigableString, Tag)
    if not items:
        raise RuntimeError(f"正文为空（#js_content={'有' if node is not None else '无'} "
                           f"#content_tpl={'有' if soup.find(id='content_tpl') is not None else '无'}；"
                           f"页面可能被风控/需验证）")
    return {"title": title or "未命名", "mp": mp, "published": published,
            "url": url, "items": items}


def safe(s):
    return re.sub(r'[/\\:*?"<>|\n\r\t]', "_", str(s)).strip()[:60]


def save(art, mp_override="", with_images=True):
    mp = mp_override or art["mp"] or "公众号"
    stem = f"{safe(mp)}_{safe(art['title'])}"
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"{stem}_原文.md")

    items = art.get("items") or [("text", art.get("body", ""))]
    mapping, ok, fail = download_images(items, stem, enabled=with_images)
    parts, n_img = [], 0
    for it in items:
        if it[0] == "text":
            parts.append(it[1])
        else:
            n_img += 1
            alt = it[2] or f"图{n_img}"
            parts.append(f"![{alt}]({mapping.get(it[1], it[1])})")
    body = "\n\n".join(parts)

    text = (f"# {art['title']}\n\n"
            f"> 公众号：{art['mp'] or mp}\n"
            f"> 发布时间：{art['published'] or '未知'}\n"
            f"> 来源链接：{art['url']}\n"
            f"> 抓取时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"> 正文图片：{n_img} 张（本地 {ok} 张 / 远程链接 {fail} 张）\n\n---\n\n"
            f"{body}\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path, len(text), n_img, ok, fail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", default="")
    ap.add_argument("--mp", default="")
    ap.add_argument("--latest", default="", help="抓 data/weread_articles.json 里该公众号最新篇")
    ap.add_argument("--no-images", action="store_true", help="不下载图片，只存纯文本")
    args = ap.parse_args()

    url, mp = args.url, args.mp
    if args.latest:
        if not os.path.exists(ARTICLES):
            print("[error] 无 data/weread_articles.json，请先跑 weread_fetch.py")
            return 1
        with open(ARTICLES, encoding="utf-8") as f:
            arts = json.load(f).get("articles", [])
        hit = next((a for a in arts if a.get("mp_name") == args.latest and a.get("link")), None)
        if not hit:
            print(f"[error] 未找到 {args.latest} 的文章记录")
            return 1
        url, mp = hit["link"], args.latest
    if not url:
        print(ap.format_help())
        return 1
    try:
        art = fetch(url)
    except Exception as e:
        print(f"[error] 抓取失败: {e}")
        return 2
    path, size, n_img, ok, fail = save(art, mp, with_images=not args.no_images)
    n_text = sum(1 for it in art["items"] if it[0] == "text")
    print(f"✅ 已保存: {path}\n"
          f"   标题: {art['title']}\n"
          f"   发布: {art['published'] or '未知'} | 正文 {size} 字符 | 文本段 {n_text} | 图片 {n_img} 张（本地 {ok} / 远程 {fail}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
