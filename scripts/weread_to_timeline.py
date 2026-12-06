#!/usr/bin/env python3
"""把一条博主观点**安全追加**到 data/blogger_reco_timeline.json。

用途：自动化检测到养心解盘新篇、AI 提炼观点后，用本脚本写入，
避免 AI 直接改 JSON 破坏 meta / 排序 / 去重。

用法：
  python3 scripts/weread_to_timeline.py --file /tmp/entry.json
  python3 scripts/weread_to_timeline.py --date 2026-11-13 --json '{"favored":[...],...}'

entry 必填：date, favored, avoided, position_stance, long_term, short_term, key_logic, source
"""
import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TIMELINE = os.path.join(ROOT, "data", "blogger_reco_timeline.json")
REQUIRED = ["date", "favored", "avoided", "position_stance",
            "long_term", "short_term", "key_logic", "source"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="", help="含单条观点的 JSON 文件")
    ap.add_argument("--date", default="")
    ap.add_argument("--json", default="")
    args = ap.parse_args()

    if args.file:
        with open(args.file, encoding="utf-8") as f:
            entry = json.load(f)
    elif args.json:
        try:
            entry = json.loads(args.json)
        except Exception as e:
            print(f"[error] --json 解析失败: {e}")
            return 1
        if args.date:
            entry["date"] = args.date
    else:
        print("[error] 需提供 --file 或 --json")
        return 1

    missing = [k for k in REQUIRED if k not in entry]
    if missing:
        print(f"[error] 缺字段: {missing}")
        return 1
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(entry["date"])):
        print(f"[error] date 格式应为 YYYY-MM-DD: {entry['date']}")
        return 1
    for k in ("favored", "avoided", "long_term", "short_term"):
        if not isinstance(entry[k], list):
            print(f"[error] {k} 必须是数组")
            return 1

    if not os.path.exists(TIMELINE):
        print(f"[error] 无 timeline 文件: {TIMELINE}")
        return 1
    with open(TIMELINE, encoding="utf-8") as f:
        d = json.load(f)
    t = d.get("timeline", [])
    if any(x.get("date") == entry["date"] for x in t):
        print(f"⚠️ {entry['date']} 已存在，跳过（未改动）")
        return 0
    t.append(entry)
    t.sort(key=lambda x: x.get("date", ""))
    d["timeline"] = t
    with open(TIMELINE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    print(f"✅ 已追加 {entry['date']}，timeline 共 {len(t)} 条，最新 {t[-1]['date']}")
    print(f"   favored={entry['favored']} avoided={entry['avoided']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
