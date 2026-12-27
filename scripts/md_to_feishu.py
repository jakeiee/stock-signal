#!/usr/bin/env python3
"""把本地「原文.md」转成可给 lark-cli docs +create 使用的 Markdown。

要点（依据 lark-doc-md.md）：
- 正文图片改为本地路径语法 ![alt](@./outputs/assets/...)，CLI 会自动上传；
  图片行保持原始顺序 → 飞书文档里图片位置与原文一致。
- 文本按飞书 Markdown 规范转义特殊字符，避免被误解析成标题/列表/标签。
- 保留文件头的标题、引用块元信息与分隔线。

用法：
  python3 scripts/md_to_feishu.py <原文.md> <输出.md>
"""
import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import OUTPUTS_DIR, PROJECT_ROOT

CWD = str(PROJECT_ROOT)
OUT_DIR = str(OUTPUTS_DIR)
UNCOND = ["\\", "`", "*", "_", "[", "]", "$", "~", "<"]


def esc_text(s):
    for ch in UNCOND:
        s = s.replace(ch, "\\" + ch)
    # 行首位置敏感：# + - >
    s = re.sub(r"^(\s*)([#+\->])", r"\1\\\2", s)
    return s


def convert(src, dst):
    with open(src, encoding="utf-8") as f:
        lines = f.read().split("\n")
    out, n_img, n_text = [], 0, 0
    first_h1_skipped = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            out.append("")
            continue
        # docs +create 会用 --title 生成标题，去掉正文首个 h1 避免重复标题
        if not first_h1_skipped and stripped.startswith("# "):
            first_h1_skipped = True
            continue
        # 图片行：保持位置，改成飞书本地图片语法
        m = re.fullmatch(r"!\[([^\]]*)\]\(([^)]+)\)", stripped)
        if m:
            alt, path = m.group(1), m.group(2)
            if not (path.startswith("http://") or path.startswith("https://")):
                # 原文里的相对路径基于 outputs/，转成基于项目根目录 cwd 的路径
                norm = os.path.normpath(os.path.join("outputs", path))
                path = "@./" + norm.replace(os.sep, "/")
            out.append(f"![{alt}](<{path}>)" if " " in path else f"![{alt}]({path})")
            n_img += 1
            continue
        # 结构性行原样保留
        if stripped.startswith("#") or stripped.startswith(">") or stripped == "---":
            out.append(line)
            continue
        out.append(esc_text(line))
        n_text += 1
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    return n_text, n_img, os.path.getsize(dst)


def main():
    if len(sys.argv) != 3:
        print("用法: md_to_feishu.py <原文.md> <输出.md>")
        return 1
    n_text, n_img, size = convert(sys.argv[1], sys.argv[2])
    print(f"✅ 已生成飞书版: {sys.argv[2]}\n   文本段 {n_text} | 图片 {n_img} | 文件 {size} 字节")
    return 0


if __name__ == "__main__":
    sys.exit(main())
