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


def build_monthly_kpi_card(
    month_key: str,
    summary: Dict[str, Any],
    canary_target: Optional[Dict[str, Any]] = None,
    fnr_candidates: Optional[List[Dict[str, Any]]] = None,
    fnr_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    lines = [f"统计月份：**{month_key}**（双轨分离：R2 实盘 vs R1 纯预测）", ""]
    r2 = summary.get("R2", {})
    r1 = summary.get("R1", {})

    r2_total = int(r2.get("total_count", 0))
    r2_settled = int(r2.get("settled_count", 0))
    r2_pending = int(r2.get("pending_count", max(r2_total - r2_settled, 0)))
    if r2_total == 0:
        lines.append(
            "**R2/R2+ 实盘轨道**（建档 0 条）\n"
            "- 暂无实盘决策记录（观察期内尚未执行实盘调仓）"
        )
    elif r2_settled == 0:
        due_note = f"，最近到期 `{r2['nearest_due_date']}`" if r2.get("nearest_due_date") else ""
        lines.append(
            f"**R2/R2+ 实盘轨道**（建档 {r2_total} 条｜在途 {r2_pending} 条｜已结算 0 条）\n"
            f"- 过程卫生：决策卫生 {r2.get('hygiene_rate', 'N/A')} | 失效线填写 {r2.get('kill_fill_rate', 'N/A')} | 纪律 {r2.get('discipline_rate', 'N/A')}\n"
            f"- 监控进展：正常监控 {r2.get('watching_count', 0)} / 已触发 {r2.get('triggered_count', 0)}{due_note}（待到期后计算 Brier / Alpha）"
        )
    else:
        lines.append(
            f"**R2/R2+ 实盘轨道**（建档 {r2_total} 条｜已结算 N={r2_settled}）\n"
            f"- 决策卫生达标率：{r2.get('hygiene_rate', 'N/A')} | 纪律执行率：{r2.get('discipline_rate', 'N/A')}\n"
            f"- 平均 Brier：{r2.get('avg_brier', 'N/A')} | 相对纸面组合平均 Alpha：{r2.get('avg_alpha_vs_paper', 'N/A')}"
        )
        if r2.get("small_sample_notice"):
            lines.append(f"- ⚠️ {r2['small_sample_notice']}")

    lines.append("")
    r1_total = int(r1.get("total_count", 0))
    r1_settled = int(r1.get("settled_count", 0))
    r1_pending = int(r1.get("pending_count", max(r1_total - r1_settled, 0)))
    if r1_total == 0:
        lines.append(
            "**R1 纯预测轨道**（建档 0 条）\n"
            "- 暂无预测命题建档"
        )
    elif r1_settled == 0:
        due_note = f"，最近到期 `{r1['nearest_due_date']}`" if r1.get("nearest_due_date") else ""
        lines.append(
            f"**R1 纯预测轨道**（建档 {r1_total} 条｜在途 {r1_pending} 条｜已结算 0 条）\n"
            f"- 过程卫生：决策卫生 {r1.get('hygiene_rate', 'N/A')} | 失效线填写 {r1.get('kill_fill_rate', 'N/A')} | 监控中 {r1.get('watching_count', 0)} / 已触发 {r1.get('triggered_count', 0)}\n"
            f"- 结算校准：尚无到期结算命题{due_note}（到期后自动计算 Brier 与命中率）"
        )
    else:
        lines.append(
            f"**R1 纯预测轨道**（建档 {r1_total} 条｜已结算 N={r1_settled}）\n"
            f"- 决策卫生：{r1.get('hygiene_rate', 'N/A')} | 平均 Brier：{r1.get('avg_brier', 'N/A')} | 命中率：{r1.get('hit_rate', 'N/A')}"
        )
        if r1.get("small_sample_notice"):
            lines.append(f"- ⚠️ {r1['small_sample_notice']}")

    if canary_target:
        lines.append("")
        lines.append(
            f"🎲 **本月 Canary 盲抽审计（1 条）**：**{canary_target.get('title', canary_target.get('record_id'))}**\n"
            f"已自动标记表 2 `Canary抽检状态 = 本月待盲抽`，请穿透核对 1 次原始口径并回填结果。"
        )
    if fnr_candidates:
        lines.append("")
        if fnr_meta:
            coverage = (
                f"｜覆盖 {fnr_meta.get('fetched_count', len(fnr_candidates))}/"
                f"{fnr_meta.get('eligible_count', len(fnr_candidates))} 只，"
                f"已剔除 {fnr_meta.get('excluded_held', 0)} 只持仓"
            )
        else:
            coverage = ""
        lines.append(f"🔍 **季度 FNR 踏空审计（核心大类 ETF 未持有涨幅 Top 5{coverage}）**：")
        for c in fnr_candidates:
            lines.append(
                f"- `{c['code']}` {c['name']}：近季含息 **{c['return_pct']:+.2f}%**（截至 {c['data_date']}）"
            )
    return _build_card(
        title=f"📊 月度双轨投资记分卡 | {month_key}",
        template="green",
        markdown_body="\n".join(lines),
    )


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
