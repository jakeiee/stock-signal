"""飞书 Webhook 交互卡片构造与推送（复用 FEISHU_WEBHOOK 约定）。"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests


def _resolve_webhook(webhook_url: Optional[str] = None) -> str:
    if webhook_url:
        return webhook_url
    env_val = os.getenv("FEISHU_WEBHOOK", "").strip()
    if env_val:
        return env_val
    try:
        from market_monitor.config import FEISHU_WEBHOOK  # type: ignore

        return str(FEISHU_WEBHOOK or "").strip()
    except Exception:
        return ""


def _build_card(title: str, template: str, markdown_body: str) -> Dict[str, Any]:
    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": [
                {"tag": "markdown", "content": markdown_body},
            ],
        },
    }


def build_kill_alert_card(as_of: str, triggered_items: List[Dict[str, Any]]) -> Dict[str, Any]:
    lines = [f"监测日期：**{as_of}**（仅状态跃迁触发，不重复刷屏）", ""]
    for item in triggered_items:
        lines.append(
            f"- **{item.get('title', item.get('record_id'))}** (`{item.get('risk_tier', '-')}`)\n"
            f"  - 状态：`{item.get('kill_status')}` | 快照：{item.get('latest_snapshot', '-')}\n"
            f"  - 原因：{item.get('reason', '-')}\n"
            f"  - 动作提醒：请按既定计划执行，或在飞书表 2 登记 `纪律执行状态`（免羞耻记录）"
        )
    return _build_card(
        title=f"🚨 客观失效线触发提醒 ({len(triggered_items)} 条) | {as_of}",
        template="red",
        markdown_body="\n".join(lines),
    )


def build_settlement_digest_card(as_of: str, settled_items: List[Dict[str, Any]]) -> Dict[str, Any]:
    lines = [
        f"结算基准日：**{as_of}** | 本次自动结算 **{len(settled_items)}** 条到期记录",
        "请在飞书表 2「本周待 10 分钟复盘队列」中仅终判 2 项：`推理质量` + `纪律执行状态`。",
        "",
    ]
    for item in settled_items:
        ret = item.get("return_pct")
        ret_str = f"{ret:.2f}%" if isinstance(ret, (int, float)) else "DATA_UNAVAILABLE"
        brier = item.get("brier_score")
        brier_str = f"{brier:.4f}" if isinstance(brier, (int, float)) else "-"
        lines.append(
            f"- **{item.get('title', item.get('record_id'))}** (`{item.get('risk_tier', '-')}`)\n"
            f"  - 客观结果：`{item.get('actual_outcome')}` | 含息收益：`{ret_str}` | Brier：`{brier_str}`\n"
            f"  - 快照：{item.get('latest_snapshot', '-')}"
        )
    return _build_card(
        title=f"⏰ 到期命题自动结算完成 ({len(settled_items)} 条待复盘) | {as_of}",
        template="blue",
        markdown_body="\n".join(lines),
    )


def _feishu_table(
    columns: List[Dict[str, Any]],
    rows: List[Dict[str, str]],
    *,
    row_height: str = "middle",
) -> Dict[str, Any]:
    return {
        "tag": "table",
        "page_size": max(len(rows), 5),
        "row_height": row_height,
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": rows,
    }


def _track_summary_row(track_label: str, track_data: Dict[str, Any], *, is_r2: bool) -> Dict[str, str]:
    total = int(track_data.get("total_count", 0))
    settled = int(track_data.get("settled_count", 0))
    pending = int(track_data.get("pending_count", max(total - settled, 0)))
    watching = int(track_data.get("watching_count", 0))
    triggered = int(track_data.get("triggered_count", 0))
    hygiene = track_data.get("hygiene_rate", "N/A")
    discipline = track_data.get("discipline_rate", "N/A")
    nearest_due = track_data.get("nearest_due_date")

    counts = f"{total} / {pending} / {settled}"
    if total == 0:
        process = "观察期暂无实盘" if is_r2 else "暂无预测建档"
        calibration = "待实盘执行后统计" if is_r2 else "待建档"
    elif settled == 0:
        if is_r2:
            process = f"卫生{hygiene} · 纪律{discipline} · 监控{watching}/触发{triggered}"
        else:
            process = f"卫生{hygiene} · 监控{watching}/触发{triggered}"
        calibration = f"待到期（最近 {nearest_due}）" if nearest_due else "待到期结算"
    else:
        if is_r2:
            process = f"卫生{hygiene} · 纪律{discipline}"
            calibration = f"Brier {track_data.get('avg_brier', 'N/A')} · Alpha {track_data.get('avg_alpha_vs_paper', 'N/A')}"
        else:
            process = f"卫生{hygiene} · 监控{watching}/触发{triggered}"
            calibration = f"Brier {track_data.get('avg_brier', 'N/A')} · 命中 {track_data.get('hit_rate', 'N/A')}"

    return {
        "track": track_label,
        "counts": counts,
        "process": process,
        "calibration": calibration,
    }


def build_monthly_kpi_card(
    month_key: str,
    summary: Dict[str, Any],
    canary_target: Optional[Dict[str, Any]] = None,
    fnr_candidates: Optional[List[Dict[str, Any]]] = None,
    fnr_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    r2 = summary.get("R2", {})
    r1 = summary.get("R1", {})

    elements: List[Dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": f"统计月份：**{month_key}**（双轨分离：R2 实盘决策 vs R1 纯预测研究）",
        },
        {"tag": "hr"},
        {"tag": "markdown", "content": "**一、双轨过程与校准总览**"},
        _feishu_table(
            columns=[
                {"name": "track", "display_name": "轨道", "width": "80px", "horizontal_align": "left", "data_type": "text"},
                {"name": "counts", "display_name": "建档/在途/结算", "width": "115px", "horizontal_align": "right", "data_type": "text"},
                {"name": "process", "display_name": "过程与监控", "width": "auto", "horizontal_align": "left", "data_type": "text"},
                {"name": "calibration", "display_name": "结算校准", "width": "auto", "horizontal_align": "left", "data_type": "text"},
            ],
            rows=[
                _track_summary_row("R2 实盘", r2, is_r2=True),
                _track_summary_row("R1 预测", r1, is_r2=False),
            ],
            row_height="middle",
        ),
    ]

    r2_settled = int(r2.get("settled_count", 0))
    r1_settled = int(r1.get("settled_count", 0))
    if (0 < r2_settled < 20) or (0 < r1_settled < 20):
        elements.append(
            {
                "tag": "markdown",
                "content": "⚠️ 小样本观察期（已结算 N<20），Brier/Alpha 仅记录观察，不据此改规则。",
            }
        )

    if canary_target:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "markdown",
                "content": (
                    f"**二、🎲 本月 Canary 盲抽审计（1 条）**\n"
                    f"- **{canary_target.get('title', canary_target.get('record_id'))}**\n"
                    f"- 已标记表 2 `Canary抽检状态 = 本月待盲抽`：请穿透核对 1 次原始数据源口径，防脚本静默失真。"
                ),
            }
        )

    if fnr_candidates:
        sec_fnr = "三" if canary_target else "二"
        if fnr_meta:
            coverage = (
                f"覆盖 {fnr_meta.get('fetched_count', len(fnr_candidates))}/"
                f"{fnr_meta.get('eligible_count', len(fnr_candidates))} 只，"
                f"已剔除 {fnr_meta.get('excluded_held', 0)} 只持仓"
            )
        else:
            coverage = "未持有核心 ETF"
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "markdown",
                "content": f"**{sec_fnr}、🔍 季度 FNR 踏空审计 Top 5**（近季含息涨幅｜{coverage}；防“该买没买”盲区）",
            }
        )
        fnr_rows = [
            {
                "asset": f"{c['code']} {c['name']}",
                "category": str(c.get("category") or "核心ETF"),
                "ret": f"{c['return_pct']:+.2f}%",
                "date": str(c.get("data_date") or "-"),
            }
            for c in fnr_candidates
        ]
        elements.append(
            _feishu_table(
                columns=[
                    {"name": "asset", "display_name": "未持有标的", "width": "auto", "horizontal_align": "left", "data_type": "text"},
                    {"name": "category", "display_name": "大类", "width": "85px", "horizontal_align": "left", "data_type": "text"},
                    {"name": "ret", "display_name": "近季涨幅", "width": "90px", "horizontal_align": "right", "data_type": "text"},
                    {"name": "date", "display_name": "截至", "width": "105px", "horizontal_align": "right", "data_type": "text"},
                ],
                rows=fnr_rows,
                row_height="middle",
            )
        )

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"📊 月度双轨投资记分卡 | {month_key}"},
                "template": "green",
            },
            "elements": elements,
        },
    }


def send_webhook_card(
    card: Dict[str, Any],
    *,
    webhook_url: Optional[str] = None,
    dry_run: bool = False,
    timeout: int = 10,
) -> Dict[str, Any]:
    """推送飞书交互卡片；dry_run=True 时严格零网络请求。"""
    if dry_run:
        return {"sent": False, "dry_run": True, "reason": "dry_run enabled"}

    url = _resolve_webhook(webhook_url)
    if not url:
        return {"sent": False, "dry_run": False, "reason": "FEISHU_WEBHOOK not configured"}

    try:
        resp = requests.post(url, json=card, timeout=timeout)
        ok = resp.status_code == 200
        if ok:
            try:
                body_json = resp.json()
                if isinstance(body_json, dict):
                    code = body_json.get("code", body_json.get("StatusCode", 0))
                    if code != 0:
                        ok = False
            except ValueError:
                pass
        return {
            "sent": ok,
            "dry_run": False,
            "status_code": resp.status_code,
            "body": resp.text[:200],
            "sent_at": datetime.now().isoformat(timespec="seconds"),
        }
    except Exception as exc:  # noqa: BLE001
        return {"sent": False, "dry_run": False, "reason": f"{type(exc).__name__}: {exc}"}
