"""持仓 ETF 卡片与 Markdown 报告生成。

从 market_monitor/report/feishu.py 拆出。
"""


def _portfolio_etf_card_text(etf_analysis: list) -> str:
    """
    构建持仓ETF分析卡片文本（简洁版）。

    Args:
        etf_analysis: analyze_portfolio() 返回的分析结果列表

    Returns:
        飞书 lark_md 格式的文本
    """
    if not etf_analysis:
        return "暂无持仓ETF数据"

    lines = []

    # 汇总统计
    total = len(etf_analysis)
    good_pattern = [e for e in etf_analysis if e.get("pattern_score", 0) >= 60]
    bullish = [e for e in etf_analysis if "多头排列" in e.get("position", "")]
    buy_signals = [e for e in etf_analysis if e.get("signal") == "BUY"]
    avg_score = sum(e.get("pattern_score", 0) for e in etf_analysis) / total if total else 0

    # 汇总行
    summary_parts = []
    if bullish:
        summary_parts.append(f"🟢多头{len(bullish)}只")
    if buy_signals:
        summary_parts.append(f"🟢买入{len(buy_signals)}只")
    if good_pattern:
        summary_parts.append(f"✅好形态{len(good_pattern)}只")
    summary_parts.append(f"📊均分{avg_score:.0f}")
    lines.append("**" + " | ".join(summary_parts) + "**")
    lines.append("")

    # 按评分排序
    sorted_etfs = sorted(etf_analysis, key=lambda x: x.get("pattern_score", 0), reverse=True)

    # 表格头部
    lines.append("| ETF | 指数 | 信号 | 评分 | 量价 | 位置 |")
    lines.append("|------|------|------|------|------|------|")

    # 每行数据
    for e in sorted_etfs:
        etf_name = e.get("etf_name", "")[:8]
        index_name = e.get("index_code", "")[:6]

        # 信号图标
        signal = e.get("signal", "")
        position = e.get("position", "")
        if signal == "BUY":
            sig_icon = "🟢买入"
        elif "多头排列" in position:
            sig_icon = "🟢多头"
        elif "空头排列" in position:
            sig_icon = "🔴空头"
        elif signal == "HOLD_BULL":
            sig_icon = "🟡持多"
        elif signal == "HOLD_BEAR":
            sig_icon = "🟠持空"
        else:
            sig_icon = "⚪观望"

        # 评分
        score = e.get("pattern_score", 0)
        score_str = f"{score:.0f}" if score else "0"

        # 量价配合
        vol_match = e.get("volume_price_match_detail", False)
        vol_ratio = e.get("volume_ratio", 1)
        if vol_match:
            vol_str = f"✅{vol_ratio:.1f}x"
        elif vol_ratio > 1.5:
            vol_str = f"📈{vol_ratio:.1f}x"
        elif vol_ratio < 0.7:
            vol_str = f"📉缩量"
        else:
            vol_str = "➡️正常"

        # 价格位置
        price_pos = e.get("price_position_60d", 50)
        if price_pos < 20:
            pos_str = "🔴低位"
        elif price_pos < 40:
            pos_str = "🟠偏下"
        elif price_pos > 80:
            pos_str = "🟢高位"
        elif price_pos > 60:
            pos_str = "🟡偏上"
        else:
            pos_str = "⚪中性"

        lines.append(f"| {etf_name} | {index_name} | {sig_icon} | {score_str} | {vol_str} | {pos_str} |")

    # 异常信号提示
    abnormal_etfs = [e for e in sorted_etfs if e.get("abnormal_signals")]
    if abnormal_etfs:
        lines.append("")
        lines.append("**⚠️ 异常量能**")
        for e in abnormal_etfs[:3]:  # 最多显示3个
            for sig in e.get("abnormal_signals", [])[:1]:  # 每个ETF最多显示1个信号
                sig_type = sig.get("type", "")
                desc = sig.get("description", "")[:20]
                etf_name = e.get("etf_name", "")[:6]
                emoji = "🔴" if sig.get("severity") == "danger" else "🟡"
                lines.append(f"- {emoji}{etf_name}: {sig_type}")

    return "\n".join(lines)

def build_portfolio_etf_card(etf_analysis: list) -> dict:
    """
    构建持仓ETF分析卡片。

    Args:
        etf_analysis: 持仓ETF分析结果列表

    Returns:
        飞书卡片 dict
    """
    content = _portfolio_etf_card_text(etf_analysis)

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": "📈 持仓ETF分析"},
                "template": "purple"
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}}
            ]
        }
    }

