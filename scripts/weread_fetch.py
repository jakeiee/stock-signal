#!/usr/bin/env python3
"""抓取微信公众号文章 —— 直连微信读书官方接口，不经任何第三方中转。

接口现状（2026-11-14 实测）：
  ✅ /api/mp/cover        稳定返回每个公众号**最新一篇**（title / reviewId / pic）
  ❌ /web/mp/articles     对该账号恒返回 -2041 配额风控 → 无法翻页补历史
  因 cover 只能拿一篇，本脚本采用「每日累积」策略：每次运行把最新篇与
  data/weread_articles.json 里已有文章按 (book_id, id) 合并去重，长期运行重建时间线。

公众号 book_id 规则（实测确认）：
  book_id = "MP_WXS_" + base64_decode(__biz)
  __biz 取自该号任意文章链接 mp.weixin.qq.com/s?__biz=XXXX 的参数。
  例：MzIzNTYxNTM4NQ== → 3235615385 → MP_WXS_3235615385（葫芦军师）

用法：
  python3 weread_fetch.py                       # 抓 config/weread_sources.json 里所有启用的号
  python3 weread_fetch.py --only 葫芦军师        # 只抓某一个号
  python3 weread_fetch.py --add '名称|__biz'     # 新增订阅源（自动算出 book_id）
  python3 weread_fetch.py --pages 20            # 列表接口恢复时可多翻几页回补历史
  python3 weread_fetch.py --verify-only         # 只验证凭据与各号最新篇

输出：data/weread_articles.json
reviewId 末段（把 '~' 还原为 '_'）即 mp.weixin.qq.com 原文短链 token。
"""
import argparse
import base64
import datetime
import json
import os
import re
import sys
import time
from urllib.parse import quote

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from weread_login import (BASE, BOOK_ID, COOKIE_FILE,  # noqa: E402
                          _headers, _save, verify, renew_cookies)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
CONFIG_DIR = os.path.join(ROOT, "config")
SOURCES_FILE = os.path.join(CONFIG_DIR, "weread_sources.json")
OUT_FILE = os.path.join(DATA_DIR, "weread_articles.json")
PAGE_STEP = 50
DEFAULT_NAME = "养心解盘"


def load_sources():
    if os.path.exists(SOURCES_FILE):
        with open(SOURCES_FILE, encoding="utf-8") as f:
            return json.load(f).get("feeds", [])
    return [{"name": DEFAULT_NAME, "book_id": BOOK_ID, "enabled": True}]


def add_source(spec):
    """spec = '名称|__biz' 或 '名称|数字ID' 或 '名称|MP_WXS_数字'"""
    if "|" not in spec:
        print("[error] 格式应为: 名称|__biz（例: 葫芦军师|MzIzNTYxNTM4NQ==）")
        return 1
    name, raw = [s.strip() for s in spec.split("|", 1)]
    if raw.startswith("MP_WXS_"):
        book_id = raw
    elif re.fullmatch(r"\d+", raw):
        book_id = f"MP_WXS_{raw}"
    else:
        try:
            num = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
            if not re.fullmatch(r"\d+", num):
                raise ValueError(num)
            book_id = f"MP_WXS_{num}"
        except Exception as e:
            print(f"[error] __biz 解码失败: {e}")
            return 1
    data = {"_note": "微信读书公众号订阅源。book_id = 'MP_WXS_' + base64_decode(__biz)。",
            "feeds": load_sources()}
    for f in data["feeds"]:
        if f["book_id"] == book_id or f["name"] == name:
            print(f"已存在: {f['name']} {f['book_id']}")
            return 0
    data["feeds"].append({"name": name, "book_id": book_id, "enabled": True})
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(SOURCES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"✅ 已新增: {name} → {book_id}")
    return 0


