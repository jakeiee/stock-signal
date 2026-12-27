#!/usr/bin/env python3
"""从飞书知识库拉取「股痴养心」最新收盘点评总结，抽取板块偏好，更新本地 timeline。

背景（2026-07-20）：原 blogger_config_view 读 data/blogger_reco_timeline.json，
而该 timeline 由 RSS/旧流程更新，常滞后（停在 07-17）。现改为以飞书知识库为权威源：
每日运行本脚本即可把最新篇（如 7/20）抽取进 timeline，dashboard 自然读到最新博主观点。

流程：
  1. 列「股痴养心总结」根节点子页（YYYY-MM 年月夹），取最新月；
  2. 列该月节点子页（X月Y日点评），取最新日期篇；
  3. lark-cli docs +fetch 读正文（HTML）；
  4. 解析「板块与策略」表 → 按策略关键词归 favor/avoid → 归一为标准板块标签；
  5. 取「结论塔尖」作 key_logic；
  6. 去重写入 data/blogger_reco_timeline.json。

依赖：lark-cli（已登录，具备 wiki:node:read / docs:document.content:read）。
用法：python scripts/fetch_blogger_from_feishu.py
"""
import os
import re
import sys
import json
import subprocess
from datetime import date

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import DATA_DIR, discover_lark_cli_bin

_LARK = discover_lark_cli_bin()
_SPACE_ID = "7658587799179857095"
_SUMMARY_NODE = "RxHYwAHyyiSOj4ksNlUcZ0H8nXe"  # 股痴养心总结（根）
_TIMELINE = str(DATA_DIR / "blogger_reco_timeline.json")

# 标准板块标签 ↔ 同义词（用于把博主口语化板块名归一到 holdings 的 sector_tags）
SECTOR_SYN = {
    "科技": ["科技", "半导体", "机器人", "CPU", "算力", "AI", "人工智能", "科创", "恒生科技", "端侧"],
    "工业金属": ["金属", "工业金属", "有色", "资源", "小金属"],
    "医药": ["医药", "创新药", "医疗", "生物", "港股创新药"],
    "证券保险": ["证券", "保险", "银行", "金融"],
    "红利": ["红利", "高股息", "红利低波"],
}
_FAVOR_WORDS = ["吃血筹", "坚持", "守", "关注", "左侧", "中线", "接力", "迁移", "逢低", "加仓", "咬牙"]
_AVOID_WORDS = ["不追", "提防", "补跌", "仅反弹", "不恋战", "规避", "红利", "不盲目"]


def _run(args, timeout=90):
    lark_bin = _LARK or discover_lark_cli_bin()
    if not lark_bin:
        print("  [warn] 未找到 lark-cli，请安装或设置 LARK_CLI_BIN")
        return ""
    env = os.environ.copy()
    bin_dir = os.path.dirname(lark_bin)
    if bin_dir:
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    try:
        p = subprocess.run([lark_bin] + args, capture_output=True, text=True, timeout=timeout, env=env)
        return p.stdout
    except subprocess.TimeoutExpired:
        print(f"  [warn] lark-cli 超时: {' '.join(args[:3])}")
        return ""
    except Exception as e:  # noqa
        print(f"  [warn] lark-cli 异常: {e}")
        return ""


def list_nodes(parent_token):
    # lark-cli 1.0.19 新语法：wiki nodes list --params '{"space_id":...,"parent_node_token":...}'
    params = json.dumps({"space_id": _SPACE_ID, "parent_node_token": parent_token})
    out = _run(["wiki", "nodes", "list", "--params", params, "--format", "json", "--page-all"])
    nodes = []
    try:
        data = json.loads(out)
    except Exception:
        return nodes
    # 兼容多种返回结构：data.items / data / 直接 list
    items = None
    if isinstance(data, dict):
        d = data.get("data", data)
        if isinstance(d, dict):
            items = d.get("items")
        elif isinstance(d, list):
            items = d
    elif isinstance(data, list):
        items = data
    if not items:
        return nodes
    for it in items:
        nodes.append({
            "title": it.get("title", ""),
            "node_token": it.get("node_token"),
            "obj_token": it.get("obj_token"),
            "obj_type": it.get("obj_type"),
        })
    return nodes


def find_latest_month():
    nodes = list_nodes(_SUMMARY_NODE)
    best = None
    for n in nodes:
        m = re.search(r"(\d{4})-(\d{2})", n["title"])
        if m:
            key = (int(m.group(1)), int(m.group(2)))
            if best is None or key > best[0]:
                best = (key, n)
    return best[1] if best else None


