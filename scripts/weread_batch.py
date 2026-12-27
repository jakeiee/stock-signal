#!/usr/bin/env python3
"""批量抓取公众号历史文章（含截图），可选同步到飞书「葫芦军师」目录。

背景：微信读书 /web/mp/articles 列表接口对当前账号恒返回 -2041 账号级风控，
无法翻页补历史。本脚本提供「人工给链接 → 自动批量抓全文+图」的确定性通道。

用法：
  # 1) 命令行直接给多个链接
  python3 scripts/weread_batch.py URL1 URL2 URL3

  # 2) 从清单文件读（每行一条，支持三种写法）
  #    https://mp.weixin.qq.com/s/xxxx
  #    https://mp.weixin.qq.com/s/xxxx | 基金与量化
  #    https://mp.weixin.qq.com/s/xxxx | 基金与量化 | 葫芦军师
  python3 scripts/weread_batch.py --file outputs/hulu_links.txt

  # 3) 抓取后同时上传飞书（需 user 身份 ready；默认只抓本地，不写飞书）
  python3 scripts/weread_batch.py --file outputs/hulu_links.txt --feishu

  # 4) 已抓过的强制重抓
  python3 scripts/weread_batch.py --file outputs/hulu_links.txt --force

产物：
  原文 md   outputs/<号>_<标题>_原文.md
  截图      outputs/assets/<号>_<标题>/img_NN.png
  飞书版 md outputs/feishu_batch_<序号>.md（仅 --feishu 时生成）
  汇总      outputs/weread_batch_report.json
"""
import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import OUTPUTS_DIR, PROJECT_ROOT

ROOT = str(PROJECT_ROOT)
SCRIPTS = os.path.join(ROOT, "scripts")
CWD = ROOT
OUT_DIR = str(OUTPUTS_DIR)
CATEGORIES = ("基金与量化", "估值与策略", "其他")


def _load_article_module():
    p = os.path.join(SCRIPTS, "weread_article.py")
    spec = importlib.util.spec_from_file_location("weread_article", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def parse_lines(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = [x.strip() for x in line.split("|")]
            if not re.match(r"https?://", parts[0]):
                print(f"  [skip] 非 URL 行: {line[:60]}")
                continue
            rows.append({
                "url": parts[0],
                "category": parts[1] if len(parts) > 1 and parts[1] in CATEGORIES else "其他",
                "mp": parts[2] if len(parts) > 2 else "",
            })
    return rows


def guess_category(title):
    if re.search(r"量化|基金|指增|公募|私募|ETF|FOF", title):
        return "基金与量化"
    if re.search(r"估值|策略|仓位|配置|择时|宏观|利率", title):
        return "估值与策略"
    return "其他"


def doc_title(art):
    """飞书文档标题：优先用发布时间 + 标题。"""
    pub = (art.get("published") or "").strip()
    date = ""
    m = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", pub)
    if m:
        date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return f"{date} {art['title']}".strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="*", help="文章链接")
    ap.add_argument("--file", default="", help="链接清单文件")
    ap.add_argument("--feishu", action="store_true", help="抓完同步到飞书（默认不写飞书）")
    ap.add_argument("--force", action="store_true", help="已存在也重新抓取")
    ap.add_argument("--no-images", action="store_true", help="不下载图片")
    args = ap.parse_args()

    rows = [{"url": u, "category": "", "mp": ""} for u in args.urls]
    if args.file:
        fp = args.file if os.path.isabs(args.file) else os.path.join(CWD, args.file)
        if not os.path.exists(fp):
            print(f"[error] 找不到清单: {fp}")
            return 1
        rows.extend(parse_lines(fp))
    if not rows:
        print(ap.format_help())
        return 1

    mod = _load_article_module()
    report, ok_cnt, skip_cnt, fail_cnt = [], 0, 0, 0

    print(f"=== 批量抓取 {len(rows)} 篇（图片: {'关' if args.no_images else '开'} | 飞书: {'写' if args.feishu else '不写'}）===\n")
    for i, row in enumerate(rows, 1):
        url = row["url"]
        print(f"[{i}/{len(rows)}] {url[:78]}")
        try:
            art = mod.fetch(url)
        except Exception as e:
            print(f"  ❌ 抓取失败: {e}\n")
            fail_cnt += 1
            report.append({"url": url, "status": "fetch_failed", "error": str(e)})
            continue

        mp = row["mp"] or art.get("mp") or "公众号"
        stem = f"{mod.safe(mp)}_{mod.safe(art['title'])}"
        md_path = os.path.join(OUT_DIR, f"{stem}_原文.md")
        if os.path.exists(md_path) and not args.force:
            print(f"  ⏭ 已存在，跳过: {os.path.basename(md_path)}\n")
            skip_cnt += 1
            report.append({"url": url, "status": "skipped", "md": md_path})
            continue

        path, size, n_img, n_ok, n_fail = mod.save(
            art, mp, with_images=not args.no_images)
        cat = row["category"] or guess_category(art["title"])
        print(f"  ✅ {os.path.basename(path)}")
        print(f"     发布 {art['published'] or '未知'} | {size} 字符 | 图片 {n_img} 张（本地 {n_ok}）| 建议分类「{cat}」")
        rec = {"url": url, "status": "ok", "md": path, "title": art["title"],
               "published": art.get("published"), "mp": mp, "category": cat,
               "images": n_img, "images_local": n_ok, "chars": size}
        ok_cnt += 1

        if args.feishu:
            rel_md = os.path.relpath(path, CWD)
            feishu_md = os.path.join(OUT_DIR, f"feishu_batch_{i:02d}.md")
            r = subprocess.run([sys.executable, os.path.join(SCRIPTS, "md_to_feishu.py"),
                                rel_md, os.path.relpath(feishu_md, CWD)],
                               cwd=CWD, capture_output=True, text=True)
            if r.returncode != 0:
                print(f"  ⚠ 飞书版 md 生成失败: {(r.stderr or r.stdout)[:160]}")
                rec["feishu"] = "md_failed"
            else:
                r2 = subprocess.run(
                    [sys.executable, os.path.join(SCRIPTS, "sync_hulu_to_feishu.py"),
                     "--content", os.path.relpath(feishu_md, CWD),
                     "--title", doc_title(art), "--category", cat],
                    cwd=CWD, capture_output=True, text=True, timeout=900)
                tail = (r2.stdout or r2.stderr).strip().splitlines()[-6:]
                print("     " + " | ".join(tail))
                rec["feishu"] = "uploaded" if r2.returncode == 0 else "upload_failed"
        report.append(rec)
        print()

    rp = os.path.join(OUT_DIR, "weread_batch_report.json")
    with open(rp, "w", encoding="utf-8") as f:
        json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "total": len(rows), "ok": ok_cnt, "skipped": skip_cnt,
                   "failed": fail_cnt, "items": report}, f,
                  ensure_ascii=False, indent=2)
    print(f"=== 完成：成功 {ok_cnt} / 跳过 {skip_cnt} / 失败 {fail_cnt} ===")
    print(f"汇总: {rp}")
    return 0 if fail_cnt == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
