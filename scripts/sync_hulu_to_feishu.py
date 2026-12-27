#!/usr/bin/env python3
"""把「葫芦军师」文章同步到飞书知识库「财经」，按主题分类存放。

结构（幂等，可重复运行）：
  财经 Space 7658587799179857095
  └── 葫芦军师                     （根节点）
      ├── 基金与量化               （分类目录）
      ├── 估值与策略
      └── 其他
          └── <YYYY-MM-DD> <标题>  （飞书文档，正文图片按原文顺序嵌入）

前置：lark-cli user 身份有效（auth login 授权后）。
用法：
  python3 scripts/sync_hulu_to_feishu.py \
      --content outputs/feishu_hulu_20261017.md \
      --title "2026-10-17 【深度】量化基金系统科普？值得买么？" \
      --category "基金与量化"
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import PROJECT_ROOT, discover_lark_cli_bin

LARK = discover_lark_cli_bin()
CWD = str(PROJECT_ROOT)
SPACE_ID = "7658587799179857095"
ROOT_TITLE = "葫芦军师"
CATEGORIES = ["基金与量化", "估值与策略", "其他"]


def run(args, timeout=180, as_user=True):
    lark_bin = LARK or discover_lark_cli_bin()
    if not lark_bin:
        return {"ok": False, "error": {"message": "未找到 lark-cli，请安装或设置 LARK_CLI_BIN"}}
    # auth status 不接受 --as，故可关闭
    cmd = [lark_bin] + args + (["--as", "user"] if as_user else [])
    env = os.environ.copy()
    bin_dir = os.path.dirname(lark_bin)
    if bin_dir:
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    try:
        r = subprocess.run(cmd, cwd=CWD, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": {"message": "timeout"}}
    out = r.stdout.strip()
    try:
        return json.loads(out)
    except Exception:
        # 可能带 [page 1] fetching... 之类的前缀，取整段 JSON
        i = out.find("{")
        j = out.rfind("}")
        if i >= 0 and j > i:
            try:
                return json.loads(out[i:j + 1])
            except Exception:
                pass
        return {"ok": False, "error": {"message": (out or r.stderr)[:300]}}


def find_token(obj, keys=("node_token", "wiki_token", "document_id", "obj_token")):
    """递归找 token（不同命令返回层级不同）。"""
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k)
            if isinstance(v, str) and v:
                return v
        for v in obj.values():
            t = find_token(v, keys)
            if t:
                return t
    elif isinstance(obj, list):
        for v in obj:
            t = find_token(v, keys)
            if t:
                return t
    return None


def list_children(parent=None):
    params = {"space_id": SPACE_ID}
    if parent:
        params["parent_node_token"] = parent
    res = run(["wiki", "nodes", "list", "--params", json.dumps(params, ensure_ascii=False),
               "--format", "json", "--page-all"])
    if not res.get("ok"):
        return None, res
    d = res.get("data", {})
    items = d.get("items") or d.get("nodes") or []
    return items, res


def node_map(items):
    m = {}
    for it in items or []:
        title = it.get("title") or ""
        tok = it.get("node_token") or it.get("wiki_token")
        if title and tok:
            m[title] = tok
    return m


def ensure_node(parent, title, label):
    items, res = list_children(parent)
    if items is None:
        print(f"  [error] 列节点失败: {res.get('error', {}).get('message')}")
        return None
    m = node_map(items)
    if title in m:
        print(f"  ✓ {label} 已存在: {m[title]}")
        return m[title]
    args = ["wiki", "+node-create", "--title", title, "--space-id", SPACE_ID]
    if parent:
        args += ["--parent-node-token", parent]
    res = run(args)
    if not res.get("ok"):
        print(f"  [error] 创建 {label} 失败: {res.get('error', {}).get('message')}")
        return None
    tok = find_token(res.get("data", {}))
    print(f"  ✓ 已创建 {label}: {tok}")
    return tok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--content", required=True, help="飞书版 md（项目根下相对路径）")
    ap.add_argument("--title", required=True, help="文档标题")
    ap.add_argument("--category", default="其他", choices=CATEGORIES)
    ap.add_argument("--setup-only", action="store_true", help="只建目录，不传文档")
    args = ap.parse_args()

    content_path = os.path.join(CWD, args.content)
    if not os.path.exists(content_path):
        print(f"[error] 找不到内容文件: {content_path}")
        return 1
    n_img = sum(1 for l in open(content_path, encoding="utf-8") if l.strip().startswith("!["))
    print(f"内容: {args.content} | 图片 {n_img} 张 | 标题: {args.title}")

    print("\n[1/4] 确认 user 身份")
    st = run(["auth", "status"], as_user=False)
    ident = st.get("identities", {}).get("user", {})
    if ident.get("status") != "ready":
        print(f"  [error] user 身份未就绪: {ident.get('message')}")
        return 2
    print("  ✓ user ready")

    print("\n[2/4] 建立根目录与分类")
    root = ensure_node(None, ROOT_TITLE, f"根节点「{ROOT_TITLE}」")
    if not root:
        return 3
    time.sleep(0.5)
    for cat in CATEGORIES:
        ensure_node(root, cat, f"分类「{cat}」")
        time.sleep(0.5)
    m = node_map(list_children(root)[0] or [])
    cat_token = m.get(args.category)
    if not cat_token:
        print(f"  [error] 分类「{args.category}」不可用")
        return 3
    if args.setup_only:
        print("\n[完成] 仅建目录模式")
        return 0

    print(f"\n[3/4] 创建飞书文档 → 分类「{args.category}」")
    rel = args.content.replace("\\", "/")
    res = run(["docs", "+create", "--parent-token", cat_token,
               "--title", args.title, "--doc-format", "markdown",
               "--content", "@./" + rel], timeout=600)
    if not res.get("ok"):
        print(f"  [error] 创建文档失败: {res.get('error', {}).get('message')}")
        return 4
    doc = res.get("data", {}).get("document", {})
    doc_id = doc.get("document_id") or find_token(res.get("data", {}))
    url = doc.get("url") or f"https://xxx.feishu.cn/docx/{doc_id}"
    warns = res.get("data", {}).get("warnings") or []
    print(f"  ✓ document_id: {doc_id}\n  ✓ url: {url}")
    if warns:
        print("  ⚠ warnings:", json.dumps(warns, ensure_ascii=False)[:400])

    print("\n[4/4] 回查文档内容")
    time.sleep(1.5)
    chk = run(["docs", "+fetch", "--doc", doc_id, "--format", "json"], timeout=180)
    if chk.get("ok"):
        blob = json.dumps(chk.get("data", {}), ensure_ascii=False)
        cnt = len(re.findall(r'"block_type"\s*:\s*\d*', blob))
        img_hits = blob.count("image")
        print(f"  ✓ 可读回文档；image 关键字命中 {img_hits} 处（含块类型字段）")
    else:
        print(f"  [warn] 回查失败（不影响创建）: {chk.get('error', {}).get('message')}")

    print("\n✅ 同步完成")
    print(json.dumps({"root": root, "category": args.category,
                      "category_token": cat_token, "document_id": doc_id,
                      "url": url, "images": n_img}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
