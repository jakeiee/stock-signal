#!/usr/bin/env python3
"""stock-signal <-> 飞书多维表格双向同步与到期自动结算 CLI。

用法示例：
  # 校验飞书表字段存在性、field_id 与本地底座状态
  .venv/bin/python scripts/sync_feishu_decisions.py --check

  # 校验本地 Spec JSON 语法（不联网）
  .venv/bin/python scripts/sync_feishu_decisions.py --mode validate-spec --spec-file spec.json

  # 干跑日常失效监控（0 写飞书、0 发告警，输出完整 diff）
  .venv/bin/python scripts/sync_feishu_decisions.py --mode daily-monitor --dry-run

  # 干跑到期自动结算
  .venv/bin/python scripts/sync_feishu_decisions.py --mode settle --dry-run

  # 正式执行月度双轨 KPI 聚合 + Canary 抽样（季度末自动含 FNR 扫描）
  .venv/bin/python scripts/sync_feishu_decisions.py --mode kpi-rollup --as-of 2026-12-31
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_dotenv_if_present(env_path: Path) -> None:
    """在 launchd 等非交互环境下自动加载仓库 .env（不覆盖已有环境变量，不打印敏感值）。"""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ and val:
            os.environ[key] = val


_load_dotenv_if_present(ROOT / ".env")

from decision_ops.feishu_bitable import create_bitable_adapter
from decision_ops.spec_schema import validate_spec_json
from decision_ops.sync_service import (
    DEFAULT_AUDIT_DB_PATH,
    DEFAULT_CONFIG_PATH,
    DEFAULT_OUTPUTS_DIR,
    DecisionSyncService,
    SyncAuditLedger,
    load_sync_config,
)


def _dump(obj: object) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync Feishu Bitable decisions with stock-signal deterministic settlement."
    )
    parser.add_argument(
        "--mode",
        choices=["validate-spec", "daily-monitor", "settle", "kpi-rollup"],
        default="daily-monitor",
        help="执行模式",
    )
    parser.add_argument("--check", action="store_true", help="探活飞书连接、校验表字段与本地账本状态")
    parser.add_argument("--dry-run", action="store_true", help="干跑模式：0 写飞书、0 发告警，仅打印 diff")
    parser.add_argument("--as-of", default=date.today().isoformat(), help="截面日期 YYYY-MM-DD")
    parser.add_argument("--record-id", default=None, help="仅处理指定 record_id")
    parser.add_argument("--force-record", default=None, help="强制重算指定 record_id（可覆盖闭环锁定）")
    parser.add_argument("--include-fnr", action="store_true", help="kpi-rollup 时强制附带核心 ETF 池 FNR 扫描")
    parser.add_argument("--spec-json", default=None, help="validate-spec 离线校验内联 JSON 字符串")
    parser.add_argument("--spec-file", type=Path, default=None, help="validate-spec 离线校验本地 JSON 文件")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="配置文件路径")
    parser.add_argument("--audit-db", type=Path, default=DEFAULT_AUDIT_DB_PATH, help="本地审计账本 SQLite 路径")
    parser.add_argument(
        "--adapter",
        choices=["auto", "lark-cli", "openapi"],
        default="auto",
        help="飞书多维表格访问适配器（默认 auto：有 APP_ID/SECRET 走 openapi，否则本机 lark-cli）",
    )
    parser.add_argument("--lark-cli-bin", default=None, help="显式指定 lark-cli 可执行文件路径")
    args = parser.parse_args(argv)

    # 离线单条 Spec 校验无需读取飞书
    if args.mode == "validate-spec" and (args.spec_json is not None or args.spec_file is not None):
        raw = args.spec_json if args.spec_json is not None else args.spec_file.read_text(encoding="utf-8")
        res = validate_spec_json(raw)
        _dump(
            {
                "valid": res.valid,
                "status": res.status,
                "hash": res.spec.content_hash() if res.spec else None,
                "errors": list(res.errors),
            }
        )
        return 0 if res.valid else 2

    config = load_sync_config(args.config)
    adapter = create_bitable_adapter(mode=args.adapter, lark_cli_bin=args.lark_cli_bin)
    service = DecisionSyncService(
        config=config,
        bitable=adapter,
        audit_ledger=SyncAuditLedger(args.audit_db),
        outputs_dir=DEFAULT_OUTPUTS_DIR,
    )

    if args.check:
        report = service.check_health()
        _dump(report)
        return 0 if report["ok"] else 2

    if args.mode == "validate-spec":
        report = service.validate_table_specs(record_id=args.record_id)
        _dump(report)
        return 0 if report["ok"] else 2

    if args.mode == "daily-monitor":
        result = service.run_daily_monitor(
            as_of=args.as_of,
            dry_run=args.dry_run,
            record_id=args.record_id,
            force_record=args.force_record,
        )
    elif args.mode == "settle":
        result = service.run_settle(
            as_of=args.as_of,
            dry_run=args.dry_run,
            record_id=args.record_id,
            force_record=args.force_record,
        )
    else:
        result = service.run_kpi_rollup(
            as_of=args.as_of,
            dry_run=args.dry_run,
            include_fnr=args.include_fnr,
        )

    if args.dry_run:
        DEFAULT_OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = DEFAULT_OUTPUTS_DIR / f"decision_sync_dryrun_{args.mode}_{args.as_of}.json"
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        result["dry_run_artifact"] = str(out_path)

    _dump(result)
    return 0 if result.get("errors_count", 0) == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
