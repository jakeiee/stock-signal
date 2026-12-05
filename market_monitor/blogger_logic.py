"""
博主逻辑判断模块 — Blogger-driven sector logic integrity.

用途：golden_pit(黄金坑) 信号的「核心逻辑是否完好(core_logic_intact)」门控，
此前是人工在 config 里填 True/False/None。但博主(股痴养心)对板块的论述本身
就是他对「逻辑是否完好」的判断——尤其他把某板块列为 long_term(中线守/底仓/越跌越买)
即等于声明「核心逻辑完好」。因此这里改为**从博主时间线自动抽取**，替代人工填写。

判定优先级（取信号日 ≤ as_of 的最新一篇点评）：
  1. 板块 ∈ long_term  → True   （博主长线底仓 = 逻辑完好）
  2. 板块 ∈ avoided    → False  （明确规避 = 逻辑破坏/不看好）
  3. 板块 ∈ favored(非long_term) / short_term → None（偏多但非核心底仓）
  4. 都不在            → None   （未提及）
再叠加 key_logic / position_text 关键词扫描做覆盖：
  - 破坏词命中且当前不为 False → False
  - 完好词命中且当前为 None    → True（弱确认）

返回 (state, evidence)：state ∈ {True, False, None}。
无博主数据(文件缺失/无 ≤as_of 点评)时返回 (None, 说明) → 调用方退人工 config。
"""
import json
import os
from datetime import date, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_TIMELINE_PATHS = [PROJECT_ROOT / "data" / "blogger_reco_timeline.json"]

# golden_pit 信号 sector 名 → 博主 canonical 板块名
SECTOR_TO_BLOGGER = {
    "有色金属": "工业金属",
    "工业金属": "工业金属",
    "黄金": "黄金贵金属",
    "黄金贵金属": "黄金贵金属",
}

# 完好词（命中且当前为 None → 弱确认 True）
INTACT_PHRASES = [
    "逻辑不变", "逻辑完好", "长期逻辑", "长期逻辑不变", "越跌越买", "底仓",
    "供需格局不变", "格局未变", "基本面没变", "主线不变", "逻辑没破", "没破",
    "逻辑未变", "逻辑未破坏",
]
# 破坏词（命中 → 强制 False，覆盖 long_term 的乐观）
BROKEN_PHRASES = [
    "逻辑破坏", "逻辑证伪", "基本面恶化", "不再看好", "逻辑变了", "逻辑变",
    "需求崩", "破位", "趋势坏了", "趋势破坏", "减仓", "清仓", "离场", "回避",
    "规避", "不看好", "逻辑证伪",
]

_TL_CACHE = {"arr": None, "mtime": 0.0}


def _load_timeline():
    best = None
    for p in _TIMELINE_PATHS:
        if os.path.exists(p):
            try:
                mtime = os.path.getmtime(p)
                if _TL_CACHE["arr"] is not None and _TL_CACHE.get("path") == p and _TL_CACHE["mtime"] == mtime:
                    return _TL_CACHE["arr"]
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                arr = d["timeline"] if isinstance(d, dict) else d
                _TL_CACHE["arr"] = arr
                _TL_CACHE["path"] = p
                _TL_CACHE["mtime"] = mtime
                return arr
            except Exception:
                continue
    return None


def _parse(d):
    if isinstance(d, (datetime, date)):
        return d.date() if isinstance(d, datetime) else d
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(d, fmt).date()
        except Exception:
            pass
    return None


def sector_logic_intact(sector: str, as_of=None):
    """返回 (state, evidence)；state ∈ {True, False, None}。

    sector: golden_pit 信号使用的板块名（默认 "有色金属"）
    as_of: 信号日（str/date/datetime）；None=今天
    """
    bname = SECTOR_TO_BLOGGER.get(sector, sector)
    arr = _load_timeline()
    if not arr:
        return (None, "timeline 缺失，退人工 config")

    if as_of is None:
        as_of = date.today()
    else:
        as_of = _parse(as_of)
        if as_of is None:
            as_of = date.today()

    # 取 ≤ as_of 的最近一篇
    cand = []
    for e in arr:
        pd_ = _parse(e.get("date", ""))
        if pd_ and pd_ <= as_of:
            cand.append((pd_, e))
    if not cand:
        return (None, "无 ≤%s 的博主点评，退人工 config" % as_of)

    cand.sort(key=lambda x: x[0])
    _, e = cand[-1]
    lt = e.get("long_term") or []
    fav = e.get("favored") or []
    av = e.get("avoided") or []
    st = e.get("short_term") or []
    text = (e.get("key_logic") or "") + " " + (e.get("position_text") or "")

    if bname in lt:
        state = True
        base = "博主 %s 将%s列为中长线(long_term=守底仓/越跌越买)，逻辑完好" % (e["date"], bname)
    elif bname in av:
        state = False
        base = "博主 %s 将%s列为规避(avoided)，逻辑破坏/不看好" % (e["date"], bname)
    elif bname in fav or bname in st:
        state = None
        base = "博主 %s 将%s列为阶段性(favored/short_term)，非核心底仓，逻辑不确定" % (e["date"], bname)
    else:
        state = None
        base = "博主 %s 未提及%s，逻辑不确定" % (e["date"], bname)

    # 关键词覆盖
    hit_broken = [p for p in BROKEN_PHRASES if p in text]
    hit_intact = [p for p in INTACT_PHRASES if p in text]
    if hit_broken and state is not False:
        state = False
        base += "；key_logic命中破坏词%s" % hit_broken
    elif hit_intact and state is None:
        state = True
        base += "；key_logic命中完好词%s" % hit_intact

    return (state, base)


if __name__ == "__main__":
    for d in ["2020-01-01", "2026-05-05", "2026-07-17", None]:
        s, ev = sector_logic_intact("有色金属", d)
        print("%s -> state=%s | %s" % (d, s, ev))