def generate_portfolio_etf_md(etf_analysis: list, output_path: str = None) -> str:
    """
    生成美观的持仓ETF分析 Markdown 报告。

    Args:
        etf_analysis: 持仓ETF分析结果列表
        output_path: 可选，保存到的文件路径

    Returns:
        Markdown 格式的报告文本
    """
    if not etf_analysis:
        md = "# 📊 持仓ETF分析报告\n\n暂无持仓数据\n"
        if output_path:
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(md)
        return md

    from datetime import datetime
    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    # 汇总统计
    total = len(etf_analysis)
    avg_score = sum(e.get("pattern_score", 0) for e in etf_analysis) / total if total else 0
    bullish = [e for e in etf_analysis if "多头排列" in e.get("position", "")]
    buy_signals = [e for e in etf_analysis if e.get("signal") == "BUY"]
    good_pattern = [e for e in etf_analysis if e.get("pattern_score", 0) >= 60]

    # 按评分排序
    sorted_etfs = sorted(etf_analysis, key=lambda x: x.get("pattern_score", 0), reverse=True)

    # 构建 Markdown
    lines = []
    lines.append("# 📊 持仓ETF分析报告")
    lines.append(f"\n**生成时间**: {now}\n")
    lines.append("---\n")

    # 概览表格
    lines.append("## 📈 持仓概览\n")
    lines.append("| 指标 | 数值 |")
    lines.append("|:-----|:-----|")
    lines.append(f"| 持仓数量 | {total} 只 |")
    lines.append(f"| 平均评分 | {avg_score:.0f}/100 |")
    lines.append(f"| 多头排列 | {len(bullish)} 只 |")
    lines.append(f"| 买入信号 | {len(buy_signals)} 只 |")
    lines.append(f"| 好形态 | {len(good_pattern)} 只 |\n")

    # 持仓详情表格
    lines.append("## 🔍 持仓详情\n")
    lines.append("| ETF | 跟踪指数 | 信号 | 评分 | 量价 | 位置 | RSI |")
    lines.append("|:----|:--------|:-----|:----:|:----:|:----:|:---:|")

    for e in sorted_etfs:
        etf_name = e.get("etf_name", "")[:10]
        index_name = e.get("index_code", "")[:8]
        signal = e.get("signal", "")
        position = e.get("position", "")

        # 信号图标
        if signal == "BUY":
            sig_icon = "🟢买入"
        elif "多头排列" in position:
            sig_icon = "🟢多头"
        elif "空头排列" in position:
            sig_icon = "🔴空头"
        elif signal == "HOLD_BULL":
            sig_icon = "🟡持多"
        elif signal == "HOLD_BEAR":
            sig_icon = "🟠持空"
        else:
            sig_icon = "⚪观望"

        # 评分
        score = e.get("pattern_score", 0)
        score_str = f"{score:.0f}"

        # 量价
        vol_ratio = e.get("volume_ratio", 1)
        vol_match = e.get("volume_price_match_detail", False)
        if vol_match:
            vol_str = f"✅{vol_ratio:.1f}x"
        elif vol_ratio > 1.5:
            vol_str = f"📈{vol_ratio:.1f}x"
        elif vol_ratio < 0.7:
            vol_str = f"📉缩"
        else:
            vol_str = "➡️正常"

        # 价格位置
        price_pos = e.get("price_position_60d", 50)
        if price_pos < 20:
            pos_str = "🔴低位"
        elif price_pos < 40:
            pos_str = "🟠偏下"
        elif price_pos > 80:
            pos_str = "🟢高位"
        elif price_pos > 60:
            pos_str = "🟡偏上"
        else:
            pos_str = "⚪中性"

        # RSI
        rsi = e.get("rsi14", 50)
        if rsi < 30:
            rsi_str = f"🔴{rsi:.0f}"
        elif rsi > 70:
            rsi_str = f"🟢{rsi:.0f}"
        else:
            rsi_str = f"{rsi:.0f}"

        lines.append(f"| {etf_name} | {index_name} | {sig_icon} | {score_str} | {vol_str} | {pos_str} | {rsi_str} |")

    lines.append("")

    # 异常量能提示
    abnormal_etfs = [e for e in sorted_etfs if e.get("abnormal_signals")]
    if abnormal_etfs:
        lines.append("## ⚠️ 异常量能提示\n")
        for e in abnormal_etfs:
            etf_name = e.get("etf_name", "")[:8]
            for sig in e.get("abnormal_signals", []):
                sig_type = sig.get("type", "")
                desc = sig.get("description", "")
                severity = sig.get("severity", "")
                emoji = "🔴" if severity == "danger" else "🟡" if severity == "warning" else "🟢"
                lines.append(f"- {emoji} **{etf_name}**: {sig_type} - {desc}")
        lines.append("")

    # 操作建议
    lines.append("## 📝 操作建议\n")
    if buy_signals:
        lines.append("- 🟢 **可关注**: 存在买入信号，建议关注")
    elif bullish:
        lines.append("- 🟡 **持有**: 多头排列中，维持现有仓位")
    elif avg_score < 20:
        lines.append("- 🔴 **谨慎**: 整体偏弱，控制仓位")
    else:
        lines.append("- ⚪ **观望**: 等待明确信号")

    lines.append("\n---\n")
    lines.append("*本报告仅供参考，不构成投资建议*")

    md = "\n".join(lines)

    if output_path:
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(md)

    return md
