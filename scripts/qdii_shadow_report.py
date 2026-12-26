#!/usr/bin/env python3
"""影子验证月度报告：IOPV 校正到底有没有把误差压下去。

读取 `data/qdii_iopv_shadow.csv`，对已回填实际净值的样本比较两种口径：
  - 静态口径：把 T-1 公布净值直接当公允值（不做校正）
  - IOPV 口径：T-1 净值 × 期货隐含涨跌 × 汇率变动
误差 = 估计值 / 实际公布净值 - 1，取绝对值看分布。

用法：
    python scripts/qdii_shadow_report.py              # 终端输出 + 飞书推送
    python scripts/qdii_shadow_report.py --check      # 仅终端输出
    python scripts/qdii_shadow_report.py --path other.csv
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.qdii_screen import SHADOW_PATH, push_feishu  # noqa: E402

TARGET_P90 = 2.0


def load_shadow(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    frame = pd.read_csv(path, dtype={"run_date": str, "code": str})
    for column in ("iopv_error_pct", "static_error_pct", "actual_nav"):
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def describe(series: pd.Series) -> Dict[str, float]:
    clean = series.dropna().abs()
    if clean.empty:
        return {}
    return {
        "n": int(len(clean)),
        "mean": float(clean.mean()),
        "p50": float(np.percentile(clean, 50)),
        "p90": float(np.percentile(clean, 90)),
        "p95": float(np.percentile(clean, 95)),
        "max": float(clean.max()),
    }


def render(frame: pd.DataFrame) -> str:
    total = len(frame)
    done = frame["actual_nav"].notna().sum() if "actual_nav" in frame.columns else 0
    lines: List[str] = ["IOPV 校正影子验证报告"]
    if total == 0:
        lines.append("影子日志为空，尚无数据。")
        return "\n".join(lines)

    dates = sorted(frame["run_date"].dropna().unique())
    lines.append(f"样本区间：{dates[0]} ~ {dates[-1]}（{len(dates)} 个交易日）")
    lines.append(f"记录 {total} 条，已回填实际净值 {done} 条")

    if done == 0:
        lines.append("尚无已回填样本（新净值尚未公布），下次运行后再看。")
        return "\n".join(lines)

    lines.append("")
    lines.append("【误差绝对值分布】估计值 vs 实际公布净值")
    for label, column in (("静态口径", "static_error_pct"), ("IOPV 校正", "iopv_error_pct")):
        stats = describe(frame[column] if column in frame.columns else pd.Series(dtype=float))
        if not stats:
            lines.append(f"  {label}：无数据")
            continue
        lines.append(
            f"  {label}：均值 {stats['mean']:.2f}%  P50 {stats['p50']:.2f}%  "
            f"P90 {stats['p90']:.2f}%  P95 {stats['p95']:.2f}%  最大 {stats['max']:.2f}%"
            f"  (n={stats['n']})"
        )

    if "index" in frame.columns:
        lines.append("")
        lines.append("【分指数 P90】")
        for index_code, group in frame.groupby("index"):
            stats = describe(group.get("iopv_error_pct", pd.Series(dtype=float)))
            if stats:
                lines.append(f"  {index_code}：P90 {stats['p90']:.2f}%  (n={stats['n']})")

    corrected = describe(frame.get("iopv_error_pct", pd.Series(dtype=float)))
    static = describe(frame.get("static_error_pct", pd.Series(dtype=float)))
    lines.append("")
    if corrected and static:
        improvement = static["p90"] - corrected["p90"]
        lines.append(f"校正对 P90 的改善：{improvement:+.2f} 个百分点")
    if corrected:
        verdict = "达标" if corrected["p90"] < TARGET_P90 else "未达标"
        lines.append(f"结论：IOPV 校正 P90 {corrected['p90']:.2f}%（目标 <{TARGET_P90}%）→ {verdict}")
        if corrected["n"] < 60:
            lines.append(f"⚠ 样本仅 {corrected['n']} 条，结论尚不稳定，建议继续累积。")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="IOPV 校正影子验证报告")
    parser.add_argument("--check", action="store_true", help="仅终端输出，不推送飞书")
    parser.add_argument("--path", default=str(SHADOW_PATH), help="影子日志路径")
    parser.add_argument(
        "--require-feishu",
        action="store_true",
        help="飞书推送失败或未配置 webhook 时返回非零退出码（供 CI 使用）",
    )
    args = parser.parse_args()

    text = render(load_shadow(Path(args.path)))
    print(text)
    if not args.check:
        pushed = push_feishu(text)
        if args.require_feishu and not pushed:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
