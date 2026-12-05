#!/usr/bin/env python3
"""
飞书推送模块 — Feishu Daily Push.

将 dashboard 输出推送到飞书群机器人。
复用 stock-signal 现有的 FEISHU_WEBHOOK 配置。

用法:
    python signals/feishu_push.py
"""

import sys
import os
import json
import requests
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 加载飞书 webhook 配置
try:
    from market_monitor.config import FEISHU_WEBHOOK
except ImportError:
    FEISHU_WEBHOOK = os.getenv("FEISHU_WEBHOOK", "")


def build_feishu_card(dashboard: dict) -> dict:
    """将 dashboard 数据转换为飞书卡片消息。"""
    o = dashboard.get("overall", {})
    position = dashboard.get("position", "N/A")
    signals = dashboard.get("signals", {})
    alerts = dashboard.get("alerts", [])

    # 信号状态 emoji 映射
    def emoji(v):
        s = str(v).lower()
        if any(w in s for w in ["balanced", "bullish", "selected", "moderate"]):
            return "🟢"
        if any(w in s for w in ["divided", "defensive", "emotional", "warning"]):
            return "🟡"
        if any(w in s for w in ["garbage", "logical", "crisis", "high_risk", "alert"]):
            return "🔴"
        return "⚪"

    # 构建信号行
    signal_lines = []
    for name, val in signals.items():
        icon = emoji(val)
        signal_lines.append(f"{icon} {name}: {val}")

    # 告警行
    alert_lines = ""
    if alerts:
        alert_lines = "\n".join(f"🚨 {a}" for a in alerts[:5])

    content = f"""📊 市场仪表盘 {datetime.now().strftime('%m/%d')}

**综合评估**: {o.get('bias', '?')}  |  建议仓位: {position}
量能状态: {o.get('volume_state', '?')}
{chr(10).join(f'⚠️ {w}' for w in o.get('warnings', []))}

**信号明细**
{chr(10).join(signal_lines)}

{alert_lines}
"""
    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": f"市场仪表盘 {datetime.now().strftime('%m/%d %H:%M')}"},
                "template": "blue",
            },
            "elements": [
                {"tag": "markdown", "content": content},
            ],
        },
    }


def push_to_feishu(dashboard: dict, webhook_url: str = None) -> bool:
    """推送仪表盘到飞书。"""
    url = webhook_url or FEISHU_WEBHOOK
    if not url:
        print("[飞书推送] 未配置 FEISHU_WEBHOOK，跳过")
        return False

    card = build_feishu_card(dashboard)

    try:
        resp = requests.post(url, json=card, timeout=10)
        if resp.status_code == 200:
            print("[飞书推送] ✅ 推送成功")
            return True
        else:
            print(f"[飞书推送] ❌ 推送失败: {resp.status_code} {resp.text[:200]}")
            return False
    except Exception as e:
        print(f"[飞书推送] ❌ 推送异常: {e}")
        return False


def main():
    # 运行 dashboard 获取最新数据
    from signals.dashboard import run as run_dashboard
    dashboard = run_dashboard()
    push_to_feishu(dashboard)


if __name__ == "__main__":
    main()