def load_cookies():
    if not os.path.exists(COOKIE_FILE):
        print("[error] 无凭据文件，请先运行: python3 scripts/weread_login.py gen 然后扫码")
        return None
    with open(COOKIE_FILE, encoding="utf-8") as f:
        d = json.load(f)
    c = d.get("cookies", {})
    if not c.get("wr_vid") or not c.get("wr_skey"):
        print("[error] 凭据缺 wr_vid / wr_skey")
        return None
    ok, detail = verify(c)
    if ok:
        print(f"   凭据: {detail}")
        return c
    print(f"   凭据失效（{detail}），尝试续期…")
    renewed, note = renew_cookies(c)
    print(f"   续期: {note}")
    if renewed:
        ok2, detail2 = verify(renewed)
        if ok2:
            _save(COOKIE_FILE, {
                "cookies": renewed, "vid": str(renewed.get("wr_vid", "")),
                "verified": True, "verify_detail": detail2,
                "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "auto_renewal",
            })
            print(f"   ✅ 续期成功: {detail2}")
            return renewed
    print("[error] Cookie 已失效且续期未成功 → 需重新扫码：python3 scripts/weread_login.py gen")
    return None


def mp_link(review_id, book_id):
    """reviewId → 微信原文短链。'~' 必须还原为 '_'，否则微信返回参数错误。"""
    token = str(review_id or "").strip()
    if not token:
        return ""
    prefix = f"{book_id}_"
    if token.startswith(prefix):
        token = token[len(prefix):]
    elif "_" in token:
        token = token.split("_")[-1]
    token = token.replace("~", "_")
    return f"https://mp.weixin.qq.com/s/{quote(token, safe='')}"


def date_from_title(title, today=None):
    """从「…（11·13收盘点评）」解析日期；无日期则返回空（不臆造）。"""
    today = today or datetime.date.today()
    m = re.search(r"(\d{1,2})\s*[·.月\-]\s*(\d{1,2})\s*日?", str(title or ""))
    if not m:
        m = re.search(r"(\d{4})[/\-年](\d{1,2})[/\-月](\d{1,2})", str(title or ""))
        if m:
            try:
                return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
            except ValueError:
                return ""
        return ""
    mm, dd = int(m.group(1)), int(m.group(2))
    try:
        cand = datetime.date(today.year, mm, dd)
        if cand > today:
            cand = datetime.date(today.year - 1, mm, dd)
    except ValueError:
        return ""
    return cand.isoformat()


def parse_list(payload, book_id, name):
    out = []
    for group in payload.get("reviews", []) or []:
        group_time = group.get("createTime", 0)
        for sub in group.get("subReviews", []) or []:
            review = sub.get("review") or {}
            info = review.get("mpInfo") or {}
            rid = review.get("reviewId") or sub.get("reviewId")
            if not rid:
                continue
            ts = review.get("createTime") or info.get("time") or group_time or 0
            try:
                date = datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
            except Exception:
                date = ""
            out.append({
                "id": rid, "book_id": book_id, "mp_name": name,
                "title": info.get("title", ""), "date": date,
                "timestamp": int(ts) if ts else 0,
                "link": mp_link(info.get("originalId") or rid, book_id),
                "cover": info.get("pic_url", ""),
                "digest": info.get("content") or review.get("content", ""),
                "source": "list",
            })
    return out


def fetch_list(h, feed, pages):
    book_id, name = feed["book_id"], feed["name"]
    articles, seen, err = [], set(), None
    for page in range(pages):
        offset = page * PAGE_STEP
        try:
            r = requests.get(BASE + "/web/mp/articles",
                             params={"bookId": book_id, "offset": offset},
                             headers=h, timeout=25)
            data = r.json()
        except Exception as e:
            print(f"  [warn] offset={offset} 请求异常: {e}")
            break
        code = data.get("errCode", data.get("errcode", 0))
        if code:
            err = code
            if page == 0:
                print(f"  列表接口 errCode={code}（{'-2041 账号级配额风控，改走 cover' if code == -2041 else '接口错误'}）")
            break
        batch = parse_list(data, book_id, name)
        fresh = [a for a in batch if a["id"] not in seen]
        for a in fresh:
            seen.add(a["id"])
        articles.extend(fresh)
        if not fresh:
            break
        time.sleep(1.2)
    return articles, err


