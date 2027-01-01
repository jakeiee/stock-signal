"""飞书多维表格 ↔ 本地 stock-signal 双向同步编排器。

核心安全防线：
  1. 三表三级写权限防火墙（Write-Ownership Firewall）：
     - create_only_draft_fields：仅建新行（is_create=True）时允许初始化；
     - script_fill_if_empty_fields：仅当飞书原值为空时允许补填（如 Canary 抽检状态、表 1 空白元数据）；
     - script_exclusive_fields：脚本独占覆写列；
     - human_immutable_fields：无论建行还是更新均物理禁止写入（含表 1 人工分诊/初判/结论列、表 2 6 个人类核心列及闭环锁定、表 3 仅允许建行且 lifecycle_status 强制限定为「草案待审」）。
  2. 人工锁定保护：纪律状态为「闭环锁定」的记录默认跳过且由防火墙拦截（除非显式 --force-record / allow_locked=True）。
  3. 字段级 diff 幂等：与飞书现值完全一致时 0 次写入。
  4. 本地审计账本（var/decision_sync.db）+ 状态跃迁告警去重（仅跃迁推卡片，不刷屏）。
  5. --dry-run 严格零写飞书、零发告警、零改状态机。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

from data_access.market.settlement_series import SettlementSeriesProvider, SeriesProviderProtocol
from data_access.paths import PROJECT_ROOT
from decision_ops.alert_card import (
    build_kill_alert_card,
    build_monthly_kpi_card,
    build_settlement_digest_card,
    send_webhook_card,
)
from decision_ops.evaluator import (
    compute_brier_score,
    compute_monthly_kpi,
    compute_paper_alpha,
    evaluate_spec,
    scan_quarterly_fnr,
    select_canary_sample,
)
from decision_ops.feishu_bitable import BitableAdapter
from decision_ops.spec_schema import validate_spec_json

DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "decision_sync.json"
DEFAULT_AUDIT_DB_PATH = PROJECT_ROOT / "var" / "decision_sync.db"
DEFAULT_HOLDINGS_PATH = PROJECT_ROOT / "config" / "holdings.json"
DEFAULT_OUTPUTS_DIR = PROJECT_ROOT / "outputs"


def load_sync_config(path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _is_empty_cell(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, dict):
        if len(value) == 0:
            return True
        if set(value.keys()) <= {"link", "text", "url"}:
            return not str(value.get("link") or value.get("url") or value.get("text") or "").strip()
        return False
    if isinstance(value, list):
        if len(value) == 0:
            return True
        # OpenAPI 空关联列读回常为 [{'table_id': 'tbl...', 'text_arr': [], 'type': 'text'}]
        if all(
            isinstance(item, dict)
            and not item.get("record_ids")
            and not item.get("link_record_ids")
            and not item.get("id")
            and not str(item.get("text") or "").strip()
            and not item.get("text_arr")
            for item in value
        ):
            return True
        return False
    return False


def _extract_cell_text(value: Any) -> str:
    """把飞书 Bitable 单元格值（纯文本 / 富文本段数组 / 单选对象）规范提取为纯文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        parts: List[str] = []
        for item in value:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "".join(parts).strip()
    if isinstance(value, dict):
        if "text" in value:
            return str(value["text"]).strip()
        if "value" in value:
            return _extract_cell_text(value["value"])
    return str(value).strip()


def _extract_iso_date(value: Any) -> Optional[str]:
    """将飞书日期单元格（YYYY-MM-DD 字符串或毫秒时间戳）标准化为 YYYY-MM-DD。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 1e11:  # 毫秒时间戳
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=SHANGHAI_TZ).strftime("%Y-%m-%d")
    text = _extract_cell_text(value)
    if not text:
        return None
    if text.isdigit() and len(text) >= 10:
        ts = float(text)
        if ts > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=SHANGHAI_TZ).strftime("%Y-%m-%d")
    cleaned = text.replace("/", "-")[:10]
    try:
        datetime.strptime(cleaned, "%Y-%m-%d")
        return cleaned
    except ValueError:
        return None


def _extract_iso_datetime_minute(value: Any) -> Optional[str]:
    """将飞书 datetime 单元格（YYYY-MM-DD HH:MM:SS / ISO8601 带时区 / 毫秒时间戳）归一化到 YYYY-MM-DD HH:MM。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")
    text = _extract_cell_text(value)
    if not text:
        return None
    normalized = text.replace("T", " ").replace("/", "-")
    # 兼容 "2026-12-27 18:00:00.000+08:00" 与 "2026-12-27 18:00:00"
    if len(normalized) >= 16:
        candidate = normalized[:16]
        try:
            datetime.strptime(candidate, "%Y-%m-%d %H:%M")
            return candidate
        except ValueError:
            return None
    return None


def _values_equal(existing: Any, proposed: Any) -> bool:
    if (
        isinstance(proposed, (int, float))
        and not isinstance(proposed, bool)
        and isinstance(existing, (int, float))
        and not isinstance(existing, bool)
    ):
        return abs(float(existing) - float(proposed)) < 1e-6
    if isinstance(proposed, str):
        proposed_clean = proposed.strip()
        # 兼容飞书 datetime 写 "YYYY-MM-DD HH:MM:SS"、读回 "YYYY-MM-DDTHH:MM:SS.000+08:00" 或毫秒时间戳
        proposed_dt = _extract_iso_datetime_minute(proposed_clean)
        if proposed_dt is not None:
            existing_dt = _extract_iso_datetime_minute(existing)
            if existing_dt is not None:
                return existing_dt == proposed_dt
        # 兼容纯日期 "YYYY-MM-DD" 与 OpenAPI 毫秒时间戳 / ISO 日期读回
        if len(proposed_clean) == 10:
            proposed_date = _extract_iso_date(proposed_clean)
            if proposed_date is not None:
                existing_date = _extract_iso_date(existing)
                if existing_date is not None:
                    return existing_date == proposed_date
        # 兼容 OpenAPI 超链接对象读回 {"link": "https://...", "text": "..."}
        if isinstance(existing, Mapping) and isinstance(existing.get("link"), str):
            if existing["link"].strip() == proposed_clean:
                return True
        return _extract_cell_text(existing) == proposed_clean
    if isinstance(proposed, Mapping) and isinstance(existing, Mapping):
        if "link" in proposed and "link" in existing:
            return str(existing.get("link") or "").strip() == str(proposed.get("link") or "").strip()
    return existing == proposed


