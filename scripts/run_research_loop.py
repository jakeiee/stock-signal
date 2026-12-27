#!/usr/bin/env python3
"""stock-signal 投研闭环统一 CLI（纯确定性 MVP，零外部 LLM Key 依赖）。

用法示例：
  # 离线/配置/信源/飞书健康检查（无副作用）
  .venv/bin/python scripts/run_research_loop.py --check

  # 仅针对葫芦军师试跑全流程（不写飞书表 1）
  .venv/bin/python scripts/run_research_loop.py --stage all --dry-run --source weread_hulu

  # 纯离线模式运行指定阶段并输出 JSON
  .venv/bin/python scripts/run_research_loop.py --stage all --dry-run --no-feishu --source weread_hulu --json

  # 云端无头 CI（GitHub Actions）：显式使用飞书 OpenAPI 适配器，无需 lark-cli
  .venv/bin/python scripts/run_research_loop.py --stage all --adapter openapi --limit 5 --no-table2 --send-digest

  # 运行 V2 月度闭环（Stage 5 归因 + 表 3 草案 + SRS 月报，--dry-run 零写入零推送）
  .venv/bin/python scripts/run_research_loop.py --stage monthly --dry-run

  # 显式只读同步表 3 人类已批准规则至 cache_data/active_guardrails.json
  .venv/bin/python scripts/run_research_loop.py --sync-guardrails --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_dotenv_if_present(env_path: Path) -> None:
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

from data_access.content.models import DEFAULT_DB_PATH
from research_loop.pipeline import ResearchLoopPipeline


def _print_human_summary(result: Dict[str, Any], *, is_check: bool) -> None:
    if is_check:
        print(f"[research_loop --check] ok={result.get('ok')} | llm={result.get('llm_mode')}")
        print(
            f"  sources: {result.get('sources_enabled')}/{result.get('sources_total')} enabled "
            f"({', '.join(result.get('enabled_source_keys') or [])})"
        )
        print(f"  db_path: {result.get('db_path')} (exists={result.get('db_exists')})")
        print(f"  entities: {result.get('entity_dict_counts')}")
        feishu = result.get("feishu") or {}
        if feishu.get("skipped"):
            print("  feishu: skipped (--no-feishu)")
        else:
            print(f"  feishu: ok={feishu.get('ok')} adapter={feishu.get('adapter', '-')}")
        for w in result.get("warnings") or []:
            print(f"  [WARN] {w}")
        for e in result.get("errors") or []:
            print(f"  [ERROR] {e}")
        return

    print(
        f"[research_loop] stage={result.get('stage')} as_of={result.get('as_of')} "
        f"dry_run={result.get('dry_run')} no_feishu={result.get('no_feishu')} no_table2={result.get('no_table2')}"
    )
    if "ingest" in result:
        ing = result["ingest"]
        print(
            f"  ingest: sources={ing.get('sources_run')} fetched={ing.get('fetched_total')} "
            f"inserted={ing.get('inserted_total')} dedup={ing.get('dedup_total')}"
        )
    if "gate" in result:
        g = result["gate"]
        print(f"  gate: total={g.get('gated_count')} verdicts={g.get('verdict_counts')}")
    if "triage" in result:
        t = result["triage"]
        print(
            f"  triage: theses={t.get('triaged_count')} conflicts={t.get('conflict_count')} "
            f"feishu_planned={t.get('feishu_planned_count')} feishu_written={t.get('feishu_synced_count')} "
            f"skipped_non_inbox={t.get('skipped_non_inbox_source', 0)}"
        )
    if "verify" in result:
        v = result["verify"]
        print(
            f"  verify: briefs={v.get('verified_count')} skipped={v.get('skipped_count')} "
            f"verdicts={v.get('verdict_counts')}"
        )
        for b in (v.get("briefs") or [])[:5]:
            print(
                f"    - {b.get('article_id')} [{b.get('verdict')}] "
                f"{b.get('primary_asset') or '-'} -> {b.get('markdown_path')}"
            )
    if "action" in result:
        a = result["action"]
        print(
            f"  action: proposals={a.get('proposal_count')} veto_skipped={a.get('skipped_veto_count')} "
            f"actions={a.get('action_counts')} statuses={a.get('status_counts')} "
            f"table2_created={a.get('table2_created_count')}"
        )
        for p in (a.get("proposals") or [])[:5]:
            print(
                f"    - {p.get('proposal_id')} [{p.get('action_type')}/{p.get('status')}] "
                f"{p.get('primary_asset') or '-'} ({p.get('risk_tier')})"
            )
    if "drift" in result:
        d = result["drift"]
        sig = d.get("signal_state") or {}
        print(
            f"  drift: watches={d.get('watch_count')} scanned={d.get('scanned_items')} "
            f"active={d.get('active_count')} (P0={d.get('p0_count')}, P1={d.get('p1_count')}) "
            f"suppressed={d.get('suppressed_count')} signal={sig.get('status', '-')}"
        )
    if "digest" in result:
        dg = result["digest"]
        print(
            f"  digest: sent={dg.get('sent')} skipped={dg.get('skipped')} "
            f"reason={dg.get('reason', '-')}"
        )
    if "feedback" in result:
        fb = result["feedback"]
        settled = int(fb.get("settled_count") or 0)
        min_n = int(fb.get("min_statistical_sample_size") or 20)
        small_sample_flag = f"N={settled}<{min_n}({fb.get('parameter_tuning_gate')})" if settled < min_n else f"N={settled}>={min_n}({fb.get('parameter_tuning_gate')})"
        print(
            f"  feedback: status={fb.get('status', 'OK')} settled={settled} "
            f"post_mortems={len(fb.get('post_mortems') or [])} "
            f"draft_patches={len(fb.get('candidate_patches') or [])} "
            f"rules_created={fb.get('rules_created_count', 0)} "
            f"rules_dup={fb.get('rules_skipped_duplicate_count', 0)} "
            f"sample_gate={small_sample_flag}"
        )
        if fb.get("cause_counts"):
            print(f"    causes={fb.get('cause_counts')}")
        if fb.get("guardrails_sync"):
            gs = fb["guardrails_sync"]
            print(
                f"    guardrails_sync: active={gs.get('active_count', 0)}/{gs.get('total_rules_scanned', 0)} "
                f"dry_run={gs.get('dry_run')} output={gs.get('output_path')}"
            )
    if "srs" in result:
        srs = result["srs"]
        srs_sum = srs.get("summary") or {}
        cp = srs.get("card_push") or {}
        print(
            f"  srs: period={srs.get('period_month')} sources={srs_sum.get('total_sources', len(srs.get('sources') or []))} "
            f"certified={srs_sum.get('outcome_certified_count', 0)} "
            f"proposals={len(srs.get('proposals') or [])} "
            f"(up={srs_sum.get('upgrade_proposals', 0)}, down={srs_sum.get('downgrade_proposals', 0)}, archive={srs_sum.get('archive_proposals', 0)}) "
            f"canary={srs_sum.get('canary_sample_count', len(srs.get('canary_audits') or []))} "
            f"gate={srs.get('governance_gate')} (N={srs.get('global_n_settled', 0)})"
        )
        print(
            f"    report: written={srs.get('report_written')} path={srs.get('report_path') or srs.get('report_planned_path')} | "
            f"card: sent={cp.get('sent')} skipped={cp.get('skipped')} reason={cp.get('reason', '-')}"
        )
    if "guardrails_sync" in result:
        gs = result["guardrails_sync"]
        print(
            f"  guardrails_sync: status={gs.get('status', 'OK')} "
            f"active={gs.get('active_count', 0)}/{gs.get('total_rules_scanned', 0)} "
            f"dry_run={gs.get('dry_run')} output={gs.get('output_path')}"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the deterministic stock-signal research loop (ingest -> gate -> triage -> verify -> action -> drift | monthly: feedback -> srs)."
    )
    parser.add_argument("--check", action="store_true", help="离线/配置/信源/飞书健康检查（无副作用）")
    parser.add_argument("--dry-run", action="store_true", help="全流程试跑但不写飞书表 1/表 2/表 3、不覆盖月报且不发 Webhook")
    parser.add_argument(
        "--stage",
        choices=["ingest", "gate", "triage", "verify", "action", "drift", "feedback", "srs", "monthly", "all"],
        default=None,
        help="执行阶段（默认 all；仅传 --sync-guardrails 时单独执行护栏同步）",
    )
    parser.add_argument(
        "--source",
        action="append",
        default=None,
        help="指定信源 source_key（可重复或逗号分隔，如 --source weread_hulu 或 --source core_etf_filings）",
    )
    parser.add_argument("--limit", type=int, default=5, help="单源抓取上限（默认 5）")
    parser.add_argument("--no-feishu", action="store_true", help="跳过所有飞书读写，纯本地运行")
    parser.add_argument("--no-table2", action="store_true", help="显式禁用飞书表 2 草案创建（仅写本地 SQLite）")
    parser.add_argument(
        "--send-digest",
        action="store_true",
        help="显式启用 20:45 单张日终摘要卡推送（--dry-run 下仍严格零网络请求，空摘要严格 0 推送）",
    )
    parser.add_argument(
        "--sync-guardrails",
        action="store_true",
        help="显式只读同步飞书表 3 人类已批准规则至 cache_data/active_guardrails.json（可单独运行或配合 --stage 执行）",
    )
    parser.add_argument(
        "--send-srs-card",
        action="store_true",
        help="显式启用月度 SRS 信源进化飞书卡片推送（--dry-run 下严格零网络请求）",
    )
    parser.add_argument(
        "--adapter",
        choices=["auto", "lark-cli", "openapi"],
        default="auto",
        help="飞书多维表格访问适配器（默认 auto：有 APP_ID/SECRET 走 openapi，否则本机 lark-cli；GitHub Actions 显式传 openapi）",
    )
    parser.add_argument("--lark-cli-bin", default=None, help="显式指定 lark-cli 可执行文件路径")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="SQLite 持久化路径")
    parser.add_argument("--as-of", default=date.today().isoformat(), help="定量核验截面日期 YYYY-MM-DD")
    parser.add_argument("--live-qdii", action="store_true", help="允许 Stage 2 实时联网查询 QDII 溢价")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出结果")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    pipeline = ResearchLoopPipeline(
        db_path=args.db_path,
        no_feishu=args.no_feishu,
        no_table2=args.no_table2,
        allow_live_qdii=args.live_qdii,
        feishu_adapter_mode=args.adapter,
        lark_cli_bin=args.lark_cli_bin,
    )

    if args.check:
        res = pipeline.check_health()
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            _print_human_summary(res, is_check=True)
        return 0 if res.get("ok") else 1

    if args.stage is None and args.sync_guardrails:
        gs = pipeline.run_sync_guardrails(dry_run=args.dry_run, as_of=args.as_of)
        res = {
            "ok": bool(gs.get("ok", True)),
            "stage": "sync_guardrails",
            "as_of": args.as_of,
            "dry_run": args.dry_run,
            "no_feishu": args.no_feishu,
            "no_table2": args.no_table2,
            "db_path": str(args.db_path),
            "guardrails_sync": gs,
        }
    else:
        stage = args.stage or "all"
        res = pipeline.run(
            stage=stage,
            sources=args.source,
            limit=max(1, int(args.limit)),
            dry_run=args.dry_run,
            as_of=args.as_of,
            send_digest=args.send_digest,
            no_table2=args.no_table2,
            sync_guardrails=args.sync_guardrails,
            send_srs_card=args.send_srs_card,
        )
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        _print_human_summary(res, is_check=False)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