def find_latest_day(month_node):
    nodes = list_nodes(month_node["node_token"])
    best = None
    for n in nodes:
        m = re.search(r"(\d+)月(\d+)日", n["title"])
        if m:
            key = (int(m.group(1)), int(m.group(2)))
            if best is None or key > best[0]:
                best = (key, n)
    return best[1] if best else None


def fetch_doc(obj_token):
    # lark-cli 1.0.19：docs +fetch --doc <token> --format json
    out = _run(["docs", "+fetch", "--doc", obj_token, "--format", "json"])
    if not out:
        return ""
    try:
        data = json.loads(out)
    except Exception:
        return out
    # 提取 HTML 正文：data.content / data.blocks / data（v1 通常 content 字段）
    d = data.get("data", data) if isinstance(data, dict) else data
    if isinstance(d, dict):
        for key in ("content", "blocks", "html"):
            v = d.get(key)
            if isinstance(v, str) and v:
                return v
            if isinstance(v, list) and v:
                return json.dumps(v, ensure_ascii=False)
    return out


def _strip(html):
    return re.sub(r"<[^>]+>", "", html or "").strip()


def extract_sectors(html):
    """解析「板块与策略」表，返回 (favored_set, avoided_set)。"""
    seg = ""
    m = re.search(r"板块与策略</h2>(.*?)</table>", html, re.S)
    if m:
        seg = m.group(1)
    favored, avoided = set(), set()
    if not seg:
        return favored, avoided
    rows = re.findall(r"<tr>(.*?)</tr>", seg, re.S)
    for r in rows:
        tds = re.findall(r"<td>(.*?)</td>", r, re.S)
        if len(tds) < 2:
            continue
        name = _strip(tds[0])
        strat = _strip(tds[1])
        if not name:
            continue
        norm = _normalize(name)
        if norm is None:
            continue
        is_avoid = any(w in strat for w in _AVOID_WORDS)
        is_favor = any(w in strat for w in _FAVOR_WORDS)
        if is_avoid:
            avoided.add(norm)
        elif is_favor:
            favored.add(norm)
    # 同板块既被 favor 又被 avoid（如科技整体 favor、恒生科技 avoid）→ favor 优先
    favored -= (favored & avoided)
    return favored, avoided


def _normalize(name):
    for std, syns in SECTOR_SYN.items():
        if any(s in name for s in syns):
            return std
    return None


def extract_key_logic(html):
    m = re.search(r"结论塔尖.*?<p><b>(.*?)</b></p>", html, re.S)
    if m:
        return _strip(m.group(1))
    # 兜底：末尾 blockquote
    m2 = re.search(r"<blockquote><p>📌(.*?)</p></blockquote>", html, re.S)
    if m2:
        return _strip(m2.group(1))[:200]
    return ""


def update_timeline(entry):
    data = {"timeline": []}
    if os.path.exists(_TIMELINE):
        with open(_TIMELINE, encoding="utf-8") as f:
            data = json.load(f)
    tl = data.get("timeline", [])
    tl = [e for e in tl if e.get("date") != entry["date"]]
    tl.append(entry)
    tl.sort(key=lambda e: e["date"])
    data["timeline"] = tl
    with open(_TIMELINE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return len(tl)


def main():
    print("🔍 定位最新博主总结（飞书知识库）...")
    month = find_latest_month()
    if not month:
        print("  [error] 找不到年月节点")
        return
    print(f"  最新月: {month['title']} ({month['node_token']})")
    day = find_latest_day(month)
    if not day:
        print("  [error] 找不到日节点")
        return
    print(f"  最新篇: {day['title']} (obj={day['obj_token']})")

    html = fetch_doc(day["obj_token"])
    if not html:
        print("  [error] 读取正文失败")
        return

    favored, avoided = extract_sectors(html)
    key_logic = extract_key_logic(html)
    # 取日期（从标题解析；month 给年，day 给月日）
    ym = re.search(r"(\d{4})-(\d{2})", month["title"])
    md = re.search(r"(\d+)月(\d+)日", day["title"])
    if ym and md:
        d = date(int(ym.group(1)), int(md.group(1)), int(md.group(2))).isoformat()
    else:
        d = date.today().isoformat()

    entry = {
        "date": d,
        "favored": sorted(favored),
        "avoided": sorted(avoided),
        "position_stance": "中性偏多",
        "long_term": sorted(favored),
        "short_term": [],
        "key_logic": key_logic,
        "source": f"feishu:股痴养心总结/{month['title']}/{day['title']}",
    }
    n = update_timeline(entry)
    print(f"✅ 已更新 timeline（共 {n} 条），最新 {d}")
    print(f"   favored={entry['favored']}  avoided={entry['avoided']}")
    print(f"   key_logic: {key_logic[:80]}...")


if __name__ == "__main__":
    main()