class WriteFirewallViolation(PermissionError):
    """企图写入非白名单人类/AI 字段、受锁记录或非法枚举值时抛出。"""


def _resolve_table_write_policy(config: Mapping[str, Any], table_key: str) -> Optional[Mapping[str, Any]]:
    policies = config.get("table_write_policies")
    if isinstance(policies, Mapping) and table_key in policies:
        policy = policies[table_key]
        if isinstance(policy, Mapping):
            return policy
    # 向后兼容仅含顶层两级配置的旧版 config（仅限 decisions 表）
    if table_key == "decisions":
        return {
            "allow_update": True,
            "lock_guard": {
                "field": "discipline_status",
                "locked_value": str(config.get("lock_discipline_value", "闭环锁定")),
            },
            "create_only_draft_fields": [],
            "script_fill_if_empty_fields": list(config.get("script_fill_if_empty_fields", [])),
            "script_exclusive_fields": list(config.get("script_exclusive_fields", [])),
            "human_immutable_fields": [],
        }
    return None


def filter_writable_patch(
    proposed_logical_patch: Mapping[str, Any],
    existing_fields: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    table_key: str = "decisions",
    is_create: bool = False,
    strict: bool = True,
    allow_locked: bool = False,
) -> Tuple[Dict[str, Any], List[str]]:
    """三表三级写权限防火墙 + 字段级 diff 过滤。

    支持按 table_key（articles / decisions / rules）和 is_create 执行强制写白名单拦截：
      - human_immutable_fields：无论建行还是更新均物理禁止写入；
      - create_only_draft_fields：仅 is_create=True 时允许初始化；
      - script_fill_if_empty_fields：建行或现有格为空时允许补填；
      - script_exclusive_fields：脚本可随时更新；
      - allow_update=False（如表 3 rules）：禁止更新已有行；
      - lock_guard（如表 2 闭环锁定）：受锁行禁止更新（除非 allow_locked=True）；
      - allowed_field_values（如表 3 lifecycle_status 强制仅「草案待审」）：枚举白名单拦截。

    返回 (feishu_patch_by_chinese_name, skipped_reasons)。
    """
    field_maps = config.get("field_map", {})
    field_map = field_maps.get(table_key) if isinstance(field_maps, Mapping) else None
    policy = _resolve_table_write_policy(config, table_key)
    if not isinstance(field_map, Mapping) or policy is None:
        msg = f"写防火墙拦截未知或未配置策略的数据表: {table_key}"
        if strict:
            raise WriteFirewallViolation(msg)
        return {}, [msg]

    non_null_items = [(k, v) for k, v in proposed_logical_patch.items() if v is not None]
    if not non_null_items:
        return {}, []

    # 1. 表级禁止更新校验（如表 3 rules 仅允许建草稿行）
    if not is_create and policy.get("allow_update", True) is False:
        msg = f"写防火墙拦截表 {table_key} 的更新操作（仅允许建行 is_create=True）"
        if strict:
            raise WriteFirewallViolation(msg)
        return {}, [msg]

    # 2. 记录级锁定保护（如表 2 闭环锁定）
    lock_guard = policy.get("lock_guard")
    if not is_create and not allow_locked and isinstance(lock_guard, Mapping):
        lock_field_key = str(lock_guard.get("field") or "")
        locked_val = str(lock_guard.get("locked_value") or config.get("lock_discipline_value", "闭环锁定"))
        lock_col_meta = field_map.get(lock_field_key)
        if isinstance(lock_col_meta, Mapping) and lock_col_meta.get("name"):
            lock_col_name = str(lock_col_meta["name"])
            if _extract_cell_text(existing_fields.get(lock_col_name)) == locked_val:
                msg = f"写防火墙拦截已锁定记录（{table_key}.{lock_col_name}={locked_val}）"
                if strict:
                    raise WriteFirewallViolation(msg)
                return {}, [msg]

    human_immutable_keys = set(policy.get("human_immutable_fields", []))
    create_only_keys = set(policy.get("create_only_draft_fields", []))
    fill_if_empty_keys = set(policy.get("script_fill_if_empty_fields", []))
    exclusive_keys = set(policy.get("script_exclusive_fields", []))
    allowed_values_map = policy.get("allowed_field_values", {}) or {}
    forbidden_values_map = policy.get("forbidden_field_values", {}) or {}

    patch: Dict[str, Any] = {}
    notes: List[str] = []

    for logical_key, new_value in non_null_items:
        # 3. 人类不可写列硬拦截（最高优先级，建行与更新均禁止）
        if logical_key in human_immutable_keys:
            msg = f"写防火墙拦截人类不可写列: {table_key}.{logical_key}"
            if strict:
                raise WriteFirewallViolation(msg)
            notes.append(msg)
            continue

        # 4. 三级白名单校验
        is_allowed = (
            logical_key in exclusive_keys
            or logical_key in fill_if_empty_keys
            or (is_create and logical_key in create_only_keys)
        )
        if not is_allowed:
            if logical_key in create_only_keys and not is_create:
                msg = f"写防火墙拦截仅建行可写列: {table_key}.{logical_key}（需 is_create=True）"
            else:
                msg = f"写防火墙拦截非白名单字段: {table_key}.{logical_key}"
            if strict:
                raise WriteFirewallViolation(msg)
            notes.append(msg)
            continue

        # 5. 字段值白名单/黑名单拦截（如表 3 lifecycle_status 强制限定「草案待审」）
        if logical_key in allowed_values_map:
            allowed_vals = [str(v) for v in allowed_values_map[logical_key]]
            actual_text = _extract_cell_text(new_value)
            if actual_text not in allowed_vals:
                msg = (
                    f"写防火墙拦截非法字段值: {table_key}.{logical_key}={new_value!r} "
                    f"（仅允许 {allowed_vals}）"
                )
                if strict:
                    raise WriteFirewallViolation(msg)
                notes.append(msg)
                continue

        if logical_key in forbidden_values_map:
            forbidden_vals = {str(v) for v in forbidden_values_map[logical_key]}
            actual_text = _extract_cell_text(new_value)
            if actual_text in forbidden_vals:
                msg = f"写防火墙拦截禁止字段值: {table_key}.{logical_key}={new_value!r}"
                if strict:
                    raise WriteFirewallViolation(msg)
                notes.append(msg)
                continue

        col_meta = field_map.get(logical_key)
        if not col_meta:
            notes.append(f"跳过未映射字段: {table_key}.{logical_key}")
            continue
        col_name = col_meta["name"]
        existing_val = None if is_create else existing_fields.get(col_name)

        if not is_create and logical_key in fill_if_empty_keys and logical_key not in exclusive_keys:
            if not _is_empty_cell(existing_val):
                notes.append(f"保护非空协管列 {col_name}（现有值={_extract_cell_text(existing_val)!r}）")
                continue

        if not is_create and _values_equal(existing_val, new_value):
            continue

        patch[col_name] = new_value

    return patch, notes


