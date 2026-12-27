#!/usr/bin/env python3
"""数据源自动缺口扫描、候选验真与拓展闭环工具。

设计定位（严格遵循 `.codebuddy/rules/02-DATA-SOURCES.md` 与 `04-PROJECT-ARCHITECTURE.md`）：
  Stage 1 [缺口自动发现]：结合 `source_registry.py` 与可选 `healthcheck.json`，
          自动识别意外失效、过期手工源与可拓展缺口，输出结构化 `data_gap_queue`。
  Stage 2 [候选交叉验真闸门]：通过 `data_access` 只读调用候选公开源与权威参考源，
          在严格重叠期内检验相关性 (`corr >= 0.98`)、中位相对误差 (`<= 2%`) 与样本量 (`n >= 50`)。
  Stage 3 [人工审核晋升]：产出 JSON + Markdown《数据源缺口与自动拓展评审报告》，
          绝不绕过测试或未审核直接篡改生产配置与注册表。

用法：
    PYTHONPATH=. .venv/bin/python -m tools.source_discovery --offline
    PYTHONPATH=. .venv/bin/python -m tools.source_discovery \
        --healthcheck healthcheck.json \
        --output-json discovery_report.json \
        --output-md discovery_report.md
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from data_access.source_registry import (
    SOURCES,
    SourceStatus,
    UNAVAILABLE_METRICS,
    stale_sources,
)


@dataclass(frozen=True)
class DataGapItem:
    gap_type: str  # unexpected_failure | stale_manual | blocked_source | unavailable_metric
    target: str
    severity: str  # P0 | P1 | P2
    detail: str
    suggested_candidates: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CrossCheckVerdict:
    name: str
    candidate_source: str
    reference_source: str
    passed: bool
    overlap_rows: int
    corr: Optional[float] = None
    median_abs_rel_err_pct: Optional[float] = None
    p90_abs_rel_err_pct: Optional[float] = None
    candidate_latest_date: Optional[str] = None
    reference_latest_date: Optional[str] = None
    reasons: Tuple[str, ...] = ()


# 已知缺口 -> 推荐白名单免登录公开候选源映射（永久废弃源如 northbound_flow 不列入）
CANDIDATE_HINTS: Dict[str, Tuple[str, ...]] = {
    "wind_app_recorded": ("csindex_official_valuation(H30269/931468/931446)", "danjuan_valuation_history(CSIH30269)"),
    "wa_pe_csv": ("csindex_official_valuation(000985)", "legulegu(全A)"),
    "znz_active_cap": ("csindex_total_return_daily(000985 成交额/换手率代理)",),
    "forex": ("sina_dxy_realtime(DINIW)", "sina_usdcny(fx_susdcny)"),
    "global_index": ("sina_global_futures(hf_ES/hf_NQ/hf_YM)",),
    "commodity": ("sina_global_futures(hf_GC/hf_CL)",),
    "cn_us_10y": ("fred_official_macro(DGS10)",),
    "us_real_yield_10y": ("fred_official_macro(DFII10)",),
}

PERMANENTLY_ABANDONED = frozenset({"northbound_flow"})


def scan_data_gaps(
    healthcheck_results: Optional[List[Dict[str, Any]]] = None,
    *,
    today: Optional[date] = None,
) -> List[DataGapItem]:
    """Stage 1：扫描注册表与运行期巡检结果，生成按优先级排序的数据缺口队列。"""
    gaps: List[DataGapItem] = []

    if healthcheck_results:
        for row in healthcheck_results:
            metric = str(row.get("metric") or "")
            if row.get("ok") is False and not row.get("known_unavailable"):
                gaps.append(
                    DataGapItem(
                        gap_type="unexpected_failure",
                        target=metric,
                        severity="P0",
                        detail=str(row.get("detail") or "运行期探测失败"),
                        suggested_candidates=CANDIDATE_HINTS.get(metric, ()),
                    )
                )

    for src in stale_sources(today):
        gaps.append(
            DataGapItem(
                gap_type="stale_manual",
                target=src.key,
                severity="P1",
                detail=f"{src.name} {src.staleness_label(today)}",
                suggested_candidates=CANDIDATE_HINTS.get(src.key, ()),
            )
        )

    for metric, reason in sorted(UNAVAILABLE_METRICS.items()):
        if metric in PERMANENTLY_ABANDONED:
            continue
        gaps.append(
            DataGapItem(
                gap_type="unavailable_metric",
                target=metric,
                severity="P2",
                detail=reason[:160],
                suggested_candidates=CANDIDATE_HINTS.get(metric, ()),
            )
        )

    severity_rank = {"P0": 0, "P1": 1, "P2": 2}
    gaps.sort(key=lambda g: (severity_rank.get(g.severity, 9), g.target))
    return gaps


def cross_check_series(
    name: str,
    candidate_df: pd.DataFrame,
    reference_df: pd.DataFrame,
    *,
    candidate_source: str,
    reference_source: str,
    min_overlap: int = 50,
    min_corr: float = 0.98,
    max_median_rel_err_pct: float = 2.0,
) -> CrossCheckVerdict:
    """Stage 2：候选源 vs 权威参考源重叠期交叉校验闸门（R-005 准入硬标准）。"""
    reasons: List[str] = []
    if candidate_df is None or candidate_df.empty or reference_df is None or reference_df.empty:
        return CrossCheckVerdict(
            name=name,
            candidate_source=candidate_source,
            reference_source=reference_source,
            passed=False,
            overlap_rows=0,
            reasons=("候选序列或参考序列为空",),
        )

    c = candidate_df[["date", "value"]].copy()
    r = reference_df[["date", "value"]].copy()
    c["date"] = pd.to_datetime(c["date"]).dt.normalize()
    r["date"] = pd.to_datetime(r["date"]).dt.normalize()
    c["value"] = pd.to_numeric(c["value"], errors="coerce")
    r["value"] = pd.to_numeric(r["value"], errors="coerce")
    c = c.dropna().sort_values("date").drop_duplicates("date", keep="last")
    r = r.dropna().sort_values("date").drop_duplicates("date", keep="last")

    merged = pd.merge(
        c.rename(columns={"value": "cand"}),
        r.rename(columns={"value": "ref"}),
        on="date",
        how="inner",
    )
    merged = merged[merged["ref"].abs() > 1e-12]
    overlap = len(merged)

    cand_last = str(c["date"].iloc[-1].date()) if len(c) else None
    ref_last = str(r["date"].iloc[-1].date()) if len(r) else None

    if overlap < min_overlap:
        reasons.append(f"重叠样本量不足: {overlap} < {min_overlap}")
        return CrossCheckVerdict(
            name=name,
            candidate_source=candidate_source,
            reference_source=reference_source,
            passed=False,
            overlap_rows=overlap,
            candidate_latest_date=cand_last,
            reference_latest_date=ref_last,
            reasons=tuple(reasons),
        )

    corr = float(merged["cand"].corr(merged["ref"]))
    rel_err = ((merged["cand"] - merged["ref"]).abs() / merged["ref"].abs()) * 100.0
    med_err = float(rel_err.median())
    p90_err = float(rel_err.quantile(0.90))

    if np.isnan(corr) or corr < min_corr:
        reasons.append(f"相关性未达标: corr={corr:.4f} < {min_corr:.2f}")
    if med_err > max_median_rel_err_pct:
        reasons.append(f"中位相对误差超限: {med_err:.2f}% > {max_median_rel_err_pct:.2f}%")

    return CrossCheckVerdict(
        name=name,
        candidate_source=candidate_source,
        reference_source=reference_source,
        passed=len(reasons) == 0,
        overlap_rows=overlap,
        corr=round(corr, 6) if not np.isnan(corr) else None,
        median_abs_rel_err_pct=round(med_err, 4),
        p90_abs_rel_err_pct=round(p90_err, 4),
        candidate_latest_date=cand_last,
        reference_latest_date=ref_last,
        reasons=tuple(reasons),
    )


def run_builtin_crosschecks() -> List[CrossCheckVerdict]:
    """运行已接入自动源 vs 本地权威底表的只读交叉校验。"""
    verdicts: List[CrossCheckVerdict] = []

    # 1. 蛋卷 SH000300 PE vs Choice H00300.CSI PE
    try:
        from data_access.market.choice_valuation import fetch_choice_valuation_history
        from data_access.market.live_valuation import fetch_danjuan_valuation_history

        ch = fetch_choice_valuation_history("H00300.CSI")
        dj = fetch_danjuan_valuation_history("SH000300")
        if ch.available and dj.available:
            verdicts.append(
                cross_check_series(
                    "沪深300 PE（蛋卷实时 vs Choice底表）",
                    dj["df"][["date", "pe"]].rename(columns={"pe": "value"}),
                    ch["df"][["date", "pe"]].rename(columns={"pe": "value"}),
                    candidate_source=dj.source,
                    reference_source=ch.source,
                )
            )
    except Exception as exc:  # noqa: BLE001
        verdicts.append(
            CrossCheckVerdict(
                name="沪深300 PE（蛋卷实时 vs Choice底表）",
                candidate_source="danjuan_valuation_history",
                reference_source="choice_terminal_export",
                passed=False,
                overlap_rows=0,
                reasons=(f"执行异常: {exc}",),
            )
        )

    # 2. 蛋卷 CSIH30269 PE vs Choice H20269.CSI PE
    try:
        from data_access.market.choice_valuation import fetch_choice_valuation_history
        from data_access.market.live_valuation import fetch_danjuan_valuation_history

        ch = fetch_choice_valuation_history("H20269.CSI")
        dj = fetch_danjuan_valuation_history("CSIH30269")
        if ch.available and dj.available:
            verdicts.append(
                cross_check_series(
                    "红利低波 PE（蛋卷实时 vs Choice全收益底表）",
                    dj["df"][["date", "pe"]].rename(columns={"pe": "value"}),
                    ch["df"][["date", "pe"]].rename(columns={"pe": "value"}),
                    candidate_source=dj.source,
                    reference_source=ch.source,
                )
            )
    except Exception as exc:  # noqa: BLE001
        verdicts.append(
            CrossCheckVerdict(
                name="红利低波 PE（蛋卷实时 vs Choice全收益底表）",
                candidate_source="danjuan_valuation_history",
                reference_source="choice_terminal_export",
                passed=False,
                overlap_rows=0,
                reasons=(f"执行异常: {exc}",),
            )
        )

    return verdicts


def build_discovery_report(
    healthcheck_results: Optional[List[Dict[str, Any]]] = None,
    *,
    run_crosschecks: bool = False,
    crosscheck_runner: Callable[[], List[CrossCheckVerdict]] = run_builtin_crosschecks,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    gaps = scan_data_gaps(healthcheck_results, today=today)
    verdicts = crosscheck_runner() if run_crosschecks else []
    active_count = sum(1 for s in SOURCES if s.status == SourceStatus.ACTIVE)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "registry_total_sources": len(SOURCES),
        "registry_active_sources": active_count,
        "gap_counts": {
            "P0": sum(1 for g in gaps if g.severity == "P0"),
            "P1": sum(1 for g in gaps if g.severity == "P1"),
            "P2": sum(1 for g in gaps if g.severity == "P2"),
        },
        "gaps": [asdict(g) for g in gaps],
        "crosschecks": [asdict(v) for v in verdicts],
    }


def render_markdown_report(report: Dict[str, Any]) -> str:
    lines: List[str] = [
        "## 数据源缺口与自动拓展评审报告",
        "",
        f"- 注册表状态：共 `{report['registry_total_sources']}` 个数据源（`{report['registry_active_sources']}` 个 ACTIVE）",
        f"- 缺口统计：P0 意外失效 `{report['gap_counts']['P0']}` ｜ P1 过期手工源 `{report['gap_counts']['P1']}` ｜ P2 待拓展缺口 `{report['gap_counts']['P2']}`",
        "",
    ]
    if report["gaps"]:
        lines.append("### 1. 缺口优先级队列")
        lines.append("")
        lines.append("| 级别 | 类型 | 目标 | 现状 | 白名单候选替代源 |")
        lines.append("|---|---|---|---|---|")
        for g in report["gaps"]:
            cands = " / ".join(g.get("suggested_candidates") or ()) or "—"
            lines.append(f"| `{g['severity']}` | `{g['gap_type']}` | `{g['target']}` | {g['detail']} | {cands} |")
        lines.append("")

    if report["crosschecks"]:
        lines.append("### 2. 自动源 vs 权威底表交叉验真闸门（门槛：`corr ≥ 0.98` & 中位误差 `≤ 2%`）")
        lines.append("")
        lines.append("| 校验项 | 结论 | 重叠样本 | 相关性 | 中位误差 | 最新日期 |")
        lines.append("|---|---|---:|---:|---:|---|")
        for v in report["crosschecks"]:
            badge = "✅ PASS" if v["passed"] else "❌ FAIL"
            corr_s = f"{v['corr']:.4f}" if v["corr"] is not None else "N/A"
            err_s = f"{v['median_abs_rel_err_pct']:.2f}%" if v["median_abs_rel_err_pct"] is not None else "N/A"
            lines.append(
                f"| {v['name']} | {badge} | {v['overlap_rows']} | {corr_s} | {err_s} | {v.get('candidate_latest_date') or 'N/A'} |"
            )
        lines.append("")

    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="数据源缺口扫描与自动拓展交叉验真闭环")
    parser.add_argument("--healthcheck", type=Path, default=None, help="healthcheck.json 路径")
    parser.add_argument("--offline", action="store_true", help="离线模式（跳过联网交叉校验）")
    parser.add_argument("--output-json", type=Path, default=None, help="输出 JSON 报告路径")
    parser.add_argument("--output-md", type=Path, default=None, help="输出 Markdown 报告路径")
    args = parser.parse_args(argv)

    hc_rows = None
    if args.healthcheck and args.healthcheck.exists():
        hc_rows = json.loads(args.healthcheck.read_text(encoding="utf-8"))

    report = build_discovery_report(hc_rows, run_crosschecks=not args.offline)
    md = render_markdown_report(report)

    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.output_md:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(md, encoding="utf-8")

    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
