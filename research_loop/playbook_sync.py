"""跨书闭环一致性校验器（纯确定性、零网络、离线可测）。

核查三份权威真源之间的结构化一致性：
1. `config/target_portfolio.json` 中的 `empirical_benchmark_anchor`：
   - 5 大跨市场纯权益 ETF 代码完整无重复且不含黄金/商品；
   - 黄金独立分桶代码（`518880`）、参考权重与允许区间 `[0.0, 0.10]` 合法；
   - 真固收阶梯 ETF 映射（`short` / `mid_5y` / `long_10y` / `prohibited_30y`）完整；
   - 6 个规范 Playbook 槽位（`SLOT-1` 至 `SLOT-6`）完整非空。
2. `config/classic_books.json`：
   - 每本书均具备合法 `target_slots`（命中 `SLOT-1` 至 `SLOT-6`）与 `recommended_study_mode`（5 大原型之一）；
   - 所有 `status == "completed"` 的书均具备完整闭环元数据（`completed_at` / `article_id` / `brief_id` /
     `feishu_record_id` / 合法四档 `decision_tier` / `rule_ids` / `portfolio_blueprint_revision`）。
3. `docs/investment-playbook.md`：
   - 文件存在且非空，覆盖全部 `SLOT-1` 至 `SLOT-6`，代码块外零成对 ASCII `~` 删除线风险；
   - 全部 `status == "completed"` 的书均已在台账中登记（含 `book_id`、`brief_id`、`article_id`、`feishu_record_id` 与对应 `rule_ids`）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

DEFAULT_REPO_ROOT: Path = Path(__file__).resolve().parents[1]

CANONICAL_PLAYBOOK_SLOTS: Dict[str, str] = {
    "SLOT-1": "大类股债痛感配比",
    "SLOT-2": "45% 真固收久期与禁令",
    "SLOT-3": "30% 永续权益选品与海外分散",
    "SLOT-4": "估值/周期分批买卖阈值",
    "SLOT-5": "25% 高波卫星止损与尾部保护",
    "SLOT-6": "费率、QDII 溢价与行为纪律",
}

ALLOWED_STUDY_MODES: Tuple[str, ...] = (
    "rebalance_portfolio",
    "bond_duration",
    "trend_10m",
    "valuation_timing",
    "cost_drag_audit",
)

CANONICAL_DECISION_TIERS: Tuple[str, ...] = (
    "A-沉淀新规则并更新目标蓝图",
    "B-仅沉淀规则草案待审",
    "C-强化现有体系（不动仓、不改参）",
    "D-证伪或暂不采纳",
)

CANONICAL_RELATION_TYPES: Tuple[str, ...] = (
    "强化验证",
    "参数细化",
    "修正冲突",
    "证伪淘汰",
)

_COMMODITY_CODES = frozenset({"518880", "159934", "159937", "518800"})
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


@dataclass
class PlaybookSyncReport:
    """跨书闭环一致性核验报告。"""

    repo_root: str
    passed: bool
    issues: List[str] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _load_json_dict(path: Path) -> Tuple[Dict[str, Any], str]:
    if not path.is_file():
        return {}, f"缺少文件 `{path.name}`"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {}, f"JSON 解析失败 ({path.name}): {exc}"
    if not isinstance(data, dict):
        return {}, f"`{path.name}` 顶层必须为 JSON 对象"
    return data, ""


def _has_paired_tilde_outside_code(markdown_text: str) -> List[str]:
    hits: List[str] = []
    in_fence = False
    for idx, line in enumerate((markdown_text or "").splitlines(), 1):
        s = line.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        cleaned = _INLINE_CODE_RE.sub("", line)
        if cleaned.count("~") >= 2:
            hits.append(f"L{idx}: {s[:60]}")
    return hits


def validate_playbook_closed_loop(repo_root: Path) -> PlaybookSyncReport:
    """校验 target_portfolio.json、classic_books.json 与 docs/investment-playbook.md 的跨书闭环一致性。"""
    root = repo_root.resolve()
    issues: List[str] = []

    tp_path = root / "config" / "target_portfolio.json"
    books_path = root / "config" / "classic_books.json"
    playbook_path = root / "docs" / "investment-playbook.md"

    tp_cfg, tp_err = _load_json_dict(tp_path)
    if tp_err:
        issues.append(f"`config/target_portfolio.json` {tp_err}")

    books_cfg, books_err = _load_json_dict(books_path)
    if books_err:
        issues.append(f"`config/classic_books.json` {books_err}")

    playbook_text = ""
    if not playbook_path.is_file():
        issues.append("缺少 `docs/investment-playbook.md` 6 槽位投资总纲")
    else:
        playbook_text = playbook_path.read_text(encoding="utf-8", errors="replace")
        if not playbook_text.strip():
            issues.append("`docs/investment-playbook.md` 内容为空")

    # 1) 校验 target_portfolio.json 的 empirical_benchmark_anchor
    valid_slots: Dict[str, str] = {}
    anchor = tp_cfg.get("empirical_benchmark_anchor") if isinstance(tp_cfg, Mapping) else None
    pure_eq_codes: List[str] = []
    if not isinstance(anchor, Mapping):
        issues.append("`config/target_portfolio.json` 缺少 `empirical_benchmark_anchor` 共用母本基准")
    else:
        raw_eq = anchor.get("pure_equity_5m_etf")
        if isinstance(raw_eq, Mapping):
            raw_eq = raw_eq.get("codes")
        if not isinstance(raw_eq, Sequence) or isinstance(raw_eq, (str, bytes)):
            issues.append("`empirical_benchmark_anchor.pure_equity_5m_etf` 必须为非空 ETF 代码数组")
        else:
            pure_eq_codes = [str(c).strip() for c in raw_eq if str(c).strip()]
            if len(pure_eq_codes) != 5 or len(set(pure_eq_codes)) != 5:
                issues.append(
                    f"`empirical_benchmark_anchor.pure_equity_5m_etf` 必须包含 5 只不重复核心权益 ETF（当前 {pure_eq_codes}）"
                )
            bad_comm = [c for c in pure_eq_codes if c in _COMMODITY_CODES]
            if bad_comm:
                issues.append(
                    f"`empirical_benchmark_anchor.pure_equity_5m_etf` 严禁混入黄金/商品标的: {bad_comm}"
                )

        gold_raw = anchor.get("gold_independent_etf")
        gold_code = str(gold_raw.get("code") if isinstance(gold_raw, Mapping) else (gold_raw or "")).strip()
        if not gold_code:
            issues.append("`empirical_benchmark_anchor.gold_independent_etf` 缺失")
        ref_w = (
            gold_raw.get("reference_weight")
            if isinstance(gold_raw, Mapping) and "reference_weight" in gold_raw
            else anchor.get("reference_weight", anchor.get("gold_reference_weight"))
        )
        rng = (
            gold_raw.get("allowed_range")
            if isinstance(gold_raw, Mapping) and "allowed_range" in gold_raw
            else anchor.get("allowed_range", anchor.get("gold_allowed_range"))
        )
        try:
            ref_w_f = float(ref_w)
            if not (0.0 <= ref_w_f <= 0.10):
                issues.append(f"`empirical_benchmark_anchor` 黄金参考权重 {ref_w_f} 超出 [0.0, 0.10]")
        except (TypeError, ValueError):
            issues.append("`empirical_benchmark_anchor` 缺少合法数值型黄金 `reference_weight`")

        if (
            not isinstance(rng, Sequence)
            or isinstance(rng, (str, bytes))
            or len(rng) != 2
            or not (0.0 <= float(rng[0]) <= float(rng[1]) <= 0.10)
        ):
            issues.append("`empirical_benchmark_anchor` 黄金 `allowed_range` 必须为 [0.0, 0.10] 内的二元区间")

        fi = anchor.get("true_fixed_income_etfs")
        if not isinstance(fi, Mapping):
            issues.append("`empirical_benchmark_anchor.true_fixed_income_etfs` 缺失")
        else:
            for req_k in ("short", "mid_5y", "long_10y", "prohibited_30y"):
                if not str(fi.get(req_k) or "").strip():
                    issues.append(f"`empirical_benchmark_anchor.true_fixed_income_etfs` 缺少 `{req_k}`")

        slots_raw = anchor.get("playbook_slots")
        if not isinstance(slots_raw, Mapping):
            issues.append("`empirical_benchmark_anchor.playbook_slots` 缺失")
        else:
            for sid in CANONICAL_PLAYBOOK_SLOTS:
                label = str(slots_raw.get(sid) or "").strip()
                if not label:
                    issues.append(f"`empirical_benchmark_anchor.playbook_slots` 缺少规范槽位 `{sid}`")
                else:
                    valid_slots[sid] = label

    slot_set = set(valid_slots.keys()) or set(CANONICAL_PLAYBOOK_SLOTS.keys())

    # 2) 校验 classic_books.json 的槽位、原型映射与已完成书闭环元数据
    books = books_cfg.get("books") if isinstance(books_cfg, Mapping) else None
    completed_books: List[Mapping[str, Any]] = []
    book_count = 0
    if not isinstance(books, list) or not books:
        issues.append("`config/classic_books.json` 缺少非空 `books` 列表")
    else:
        book_count = len(books)
        for b in books:
            if not isinstance(b, Mapping):
                issues.append("`config/classic_books.json` 存在非对象书籍条目")
                continue
            bid = str(b.get("book_id") or b.get("title") or "?")
            tslots = b.get("target_slots")
            if not isinstance(tslots, list) or not tslots:
                issues.append(f"`classic_books.json` 书籍 `{bid}` 缺少非空 `target_slots`")
            else:
                bad_slots = [s for s in tslots if str(s) not in slot_set]
                if bad_slots:
                    issues.append(f"`classic_books.json` 书籍 `{bid}` 含非法槽位: {bad_slots}")

            mode = str(b.get("recommended_study_mode") or "").strip()
            if mode not in ALLOWED_STUDY_MODES:
                issues.append(
                    f"`classic_books.json` 书籍 `{bid}` 的 `recommended_study_mode={mode!r}` 不在允许集合 {ALLOWED_STUDY_MODES}"
                )

            if str(b.get("status") or "").strip() == "completed":
                completed_books.append(b)
                for req_f in ("completed_at", "article_id", "brief_id", "feishu_record_id", "portfolio_blueprint_revision"):
                    if not str(b.get(req_f) or "").strip():
                        issues.append(f"已完成书籍 `{bid}` 缺少闭环元数据 `{req_f}`")
                dtier = str(b.get("decision_tier") or "").strip()
                if dtier not in CANONICAL_DECISION_TIERS:
                    issues.append(f"已完成书籍 `{bid}` 的 `decision_tier={dtier!r}` 不在规范四档内")
                rids = b.get("rule_ids")
                if not isinstance(rids, list):
                    issues.append(f"已完成书籍 `{bid}` 缺少列表字段 `rule_ids`")
                elif dtier.startswith(("A-", "B-")) and not rids:
                    issues.append(f"已完成书籍 `{bid}` 定档 {dtier} 但 `rule_ids` 为空")

    # 3) 校验 docs/investment-playbook.md 覆盖 6 槽位 + 已完成书台账 + 零删除线风险
    if playbook_text.strip():
        missing_slots_in_doc = [sid for sid in CANONICAL_PLAYBOOK_SLOTS if sid not in playbook_text]
        if missing_slots_in_doc:
            issues.append(f"`docs/investment-playbook.md` 缺少规范槽位说明: {missing_slots_in_doc}")

        tilde_hits = _has_paired_tilde_outside_code(playbook_text)
        if tilde_hits:
            issues.append(f"`docs/investment-playbook.md` 含成对 ASCII `~` 删除线风险: {tilde_hits[0]}")

        for cb in completed_books:
            bid = str(cb.get("book_id") or "")
            art_id = str(cb.get("article_id") or "")
            brief_id = str(cb.get("brief_id") or "")
            rec_id = str(cb.get("feishu_record_id") or "")
            if bid and bid not in playbook_text:
                issues.append(f"已完成书籍 `{bid}` 未在 `docs/investment-playbook.md` 台账中登记")
            if brief_id and brief_id not in playbook_text:
                issues.append(f"已完成书籍 `{bid}` 的 `brief_id={brief_id}` 未在 `docs/investment-playbook.md` 登记")
            if art_id and art_id not in playbook_text:
                issues.append(f"已完成书籍 `{bid}` 的 `article_id={art_id}` 未在 `docs/investment-playbook.md` 登记")
            if rec_id and rec_id not in playbook_text:
                issues.append(f"已完成书籍 `{bid}` 的 `feishu_record_id={rec_id}` 未在 `docs/investment-playbook.md` 登记")
            for rid in cb.get("rule_ids") or []:
                rid_s = str(rid).strip()
                if rid_s and rid_s not in playbook_text:
                    issues.append(f"已完成书籍 `{bid}` 的规则 `{rid_s}` 未在 `docs/investment-playbook.md` 登记")

    metrics = {
        "pure_equity_5m_count": len(pure_eq_codes),
        "playbook_slot_count": len(valid_slots),
        "classic_book_count": book_count,
        "completed_book_count": len(completed_books),
    }
    return PlaybookSyncReport(
        repo_root=str(root),
        passed=len(issues) == 0,
        issues=issues,
        metrics=metrics,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic Cross-Book Closed-Loop Consistency Validator (target_portfolio / classic_books / investment-playbook)"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Enforce closed-loop gate: exit 1 if any inconsistency is found.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=DEFAULT_REPO_ROOT,
        help="Override repository root directory.",
    )
    args = parser.parse_args(argv)

    rep = validate_playbook_closed_loop(args.repo_root)
    if args.json:
        sys.stdout.write(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2) + "\n")
    else:
        verdict = "PASS" if rep.passed else "FAIL"
        m = rep.metrics
        sys.stdout.write(
            f"Playbook Closed-Loop Check [{verdict}] "
            f"(equity={m.get('pure_equity_5m_count', 0)}, slots={m.get('playbook_slot_count', 0)}, "
            f"books={m.get('classic_book_count', 0)}, completed={m.get('completed_book_count', 0)}) "
            f"— {rep.repo_root}\n"
        )
        for iss in rep.issues:
            sys.stdout.write(f"  - [FAIL] {iss}\n")

    if args.check and not rep.passed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