class SyncAuditLedger:
    """本地同步审计账本与告警状态机（var/decision_sync.db）。"""

    def __init__(self, path: Path = DEFAULT_AUDIT_DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sync_runs (
                    run_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    as_of TEXT NOT NULL,
                    dry_run INTEGER NOT NULL,
                    records_scanned INTEGER NOT NULL,
                    records_updated INTEGER NOT NULL,
                    alerts_sent INTEGER NOT NULL,
                    errors_count INTEGER NOT NULL,
                    summary_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS record_states (
                    record_id TEXT PRIMARY KEY,
                    last_kill_status TEXT,
                    last_settlement_status TEXT,
                    last_alert_hash TEXT,
                    last_write_hash TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS record_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    as_of TEXT NOT NULL,
                    diff_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS canary_history (
                    month_key TEXT PRIMARY KEY,
                    record_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def get_record_state(self, record_id: str) -> Optional[Dict[str, Any]]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM record_states WHERE record_id = ?", (record_id,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_record_state(
        self,
        record_id: str,
        *,
        kill_status: Optional[str] = None,
        settlement_status: Optional[str] = None,
        alert_hash: Optional[str] = None,
        write_hash: Optional[str] = None,
    ) -> None:
        existing = self.get_record_state(record_id) or {}
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO record_states
                   (record_id, last_kill_status, last_settlement_status, last_alert_hash, last_write_hash, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(record_id) DO UPDATE SET
                     last_kill_status = excluded.last_kill_status,
                     last_settlement_status = excluded.last_settlement_status,
                     last_alert_hash = excluded.last_alert_hash,
                     last_write_hash = excluded.last_write_hash,
                     updated_at = excluded.updated_at""",
                (
                    record_id,
                    kill_status if kill_status is not None else existing.get("last_kill_status"),
                    settlement_status if settlement_status is not None else existing.get("last_settlement_status"),
                    alert_hash if alert_hash is not None else existing.get("last_alert_hash"),
                    write_hash if write_hash is not None else existing.get("last_write_hash"),
                    now,
                ),
            )
            conn.commit()

    def record_run(
        self,
        *,
        run_id: str,
        mode: str,
        as_of: str,
        dry_run: bool,
        records_scanned: int,
        records_updated: int,
        alerts_sent: int,
        errors_count: int,
        summary: Mapping[str, Any],
    ) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO sync_runs
                   (run_id, mode, as_of, dry_run, records_scanned, records_updated, alerts_sent, errors_count, summary_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    mode,
                    as_of,
                    1 if dry_run else 0,
                    records_scanned,
                    records_updated,
                    alerts_sent,
                    errors_count,
                    json.dumps(dict(summary), ensure_ascii=False),
                    now,
                ),
            )
            conn.commit()

    def record_snapshot(
        self,
        *,
        run_id: str,
        record_id: str,
        as_of: str,
        diff: Mapping[str, Any],
        evidence: Mapping[str, Any],
    ) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO record_snapshots (run_id, record_id, as_of, diff_json, evidence_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    record_id,
                    as_of,
                    json.dumps(dict(diff), ensure_ascii=False),
                    json.dumps(dict(evidence), ensure_ascii=False),
                    now,
                ),
            )
            conn.commit()

    def list_canary_record_ids(self) -> List[str]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT record_id FROM canary_history").fetchall()
            return [str(r["record_id"]) for r in rows]

    def get_canary_for_month(self, month_key: str) -> Optional[str]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT record_id FROM canary_history WHERE month_key = ?", (month_key,)
            ).fetchone()
            return str(row["record_id"]) if row else None

    def save_canary_for_month(self, month_key: str, record_id: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO canary_history (month_key, record_id, created_at) VALUES (?, ?, ?)",
                (month_key, record_id, now),
            )
            conn.commit()


def extract_record_id_from_response(response: Any, *, _depth: int = 0) -> Optional[str]:
    """稳健提取 Feishu OpenAPI / lark-cli 建行或更新响应中的 record_id（兼容多层嵌套、列表与 camelCase）。"""
    if response is None or _depth > 6:
        return None
    if isinstance(response, Mapping):
        for key in ("record_id", "recordId"):
            val = response.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for list_key in ("record_id_list", "record_ids", "recordIds"):
            seq = response.get(list_key)
            if isinstance(seq, (list, tuple)):
                for elem in seq:
                    if isinstance(elem, str) and elem.strip():
                        return elem.strip()
                    found = extract_record_id_from_response(elem, _depth=_depth + 1)
                    if found:
                        return found
        for container_key in ("record", "data", "result", "records", "items"):
            if container_key in response:
                found = extract_record_id_from_response(response.get(container_key), _depth=_depth + 1)
                if found:
                    return found
        raw_id = response.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            return raw_id.strip()
        skip_keys = {
            "fields",
            "ignored_fields",
            "error",
            "errors",
            "record",
            "data",
            "result",
            "records",
            "items",
        }
        for k, v in response.items():
            if k in skip_keys or not isinstance(v, (Mapping, list, tuple)):
                continue
            found = extract_record_id_from_response(v, _depth=_depth + 1)
            if found:
                return found
    elif isinstance(response, (list, tuple)):
        for elem in response:
            found = extract_record_id_from_response(elem, _depth=_depth + 1)
            if found:
                return found
    return None


class DecisionSyncService:
    """大类资产决策同步、失效监控、到期结算与月度 KPI 编排服务。"""

    def __init__(
        self,
        *,
        config: Mapping[str, Any],
        bitable: BitableAdapter,
        series_provider: Optional[SeriesProviderProtocol] = None,
        audit_ledger: Optional[SyncAuditLedger] = None,
        holdings_path: Path = DEFAULT_HOLDINGS_PATH,
        outputs_dir: Path = DEFAULT_OUTPUTS_DIR,
        webhook_url: Optional[str] = None,
    ):
        self.config = dict(config)
        self.bitable = bitable
        self.series_provider = series_provider or SettlementSeriesProvider(
            paper_frozen_at=str(config.get("paper_portfolio_frozen_at", "2026-12-12")),
            staleness_policy=config.get("staleness_policy"),
        )
        self.audit_ledger = audit_ledger or SyncAuditLedger()
        self.holdings_path = Path(holdings_path)
        self.outputs_dir = Path(outputs_dir)
        self.webhook_url = webhook_url

    @property
    def base_token(self) -> str:
        return str(self.config["base_token"])

    @property
    def articles_table_id(self) -> str:
        return str(self.config["tables"]["articles"]["table_id"])

    @property
    def decisions_table_id(self) -> str:
        return str(self.config["tables"]["decisions"]["table_id"])

    @property
    def rules_table_id(self) -> str:
        return str(self.config["tables"]["rules"]["table_id"])

    def _table_id(self, table_key: str) -> str:
        return str(self.config["tables"][table_key]["table_id"])

    def safe_upsert_table_record(
        self,
        table_key: str,
        proposed_logical_fields: Mapping[str, Any],
        *,
        record_id: Optional[str] = None,
        existing_fields: Optional[Mapping[str, Any]] = None,
        dry_run: bool = False,
        strict: bool = True,
        allow_locked: bool = False,
    ) -> Dict[str, Any]:
        """经由写防火墙安全新建或更新任意表（articles / decisions / rules）记录。"""
        is_create = record_id is None
        tid = self._table_id(table_key)
        current_fields: Mapping[str, Any] = existing_fields if existing_fields is not None else {}
        if not is_create and existing_fields is None:
            for rec in self.bitable.list_records(self.base_token, tid):
                if rec.get("record_id") == record_id:
                    current_fields = rec.get("fields") or {}
                    break

        patch, notes = filter_writable_patch(
            proposed_logical_fields,
            current_fields,
            self.config,
            table_key=table_key,
            is_create=is_create,
            strict=strict,
            allow_locked=allow_locked,
        )
        response: Optional[Dict[str, Any]] = None
        written = False
        resolved_record_id = record_id
        if patch and not dry_run:
            response = self.bitable.upsert_record(self.base_token, tid, patch, record_id=record_id)
            written = True
            if resolved_record_id is None and isinstance(response, Mapping):
                cand = extract_record_id_from_response(response)
                if cand:
                    resolved_record_id = cand

        return {
            "ok": True,
            "table_key": table_key,
            "table_id": tid,
            "is_create": is_create,
            "record_id": resolved_record_id,
            "written": written,
            "dry_run": dry_run,
            "patch": patch,
            "notes": notes,
            "response": response,
        }

    def upsert_article_record(
        self,
        proposed_logical_fields: Mapping[str, Any],
        *,
        record_id: Optional[str] = None,
        existing_fields: Optional[Mapping[str, Any]] = None,
        dry_run: bool = False,
        strict: bool = True,
    ) -> Dict[str, Any]:
        """表 1（articles）便捷安全写入接口：全程受写防火墙保护，绝不触碰人类分诊与结论列。"""
        return self.safe_upsert_table_record(
            "articles",
            proposed_logical_fields,
            record_id=record_id,
            existing_fields=existing_fields,
            dry_run=dry_run,
            strict=strict,
        )

    def _col(self, logical_key: str) -> str:
        return str(self.config["field_map"]["decisions"][logical_key]["name"])

    def _field_names_dict(self) -> Dict[str, str]:
        return {k: str(v["name"]) for k, v in self.config["field_map"]["decisions"].items()}

    def _is_locked(self, fields: Mapping[str, Any], force_record: Optional[str], record_id: str) -> bool:
        if force_record and force_record == record_id:
            return False
        lock_val = str(self.config.get("lock_discipline_value", "闭环锁定"))
        disc_col = self._col("discipline_status")
        return _extract_cell_text(fields.get(disc_col)) == lock_val

    def _is_r2_track(self, fields: Mapping[str, Any]) -> bool:
        risk = _extract_cell_text(fields.get(self._col("risk_tier")))
        return risk.startswith("R2")

    def _map_outcome_option(self, internal_status: str) -> str:
        opts = self.config.get("field_values", {}).get("auto_actual_outcome", {})
        return str(opts.get(internal_status, internal_status))

    def _map_kill_option(self, internal_status: str) -> str:
        opts = self.config.get("field_values", {}).get("auto_kill_status", {})
        return str(opts.get(internal_status, internal_status))

    def _map_settlement_option(self, internal_status: str) -> str:
        opts = self.config.get("field_values", {}).get("auto_settlement_status", {})
        return str(opts.get(internal_status, internal_status))

    def _load_holdings_codes(self) -> List[str]:
        """按优先级加载当前持仓 ETF 代码：本地 config/holdings.json > 环境变量 HOLDINGS_JSON > 空列表。"""
        data: Optional[Dict[str, Any]] = None
        if self.holdings_path.exists():
            try:
                loaded = json.loads(self.holdings_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = None
        if data is None:
            raw_env = os.getenv("HOLDINGS_JSON", "").strip()
            if raw_env:
                try:
                    loaded = json.loads(raw_env)
                    if isinstance(loaded, dict):
                        data = loaded
                except Exception:
                    data = None
        if not data:
            return []
        return [str(h["code"]).strip() for h in data.get("holdings", []) if isinstance(h, dict) and h.get("code")]

    # ── 1. Schema 与环境探活（--check）───────────────────────────────────────

    def check_health(self) -> Dict[str, Any]:
        """校验飞书表字段真实存在性（含 field_id 校验）、本地 holdings 与纸面账本状态。"""
        errors: List[str] = []
        warnings: List[str] = []
        table_checks: Dict[str, Any] = {}

        for table_key, table_cfg in self.config.get("tables", {}).items():
            tid = str(table_cfg.get("table_id", "")).strip()
            if not tid or tid.startswith("TBD"):
                warnings.append(f"表 {table_key} 的 table_id 尚未锁定 ({tid!r})")
                continue
            try:
                live_fields = self.bitable.list_fields(self.base_token, tid)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"读取表 {table_key}({tid}) 字段失败: {exc}")
                continue
            by_name = {f["field_name"]: f for f in live_fields}
            by_id = {f["field_id"]: f for f in live_fields}

            missing_cols: List[str] = []
            id_mismatches: List[str] = []
            mapped = self.config.get("field_map", {}).get(table_key, {})
            for logical_key, spec in mapped.items():
                expected_name = spec["name"]
                expected_id = str(spec.get("field_id", "") or "").strip()
                if expected_name not in by_name:
                    missing_cols.append(f"{logical_key} -> {expected_name}")
                elif expected_id and not expected_id.startswith("TBD"):
                    actual_id = by_name[expected_name]["field_id"]
                    if actual_id != expected_id:
                        id_mismatches.append(
                            f"{logical_key}({expected_name}): 配置 field_id={expected_id}, 实际={actual_id}"
                        )
                elif expected_id and expected_id in by_id and by_id[expected_id]["field_name"] != expected_name:
                    id_mismatches.append(
                        f"{logical_key}: field_id={expected_id} 已被重命名为 {by_id[expected_id]['field_name']}"
                    )
            if missing_cols:
                errors.append(f"表 {table_key}({tid}) 缺失映射列: {missing_cols}")
            if id_mismatches:
                errors.append(f"表 {table_key}({tid}) field_id 漂移: {id_mismatches}")
            table_checks[table_key] = {
                "table_id": tid,
                "live_field_count": len(live_fields),
                "missing_columns": missing_cols,
                "id_mismatches": id_mismatches,
            }

        paper_db = getattr(self.series_provider, "paper_db_path", PROJECT_ROOT / "var" / "paper_portfolios.db")
        if not Path(paper_db).exists():
            warnings.append(
                f"本地纸面账本 {paper_db} 尚未初始化（相对纸面 Alpha 将自动降级 DATA_UNAVAILABLE，可先运行 scripts/update_paper_portfolios.py）"
            )

        return {
            "ok": len(errors) == 0,
            "adapter": self.bitable.adapter_name,
            "base_token": self.base_token,
            "tables": table_checks,
            "holdings_count": len(self._load_holdings_codes()),
            "errors": errors,
            "warnings": warnings,
        }

    # ── 2. 表 2 Spec 批量静态校验（--mode validate-spec）─────────────────────

    def validate_table_specs(self, record_id: Optional[str] = None) -> Dict[str, Any]:
        records = self.bitable.list_records(self.base_token, self.decisions_table_id)
        if record_id:
            records = [r for r in records if r["record_id"] == record_id]
        results = []
        error_count = 0
        for rec in records:
            f = rec["fields"]
            ev = validate_spec_json(_extract_cell_text(f.get(self._col("eval_spec_json"))))
            kv = validate_spec_json(_extract_cell_text(f.get(self._col("kill_spec_json"))))
            if ev.status == "SPEC_ERROR" or kv.status == "SPEC_ERROR":
                error_count += 1
            results.append(
                {
                    "record_id": rec["record_id"],
                    "title": _extract_cell_text(f.get(self._col("title")))[:60],
                    "eval_spec_status": ev.status,
                    "eval_errors": list(ev.errors),
                    "kill_spec_status": kv.status,
                    "kill_errors": list(kv.errors),
                }
            )
        return {"ok": error_count == 0, "checked": len(results), "errors": error_count, "items": results}

    # ── 3. 日常失效线监控（--mode daily-monitor）─────────────────────────────

    def run_daily_monitor(
        self,
        *,
        as_of: str,
        dry_run: bool = False,
        record_id: Optional[str] = None,
        force_record: Optional[str] = None,
    ) -> Dict[str, Any]:
        run_id = f"daily-monitor-{as_of}-{datetime.now().strftime('%H%M%S')}"
        records = self.bitable.list_records(self.base_token, self.decisions_table_id)
        if record_id:
            records = [r for r in records if r["record_id"] == record_id]

        updated = 0
        skipped_locked = 0
        errors_count = 0
        diffs: List[Dict[str, Any]] = []
        newly_triggered: List[Dict[str, Any]] = []

        for rec in records:
            rid = rec["record_id"]
            f = rec["fields"]
            if self._is_locked(f, force_record, rid):
                skipped_locked += 1
                continue

            title = _extract_cell_text(f.get(self._col("title"))) or rid
            risk_tier = _extract_cell_text(f.get(self._col("risk_tier")))
            entry_dt = _extract_iso_date(f.get(self._col("entry_date")))
            due_dt = _extract_iso_date(f.get(self._col("due_date")))

            eval_val = validate_spec_json(_extract_cell_text(f.get(self._col("eval_spec_json"))))
            kill_val = validate_spec_json(_extract_cell_text(f.get(self._col("kill_spec_json"))))

            spec_overall = (
                "SPEC_ERROR"
                if "SPEC_ERROR" in {eval_val.status, kill_val.status}
                else ("VALID" if "VALID" in {eval_val.status, kill_val.status} else "EMPTY")
            )
            proposed: Dict[str, Any] = {"auto_spec_status": spec_overall}
            evidence: Dict[str, Any] = {"spec_status": spec_overall}

            kill_status_internal: Optional[str] = None
            latest_snap = ""
            reason = ""

            if kill_val.status == "VALID" and kill_val.spec is not None:
                if due_dt and due_dt < as_of and _extract_cell_text(f.get(self._col("auto_settlement_status"))) in {
                    "SETTLED",
                    self._map_settlement_option("SETTLED"),
                }:
                    kill_status_internal = "EXPIRED"
                elif not entry_dt:
                    kill_status_internal = "DATA_UNAVAILABLE"
                    reason = "缺少观察起点日期"
                else:
                    cost_bps = float(self.config.get("r2_transaction_cost_bps", 30)) if self._is_r2_track(f) else 0.0
                    outcome = evaluate_spec(
                        kill_val.spec,
                        entry_date=entry_dt,
                        as_of=as_of,
                        provider=self.series_provider,
                        mode="kill",
                        cost_bps=cost_bps,
                    )
                    kill_status_internal = outcome.status
                    latest_snap = outcome.latest_snapshot
                    reason = outcome.reason
                    proposed["auto_kill_status"] = self._map_kill_option(outcome.status)
                    if outcome.entry_snapshot:
                        proposed["auto_entry_snapshot"] = outcome.entry_snapshot
                    if outcome.latest_snapshot:
                        proposed["auto_latest_snapshot"] = outcome.latest_snapshot
                    if outcome.return_pct is not None:
                        proposed["auto_return_pct"] = outcome.return_pct
                    evidence["kill_outcome"] = {
                        "status": outcome.status,
                        "reason": outcome.reason,
                        "data_date": outcome.data_date,
                        "data_source": outcome.data_source,
                    }
            elif kill_val.status == "SPEC_ERROR":
                errors_count += 1
                evidence["kill_errors"] = list(kill_val.errors)

            if kill_status_internal == "EXPIRED":
                proposed["auto_kill_status"] = self._map_kill_option("EXPIRED")

            patch, fw_notes = filter_writable_patch(
                proposed,
                f,
                self.config,
                table_key="decisions",
                is_create=False,
                strict=True,
                allow_locked=(force_record == rid),
            )
            if patch:
                diffs.append({"record_id": rid, "title": title, "patch": patch, "notes": fw_notes})
                if not dry_run:
                    self.bitable.upsert_record(self.base_token, self.decisions_table_id, patch, record_id=rid)
                    self.audit_ledger.record_snapshot(
                        run_id=run_id, record_id=rid, as_of=as_of, diff=patch, evidence=evidence
                    )
                updated += 1

            # 仅在状态跃迁为 TRIGGERED 时推告警卡片（防重复刷屏）
            prev_state = self.audit_ledger.get_record_state(rid) or {}
            prev_kill = prev_state.get("last_kill_status")
            alert_hash = prev_state.get("last_alert_hash")
            if kill_status_internal == "TRIGGERED" and prev_kill != "TRIGGERED":
                newly_triggered.append(
                    {
                        "record_id": rid,
                        "title": title,
                        "risk_tier": risk_tier,
                        "kill_status": kill_status_internal,
                        "latest_snapshot": latest_snap,
                        "reason": reason,
                    }
                )
                alert_hash = hashlib.sha256(f"{rid}:{as_of}:TRIGGERED".encode("utf-8")).hexdigest()[:12]

            if not dry_run and kill_status_internal is not None:
                write_hash = (
                    hashlib.sha256(json.dumps(patch, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
                    if patch
                    else prev_state.get("last_write_hash")
                )
                self.audit_ledger.upsert_record_state(
                    rid,
                    kill_status=kill_status_internal,
                    alert_hash=alert_hash,
                    write_hash=write_hash,
                )

        alert_result: Optional[Dict[str, Any]] = None
        alerts_sent = 0
        if newly_triggered:
            card = build_kill_alert_card(as_of, newly_triggered)
            alert_result = send_webhook_card(card, webhook_url=self.webhook_url, dry_run=dry_run)
            if alert_result.get("sent"):
                alerts_sent = 1

        summary = {
            "run_id": run_id,
            "mode": "daily-monitor",
            "as_of": as_of,
            "dry_run": dry_run,
            "records_scanned": len(records),
            "records_updated": updated,
            "skipped_locked": skipped_locked,
            "newly_triggered_count": len(newly_triggered),
            "alerts_sent": alerts_sent,
            "alert_result": alert_result,
            "errors_count": errors_count,
            "diffs": diffs,
        }
        if not dry_run:
            self.audit_ledger.record_run(
                run_id=run_id,
                mode="daily-monitor",
                as_of=as_of,
                dry_run=False,
                records_scanned=len(records),
                records_updated=updated,
                alerts_sent=alerts_sent,
                errors_count=errors_count,
                summary=summary,
            )
        return summary

    # ── 4. 到期命题自动结算（--mode settle）──────────────────────────────────

    def run_settle(
        self,
        *,
        as_of: str,
        dry_run: bool = False,
        record_id: Optional[str] = None,
        force_record: Optional[str] = None,
    ) -> Dict[str, Any]:
        run_id = f"settle-{as_of}-{datetime.now().strftime('%H%M%S')}"
        records = self.bitable.list_records(self.base_token, self.decisions_table_id)
        if record_id:
            records = [r for r in records if r["record_id"] == record_id]

        updated = 0
        skipped_locked = 0
        errors_count = 0
        diffs: List[Dict[str, Any]] = []
        newly_settled: List[Dict[str, Any]] = []

        for rec in records:
            rid = rec["record_id"]
            f = rec["fields"]
            if self._is_locked(f, force_record, rid):
                skipped_locked += 1
                continue

            due_dt = _extract_iso_date(f.get(self._col("due_date")))
            if not due_dt or due_dt > as_of:
                continue

            current_settle = _extract_cell_text(f.get(self._col("auto_settlement_status")))
            if current_settle in {"SETTLED", self._map_settlement_option("SETTLED")} and force_record != rid:
                continue

            title = _extract_cell_text(f.get(self._col("title"))) or rid
            risk_tier = _extract_cell_text(f.get(self._col("risk_tier")))
            entry_dt = _extract_iso_date(f.get(self._col("entry_date")))
            prob_raw = f.get(self._col("prob_bucket"))
            paper_key = _extract_cell_text(f.get(self._col("paper_benchmark_key")))

            eval_val = validate_spec_json(_extract_cell_text(f.get(self._col("eval_spec_json"))))
            proposed: Dict[str, Any] = {"auto_spec_status": eval_val.status}
            evidence: Dict[str, Any] = {"due_date": due_dt, "eval_spec_status": eval_val.status}

            settle_status_internal = "PENDING"
            if eval_val.status == "EMPTY":
                continue
            if eval_val.status == "SPEC_ERROR" or eval_val.spec is None:
                settle_status_internal = "SPEC_ERROR"
                proposed["auto_settlement_status"] = self._map_settlement_option("SPEC_ERROR")
                errors_count += 1
                evidence["errors"] = list(eval_val.errors)
            elif not entry_dt:
                settle_status_internal = "DATA_UNAVAILABLE"
                proposed["auto_settlement_status"] = self._map_settlement_option("DATA_UNAVAILABLE")
                proposed["auto_actual_outcome"] = self._map_outcome_option("DATA_UNAVAILABLE")
                evidence["reason"] = "缺少观察起点日期"
            else:
                cost_bps = float(self.config.get("r2_transaction_cost_bps", 30)) if self._is_r2_track(f) else 0.0
                # 严格以 due_date 作为结算截面（防止事后跑脚本引入未来函数！）
                outcome = evaluate_spec(
                    eval_val.spec,
                    entry_date=entry_dt,
                    as_of=due_dt,
                    provider=self.series_provider,
                    mode="settle",
                    cost_bps=cost_bps,
                )
                if outcome.status == "DATA_UNAVAILABLE":
                    settle_status_internal = "DATA_UNAVAILABLE"
                    proposed["auto_settlement_status"] = self._map_settlement_option("DATA_UNAVAILABLE")
                    proposed["auto_actual_outcome"] = self._map_outcome_option("DATA_UNAVAILABLE")
                    proposed["auto_latest_snapshot"] = outcome.latest_snapshot
                else:
                    settle_status_internal = "SETTLED"
                    mapped_outcome = self._map_outcome_option(outcome.status)
                    proposed["auto_settlement_status"] = self._map_settlement_option("SETTLED")
                    proposed["auto_actual_outcome"] = mapped_outcome
                    if outcome.entry_snapshot:
                        proposed["auto_entry_snapshot"] = outcome.entry_snapshot
                    if outcome.latest_snapshot:
                        proposed["auto_latest_snapshot"] = outcome.latest_snapshot
                    if outcome.return_pct is not None:
                        proposed["auto_return_pct"] = outcome.return_pct
                    if outcome.excess_pct is not None:
                        proposed["auto_excess_vs_benchmark"] = outcome.excess_pct

                    brier = compute_brier_score(prob_raw, outcome.status)
                    if brier is not None:
                        proposed["auto_brier_score"] = brier

                    alpha_val, alpha_note = compute_paper_alpha(
                        outcome.return_pct,
                        paper_key,
                        entry_date=entry_dt,
                        as_of=due_dt,
                        provider=self.series_provider,
                    )
                    if alpha_val is not None:
                        proposed["auto_alpha_vs_paper"] = alpha_val
                    evidence["paper_alpha_note"] = alpha_note

                    existing_settled_at = f.get(self._col("auto_settled_at"))
                    if _is_empty_cell(existing_settled_at) or _extract_iso_date(existing_settled_at) != as_of:
                        proposed["auto_settled_at"] = f"{as_of} {datetime.now().strftime('%H:%M:%S')}"
                    prev_state = self.audit_ledger.get_record_state(rid) or {}
                    if prev_state.get("last_settlement_status") != "SETTLED":
                        newly_settled.append(
                            {
                                "record_id": rid,
                                "title": title,
                                "risk_tier": risk_tier,
                                "actual_outcome": mapped_outcome,
                                "return_pct": outcome.return_pct,
                                "brier_score": brier,
                                "latest_snapshot": outcome.latest_snapshot,
                            }
                        )
                evidence["eval_outcome"] = {
                    "status": outcome.status,
                    "reason": outcome.reason,
                    "data_date": outcome.data_date,
                    "data_source": outcome.data_source,
                }

            patch, fw_notes = filter_writable_patch(
                proposed,
                f,
                self.config,
                table_key="decisions",
                is_create=False,
                strict=True,
                allow_locked=(force_record == rid),
            )
            if patch:
                diffs.append({"record_id": rid, "title": title, "patch": patch, "notes": fw_notes})
                if not dry_run:
                    self.bitable.upsert_record(self.base_token, self.decisions_table_id, patch, record_id=rid)
                    self.audit_ledger.record_snapshot(
                        run_id=run_id, record_id=rid, as_of=as_of, diff=patch, evidence=evidence
                    )
                updated += 1

            if not dry_run:
                self.audit_ledger.upsert_record_state(rid, settlement_status=settle_status_internal)

        alert_result: Optional[Dict[str, Any]] = None
        alerts_sent = 0
        if newly_settled:
            card = build_settlement_digest_card(as_of, newly_settled)
            alert_result = send_webhook_card(card, webhook_url=self.webhook_url, dry_run=dry_run)
            if alert_result.get("sent"):
                alerts_sent = 1

        summary = {
            "run_id": run_id,
            "mode": "settle",
            "as_of": as_of,
            "dry_run": dry_run,
            "records_scanned": len(records),
            "records_updated": updated,
            "skipped_locked": skipped_locked,
            "newly_settled_count": len(newly_settled),
            "alerts_sent": alerts_sent,
            "alert_result": alert_result,
            "errors_count": errors_count,
            "diffs": diffs,
        }
        if not dry_run:
            self.audit_ledger.record_run(
                run_id=run_id,
                mode="settle",
                as_of=as_of,
                dry_run=False,
                records_scanned=len(records),
                records_updated=updated,
                alerts_sent=alerts_sent,
                errors_count=errors_count,
                summary=summary,
            )
        return summary

    # ── 5. 月度双轨 KPI 聚合 + Canary 盲抽 + 季度 FNR 扫描（--mode kpi-rollup）──

    def run_kpi_rollup(
        self,
        *,
        as_of: str,
        dry_run: bool = False,
        include_fnr: bool = False,
    ) -> Dict[str, Any]:
        month_key = as_of[:7]
        run_id = f"kpi-rollup-{month_key}-{datetime.now().strftime('%H%M%S')}"
        records = self.bitable.list_records(self.base_token, self.decisions_table_id)
        fnames = self._field_names_dict()

        kpi_summary, md_report = compute_monthly_kpi(records, month_key=month_key, field_names=fnames)

        # Canary 抽样（严格经由 script_fill_if_empty_fields 写空值，绝不覆盖人类抽检结论）
        canary_target: Optional[Dict[str, Any]] = None
        canary_patch_record: Optional[Dict[str, Any]] = None
        existing_month_canary = self.audit_ledger.get_canary_for_month(month_key)
        if existing_month_canary:
            for r in records:
                if r["record_id"] == existing_month_canary:
                    canary_target = {
                        "record_id": r["record_id"],
                        "title": _extract_cell_text(r["fields"].get(self._col("title"))) or r["record_id"],
                    }
                    break
        else:
            picked = select_canary_sample(
                records,
                already_sampled_ids=self.audit_ledger.list_canary_record_ids(),
                month_key=month_key,
                risk_field=self._col("risk_tier"),
                canary_field=self._col("canary_audit_status"),
            )
            if picked is not None:
                rid = picked["record_id"]
                canary_label = str(
                    self.config.get("field_values", {})
                    .get("canary_audit_status", {})
                    .get("PENDING", "本月待盲抽")
                )
                patch, notes = filter_writable_patch(
                    {"canary_audit_status": canary_label}, picked["fields"], self.config, strict=True
                )
                canary_target = {
                    "record_id": rid,
                    "title": _extract_cell_text(picked["fields"].get(self._col("title"))) or rid,
                }
                if patch:
                    canary_patch_record = {"record_id": rid, "patch": patch, "notes": notes}
                    if not dry_run:
                        self.bitable.upsert_record(self.base_token, self.decisions_table_id, patch, record_id=rid)
                        self.audit_ledger.save_canary_for_month(month_key, rid)

        # 季度末或显式开启 --include-fnr 时扫描核心大类 ETF 池（不依赖表 1 无代码列）
        fnr_candidates: List[Dict[str, Any]] = []
        fnr_meta: Optional[Dict[str, Any]] = None
        month_num = int(as_of[5:7])
        if include_fnr or month_num in {3, 6, 9, 12}:
            core_pool = self.config.get("core_etf_fnr_pool", [])
            held_codes = self._load_holdings_codes()
            held_set = {str(c).strip() for c in held_codes}
            pool_codes = [str(item.get("code", "")).strip() for item in core_pool if item.get("code")]
            excluded_held = sum(1 for c in pool_codes if c in held_set)
            eligible_count = len(pool_codes) - excluded_held
            all_ranked = scan_quarterly_fnr(
                as_of=as_of,
                core_etf_pool=core_pool,
                holdings_codes=held_codes,
                provider=self.series_provider,
                top_n=max(len(pool_codes), 5),
            )
            fnr_candidates = all_ranked[:5]
            fnr_meta = {
                "pool_total": len(pool_codes),
                "excluded_held": excluded_held,
                "eligible_count": eligible_count,
                "fetched_count": len(all_ranked),
                "holdings_loaded": bool(held_codes),
            }
            if fnr_candidates:
                md_report += (
                    f"\n## 季度 FNR 踏空审计（核心大类 ETF 未持有涨幅 Top 5｜覆盖 {len(all_ranked)}/{eligible_count} 只，"
                    f"已剔除 {excluded_held} 只持仓）\n\n"
                )
                md_lines = [
                    "| 代码 | 名称 | 分类 | 区间 | 近季含息涨幅 |",
                    "| :--- | :--- | :--- | :--- | :--- |",
                ]
                for item in fnr_candidates:
                    md_lines.append(
                        f"| {item['code']} | {item['name']} | {item['category']} | "
                        f"{item['start_date']} ~ {item['data_date']} | {item['return_pct']:+.2f}% |"
                    )
                md_report += "\n".join(md_lines) + "\n"

        report_path = self.outputs_dir / f"kpi_scorecard_{month_key}.md"
        if not dry_run:
            self.outputs_dir.mkdir(parents=True, exist_ok=True)
            report_path.write_text(md_report, encoding="utf-8")

        card = build_monthly_kpi_card(
            month_key=month_key,
            summary=kpi_summary,
            canary_target=canary_target,
            fnr_candidates=fnr_candidates or None,
            fnr_meta=fnr_meta,
        )
        alert_result = send_webhook_card(card, webhook_url=self.webhook_url, dry_run=dry_run)
        alerts_sent = 1 if alert_result.get("sent") else 0

        summary = {
            "run_id": run_id,
            "mode": "kpi-rollup",
            "as_of": as_of,
            "month": month_key,
            "dry_run": dry_run,
            "report_path": str(report_path),
            "kpi_summary": kpi_summary,
            "canary_target": canary_target,
            "canary_patch": canary_patch_record,
            "fnr_candidates": fnr_candidates,
            "fnr_meta": fnr_meta,
            "alerts_sent": alerts_sent,
            "alert_result": alert_result,
        }
        if not dry_run:
            self.audit_ledger.record_run(
                run_id=run_id,
                mode="kpi-rollup",
                as_of=as_of,
                dry_run=False,
                records_scanned=len(records),
                records_updated=1 if canary_patch_record else 0,
                alerts_sent=alerts_sent,
                errors_count=0,
                summary=summary,
            )
        return summary
