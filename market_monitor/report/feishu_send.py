"""飞书推送入口（Webhook 发送）。

从 market_monitor/report/feishu.py 拆出。
"""
from ..config import FEISHU_WEBHOOK
import requests
from market_monitor.report.feishu_portfolio import generate_portfolio_etf_md


def send_portfolio_etf_md(etf_analysis: list, webhook: str = FEISHU_WEBHOOK) -> bool:
    """
    发送持仓ETF分析 Markdown 报告到飞书。

    Args:
        etf_analysis: 持仓ETF分析结果列表
        webhook: 飞书 Webhook 地址

    Returns:
        发送是否成功
    """
    md_content = generate_portfolio_etf_md(etf_analysis)

    # 飞书 text 消息类型支持简单的文本，可以将 md 内容作为 text 发送
    # 或者使用 post 类型支持富文本
    payload = {
        "msg_type": "text",
        "content": {
            "text": md_content
        }
    }

    if not webhook:
        print("  跳过飞书推送：未配置 FEISHU_WEBHOOK")
        return False

    try:
        import requests
        r = requests.post(webhook, json=payload, timeout=15)
        resp = r.json()
        if resp.get("code") == 0 or resp.get("StatusCode") == 0:
            print("  ✓ 持仓ETF分析 Markdown 已发送")
            return True
        print(f"  ✗ 发送失败: {resp}")
        return False
    except Exception as e:
        print(f"  ✗ 发送异常: {e}")
        return False

def send(payload: dict, webhook: str = FEISHU_WEBHOOK) -> bool:
    """发送飞书消息，成功返回 True。"""
    if not webhook:
        print("  跳过飞书推送：未配置 FEISHU_WEBHOOK")
        return False

    try:
        r    = requests.post(webhook, json=payload, timeout=15)
        resp = r.json()
        if resp.get("code") == 0 or resp.get("StatusCode") == 0:
            return True
        print(f"  飞书返回异常: {resp}")
        return False
    except Exception as e:
        print(f"  飞书推送失败: {e}")
        return False

def send_cards(cards: list, webhook: str = FEISHU_WEBHOOK) -> bool:
    """发送多张飞书卡片消息，成功返回 True。"""
    if not webhook:
        print("  跳过飞书推送：未配置 FEISHU_WEBHOOK")
        return False

    try:
        for i, card in enumerate(cards):
            r = requests.post(webhook, json=card, timeout=15)
            resp = r.json()
            if resp.get("code") != 0 and resp.get("StatusCode") != 0:
                print(f"  卡片{i+1}发送异常: {resp}")
                return False
        return True
    except Exception as e:
        print(f"  飞书推送失败: {e}")
        return False
