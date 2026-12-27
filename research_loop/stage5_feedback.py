"""Stage 5：三轴自动归因 + 飞书表 3 错题规则草案进化引擎 + 已批准护栏热区只读同步。

核心原则（纯确定性、零外部 LLM Key、严守写权限防火墙与统计样本红线）：
1. 拉取飞书表 2 `decisions` 已结算预测（`HIT`/`MISS`），联结本地只读 `var/trade_journal.db`
   实盘成交账本以及 `ResearchLoopStore` 原文/Stage 2 核验简报，执行三轴自动归因：
   - `EXECUTION_DISCIPLINE_ERROR` → 表 3 `行为纪律偏差` / `["个人红线卡", "Prompt4-复盘"]`
   - `DATA_OR_FACT_ERROR`         → 表 3 `AI口径或事实错` / `["Prompt2-事实", "stock-signal代码校验"]`
   - `SOURCE_LOGIC_ERROR`         → 表 3 `推理逻辑盲区` / `["Prompt1-快审", "Prompt3-红队"]`
   - `MARKET_TIMING_ERROR`        → 表 3 `概率过度自信` / `["Prompt3-红队", "Prompt4-复盘"]`
   - `GOOD_PROCESS_HIT` / `GOOD_PROCESS_BAD_LUCK`（正向/小样本合理失手，不生成错题补丁）
2. 表 3 错题候选补丁编译与幂等入库：
   - 同类 `feishu_root_cause` 出现 >= `min_recurrence`（默认 2）次即编译确定性候选规则补丁
     （`AUTO-RULE-<CODE>-<HASH6>`）；
   - 严格查重（按 `rule_id_name` 或同 `root_cause` + 同核心案例集去重，绝不重复建行）；
   - 物理强制经由 `DecisionSyncService.safe_upsert_table_record("rules", ..., record_id=None, strict=True)`
     仅建草稿行，严格写入 `lifecycle_status="草案待审"`，物理禁止写入 `"已注入生效"` / `"升维为代码校验"`，
     且绝不触碰表 3 人类不可写列 `effective_version`。
3. 统计样本红线（`N >= 20`）：
   - `settled_count < 20` 时强制置 `parameter_tuning_gate = "OBSERVATION_ONLY_SMALL_SAMPLE"`，
     严禁生成任何 `config/signal_weights.json` 或监测阈值修改补丁；
   - 即使 `settled_count >= 20` 也仅输出离线回测调参建议，绝不自动改写任何 `config/*.json`。
4. 显式只读同步已批准护栏：
   - 仅读取表 3 `lifecycle_status in ("已注入生效", "升维为代码校验")` 的人工审批规则，
     导出至 `cache_data/active_guardrails.json` 供 Stage 1/2 与未来 Prompt 只读引用。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from data_access.content.models import utc_now_iso
from data_access.paths import CACHE_DIR, PROJECT_ROOT
from decision_ops.evaluator import compute_brier_score, parse_prob_bucket
from decision_ops.feishu_bitable import extract_link_record_ids
from decision_ops.sync_service import (
    DEFAULT_CONFIG_PATH as DEFAULT_DECISION_SYNC_CONFIG_PATH,
    DecisionSyncService,
    WriteFirewallViolation,
    _extract_cell_text,
    _extract_iso_date,
    load_sync_config,
)

DEFAULT_TRADE_JOURNAL_DB_PATH: Path = PROJECT_ROOT / "var" / "trade_journal.db"
DEFAULT_ACTIVE_GUARDRAILS_PATH: Path = CACHE_DIR / "active_guardrails.json"
DEFAULT_TRADE_DISCIPLINE_PATH: Path = PROJECT_ROOT / "config" / "trade_discipline.json"

MIN_STATISTICAL_SAMPLE_SIZE: int = 20

# ── 飞书表 3 实表选项常量（100% 字面锁定）────────────────────────────────────

RULE_LIFECYCLE_DRAFT: str = "草案待审"
APPROVED_RULE_LIFECYCLE_STATUSES: Tuple[str, ...] = ("已注入生效", "升维为代码校验")
FORBIDDEN_WRITE_LIFECYCLE_STATUSES: frozenset[str] = frozenset(APPROVED_RULE_LIFECYCLE_STATUSES)

FEISHU_ROOT_CAUSE_OPTIONS: Tuple[str, ...] = (
    "AI口径或事实错",
    "推理逻辑盲区",
    "概率过度自信",
    "行为纪律偏差",
)

FEISHU_FEEDBACK_TARGET_OPTIONS: Tuple[str, ...] = (
    "Prompt1-快审",
    "Prompt2-事实",
    "Prompt3-红队",
    "Prompt4-复盘",
    "stock-signal代码校验",
    "个人红线卡",
)

# 与 config/decision_sync.json -> table_write_policies.rules.create_only_draft_fields 严格对齐
# 注意：effective_version 属于 rules.human_immutable_fields，绝不放入飞书写入负载
TABLE3_DRAFT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "rule_id_name",
        "root_cause",
        "linked_cases",
        "feedback_target",
        "patch_text",
        "lifecycle_status",
    }
)

PRIMARY_CAUSE_MAPPING: Dict[str, Dict[str, Any]] = {
    "EXECUTION_DISCIPLINE_ERROR": {
        "feishu_root_cause": "行为纪律偏差",
        "feedback_target": ["个人红线卡", "Prompt4-复盘"],
        "rule_code": "EXEC",
        "axis": "execution_discipline",
        "triggers_patch": True,
        "label_zh": "执行纪律偏差",
    },
    "DATA_OR_FACT_ERROR": {
        "feishu_root_cause": "AI口径或事实错",
        "feedback_target": ["Prompt2-事实", "stock-signal代码校验"],
        "rule_code": "FACT",
        "axis": "source_logic",
        "triggers_patch": True,
        "label_zh": "数据口径或事实错误",
    },
    "SOURCE_LOGIC_ERROR": {
        "feishu_root_cause": "推理逻辑盲区",
        "feedback_target": ["Prompt1-快审", "Prompt3-红队"],
        "rule_code": "LOGIC",
        "axis": "source_logic",
        "triggers_patch": True,
        "label_zh": "信源推理逻辑盲区",
    },
    "MARKET_TIMING_ERROR": {
        "feishu_root_cause": "概率过度自信",
        "feedback_target": ["Prompt3-红队", "Prompt4-复盘"],
        "rule_code": "TIMING",
        "axis": "market_timing",
        "triggers_patch": True,
        "label_zh": "概率过度自信或节奏错配",
    },
    "GOOD_PROCESS_HIT": {
        "feishu_root_cause": "",
        "feedback_target": [],
        "rule_code": "",
        "axis": "source_logic",
        "triggers_patch": False,
        "label_zh": "正向好过程命中",
    },
    "GOOD_PROCESS_BAD_LUCK": {
        "feishu_root_cause": "",
        "feedback_target": [],
        "rule_code": "",
        "axis": "market_timing",
        "triggers_patch": False,
        "label_zh": "好过程小样本失手",
    },
}

ROOT_CAUSE_TO_META: Dict[str, Dict[str, Any]] = {
    meta["feishu_root_cause"]: {**meta, "primary_cause": cause}
    for cause, meta in PRIMARY_CAUSE_MAPPING.items()
    if meta["feishu_root_cause"]
}

_CODE_6_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_CODE_5_HK_RE = re.compile(r"(?<!\d)(0\d{4})(?!\d)")

# 文本关键词判定表（与 decision_ops/evaluator.py 语义保持一致）
_DISCIPLINE_VIOLATION_KEYWORDS: Tuple[str, ...] = (
    "偏离",
    "违纪",
    "扛单",
    "追高",
    "冲动",
    "情绪",
    "反手",
    "未执行",
    "未止损",
    "破纪",
    "偷跑",
    "违背",
    "擅自",
    "频繁交易",
    "fomo",
)
_DISCIPLINE_OK_KEYWORDS: Tuple[str, ...] = ("按约", "守纪", "严格执行", "合规")

_FACT_DISSENT_KEYWORDS: Tuple[str, ...] = (
    "反驳",
    "修正",
    "口径",
    "事实错",
    "数据错",
    "失实",
    "误导",
    "有误",
    "核验失败",
    "口径冲突",
    "不一致",
    "异议",
    "造假",
    "错漏",
)
_FACT_BENIGN_PHRASES: Tuple[str, ...] = (
    "无异议",
    "未发现异议",
    "一致",
    "未抽检",
    "待盲抽",
    "本月待盲抽",
    "通过",
)

_GOOD_REASON_KEYWORDS: Tuple[str, ...] = ("有充分支持", "合理", "正确", "严谨", "扎实", "优", "清晰", "完备")
_BAD_REASON_KEYWORDS: Tuple[str, ...] = ("推理有误", "证据不足", "有误", "偏差", "错误", "漏洞", "差", "盲区", "拍脑袋", "缺乏依据")

_TIMING_MISMATCH_KEYWORDS: Tuple[str, ...] = ("窗口", "节奏", "过早", "过晚", "提前", "滞后", "时点", "周期错配", "太早", "太晚")

_TRADE_CHASE_KEYWORDS: Tuple[str, ...] = ("追高", "追涨", "fomo", "冲动", "情绪", "违纪", "扛单", "无计划", "反手")

_DEFAULT_ROUNDTRIP_DAYS: int = 7
_DEFAULT_CHASE_ADD_PCT: float = 0.02
_DEFAULT_UNDERPERFORM_GAP_PCT: float = 3.0


# ── 通用解析与辅助函数 ────────────────────────────────────────────────────────


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return None if (math.isnan(f) or math.isinf(f)) else f
    text = _extract_cell_text(value).replace("%", "").replace(",", "").strip()
    if not text:
        return None
    try:
        f = float(text)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except ValueError:
        return None


def _parse_iso_date_obj(raw: Any) -> Optional[date]:
    iso = _extract_iso_date(raw)
    if not iso:
        return None
    try:
        return datetime.strptime(iso, "%Y-%m-%d").date()
    except ValueError:
        return None


def _load_field_map(config: Optional[Mapping[str, Any]], table_key: str) -> Dict[str, str]:
    cfg: Mapping[str, Any]
    if config is not None:
        cfg = config
    else:
        try:
            cfg = load_sync_config(DEFAULT_DECISION_SYNC_CONFIG_PATH)
        except Exception:
            cfg = {}
    raw_map = (cfg.get("field_map") or {}).get(table_key) or {}
    return {
        str(k): str(v["name"])
        for k, v in raw_map.items()
        if isinstance(v, Mapping) and v.get("name")
    }


def _get_record_field(
    fields: Mapping[str, Any],
    logical_key: str,
    field_names: Mapping[str, str],
    aliases: Sequence[str] = (),
) -> Any:
    """兼容飞书中文列名与测试逻辑字段名提取单元格值。"""
    col_name = field_names.get(logical_key)
    if col_name and col_name in fields and fields[col_name] is not None:
        return fields[col_name]
    if logical_key in fields and fields[logical_key] is not None:
        return fields[logical_key]
    for alias in aliases:
        if alias in fields and fields[alias] is not None:
            return fields[alias]
    return None


def _normalize_outcome(raw: Any) -> str:
    text = _extract_cell_text(raw).strip()
    if not text:
        return ""
    upper = text.upper()
    if "DATA_UNAVAILABLE" in upper or "PENDING" in upper or "SPEC_ERROR" in upper:
        return ""
    if "HIT" in upper or text in {"符合", "1", "命中", "正确"}:
        return "HIT"
    if "MISS" in upper or text in {"不符合", "0", "未命中", "失误"}:
        return "MISS"
    return ""


def _extract_asset_codes(*texts: Any) -> List[str]:
    codes: List[str] = []
    seen: Set[str] = set()
    for raw in texts:
        text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False) if raw else ""
        if not text:
            continue
        for m in _CODE_6_RE.findall(text):
            if m not in seen:
                seen.add(m)
                codes.append(m)
        for m in _CODE_5_HK_RE.findall(text):
            if m not in seen:
                seen.add(m)
                codes.append(m)
    return codes


def _classify_reasoning_grade(grade_text: str) -> Tuple[bool, bool]:
    text = (grade_text or "").strip()
    if not text:
        return False, False
    bad = any(k in text for k in _BAD_REASON_KEYWORDS)
    good = (not bad) and any(k in text for k in _GOOD_REASON_KEYWORDS)
    return good, bad


def _derive_quadrant(explicit_quadrant: str, outcome: str, reasoning_grade: str) -> str:
    q = (explicit_quadrant or "").strip().upper()
    for token in ("Q1", "Q2", "Q3", "Q4"):
        if token in q:
            return token
    if outcome not in ("HIT", "MISS"):
        return ""
    good_reason, bad_reason = _classify_reasoning_grade(reasoning_grade)
    if good_reason and outcome == "HIT":
        return "Q1"
    if good_reason and outcome == "MISS":
        return "Q2"
    if bad_reason and outcome == "HIT":
        return "Q3"
    if bad_reason and outcome == "MISS":
        return "Q4"
    return ""


def _is_discipline_violation_text(discipline_status: str) -> bool:
    text = (discipline_status or "").strip()
    if not text:
        return False
    low = text.lower()
    if any(k in low for k in _DISCIPLINE_VIOLATION_KEYWORDS):
        return True
    return False


def _is_fact_dissent_text(dissent_text: str, note_text: str = "") -> bool:
    combined = f"{dissent_text or ''} {note_text or ''}".strip()
    if not combined:
        return False
    # 先剥离明确的良性无异议短语，避免 "无异议" 命中 "异议"
    cleaned = combined
    for benign in _FACT_BENIGN_PHRASES:
        cleaned = cleaned.replace(benign, "")
    cleaned = cleaned.strip()
    if not cleaned:
        return False
    return any(k in cleaned for k in _FACT_DISSENT_KEYWORDS)


def _normalize_weights(raw_weights: Mapping[str, float]) -> Dict[str, float]:
    axes = ("source_logic", "market_timing", "execution_discipline")
    cleaned = {ax: max(0.0, float(raw_weights.get(ax, 0.0))) for ax in axes}
    total = sum(cleaned.values())
    if total <= 0.0:
        return {"source_logic": 0.5, "market_timing": 0.25, "execution_discipline": 0.25}
    rounded = {ax: round(cleaned[ax] / total, 4) for ax in axes}
    diff = round(1.0 - sum(rounded.values()), 4)
    if diff != 0.0:
        dominant = max(axes, key=lambda ax: cleaned[ax])
        rounded[dominant] = round(rounded[dominant] + diff, 4)
    return rounded


def _normalize_decision_record(
    rec: Mapping[str, Any],
    field_names: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """将飞书表 2 原始记录或测试逻辑字典统一归一化为标准结算决策结构。"""
    fnames = field_names or _load_field_map(None, "decisions")
    if isinstance(rec.get("fields"), Mapping):
        fields: Mapping[str, Any] = rec["fields"]
        record_id = str(rec.get("record_id") or fields.get("record_id") or "").strip()
    else:
        fields = rec
        record_id = str(rec.get("record_id") or rec.get("decision_record_id") or "").strip()

    title = _extract_cell_text(_get_record_field(fields, "title", fnames))
    risk_tier = _extract_cell_text(_get_record_field(fields, "risk_tier", fnames))
    entry_date = _extract_iso_date(_get_record_field(fields, "entry_date", fnames))
    due_date = _extract_iso_date(_get_record_field(fields, "due_date", fnames))
    settled_at_raw = _get_record_field(fields, "auto_settled_at", fnames, aliases=("settled_at",))
    settled_at = _extract_iso_date(settled_at_raw) or _extract_cell_text(settled_at_raw) or (due_date or "")
    settlement_status = _extract_cell_text(
        _get_record_field(fields, "auto_settlement_status", fnames, aliases=("settlement_status",))
    )

    auto_outcome_raw = _extract_cell_text(
        _get_record_field(
            fields,
            "auto_actual_outcome",
            fnames,
            aliases=("auto_outcome", "outcome"),
        )
    )
    legacy_outcome_raw = _extract_cell_text(_get_record_field(fields, "legacy_outcome", fnames))
    auto_outcome = _normalize_outcome(auto_outcome_raw) or _normalize_outcome(legacy_outcome_raw)

    prob_raw = _get_record_field(fields, "prob_bucket", fnames)
    prob_bucket = _extract_cell_text(prob_raw)
    prob_value = parse_prob_bucket(prob_raw)

    brier_val = _safe_float(
        _get_record_field(fields, "auto_brier_score", fnames, aliases=("brier_score",))
    )
    if brier_val is None and prob_raw is not None and auto_outcome:
        brier_val = compute_brier_score(prob_raw, auto_outcome)

    return_pct = _safe_float(
        _get_record_field(fields, "auto_return_pct", fnames, aliases=("return_pct",))
    )
    excess_pct = _safe_float(
        _get_record_field(
            fields,
            "auto_excess_vs_benchmark",
            fnames,
            aliases=("excess_pct", "auto_excess_pct"),
        )
    )
    paper_alpha = _safe_float(
        _get_record_field(
            fields,
            "auto_alpha_vs_paper",
            fnames,
            aliases=("paper_alpha", "alpha_vs_paper"),
        )
    )

    human_reasoning_grade = _extract_cell_text(
        _get_record_field(fields, "human_reasoning_grade", fnames, aliases=("reasoning_grade",))
    )
    explicit_quadrant = _extract_cell_text(
        _get_record_field(fields, "auto_quadrant", fnames, aliases=("quadrant",))
    )
    auto_quadrant = _derive_quadrant(explicit_quadrant, auto_outcome, human_reasoning_grade)

    discipline_status = _extract_cell_text(_get_record_field(fields, "discipline_status", fnames))
    spot_check_dissent = _extract_cell_text(_get_record_field(fields, "spot_check_dissent", fnames))
    spot_check_note = _extract_cell_text(_get_record_field(fields, "spot_check_note", fnames))
    auto_kill_status = _extract_cell_text(_get_record_field(fields, "auto_kill_status", fnames))
    paper_benchmark_key = _extract_cell_text(_get_record_field(fields, "paper_benchmark_key", fnames))

    eval_spec_json = _extract_cell_text(_get_record_field(fields, "eval_spec_json", fnames))
    kill_spec_json = _extract_cell_text(_get_record_field(fields, "kill_spec_json", fnames))

    source_article_raw = _get_record_field(
        fields,
        "source_article",
        fnames,
        aliases=("source_article_record_ids",),
    )
    source_article_record_ids = extract_link_record_ids(source_article_raw)

    rule_patches_raw = _get_record_field(fields, "rule_patches", fnames)
    rule_patch_record_ids = extract_link_record_ids(rule_patches_raw)

    explicit_codes = fields.get("asset_codes") or rec.get("asset_codes")
    if isinstance(explicit_codes, (list, tuple, set)):
        asset_codes = [str(c).strip() for c in explicit_codes if str(c).strip()]
    else:
        asset_codes = []
    for code in _extract_asset_codes(eval_spec_json, kill_spec_json, title):
        if code not in asset_codes:
            asset_codes.append(code)

    return {
        "record_id": record_id,
        "title": title,
        "risk_tier": risk_tier,
        "entry_date": entry_date,
        "due_date": due_date,
        "settled_at": settled_at,
        "settlement_status": settlement_status,
        "auto_outcome": auto_outcome,
        "auto_outcome_raw": auto_outcome_raw or legacy_outcome_raw,
        "auto_brier_score": brier_val,
        "auto_return_pct": return_pct,
        "auto_excess_vs_benchmark": excess_pct,
        "auto_alpha_vs_paper": paper_alpha,
        "auto_quadrant": auto_quadrant,
        "human_reasoning_grade": human_reasoning_grade,
        "discipline_status": discipline_status,
        "prob_bucket": prob_bucket,
        "prob_value": prob_value,
        "spot_check_dissent": spot_check_dissent,
        "spot_check_note": spot_check_note,
        "auto_kill_status": auto_kill_status,
        "paper_benchmark_key": paper_benchmark_key,
        "eval_spec_json": eval_spec_json,
        "kill_spec_json": kill_spec_json,
        "source_article_record_ids": source_article_record_ids,
        "rule_patch_record_ids": rule_patch_record_ids,
        "asset_codes": asset_codes,
        "article_id": str(rec.get("article_id") or fields.get("article_id") or "").strip(),
        "source_key": str(rec.get("source_key") or fields.get("source_key") or "").strip(),
        "research_brief": rec.get("research_brief") or fields.get("research_brief"),
        "raw_fields": dict(fields),
    }


# ── 1. 拉取已结算预测 & 只读索引实盘交易账本 ──────────────────────────────────


def load_settled_decisions(
    sync_service: Optional[DecisionSyncService] = None,
    *,
    decisions_override: Optional[Sequence[Mapping[str, Any]]] = None,
    config: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """拉取并筛选表 2 `decisions` 已结算记录（`HIT`/`MISS` 或已结算/闭环且具备结果）。

    支持注入 `decisions_override` 供全离线单测。
    """
    resolved_config = config if config is not None else (sync_service.config if sync_service is not None else None)
    field_names = _load_field_map(resolved_config, "decisions")

    if decisions_override is not None:
        raw_records = list(decisions_override)
    elif sync_service is not None:
        raw_records = sync_service.bitable.list_records(
            sync_service.base_token,
            sync_service.decisions_table_id,
        )
    else:
        return []

    settled: List[Dict[str, Any]] = []
    for raw in raw_records:
        if not isinstance(raw, Mapping):
            continue
        norm = _normalize_decision_record(raw, field_names=field_names)
        outcome = norm["auto_outcome"]
        settle_upper = (norm["settlement_status"] or "").upper()
        disc = norm["discipline_status"] or ""

        is_settled_outcome = outcome in ("HIT", "MISS")
        outcome_raw_upper = (norm["auto_outcome_raw"] or "").upper()
        is_invalid_outcome = any(
            tok in outcome_raw_upper for tok in ("DATA_UNAVAILABLE", "SPEC_ERROR", "PENDING")
        )
        is_settled_status = (
            settle_upper in {"SETTLED", "已结算", "CLOSED"}
            or disc == "闭环锁定"
        )
        # 仅纳入有明确 HIT/MISS 结算结果，或状态已结算/闭环且非缺数据/异常的记录
        if is_settled_outcome or (
            is_settled_status
            and not is_invalid_outcome
            and settle_upper not in {"PENDING", "DATA_UNAVAILABLE", "SPEC_ERROR"}
        ):
            settled.append(norm)

    return settled


def load_trade_journal_index(
    trade_db_path: Optional[Path] = DEFAULT_TRADE_JOURNAL_DB_PATH,
) -> Dict[str, Any]:
    """只读查询 `var/trade_journal.db`（`trades` 表），按标的与日期窗索引实盘成交。

    无库、无表或表为空时安全返回空索引，不报错；全部连接经 `closing()` 显式关闭（零 ResourceWarning）。
    """
    empty_index: Dict[str, Any] = {
        "available": False,
        "db_path": str(trade_db_path) if trade_db_path is not None else "",
        "total_trades": 0,
        "by_symbol": {},
        "all_trades": [],
        "snapshots_by_symbol": {},
    }
    if trade_db_path is None:
        return empty_index
    db_file = Path(trade_db_path)
    if not db_file.is_file():
        return empty_index

    try:
        uri = f"file:{db_file.resolve()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error:
            conn = sqlite3.connect(str(db_file), timeout=5.0)

        with closing(conn):
            conn.row_factory = sqlite3.Row
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='trades'"
            ).fetchone()
            if tbl is None:
                return empty_index

            rows = conn.execute(
                """
                SELECT trade_date, trade_time, etf_code, etf_name, action,
                       shares, price, amount, fee, strategy_tag, reason, source
                FROM trades
                ORDER BY trade_date ASC, trade_time ASC, id ASC
                """
            ).fetchall()

            by_symbol: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            all_trades: List[Dict[str, Any]] = []
            for r in rows:
                item = {
                    "trade_date": str(r["trade_date"] or "").strip()[:10],
                    "trade_time": str(r["trade_time"] or "").strip(),
                    "etf_code": str(r["etf_code"] or "").strip(),
                    "etf_name": str(r["etf_name"] or "").strip(),
                    "action": str(r["action"] or "").strip().upper(),
                    "shares": float(r["shares"] or 0.0),
                    "price": float(r["price"] or 0.0),
                    "amount": float(r["amount"] or 0.0),
                    "fee": float(r["fee"] or 0.0),
                    "strategy_tag": str(r["strategy_tag"] or "").strip(),
                    "reason": str(r["reason"] or "").strip(),
                    "source": str(r["source"] or "").strip(),
                }
                all_trades.append(item)
                if item["etf_code"]:
                    by_symbol[item["etf_code"]].append(item)

            snapshots_by_symbol: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            snap_tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='broker_position_snapshots'"
            ).fetchone()
            if snap_tbl is not None:
                snap_rows = conn.execute(
                    """
                    SELECT snapshot_date, etf_code, etf_name, current_price,
                           avg_buy_price, return_pct, weight_pct, shares, note
                    FROM broker_position_snapshots
                    ORDER BY snapshot_date ASC
                    """
                ).fetchall()
                for sr in snap_rows:
                    code = str(sr["etf_code"] or "").strip()
                    if not code:
                        continue
                    snapshots_by_symbol[code].append(
                        {
                            "snapshot_date": str(sr["snapshot_date"] or "").strip()[:10],
                            "etf_code": code,
                            "etf_name": str(sr["etf_name"] or "").strip(),
                            "current_price": _safe_float(sr["current_price"]),
                            "avg_buy_price": _safe_float(sr["avg_buy_price"]),
                            "return_pct": _safe_float(sr["return_pct"]),
                            "weight_pct": _safe_float(sr["weight_pct"]),
                            "shares": _safe_float(sr["shares"]),
                            "note": str(sr["note"] or "").strip(),
                        }
                    )

            return {
                "available": len(all_trades) > 0 or len(snapshots_by_symbol) > 0,
                "db_path": str(db_file),
                "total_trades": len(all_trades),
                "by_symbol": dict(by_symbol),
                "all_trades": all_trades,
                "snapshots_by_symbol": dict(snapshots_by_symbol),
            }
    except Exception:
        return empty_index


def _load_discipline_thresholds() -> Tuple[int, float]:
    roundtrip_days = _DEFAULT_ROUNDTRIP_DAYS
    chase_pct = _DEFAULT_CHASE_ADD_PCT
    try:
        if DEFAULT_TRADE_DISCIPLINE_PATH.is_file():
            data = json.loads(DEFAULT_TRADE_DISCIPLINE_PATH.read_text(encoding="utf-8"))
            freq = data.get("frequency") or {}
            add_pos = data.get("add_position") or {}
            if freq.get("min_roundtrip_days") is not None:
                roundtrip_days = max(1, int(freq["min_roundtrip_days"]))
            if add_pos.get("warn_chase_add_above_pct") is not None:
                chase_pct = max(0.005, float(add_pos["warn_chase_add_above_pct"]))
    except Exception:
        pass
    return roundtrip_days, chase_pct


def _inspect_window_trades(
    trade_index: Optional[Mapping[str, Any]],
    asset_codes: Sequence[str],
    entry_date: Optional[str],
    due_date: Optional[str],
    *,
    pad_days_before: int = 3,
    pad_days_after: int = 5,
) -> Dict[str, Any]:
    """按标的代码与观察日期窗检索实盘成交并提取纪律偏差指标。"""
    empty: Dict[str, Any] = {
        "matched_trades": 0,
        "buy_count": 0,
        "sell_count": 0,
        "realized_return_pct": None,
        "rapid_roundtrip": False,
        "chase_buy_detected": False,
        "overtrading_in_window": False,
        "discipline_flags": [],
        "trades": [],
    }
    if not trade_index or not asset_codes:
        return empty
    by_symbol = trade_index.get("by_symbol")
    if not isinstance(by_symbol, Mapping):
        return empty

    d_start = _parse_iso_date_obj(entry_date)
    d_end = _parse_iso_date_obj(due_date)
    win_start = (d_start - timedelta(days=pad_days_before)).isoformat() if d_start else None
    win_end = (d_end + timedelta(days=pad_days_after)).isoformat() if d_end else None

    matched: List[Dict[str, Any]] = []
    for code in asset_codes:
        for tr in by_symbol.get(str(code).strip(), []):
            if not isinstance(tr, Mapping):
                continue
            action = str(tr.get("action") or "").upper()
            if action not in ("BUY", "SELL"):
                continue
            td = str(tr.get("trade_date") or "")[:10]
            if win_start and td and td < win_start:
                continue
            if win_end and td and td > win_end:
                continue
            matched.append(dict(tr))

    if not matched:
        return empty

    matched.sort(key=lambda x: (x.get("trade_date", ""), x.get("trade_time", "")))
    roundtrip_days, chase_pct = _load_discipline_thresholds()

    buys = [t for t in matched if t["action"] == "BUY"]
    sells = [t for t in matched if t["action"] == "SELL"]
    flags: List[str] = []

    # 1. 估算实盘窗口收益率（优先按买卖加权均价；否则参考 broker_position_snapshots）
    realized_return_pct: Optional[float] = None
    buy_shares = sum(float(t.get("shares") or 0.0) for t in buys if float(t.get("price") or 0.0) > 0)
    sell_shares = sum(float(t.get("shares") or 0.0) for t in sells if float(t.get("price") or 0.0) > 0)
    if buy_shares > 0 and sell_shares > 0:
        avg_buy = sum(float(t["shares"]) * float(t["price"]) for t in buys if float(t.get("price") or 0.0) > 0) / buy_shares
        avg_sell = sum(float(t["shares"]) * float(t["price"]) for t in sells if float(t.get("price") or 0.0) > 0) / sell_shares
        if avg_buy > 0:
            realized_return_pct = round((avg_sell / avg_buy - 1.0) * 100.0, 2)
    else:
        snaps = trade_index.get("snapshots_by_symbol") or {}
        for code in asset_codes:
            for sp in reversed(snaps.get(str(code).strip(), [])):
                s_dt = str(sp.get("snapshot_date") or "")[:10]
                if win_start and s_dt and s_dt < win_start:
                    continue
                if win_end and s_dt and s_dt > win_end:
                    continue
                if sp.get("return_pct") is not None:
                    realized_return_pct = round(float(sp["return_pct"]), 2)
                    break
            if realized_return_pct is not None:
                break

    # 2. 频繁反手 / 短周期来回倒腾检测（BUY <-> SELL 间隔 < min_roundtrip_days 或 >=2 次反向）
    rapid_roundtrip = False
    reversals = 0
    for prev, curr in zip(matched, matched[1:]):
        if prev["action"] != curr["action"]:
            reversals += 1
            d1 = _parse_iso_date_obj(prev.get("trade_date"))
            d2 = _parse_iso_date_obj(curr.get("trade_date"))
            if d1 and d2 and (d2 - d1).days < roundtrip_days:
                rapid_roundtrip = True
    if reversals >= 2:
        rapid_roundtrip = True
    if rapid_roundtrip:
        flags.append(f"RAPID_ROUNDTRIP(reversals={reversals})")

    # 3. 追高加仓 / 情绪违纪备注检测
    chase_buy_detected = False
    for tr in matched:
        tag_reason = f"{tr.get('strategy_tag', '')} {tr.get('reason', '')}".lower()
        if any(k in tag_reason for k in _TRADE_CHASE_KEYWORDS):
            chase_buy_detected = True
            flags.append(f"DISCIPLINE_TAG({tr.get('trade_date')}:{tr.get('strategy_tag') or tr.get('reason')})")
            break

    if not chase_buy_detected and len(buys) >= 2:
        for b1, b2 in zip(buys, buys[1:]):
            p1 = float(b1.get("price") or 0.0)
            p2 = float(b2.get("price") or 0.0)
            d1 = _parse_iso_date_obj(b1.get("trade_date"))
            d2 = _parse_iso_date_obj(b2.get("trade_date"))
            if p1 > 0 and p2 >= p1 * (1.0 + chase_pct) and d1 and d2 and (d2 - d1).days <= 5:
                chase_buy_detected = True
                flags.append(f"CHASE_BUY({b1['trade_date']}@{p1:.3f}->{b2['trade_date']}@{p2:.3f})")
                break

    # 4. 窗口高频交易检测（14 天内同标的 >=4 笔）
    overtrading = False
    if len(matched) >= 4:
        for i in range(len(matched) - 3):
            di = _parse_iso_date_obj(matched[i].get("trade_date"))
            dj = _parse_iso_date_obj(matched[i + 3].get("trade_date"))
            if di and dj and (dj - di).days <= 14:
                overtrading = True
                flags.append(f"OVERTRADING_14D(count={len(matched)})")
                break

    return {
        "matched_trades": len(matched),
        "buy_count": len(buys),
        "sell_count": len(sells),
        "realized_return_pct": realized_return_pct,
        "rapid_roundtrip": rapid_roundtrip,
        "chase_buy_detected": chase_buy_detected,
        "overtrading_in_window": overtrading,
        "discipline_flags": flags,
        "trades": matched,
    }


# ── Store 上下文回溯辅助 ──────────────────────────────────────────────────────


def _build_store_lookup_caches(
    store: Optional[Any],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """一次性预加载 store 文章与 Stage 2 简报索引，避免逐条归因重复扫表。"""
    by_feishu_id: Dict[str, Dict[str, Any]] = {}
    by_title: Dict[str, Dict[str, Any]] = {}
    briefs_by_article: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    if store is None:
        return by_feishu_id, by_title, briefs_by_article

    list_articles = getattr(store, "list_articles", None)
    if callable(list_articles):
        try:
            for art in list_articles(limit=500, include_body=False):
                if not isinstance(art, Mapping):
                    continue
                art_dict = dict(art)
                frid = str(art_dict.get("feishu_record_id") or "").strip()
                if frid:
                    by_feishu_id[frid] = art_dict
                t = str(art_dict.get("title") or "").strip().lower()
                if t:
                    by_title[t] = art_dict
        except Exception:
            pass

    list_briefs = getattr(store, "list_research_briefs", None)
    if callable(list_briefs):
        try:
            for br in list_briefs(limit=500):
                if not isinstance(br, Mapping):
                    continue
                aid = str(br.get("article_id") or "").strip()
                if aid:
                    briefs_by_article[aid].append(dict(br))
        except Exception:
            pass

    return by_feishu_id, by_title, dict(briefs_by_article)


def _resolve_article_and_briefs(
    decision: Mapping[str, Any],
    *,
    store: Optional[Any],
    articles_by_feishu_id: Optional[Mapping[str, Mapping[str, Any]]],
    articles_by_title: Optional[Mapping[str, Mapping[str, Any]]],
    briefs_by_article: Optional[Mapping[str, Sequence[Mapping[str, Any]]]],
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """经 `source_article` record_id、article_id 或标题回溯 `article_id`、`source_key` 与关联 `ResearchBrief`。"""
    article_id = str(decision.get("article_id") or "").strip()
    source_key = str(decision.get("source_key") or "").strip()
    matched_article: Optional[Mapping[str, Any]] = None

    by_fid = articles_by_feishu_id or {}
    by_title = articles_by_title or {}

    if not article_id or not source_key:
        for fid in decision.get("source_article_record_ids") or []:
            if fid in by_fid:
                matched_article = by_fid[fid]
                break

    if matched_article is None and article_id and store is not None:
        load_art = getattr(store, "load_article", None)
        if callable(load_art):
            try:
                art_obj = load_art(article_id, include_body=False)
                if art_obj is not None:
                    matched_article = art_obj.to_dict() if hasattr(art_obj, "to_dict") else dict(art_obj)
            except Exception:
                pass

    if matched_article is None and (not article_id or not source_key):
        norm_title = str(decision.get("title") or "").strip().lower()
        if norm_title:
            if norm_title in by_title:
                matched_article = by_title[norm_title]
            else:
                # 允许命题包含原文标题（或原文标题包含命题主干）的轻量回溯
                for art_title, art_rec in by_title.items():
                    if len(art_title) >= 6 and (art_title in norm_title or norm_title in art_title):
                        matched_article = art_rec
                        break

    if matched_article is not None:
        if not article_id:
            article_id = str(matched_article.get("article_id") or "").strip()
        if not source_key:
            source_key = str(matched_article.get("source_key") or "").strip()

    briefs: List[Dict[str, Any]] = []
    inline_brief = decision.get("research_brief")
    if isinstance(inline_brief, Mapping):
        briefs.append(dict(inline_brief))
    if article_id:
        if briefs_by_article is not None and article_id in briefs_by_article:
            briefs.extend(dict(b) for b in briefs_by_article[article_id])
        elif store is not None:
            list_briefs = getattr(store, "list_research_briefs", None)
            if callable(list_briefs):
                try:
                    briefs.extend(dict(b) for b in list_briefs(article_id=article_id, limit=5))
                except Exception:
                    pass

    return article_id, source_key, briefs


def _brief_has_fact_veto_or_conflict(briefs: Sequence[Mapping[str, Any]]) -> Tuple[bool, str]:
    for br in briefs:
        verdict = str(br.get("verdict") or "").strip().upper()
        if verdict == "VETO" or "VETO" in verdict:
            return True, f"Stage 2 ResearchBrief verdict={verdict} (brief_id={br.get('brief_id', '-')})"
        metrics = br.get("metrics") or {}
        if isinstance(metrics, Mapping):
            guardrails = metrics.get("guardrails") or br.get("guardrails") or []
            if isinstance(guardrails, Sequence):
                for g in guardrails:
                    if isinstance(g, Mapping) and str(g.get("verdict") or "").upper() == "VETO":
                        return True, f"Stage 2 护栏 {g.get('rule_id', '')} VETO: {g.get('detail', '')}"
            if metrics.get("fact_conflict") or metrics.get("metric_conflict"):
                return True, f"Stage 2 口径核验冲突: {metrics.get('fact_conflict') or metrics.get('metric_conflict')}"
        summary = str(br.get("summary_md") or "")
        if any(tok in summary for tok in ("口径冲突", "事实错误", "FACT_ERROR", "DATA_CONFLICT")):
            return True, "Stage 2 简报摘要存在口径/事实冲突标记"
    return False, ""


# ── 2. 三轴自动归因器 ─────────────────────────────────────────────────────────


def attribute_decision(
    decision: Mapping[str, Any],
    *,
    trade_index: Optional[Mapping[str, Any]] = None,
    store: Optional[Any] = None,
    briefs_by_article: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
    articles_by_feishu_id: Optional[Mapping[str, Mapping[str, Any]]] = None,
    articles_by_title: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """对单条已结算预测执行三轴自动归因，输出标准 `PostMortem` 字典。

    三轴：
    - `source_logic`（信源/事实与逻辑轴）
    - `market_timing`（市场节奏与概率校准轴）
    - `execution_discipline`（实盘执行纪律轴）
    """
    if isinstance(decision.get("fields"), Mapping) or "auto_outcome" not in decision:
        dec = _normalize_decision_record(decision)
    else:
        dec = dict(decision)

    record_id = str(dec.get("record_id") or "").strip()
    title = str(dec.get("title") or record_id).strip()
    outcome = str(dec.get("auto_outcome") or "").strip().upper()
    brier = _safe_float(dec.get("auto_brier_score"))
    return_pct = _safe_float(dec.get("auto_return_pct"))
    excess_pct = _safe_float(dec.get("auto_excess_vs_benchmark"))
    paper_alpha = _safe_float(dec.get("auto_alpha_vs_paper"))
    prob_bucket = str(dec.get("prob_bucket") or "").strip()
    prob_val = dec.get("prob_value")
    if prob_val is None:
        prob_val = parse_prob_bucket(prob_bucket)
    reasoning_grade = str(dec.get("human_reasoning_grade") or "").strip()
    quadrant = _derive_quadrant(str(dec.get("auto_quadrant") or ""), outcome, reasoning_grade)
    discipline_status = str(dec.get("discipline_status") or "").strip()
    spot_check_dissent = str(dec.get("spot_check_dissent") or "").strip()
    spot_check_note = str(dec.get("spot_check_note") or "").strip()
    auto_kill_status = str(dec.get("auto_kill_status") or "").strip().upper()
    settled_at = str(dec.get("settled_at") or dec.get("due_date") or "").strip()
    asset_codes = list(dec.get("asset_codes") or [])

    if brier is None and prob_val is not None and outcome in ("HIT", "MISS"):
        brier = compute_brier_score(prob_val, outcome)

    # 1. 回溯原文与 Stage 2 简报
    article_id, source_key, briefs = _resolve_article_and_briefs(
        dec,
        store=store,
        articles_by_feishu_id=articles_by_feishu_id,
        articles_by_title=articles_by_title,
        briefs_by_article=briefs_by_article,
    )

    # 2. 联结本地实盘交割单
    trade_summary = _inspect_window_trades(
        trade_index,
        asset_codes,
        dec.get("entry_date"),
        dec.get("due_date"),
    )

    # 3. 收集三轴溯源证据与分轴原始信号强度
    evidence: List[Dict[str, Any]] = []
    axis_scores: Dict[str, float] = {
        "source_logic": 0.0,
        "market_timing": 0.0,
        "execution_discipline": 0.0,
    }

    # --- 轴 3：行为纪律偏差信号 ---
    disc_table_breach = _is_discipline_violation_text(discipline_status)
    if disc_table_breach:
        axis_scores["execution_discipline"] += 1.0
        evidence.append(
            {
                "axis": "execution_discipline",
                "source": "feishu_table2:discipline_status",
                "signal": "TABLE2_DISCIPLINE_BREACH",
                "detail": f"表 2 纪律执行状态标明偏差：{discipline_status}",
            }
        )

    realized_ret = trade_summary.get("realized_return_pct")
    underperform_vs_obj = False
    if (outcome == "HIT" or (return_pct is not None and return_pct > 0.0)) and realized_ret is not None:
        obj_ref = return_pct if return_pct is not None else 0.0
        gap = obj_ref - realized_ret
        if gap >= _DEFAULT_UNDERPERFORM_GAP_PCT or (obj_ref >= 2.0 and realized_ret < 0.0):
            underperform_vs_obj = True
            axis_scores["execution_discipline"] += 0.9
            evidence.append(
                {
                    "axis": "execution_discipline",
                    "source": "trade_journal.db",
                    "signal": "REALIZED_UNDERPERFORM_VS_OBJECTIVE",
                    "detail": f"客观收益 {obj_ref:+.2f}%({outcome})，但实盘成交估算收益仅 {realized_ret:+.2f}%（落后 {gap:.2f}pp）",
                }
            )

    trade_discipline_breach = bool(
        trade_summary.get("rapid_roundtrip")
        or trade_summary.get("chase_buy_detected")
        or trade_summary.get("overtrading_in_window")
    )
    if trade_discipline_breach:
        axis_scores["execution_discipline"] += 0.85
        evidence.append(
            {
                "axis": "execution_discipline",
                "source": "trade_journal.db",
                "signal": "TRADE_JOURNAL_DISCIPLINE_FLAGS",
                "detail": f"实盘交割单检测到纪律偏差：{', '.join(trade_summary.get('discipline_flags') or [])}",
            }
        )

    has_exec_error = disc_table_breach or underperform_vs_obj or trade_discipline_breach

    # --- 轴 1A：AI 口径或事实错信号 ---
    fact_dissent = _is_fact_dissent_text(spot_check_dissent, spot_check_note)
    if fact_dissent:
        axis_scores["source_logic"] += 1.0
        evidence.append(
            {
                "axis": "source_logic",
                "source": "feishu_table2:spot_check_dissent",
                "signal": "SPOT_CHECK_FACT_DISSENT",
                "detail": f"一手源抽检存在口径/事实异议：{spot_check_dissent or spot_check_note}",
            }
        )

    brief_fact_conflict, brief_conflict_detail = _brief_has_fact_veto_or_conflict(briefs)
    if brief_fact_conflict:
        axis_scores["source_logic"] += 0.95
        evidence.append(
            {
                "axis": "source_logic",
                "source": "research_loop.db:research_briefs",
                "signal": "STAGE2_BRIEF_VETO_OR_CONFLICT",
                "detail": brief_conflict_detail,
            }
        )

    has_fact_error = fact_dissent or brief_fact_conflict

    # --- 轴 1B：推理逻辑盲区信号 ---
    good_reason, bad_reason = _classify_reasoning_grade(reasoning_grade)
    is_q4 = quadrant == "Q4" or (outcome == "MISS" and bad_reason)
    is_q3 = quadrant == "Q3" or (outcome == "HIT" and bad_reason)
    is_q2 = quadrant == "Q2" or (outcome == "MISS" and good_reason)
    is_q1 = quadrant == "Q1" or (outcome == "HIT" and good_reason)

    if is_q4:
        axis_scores["source_logic"] += 0.9
        evidence.append(
            {
                "axis": "source_logic",
                "source": "feishu_table2:human_reasoning_grade",
                "signal": "Q4_LOGIC_BLINDSPOT",
                "detail": f"Q4 盲区：客观 {outcome} 且推理质量评估为「{reasoning_grade or 'Q4'}」",
            }
        )
    elif is_q3:
        axis_scores["source_logic"] += 0.85
        evidence.append(
            {
                "axis": "source_logic",
                "source": "feishu_table2:human_reasoning_grade",
                "signal": "Q3_LUCKY_HIT_FLAWED_LOGIC",
                "detail": f"Q3 狗屎运：客观 {outcome} 但推理质量存在缺陷「{reasoning_grade or 'Q3'}」",
            }
        )

    # --- 轴 2：概率过度自信 / 市场节奏错配信号 ---
    high_prob_miss = outcome == "MISS" and prob_val is not None and prob_val >= 0.80
    high_brier_miss = outcome == "MISS" and brier is not None and brier >= 0.36
    timing_note_hint = any(k in f"{spot_check_note} {reasoning_grade}" for k in _TIMING_MISMATCH_KEYWORDS)
    timing_mismatch_q2 = (
        outcome == "MISS"
        and is_q2
        and (
            high_prob_miss
            or high_brier_miss
            or (prob_val is not None and prob_val >= 0.70)
            or auto_kill_status == "TRIGGERED"
            or timing_note_hint
        )
    )

    if high_prob_miss:
        axis_scores["market_timing"] += 1.0
        evidence.append(
            {
                "axis": "market_timing",
                "source": "feishu_table2:prob_bucket",
                "signal": "HIGH_CONFIDENCE_OVERCONFIDENCE_MISS",
                "detail": f"高把握度({prob_val * 100:.0f}%) 预测落空({outcome})，Brier={brier}",
            }
        )
    elif high_brier_miss:
        axis_scores["market_timing"] += 0.8
        evidence.append(
            {
                "axis": "market_timing",
                "source": "feishu_table2:auto_brier_score",
                "signal": "HIGH_BRIER_MISS",
                "detail": f"单条 Brier={brier:.4f} >= 0.36（把握度={prob_bucket or '-'}，结果={outcome}）",
            }
        )

    if timing_mismatch_q2 and not (high_prob_miss or high_brier_miss):
        axis_scores["market_timing"] += 0.75
        evidence.append(
            {
                "axis": "market_timing",
                "source": "feishu_table2:quadrant_timing",
                "signal": "GOOD_LOGIC_TIMING_MISMATCH",
                "detail": (
                    f"基本面推理合理({quadrant})但窗口/节奏错配"
                    f"（kill={auto_kill_status or '-'}, prob={prob_bucket or '-'}, ret={return_pct}）"
                ),
            }
        )

    # 4. 主归因判定（确定性优先级，避免模糊摇摆）
    if has_exec_error:
        primary_cause = "EXECUTION_DISCIPLINE_ERROR"
    elif has_fact_error:
        primary_cause = "DATA_OR_FACT_ERROR"
    elif is_q3:
        primary_cause = "SOURCE_LOGIC_ERROR"
    elif high_prob_miss:
        primary_cause = "MARKET_TIMING_ERROR"
    elif is_q4:
        primary_cause = "SOURCE_LOGIC_ERROR"
    elif high_brier_miss or timing_mismatch_q2:
        primary_cause = "MARKET_TIMING_ERROR"
    elif outcome == "MISS":
        if is_q2:
            primary_cause = "GOOD_PROCESS_BAD_LUCK"
            axis_scores["market_timing"] = max(axis_scores["market_timing"], 0.75)
            axis_scores["source_logic"] = max(axis_scores["source_logic"], 0.15)
            axis_scores["execution_discipline"] = max(axis_scores["execution_discipline"], 0.10)
            evidence.append(
                {
                    "axis": "market_timing",
                    "source": "feishu_table2:quadrant",
                    "signal": "Q2_REASONABLE_SMALL_SAMPLE_MISS",
                    "detail": f"推理合理({reasoning_grade or 'Q2'})且概率校准克制(Brier={brier})，归为小样本正常随机波动",
                }
            )
        else:
            # 未评级但客观 MISS 且非高把握度过自信 → 归为推理逻辑盲区待复盘
            primary_cause = "SOURCE_LOGIC_ERROR"
            axis_scores["source_logic"] = max(axis_scores["source_logic"], 0.70)
            axis_scores["market_timing"] = max(axis_scores["market_timing"], 0.20)
            axis_scores["execution_discipline"] = max(axis_scores["execution_discipline"], 0.10)
            evidence.append(
                {
                    "axis": "source_logic",
                    "source": "feishu_table2:auto_actual_outcome",
                    "signal": "UNGRADED_MISS_LOGIC_REVIEW",
                    "detail": f"客观结果 MISS（收益={return_pct}, 超额={excess_pct}），缺乏有效推理支撑证据",
                }
            )
    elif outcome == "HIT" or (outcome == "" and (return_pct is None or return_pct >= 0.0)):
        primary_cause = "GOOD_PROCESS_HIT"
        axis_scores["source_logic"] = 0.50
        axis_scores["market_timing"] = 0.25
        axis_scores["execution_discipline"] = 0.25
        evidence.append(
            {
                "axis": "source_logic",
                "source": "feishu_table2:auto_actual_outcome",
                "signal": "GOOD_PROCESS_HIT",
                "detail": f"客观命中({outcome or 'CLOSED'})，推理({reasoning_grade or 'Q1/未标缺陷'})与执行纪律均无偏差",
            }
        )
    else:
        primary_cause = "GOOD_PROCESS_BAD_LUCK"
        axis_scores["market_timing"] = 0.70
        axis_scores["source_logic"] = 0.20
        axis_scores["execution_discipline"] = 0.10
        evidence.append(
            {
                "axis": "market_timing",
                "source": "feishu_table2:auto_actual_outcome",
                "signal": "CLOSED_NO_ERROR_OBSERVED",
                "detail": f"已闭环记录（outcome={outcome or '-'}, ret={return_pct}），未检出纪律/事实/逻辑偏差",
            }
        )

    # 对错误案例补充小额基线残差（仅当其它轴完全为 0 时保持主轴主导且权重归一化精确 = 1.0）
    meta = PRIMARY_CAUSE_MAPPING[primary_cause]
    if meta["triggers_patch"]:
        dom_axis = meta["axis"]
        if axis_scores[dom_axis] <= 0.0:
            axis_scores[dom_axis] = 0.8
        # 确保主因轴为严格主导轴
        max_other = max(v for k, v in axis_scores.items() if k != dom_axis)
        if axis_scores[dom_axis] <= max_other:
            axis_scores[dom_axis] = round(max_other + 0.25, 4)

    breakdown_weights = _normalize_weights(axis_scores)

    now_iso = utc_now_iso()
    pm_seed = f"{record_id}|{settled_at}|{outcome}"
    postmortem_id = f"pm_{hashlib.sha256(pm_seed.encode('utf-8')).hexdigest()[:12]}"

    feishu_root_cause = str(meta["feishu_root_cause"])
    feedback_target = list(meta["feedback_target"])
    status = "GOOD_PROCESS" if not meta["triggers_patch"] else "ATTRIBUTED"

    payload: Dict[str, Any] = {
        "title": title,
        "risk_tier": str(dec.get("risk_tier") or ""),
        "entry_date": dec.get("entry_date"),
        "due_date": dec.get("due_date"),
        "prob_bucket": dec.get("prob_bucket") or "",
        "prob_value": prob_val,
        "discipline_status": discipline_status,
        "human_reasoning_grade": reasoning_grade,
        "spot_check_dissent": spot_check_dissent,
        "spot_check_note": spot_check_note,
        "asset_codes": asset_codes,
        "feedback_target": feedback_target,
        "evidence": evidence,
        "breakdown_weights": breakdown_weights,
        "trade_summary": {
            k: v for k, v in trade_summary.items() if k != "trades"
        },
        "matched_brief_ids": [str(b.get("brief_id") or "") for b in briefs if b.get("brief_id")],
    }

    return {
        "postmortem_id": postmortem_id,
        "decision_record_id": record_id,
        "article_id": article_id,
        "source_key": source_key,
        "settled_at": settled_at,
        "outcome": outcome,
        "brier_score": brier,
        "return_pct": return_pct,
        "excess_pct": excess_pct,
        "paper_alpha": paper_alpha,
        "quadrant": quadrant,
        "primary_cause": primary_cause,
        "feishu_root_cause": feishu_root_cause,
        "feedback_target": feedback_target,
        "rule_patch_record_id": "",
        "status": status,
        "title": title,
        "risk_tier": str(dec.get("risk_tier") or ""),
        "asset_codes": asset_codes,
        "evidence": evidence,
        "breakdown_weights": breakdown_weights,
        "trade_summary": trade_summary,
        "payload": payload,
        "created_at": now_iso,
        "updated_at": now_iso,
    }


# ── 3. 表 3 错题候选补丁编译 & 幂等防火墙写入 ─────────────────────────────────


def _validate_rule_patch_fields(fields: Mapping[str, Any]) -> None:
    """双重防线：写表 3 前本地强校验枚举值与防火墙红线。"""
    lifecycle = _extract_cell_text(fields.get("lifecycle_status"))
    if lifecycle != RULE_LIFECYCLE_DRAFT:
        raise WriteFirewallViolation(
            f"Stage 5 防火墙拦截非法表 3 生命周期写入: lifecycle_status={lifecycle!r} "
            f"（仅允许 {RULE_LIFECYCLE_DRAFT!r}，物理禁止写入已批准状态）"
        )
    root_cause = _extract_cell_text(fields.get("root_cause"))
    if root_cause not in FEISHU_ROOT_CAUSE_OPTIONS:
        raise ValueError(
            f"非法表 3 根因分类: {root_cause!r}（仅允许 {FEISHU_ROOT_CAUSE_OPTIONS}）"
        )
    targets = fields.get("feedback_target")
    if not isinstance(targets, (list, tuple)) or not targets:
        raise ValueError("表 3 feedback_target 必须为非空多选数组")
    invalid_targets = [t for t in targets if str(t) not in FEISHU_FEEDBACK_TARGET_OPTIONS]
    if invalid_targets:
        raise ValueError(
            f"非法表 3 回流落点选项: {invalid_targets!r}（仅允许 {FEISHU_FEEDBACK_TARGET_OPTIONS}）"
        )


def _build_patch_guidance_text(
    *,
    root_cause: str,
    rule_id_name: str,
    items: Sequence[Mapping[str, Any]],
    settled_count: Optional[int],
) -> str:
    n_cases = len(items)
    briers = [float(x["brier_score"]) for x in items if isinstance(x.get("brier_score"), (int, float))]
    rets = [float(x["return_pct"]) for x in items if isinstance(x.get("return_pct"), (int, float))]
    avg_brier_str = f"{sum(briers) / len(briers):.3f}" if briers else "N/A"
    avg_ret_str = f"{sum(rets) / len(rets):+.2f}%" if rets else "N/A"

    assets: List[str] = []
    sources: List[str] = []
    for it in items:
        for c in it.get("asset_codes") or []:
            if c not in assets:
                assets.append(c)
        sk = str(it.get("source_key") or "").strip()
        if sk and sk not in sources:
            sources.append(sk)

    action_templates: Dict[str, str] = {
        "行为纪律偏差": (
            "1) 下单前强制核对个人红线卡与计划书，禁止盘中追高加仓与 7 日内情绪化反手；"
            "2) Prompt4-复盘增加实盘成交价 vs 观察起点/失效线偏离度核对，触发违纪即强制 24h 冷静期。"
        ),
        "AI口径或事实错": (
            "1) Prompt2-事实核验必须附带一手来源口径（指数编制/含息口径/溢价率截面日期），严禁引用二手转述数字；"
            "2) stock-signal 代码校验层对该类指标增加缺失/口径不一致 VETO 拦截。"
        ),
        "推理逻辑盲区": (
            "1) Prompt1-快审对同类型论点强制要求列明反方证伪条件与关键假设链条；"
            "2) Prompt3-红队在升级 R1/R2 前至少构造 2 条结构性反例（含 Q3 狗屎运复盘警示）。"
        ),
        "概率过度自信": (
            "1) Prompt3-红队强制对 >=80% 高把握度命题执行基准率锚定（默认下调一档，除非具备 L0 硬数据支撑）；"
            "2) Prompt4-复盘按把握度分桶追踪 Brier 校准偏差，并核查估值/均线入场节奏窗口。"
        ),
    }

    sample_lines: List[str] = []
    for it in items[:5]:
        rid = str(it.get("decision_record_id") or "")
        ttl = str(it.get("title") or rid)[:42]
        ev_list = it.get("evidence") or []
        ev_brief = str(ev_list[0].get("detail") or "")[:70] if ev_list else ""
        sample_lines.append(f"- [{rid}] {ttl} ({it.get('outcome') or '-'}): {ev_brief}")

    sample_notice = ""
    if settled_count is not None and settled_count < MIN_STATISTICAL_SAMPLE_SIZE:
        sample_notice = (
            f"\n[小样本红线提示] 当前总已结算样本 N={settled_count} < {MIN_STATISTICAL_SAMPLE_SIZE}，"
            "本草案仅用于人工复盘与流程防呆审阅，严禁自动修改 signal_weights 或仓位/监测阈值。"
        )

    return (
        f"【{rule_id_name} | 根因：{root_cause} | 复发 {n_cases} 次】\n"
        f"统计摘要：均值 Brier={avg_brier_str} | 均值含息收益={avg_ret_str} | "
        f"涉及标的={','.join(assets[:6]) or '-'} | 关联信源={','.join(sources[:5]) or '-'}\n"
        f"可执行补丁建议：{action_templates.get(root_cause, '请人工审阅复发模式并补充对应检查清单。')}\n"
        f"典型触发案例：\n" + "\n".join(sample_lines) + sample_notice
    )


def draft_rule_patches(
    post_mortems: Sequence[Mapping[str, Any]],
    *,
    min_recurrence: int = 2,
    group_by_asset: bool = False,
    settled_count: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """按 `feishu_root_cause`（及可选主标的）聚合归因结果，编译表 3 候选规则补丁。

    - 同类根因出现 >= `min_recurrence`（默认 2）次即生成一条确定性补丁草案；
    - 强制锁定 `lifecycle_status = "草案待审"`；
    - `effective_version = "draft-v0"` 仅作为本地草案元数据保留，不放入 `feishu_fields` 写入负载。
    """
    threshold = max(1, int(min_recurrence))
    grouped: Dict[Tuple[str, str], List[Mapping[str, Any]]] = defaultdict(list)

    for pm in post_mortems:
        root_cause = str(pm.get("feishu_root_cause") or "").strip()
        primary_cause = str(pm.get("primary_cause") or "").strip()
        if not root_cause or root_cause not in FEISHU_ROOT_CAUSE_OPTIONS:
            continue
        if primary_cause in ("GOOD_PROCESS_HIT", "GOOD_PROCESS_BAD_LUCK"):
            continue
        asset_key = ""
        if group_by_asset:
            codes = pm.get("asset_codes") or []
            asset_key = str(codes[0]).strip() if codes else "GENERAL"
        grouped[(root_cause, asset_key)].append(pm)

    patches: List[Dict[str, Any]] = []
    for (root_cause, asset_key), items in sorted(grouped.items(), key=lambda kv: kv[0]):
        if len(items) < threshold:
            continue
        meta = ROOT_CAUSE_TO_META.get(root_cause, {})
        rule_code = str(meta.get("rule_code") or "RULE")

        linked_cases: List[str] = []
        seen_cases: Set[str] = set()
        for it in sorted(items, key=lambda x: str(x.get("decision_record_id") or "")):
            rid = str(it.get("decision_record_id") or "").strip()
            if rid and rid not in seen_cases:
                seen_cases.add(rid)
                linked_cases.append(rid)

        # 聚合回流落点：先保留该根因的规范推荐顺序，再追加其它合法选项
        feedback_target: List[str] = []
        for t in meta.get("feedback_target") or []:
            ts = str(t)
            if ts in FEISHU_FEEDBACK_TARGET_OPTIONS and ts not in feedback_target:
                feedback_target.append(ts)
        for it in items:
            for t in it.get("feedback_target") or []:
                ts = str(t)
                if ts in FEISHU_FEEDBACK_TARGET_OPTIONS and ts not in feedback_target:
                    feedback_target.append(ts)

        seed = f"{root_cause}|{asset_key}|{','.join(linked_cases)}"
        hash6 = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:6]
        if asset_key and asset_key != "GENERAL":
            rule_id_name = f"AUTO-RULE-{rule_code}-{asset_key}-{hash6}"
        else:
            rule_id_name = f"AUTO-RULE-{rule_code}-{hash6}"

        patch_text = _build_patch_guidance_text(
            root_cause=root_cause,
            rule_id_name=rule_id_name,
            items=items,
            settled_count=settled_count,
        )

        # 严格限定为表 3 create_only_draft_fields 6 列（不含 human_immutable effective_version）
        feishu_fields: Dict[str, Any] = {
            "rule_id_name": rule_id_name,
            "root_cause": root_cause,
            "linked_cases": linked_cases,
            "feedback_target": feedback_target,
            "patch_text": patch_text,
            "lifecycle_status": RULE_LIFECYCLE_DRAFT,
        }
        _validate_rule_patch_fields(feishu_fields)

        patches.append(
            {
                "rule_id_name": rule_id_name,
                "root_cause": root_cause,
                "primary_cause": str(meta.get("primary_cause") or ""),
                "linked_cases": linked_cases,
                "feedback_target": feedback_target,
                "patch_text": patch_text,
                "lifecycle_status": RULE_LIFECYCLE_DRAFT,
                "effective_version": "draft-v0",
                "recurrence_count": len(items),
                "asset_scope": asset_key,
                "feishu_fields": feishu_fields,
            }
        )

    return patches


def _match_existing_rule_record(
    existing_rules: Sequence[Mapping[str, Any]],
    *,
    rule_id_name: str,
    root_cause: str,
    linked_cases: Sequence[str],
    field_names: Mapping[str, str],
) -> Optional[str]:
    """按 `rule_id_name` 或同 `root_cause` + 同核心案例集去重，绝不重复建表 3 行。"""
    norm_id = (rule_id_name or "").strip().lower()
    new_case_set = {str(c).strip() for c in linked_cases if str(c).strip()}

    for rec in existing_rules:
        if not isinstance(rec, Mapping):
            continue
        fields = rec.get("fields") if isinstance(rec.get("fields"), Mapping) else rec
        rid = str(rec.get("record_id") or fields.get("record_id") or "").strip()

        existing_id = _extract_cell_text(
            _get_record_field(fields, "rule_id_name", field_names)
        ).strip().lower()
        if norm_id and existing_id and (existing_id == norm_id or existing_id.startswith(norm_id)):
            return rid or existing_id

        existing_rc = _extract_cell_text(
            _get_record_field(fields, "root_cause", field_names)
        ).strip()
        if existing_rc != root_cause or not new_case_set:
            continue

        existing_cases = set(
            extract_link_record_ids(_get_record_field(fields, "linked_cases", field_names))
        )
        if not existing_cases:
            continue
        # 若新案例集完全被存量覆盖，或核心案例集高度重合（Jaccard >= 0.70），视为已存在规则
        if new_case_set.issubset(existing_cases) or existing_cases == new_case_set:
            return rid or existing_id or f"matched:{root_cause}"
        inter = len(new_case_set & existing_cases)
        union = len(new_case_set | existing_cases)
        if union > 0 and (inter / union) >= 0.70:
            return rid or existing_id or f"matched:{root_cause}"

    return None


def submit_rule_patch_to_feishu(
    patch: Mapping[str, Any],
    sync_service: DecisionSyncService,
    *,
    existing_rules: Optional[Sequence[Mapping[str, Any]]] = None,
    dry_run: bool = False,
    strict: bool = True,
) -> Dict[str, Any]:
    """幂等向飞书表 3 `rules` 提交单条规则补丁草案（物理受写权限防火墙保护）。

    - 试图传入任何非 `"草案待审"` 的 `lifecycle_status`（如 `"已注入生效"` / `"升维为代码校验"`）
      必抛 `WriteFirewallViolation`；
    - 仅提交表 3 `create_only_draft_fields` 白名单字段，且强制 `record_id=None`（仅建行，绝不更新）。
    """
    source_fields = patch.get("feishu_fields") if isinstance(patch.get("feishu_fields"), Mapping) else patch

    # 显式先检查原始传入的 lifecycle_status（防止调用方绕过或篡改）
    raw_lifecycle = patch.get("lifecycle_status") if "lifecycle_status" in patch else source_fields.get("lifecycle_status")
    feishu_payload: Dict[str, Any] = {
        k: source_fields[k]
        for k in TABLE3_DRAFT_ALLOWED_KEYS
        if k in source_fields and source_fields[k] is not None
    }
    if raw_lifecycle is not None:
        feishu_payload["lifecycle_status"] = raw_lifecycle

    # 第一道防线：Stage 5 本地防火墙 + 枚举校验
    _validate_rule_patch_fields(feishu_payload)

    field_names = _load_field_map(sync_service.config, "rules")
    records = (
        list(existing_rules)
        if existing_rules is not None
        else sync_service.bitable.list_records(sync_service.base_token, sync_service.rules_table_id)
    )

    matched_rid = _match_existing_rule_record(
        records,
        rule_id_name=str(feishu_payload.get("rule_id_name") or ""),
        root_cause=str(feishu_payload.get("root_cause") or ""),
        linked_cases=list(feishu_payload.get("linked_cases") or []),
        field_names=field_names,
    )
    if matched_rid:
        return {
            "ok": True,
            "written": False,
            "matched_existing": True,
            "record_id": matched_rid,
            "rule_id_name": feishu_payload["rule_id_name"],
            "root_cause": feishu_payload["root_cause"],
            "lifecycle_status": feishu_payload["lifecycle_status"],
            "status": "SKIPPED_DUPLICATE",
            "dry_run": dry_run,
        }

    # 第二道防线：DecisionSyncService.safe_upsert_table_record("rules", ..., record_id=None)
    # 内部执行 filter_writable_patch(..., table_key="rules", is_create=True, strict=True)
    res = sync_service.safe_upsert_table_record(
        "rules",
        feishu_payload,
        record_id=None,
        dry_run=dry_run,
        strict=strict,
    )
    return {
        "ok": bool(res.get("ok")),
        "written": bool(res.get("written")),
        "matched_existing": False,
        "record_id": res.get("record_id"),
        "rule_id_name": feishu_payload["rule_id_name"],
        "root_cause": feishu_payload["root_cause"],
        "lifecycle_status": feishu_payload["lifecycle_status"],
        "status": "DRY_RUN_READY" if dry_run else ("CREATED" if res.get("written") else "NOOP"),
        "dry_run": dry_run,
        "patch": res.get("patch"),
        "notes": res.get("notes") or [],
    }


# ── 4. 显式只读同步表 3 已批准规则至热区 ──────────────────────────────────────


def _guard_not_config_path(path: Path) -> None:
    """物理禁止将热区护栏文件写入受版本控制的 `config/` 目录。"""
    resolved = path.resolve()
    config_root = (PROJECT_ROOT / "config").resolve()
    if resolved == config_root or config_root in resolved.parents:
        raise PermissionError(
            f"禁止写入受版本控制的配置目录 config/: {resolved}（仅允许导出至 cache_data/ 或自定义热区路径）"
        )


def _render_active_guardrails_markdown(active_rules: Sequence[Mapping[str, Any]], as_of: str) -> str:
    lines = [
        f"# 活跃已批准规则护栏摘要（只读热区 | {as_of}）",
        "",
        f"> 来源：飞书表 3 `rules`（仅同步 `{' / '.join(APPROVED_RULE_LIFECYCLE_STATUSES)}` 人工批准条目，共 {len(active_rules)} 条）",
        "",
    ]
    if not active_rules:
        lines.append("- 当前尚无人工批准生效的规则护栏。")
        return "\n".join(lines) + "\n"

    for r in active_rules:
        targets = ", ".join(r.get("feedback_target") or []) or "-"
        ver = r.get("effective_version") or "-"
        lines.append(
            f"## {r.get('rule_id_name') or r.get('record_id')} "
            f"[{r.get('lifecycle_status')} | {r.get('root_cause') or '-'} | ver={ver}]"
        )
        lines.append(f"- 回流落点：{targets}")
        if r.get("linked_cases"):
            lines.append(f"- 关联案例：{', '.join(r['linked_cases'])}")
        lines.append(f"- 规则文本：{r.get('patch_text') or '-'}")
        lines.append("")
    return "\n".join(lines)


def sync_approved_guardrails(
    sync_service: Optional[DecisionSyncService] = None,
    *,
    rules_override: Optional[Sequence[Mapping[str, Any]]] = None,
    config: Optional[Mapping[str, Any]] = None,
    output_path: Optional[Path] = DEFAULT_ACTIVE_GUARDRAILS_PATH,
    summary_md_path: Optional[Path] = None,
    dry_run: bool = False,
    as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """从飞书表 3 显式只读拉取人工批准规则，导出结构化 JSON 至 `cache_data/active_guardrails.json`。

    - 仅识别 `lifecycle_status in ("已注入生效", "升维为代码校验")`；
    - 绝不修改任何受版本控制的 `config/*.json`；
    - 支持 `rules_override` 供全离线单测。
    """
    resolved_config = config if config is not None else (sync_service.config if sync_service is not None else None)
    field_names = _load_field_map(resolved_config, "rules")
    as_of_str = (as_of or date.today().isoformat())[:10]

    if rules_override is not None:
        raw_rules = list(rules_override)
    elif sync_service is not None:
        raw_rules = sync_service.bitable.list_records(
            sync_service.base_token,
            sync_service.rules_table_id,
        )
    else:
        raw_rules = []

    active_rules: List[Dict[str, Any]] = []
    by_target: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_root_cause: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for raw in raw_rules:
        if not isinstance(raw, Mapping):
            continue
        fields = raw.get("fields") if isinstance(raw.get("fields"), Mapping) else raw
        record_id = str(raw.get("record_id") or fields.get("record_id") or "").strip()

        lifecycle = _extract_cell_text(_get_record_field(fields, "lifecycle_status", field_names)).strip()
        if lifecycle not in APPROVED_RULE_LIFECYCLE_STATUSES:
            continue

        rule_id_name = _extract_cell_text(_get_record_field(fields, "rule_id_name", field_names)).strip()
        root_cause = _extract_cell_text(_get_record_field(fields, "root_cause", field_names)).strip()
        patch_text = _extract_cell_text(_get_record_field(fields, "patch_text", field_names)).strip()
        effective_version = _extract_cell_text(_get_record_field(fields, "effective_version", field_names)).strip()
        linked_cases = extract_link_record_ids(_get_record_field(fields, "linked_cases", field_names))

        raw_targets = _get_record_field(fields, "feedback_target", field_names)
        targets: List[str] = []
        if isinstance(raw_targets, (list, tuple)):
            for t in raw_targets:
                tt = _extract_cell_text(t)
                if tt and tt not in targets:
                    targets.append(tt)
        else:
            tt = _extract_cell_text(raw_targets)
            if tt:
                targets = [seg.strip() for seg in re.split(r"[,，;；]+", tt) if seg.strip()]

        rule_entry: Dict[str, Any] = {
            "record_id": record_id,
            "rule_id_name": rule_id_name,
            "root_cause": root_cause,
            "lifecycle_status": lifecycle,
            "effective_version": effective_version,
            "feedback_target": targets,
            "linked_cases": linked_cases,
            "patch_text": patch_text,
        }
        active_rules.append(rule_entry)
        if root_cause:
            by_root_cause[root_cause].append(rule_entry)
        for tg in targets:
            by_target[tg].append(rule_entry)

    active_rules.sort(key=lambda r: (r["lifecycle_status"], r["rule_id_name"], r["record_id"]))
    summary_md = _render_active_guardrails_markdown(active_rules, as_of_str)

    payload: Dict[str, Any] = {
        "schema_version": 1,
        "synced_at": utc_now_iso(),
        "as_of": as_of_str,
        "source_table": "feishu_bitable:rules",
        "read_only_cache": True,
        "approved_statuses": list(APPROVED_RULE_LIFECYCLE_STATUSES),
        "total_rules_scanned": len(raw_rules),
        "active_count": len(active_rules),
        "by_feedback_target": dict(by_target),
        "by_root_cause": dict(by_root_cause),
        "rules": active_rules,
        "prompt_summary_md": summary_md,
    }

    written_path: Optional[str] = None
    written_md_path: Optional[str] = None
    if output_path is not None:
        out_p = Path(output_path)
        _guard_not_config_path(out_p)
        if not dry_run:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            written_path = str(out_p)

    if summary_md_path is not None:
        md_p = Path(summary_md_path)
        _guard_not_config_path(md_p)
        if not dry_run:
            md_p.parent.mkdir(parents=True, exist_ok=True)
            md_p.write_text(summary_md, encoding="utf-8")
            written_md_path = str(md_p)

    return {
        "ok": True,
        "dry_run": dry_run,
        "output_path": written_path or (str(output_path) if output_path is not None else None),
        "summary_md_path": written_md_path or (str(summary_md_path) if summary_md_path is not None else None),
        "total_rules_scanned": len(raw_rules),
        "active_count": len(active_rules),
        "payload": payload,
    }


def load_active_guardrails(
    path: Path = DEFAULT_ACTIVE_GUARDRAILS_PATH,
) -> Dict[str, Any]:
    """供 Stage 1/2 及未来 LLM Prompt 只读读取热区已批准护栏 JSON（缺失时安全返回空结构）。"""
    p = Path(path)
    if not p.is_file():
        return {
            "schema_version": 1,
            "active_count": 0,
            "rules": [],
            "by_feedback_target": {},
            "by_root_cause": {},
            "prompt_summary_md": "",
        }
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"active_count": 0, "rules": []}
    except Exception:
        return {"active_count": 0, "rules": []}


# ── 5. 统计样本红线 & Stage 5 端到端编排器 ────────────────────────────────────


def _evaluate_parameter_tuning_gate(
    settled_count: int,
    post_mortems: Sequence[Mapping[str, Any]],
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """执行 `N >= 20` 统计样本红线判定：小样本仅观察，大样本仅输出离线回测建议（绝不自动改配置）。"""
    if settled_count < MIN_STATISTICAL_SAMPLE_SIZE:
        notice = (
            f"小样本观察期（N={settled_count} < {MIN_STATISTICAL_SAMPLE_SIZE}），"
            "严禁据此生成或应用任何 config/signal_weights.json、仓位或监测阈值修改补丁，仅记录归因与待审规则草案。"
        )
        return "OBSERVATION_ONLY_SMALL_SAMPLE", notice, []

    advice: List[Dict[str, Any]] = []
    cause_counts: Dict[str, int] = defaultdict(int)
    briers: List[float] = []
    for pm in post_mortems:
        cause_counts[str(pm.get("primary_cause") or "")] += 1
        if isinstance(pm.get("brier_score"), (int, float)):
            briers.append(float(pm["brier_score"]))

    avg_brier = round(sum(briers) / len(briers), 4) if briers else None
    if cause_counts.get("MARKET_TIMING_ERROR", 0) >= 3 or (avg_brier is not None and avg_brier > 0.28):
        advice.append(
            {
                "topic": "PROBABILITY_CALIBRATION_OFFLINE_REVIEW",
                "target": "Prompt3-红队 / 概率分桶校准（离线回测评估）",
                "auto_apply": False,
                "requires_offline_backtest": True,
                "detail": (
                    f"已达统计样本门槛 N={settled_count}，概率过度自信/节奏错配 {cause_counts.get('MARKET_TIMING_ERROR', 0)} 次，"
                    f"均值 Brier={avg_brier}，建议离线复核高把握度分桶与信号入场窗口（绝不自动改生产配置）。"
                ),
            }
        )
    if cause_counts.get("SOURCE_LOGIC_ERROR", 0) >= 3:
        advice.append(
            {
                "topic": "SOURCE_WEIGHT_OFFLINE_REVIEW",
                "target": "SRS 信源分级与 Stage 1/2 过滤阈值（离线回测评估）",
                "auto_apply": False,
                "requires_offline_backtest": True,
                "detail": (
                    f"推理逻辑盲区累计 {cause_counts.get('SOURCE_LOGIC_ERROR', 0)} 次，"
                    "建议结合 SRS 月报在离线沙箱复核相关信源评级与权重（严禁直接改写 config/content_sources.json 或 signal_weights.json）。"
                ),
            }
        )
    if cause_counts.get("EXECUTION_DISCIPLINE_ERROR", 0) >= 2:
        advice.append(
            {
                "topic": "EXECUTION_DISCIPLINE_COOLING_REVIEW",
                "target": "个人红线卡与实盘交易频次纪律复盘",
                "auto_apply": False,
                "requires_offline_backtest": True,
                "detail": (
                    f"行为纪律偏差累计 {cause_counts.get('EXECUTION_DISCIPLINE_ERROR', 0)} 次，"
                    "建议人工复盘交割单并检视个人交易纪律执行率。"
                ),
            }
        )

    notice = (
        f"已满足统计样本红线（N={settled_count} >= {MIN_STATISTICAL_SAMPLE_SIZE}），"
        "允许输出离线回测调参建议，但所有生产配置（config/*.json）维持人工审批制，严禁自动改写。"
    )
    return "OFFLINE_BACKTEST_ADVISORY_ONLY", notice, advice


def run_stage5_feedback(
    *,
    store: Optional[Any] = None,
    sync_service: Optional[DecisionSyncService] = None,
    trade_db_path: Optional[Path] = DEFAULT_TRADE_JOURNAL_DB_PATH,
    decisions_override: Optional[Sequence[Mapping[str, Any]]] = None,
    existing_rules_override: Optional[Sequence[Mapping[str, Any]]] = None,
    rules_override: Optional[Sequence[Mapping[str, Any]]] = None,
    guardrails_output_path: Optional[Path] = DEFAULT_ACTIVE_GUARDRAILS_PATH,
    guardrails_summary_md_path: Optional[Path] = None,
    min_recurrence: int = 2,
    group_by_asset: bool = False,
    sync_guardrails: bool = True,
    dry_run: bool = False,
    as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """Stage 5 端到端闭环反馈主入口：拉取结算 → 联结交割单 → 三轴归因 → 落库 → 写表 3 草案 → 同步已批准护栏。"""
    as_of_str = (as_of or date.today().isoformat())[:10]

    # 1. 拉取已结算表 2 记录与实盘成交账本
    settled_decisions = load_settled_decisions(
        sync_service,
        decisions_override=decisions_override,
    )
    trade_index = load_trade_journal_index(trade_db_path)
    settled_count = len(settled_decisions)

    # 2. 预加载 store 文章与 Stage 2 简报缓存并执行三轴自动归因
    articles_by_fid, articles_by_title, briefs_by_article = _build_store_lookup_caches(store)
    post_mortems: List[Dict[str, Any]] = [
        attribute_decision(
            dec,
            trade_index=trade_index,
            store=store,
            briefs_by_article=briefs_by_article,
            articles_by_feishu_id=articles_by_fid,
            articles_by_title=articles_by_title,
        )
        for dec in settled_decisions
    ]

    # 3. 编译表 3 错题候选补丁（>= min_recurrence 次触发，强制 lifecycle_status="草案待审"）
    candidate_patches = draft_rule_patches(
        post_mortems,
        min_recurrence=min_recurrence,
        group_by_asset=group_by_asset,
        settled_count=settled_count,
    )

    # 4. 幂等提交至飞书表 3（经写权限防火墙保护，绝不重复建行）
    rule_submissions: List[Dict[str, Any]] = []
    cached_existing_rules: Optional[List[Mapping[str, Any]]] = None
    if existing_rules_override is not None:
        cached_existing_rules = list(existing_rules_override)
    elif sync_service is not None:
        cached_existing_rules = list(
            sync_service.bitable.list_records(sync_service.base_token, sync_service.rules_table_id)
        )

    case_to_rule_rid: Dict[str, str] = {}
    if sync_service is not None and candidate_patches:
        working_rules = list(cached_existing_rules or [])
        for patch in candidate_patches:
            sub = submit_rule_patch_to_feishu(
                patch,
                sync_service,
                existing_rules=working_rules,
                dry_run=dry_run,
                strict=True,
            )
            rule_submissions.append(sub)
            rid = str(sub.get("record_id") or "")
            if rid:
                for cid in patch.get("linked_cases") or []:
                    case_to_rule_rid[str(cid)] = rid
            # 批次内若新建成功，则追加至内存去重表防同批重复
            if sub.get("written") or sub.get("status") == "DRY_RUN_READY":
                working_rules.append(
                    {
                        "record_id": rid or patch["rule_id_name"],
                        "fields": dict(patch["feishu_fields"]),
                    }
                )

    # 将表 3 补丁记录 ID 回填至归因对象并持久化至 store（若 store 支持 upsert_post_mortem）
    persisted_count = 0
    upsert_pm = getattr(store, "upsert_post_mortem", None) if store is not None else None
    for pm in post_mortems:
        cid = str(pm.get("decision_record_id") or "")
        if cid in case_to_rule_rid:
            pm["rule_patch_record_id"] = case_to_rule_rid[cid]
            pm["status"] = "PATCH_DRAFTED"
        elif any(cid in (p.get("linked_cases") or []) for p in candidate_patches):
            pm["status"] = "PATCH_DRAFTED"

        if callable(upsert_pm) and not dry_run:
            upsert_pm(pm)
            persisted_count += 1

    # 5. 统计样本红线评估（N >= 20）
    tuning_gate, tuning_notice, tuning_advice = _evaluate_parameter_tuning_gate(
        settled_count, post_mortems
    )

    # 6. 显式只读同步表 3 已批准规则至热区 JSON
    guardrails_sync_result: Optional[Dict[str, Any]] = None
    if sync_guardrails and (sync_service is not None or rules_override is not None or cached_existing_rules is not None):
        effective_rules_override = rules_override if rules_override is not None else cached_existing_rules
        guardrails_sync_result = sync_approved_guardrails(
            sync_service=sync_service,
            rules_override=effective_rules_override,
            output_path=guardrails_output_path,
            summary_md_path=guardrails_summary_md_path,
            dry_run=dry_run,
            as_of=as_of_str,
        )

    # 7. 汇总指标
    cause_counts: Dict[str, int] = defaultdict(int)
    feishu_root_cause_counts: Dict[str, int] = defaultdict(int)
    quadrant_counts: Dict[str, int] = {"Q1": 0, "Q2": 0, "Q3": 0, "Q4": 0}
    briers: List[float] = []
    hits = 0

    for pm in post_mortems:
        cause_counts[str(pm.get("primary_cause") or "")] += 1
        rc = str(pm.get("feishu_root_cause") or "")
        if rc:
            feishu_root_cause_counts[rc] += 1
        q = str(pm.get("quadrant") or "")
        if q in quadrant_counts:
            quadrant_counts[q] += 1
        if isinstance(pm.get("brier_score"), (int, float)):
            briers.append(float(pm["brier_score"]))
        if pm.get("outcome") == "HIT":
            hits += 1

    return {
        "ok": True,
        "as_of": as_of_str,
        "dry_run": dry_run,
        "settled_count": settled_count,
        "min_statistical_sample_size": MIN_STATISTICAL_SAMPLE_SIZE,
        "parameter_tuning_gate": tuning_gate,
        "parameter_tuning_notice": tuning_notice,
        "parameter_tuning_advice": tuning_advice,
        "trade_journal_available": bool(trade_index.get("available")),
        "trade_journal_total_trades": int(trade_index.get("total_trades") or 0),
        "hit_rate": round(hits / settled_count, 4) if settled_count else None,
        "avg_brier": round(sum(briers) / len(briers), 4) if briers else None,
        "cause_counts": dict(cause_counts),
        "feishu_root_cause_counts": dict(feishu_root_cause_counts),
        "quadrant_counts": quadrant_counts,
        "post_mortems": post_mortems,
        "post_mortems_persisted": persisted_count,
        "candidate_patches": candidate_patches,
        "rule_submissions": rule_submissions,
        "rules_created_count": sum(1 for s in rule_submissions if s.get("written")),
        "rules_skipped_duplicate_count": sum(1 for s in rule_submissions if s.get("matched_existing")),
        "guardrails_sync": guardrails_sync_result,
    }


__all__ = [
    "APPROVED_RULE_LIFECYCLE_STATUSES",
    "DEFAULT_ACTIVE_GUARDRAILS_PATH",
    "DEFAULT_TRADE_JOURNAL_DB_PATH",
    "FEISHU_FEEDBACK_TARGET_OPTIONS",
    "FEISHU_ROOT_CAUSE_OPTIONS",
    "FORBIDDEN_WRITE_LIFECYCLE_STATUSES",
    "MIN_STATISTICAL_SAMPLE_SIZE",
    "PRIMARY_CAUSE_MAPPING",
    "ROOT_CAUSE_TO_META",
    "RULE_LIFECYCLE_DRAFT",
    "TABLE3_DRAFT_ALLOWED_KEYS",
    "attribute_decision",
    "draft_rule_patches",
    "load_active_guardrails",
    "load_settled_decisions",
    "load_trade_journal_index",
    "run_stage5_feedback",
    "submit_rule_patch_to_feishu",
    "sync_approved_guardrails",
]