def fetch_cover(h, feed):
    book_id, name = feed["book_id"], feed["name"]
    try:
        r = requests.get(BASE + "/api/mp/cover",
                         params={"bookId": book_id}, headers=h, timeout=20)
        j = r.json()
    except Exception as e:
        return None, f"请求异常: {e}"
    if j.get("errCode") or not j.get("title"):
        return None, f"errCode={j.get('errCode')} {j.get('errMsg', '')}"
    title = str(j["title"])
    date = date_from_title(title)
    ts = 0
    if date:
        ts = int(datetime.datetime.combine(
            datetime.date.fromisoformat(date), datetime.time(18, 0)).timestamp())
    return {
        "id": j.get("reviewId", "") or f"cover_{date}_{title[:12]}",
        "book_id": book_id, "mp_name": name,
        "title": title, "date": date, "timestamp": ts,
        "link": mp_link(j.get("reviewId", ""), book_id),
        "cover": j.get("pic", ""), "digest": "", "source": "cover",
    }, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=1)
    ap.add_argument("--only", default="", help="只抓指定名称的公众号")
    ap.add_argument("--add", default="", help="新增订阅源: '名称|__biz'")
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()

    if args.add:
        return add_source(args.add)

    cookies = load_cookies()
    if not cookies:
        return 1
    h = _headers(cookies)

    feeds = [f for f in load_sources()
             if f.get("enabled", True) and (not args.only or f["name"] == args.only)]
    if not feeds:
        print(f"[error] 没有匹配的订阅源（--only={args.only}）")
        return 1
    if args.verify_only:
        ok, detail = verify(cookies)
        print(f"{'✅' if ok else '❌'} {detail}")
        for feed in feeds:
            art, err = fetch_cover(h, feed)
            if art:
                print(f"  [{feed['name']}] {art['date'] or '?'} {art['title']}\n    {art['link']}")
            else:
                print(f"  [{feed['name']}] 未取到: {err}")
        return 0 if ok else 3

    new_articles, source_summary = [], []
    for feed in feeds:
        print(f"\n=== {feed['name']} ({feed['book_id']}) ===")
        arts, list_err = fetch_list(h, feed, args.pages)
        cover, cover_err = fetch_cover(h, feed)
        if cover:
            print(f"  cover: {cover['date'] or '(标题无日期)'} {cover['title']}")
        else:
            print(f"  [warn] cover 未取到: {cover_err}")
        batch = arts + ([cover] if cover else [])
        new_articles.extend(batch)
        source_summary.append({
            "name": feed["name"], "book_id": feed["book_id"],
            "latest": cover["title"] if cover else "",
            "latest_date": cover["date"] if cover else "",
            "list_api": "ok" if list_err is None else f"errCode={list_err}",
        })

    # 载入历史 + 按 (book_id, id) 合并去重；旧数据缺 book_id 时补默认值
    existing = []
    if os.path.exists(OUT_FILE):
        try:
            with open(OUT_FILE, encoding="utf-8") as f:
                existing = json.load(f).get("articles", [])
        except Exception:
            existing = []

    merged = {}

    def key(a):
        return (a.get("book_id") or BOOK_ID, a.get("id") or f"{a.get('date')}|{a.get('title')}")

    for a in existing:
        a.setdefault("book_id", BOOK_ID)
        a.setdefault("mp_name", DEFAULT_NAME)
        merged[key(a)] = a
    before = set(merged)
    for a in new_articles:
        k = key(a)
        if k not in merged:
            merged[k] = a
        else:
            for f, v in a.items():
                if v and not merged[k].get(f):
                    merged[k][f] = v

    result = sorted(merged.values(),
                    key=lambda a: (a.get("date", ""), a.get("timestamp", 0)), reverse=True)
    added = [a for a in result if key(a) not in before]
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "fetched_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "count": len(result), "new_count": len(added),
            "sources": source_summary,
            "note": "cover 通道仅返回每个号最新一篇；每日累积合并，长期运行重建时间线",
            "articles": result,
        }, f, ensure_ascii=False, indent=2)

    print(f"\n✅ 累计 {len(result)} 篇（本次新增 {len(added)}）→ {OUT_FILE}")
    for s in source_summary:
        print(f"   [{s['name']}] 最新: {s['latest_date'] or '?'} {s['latest']}")
    if added:
        print("\n本次新增文章:")
        for a in added:
            print(f"   [{a['mp_name']}] {a['date'] or '?'} {a['title']}")
            print(f"     {a['link']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
