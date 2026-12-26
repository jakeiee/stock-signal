"""仓位卡片、选股卡片与市场总览卡片构建。

从 market_monitor/report/feishu.py 拆出。
"""
from market_monitor.report.feishu_format import _collect_risks, _collect_watchlist, _score_icon, _score_to_position
from market_monitor.report.feishu_kpi import _cap_kpi_block, _cap_summary, _fun_kpi_block, _fun_summary, _glb_kpi_block, _glb_summary, _policy_kpi_block


def _position_card_text(position_report: dict) -> str:
    """
    构建持仓监控卡片文本。
    
    Args:
        position_report: position_monitor.get_report_for_feishu() 返回的数据
    
    Returns:
        飞书 lark_md 格式的文本
    """
    if not position_report or "error" in position_report:
        return "暂无持仓数据"
    
    lines = []
    
    summary = position_report.get("summary", {})
    
    # 汇总统计
    lines.append(f"**📊 持仓概览**")
    lines.append(f"- 总持仓: {summary.get('total', 0)} 只")
    lines.append(f"- 多头排列: {summary.get('bullish_count', 0)} 只")
    lines.append(f"- 空头排列: {summary.get('bearish_count', 0)} 只")
    lines.append(f"- 总盈亏: {summary.get('profit', '0')} ({summary.get('profit_pct', '0')}%)")
    lines.append("")
    
    # 买入信号
    buy_alerts = position_report.get("buy_alerts", [])
    if buy_alerts:
        lines.append("**🟢 持仓中关注买入信号**")
        for alert in buy_alerts:
            lines.append(f"- {alert.get('code')} {alert.get('name')}: {alert.get('action', '')}")
        lines.append("")
    
    # 卖出信号
    sell_alerts = position_report.get("sell_alerts", [])
    if sell_alerts:
        lines.append("**🔴 持仓中关注卖出信号**")
        for alert in sell_alerts:
            profit = alert.get('profit_pct', 0)
            profit_str = f"(盈{profit:+.1f}%)" if profit else ""
            lines.append(f"- {alert.get('code')} {alert.get('name')} {profit_str}: {alert.get('action', '')}")
        lines.append("")
    
    # 持仓明细（前5）
    positions = position_report.get("positions", [])[:5]
    if positions:
        lines.append("**📋 持仓明细（部分）**")
        lines.append("| 代码 | 名称 | 信号 | 排列 | 盈亏% |")
        lines.append("|------|------|------|------|-------|")
        for p in positions:
            sig_icon = {"BUY": "🟢", "SELL": "🔴", "HOLD_BULL": "🟢", "HOLD_BEAR": "🔴"}.get(p.get("signal", ""), "🟡")
            lines.append(f"| {p.get('code', '')} | {p.get('name', '')} | {sig_icon}{p.get('signal', '')} | {p.get('position', '')} | {p.get('profit_pct', 0):+.1f}% |")
    
    return "\n".join(lines)

def _selector_card_text(selector_report: dict) -> str:
    """
    构建选股建议卡片文本。
    
    Args:
        selector_report: stock_selector.get_selector_report_for_feishu() 返回的数据
    
    Returns:
        飞书 lark_md 格式的文本
    """
    if not selector_report or "error" in selector_report:
        return "暂无选股建议"
    
    lines = []
    
    summary = selector_report.get("summary", {})
    
    # 汇总统计
    lines.append(f"**📊 选股概览**")
    lines.append(f"- 分析数量: {summary.get('total_analyzed', 0)} 只")
    lines.append(f"- 符合条件: {summary.get('final_count', 0)} 只")
    lines.append(f"- 买入信号: {summary.get('buy_signals', 0)} 只")
    lines.append(f"- 策略: {summary.get('strategy', 'KDJ超卖 + 知行趋势线')}")
    lines.append("")
    
    # 买入推荐
    buy_recs = selector_report.get("buy_recommendations", [])
    if buy_recs:
        lines.append("**🟢 ETF买入推荐**")
        lines.append("| 代码 | 名称 | 类型 | 差值% | KDJ_J | 规模(亿) |")
        lines.append("|------|------|------|-------|-------|----------|")
        for r in buy_recs:
            scale = r.get('scale', 0)
            scale_str = f"{scale/10000:.1f}" if scale else "--"
            lines.append(f"| {r.get('code', '')} | {r.get('name', '')} | {r.get('type', '')} | {r.get('trend_diff_pct', 0):.2f} | {r.get('kdj_j', 0):.1f} | {scale_str} |")
        lines.append("")
    
    # 关注推荐
    attention_recs = selector_report.get("attention_recommendations", [])
    if attention_recs:
        lines.append("**🟡 关注ETF（多头排列）**")
        for r in attention_recs[:5]:
            lines.append(f"- {r.get('code')} {r.get('name')}: {r.get('position', '')}")
    
    return "\n".join(lines)

def build_position_card(position_report: dict) -> dict:
    """构建持仓监控卡片"""
    content = _position_card_text(position_report)
    
    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": "📊 持仓监控"},
                "template": "purple"
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}}
            ]
        }
    }

def build_selector_card(selector_report: dict) -> dict:
    """构建选股建议卡片"""
    content = _selector_card_text(selector_report)
    
    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": "📊 知行趋势线选股建议"},
                "template": "purple"
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}}
            ]
        }
    }

def build_card(report_data: dict) -> dict:
    """
    构建飞书交互式卡片（单卡片版本，保持向后兼容）。

    Args:
        report_data: signal.build_report() 返回的完整报告字典。

    Returns:
        飞书消息 payload dict。
    """
    return build_summary_card(report_data)


def build_summary_card(report_data: dict) -> dict:
    """
    构建单张精简总览卡片（合并决策结论、风险提示与全球估值图，避免多卡刷屏）。
    """
    now = report_data.get("generated_at", "?")
    cap_dim = report_data.get("capital", {})
    fun_dim = report_data.get("fundamental", {})
    pol_dim = report_data.get("policy", {})
    glb_dim = report_data.get("global", {})
    comp = report_data.get("composite", {})

    cap_s = cap_dim.get("score", 0.0)
    fun_s = fun_dim.get("score", 0.0)
    pol_s = pol_dim.get("score", 0.0)
    glb_s = glb_dim.get("score", 0.0)
    comp_s = comp.get("score", 0.0)
    comp_l = comp.get("label", "N/A")

    cap_data_raw = cap_dim.get("data", {})
    znz = cap_data_raw.get("znz_active_cap", {})
    znz_signal = znz.get("last_clear_signal") if znz and znz.get("error") is None else None

    pos_range, pos_reason = _score_to_position(comp_s, znz_signal, cap_s, fun_s, pol_s, glb_s)
    risks = _collect_risks(report_data)
    watchlist = _collect_watchlist(report_data)

    cap_summ = _cap_summary(cap_dim)
    fun_summ = _fun_summary(fun_dim)
    pol_data = pol_dim.get("data", {})
    monetary = pol_data.get("monetary", {})
    if monetary and monetary.get("error") is None:
        signal = monetary.get("signal", "🟡 货币中性")
        bond = monetary.get("bond_10y")
        mlf = monetary.get("mlf_1y")
        if mlf and bond:
            pol_summ = f"{signal} MLF {mlf}% 国债 {bond}%"
        elif bond:
            pol_summ = f"{signal} 国债 {bond}%"
        else:
            pol_summ = signal
    else:
        pol_summ = "政策数据待接入"
    glb_summ = _glb_summary(glb_dim)

    decision_lines = [
        f"资金面(30%) {_score_icon(cap_s)} **{cap_s:+.2f}** {cap_summ}",
        f"基本面(40%) {_score_icon(fun_s)} **{fun_s:+.2f}** {fun_summ}",
        f"政策面(10%) {_score_icon(pol_s)} **{pol_s:+.2f}** {pol_summ}",
        f"全球市场(20%) {_score_icon(glb_s)} **{glb_s:+.2f}** {glb_summ}",
        f"**综合加权 {_score_icon(comp_s)} {comp_s:+.2f} · {comp_l}｜建议仓位：{pos_range}**",
        f"*{pos_reason}*",
    ]
    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(decision_lines)}}
    ]

    if risks:
        risk_lines = ["**⚠️ 主要风险点**"] + [f"- {r}" for r in risks[:4]]
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(risk_lines)}})

    if watchlist:
        watch_lines = ["**📌 近期关注**"] + [f"- {w}" for w in watchlist[:3]]
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(watch_lines)}})

    _, glb_img_key = _glb_kpi_block(glb_dim)
    if glb_img_key:
        elements.append({"tag": "img", "img_key": glb_img_key})

    if report_data.get("fund_watch"):
        elements.append({"tag": "div", "text": {"tag": "plain_text", "content": report_data["fund_watch"]}})

    return {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": f"📋 市场监控日报  {now}"}, "template": "indigo"},
            "elements": elements,
        },
    }

def build_cards(report_data: dict) -> list:
    """
    构建飞书多卡片消息（多卡片版本）。

    Args:
        report_data: signal.build_report() 返回的完整报告字典。

    Returns:
        多张卡片的消息 payload 列表。
    """
    now = report_data.get("generated_at", "?")
    
    cards = []

    cap_dim = report_data.get("capital",     {})
    fun_dim = report_data.get("fundamental", {})
    pol_dim = report_data.get("policy",      {})
    glb_dim = report_data.get("global",      {})
    comp    = report_data.get("composite",   {})

    cap_s  = cap_dim.get("score", 0.0)
    fun_s  = fun_dim.get("score", 0.0)
    pol_s  = pol_dim.get("score", 0.0)
    glb_s  = glb_dim.get("score", 0.0)
    comp_s = comp.get("score", 0.0)
    comp_l = comp.get("label", "N/A")

    # 指南针信号（用于仓位建议）- 使用最近明显信号，避免追涨杀跌
    cap_data_raw = cap_dim.get("data", {})
    znz = cap_data_raw.get("znz_active_cap", {})
    znz_signal = znz.get("last_clear_signal") if znz and znz.get("error") is None else None

    pos_range, pos_reason = _score_to_position(comp_s, znz_signal, cap_s, fun_s, pol_s, glb_s)
    risks    = _collect_risks(report_data)
    watchlist = _collect_watchlist(report_data)

    cap_summ = _cap_summary(cap_dim)
    fun_summ = _fun_summary(fun_dim)
    # 政策面：从monetary数据获取
    pol_data = pol_dim.get("data", {})
    monetary = pol_data.get("monetary", {})
    if monetary and monetary.get("error") is None:
        signal = monetary.get("signal", "🟡 货币中性")
        bond = monetary.get("bond_10y")
        # MLF无数据时不展示
        mlf = monetary.get("mlf_1y")
        if mlf and bond:
            pol_summ = f"{signal} MLF {mlf}% 国债 {bond}%"
        elif bond:
            pol_summ = f"{signal} 国债 {bond}%"
        else:
            pol_summ = signal
    else:
        pol_summ = "政策数据待接入"
    glb_summ = _glb_summary(glb_dim)

    # =====================
    # 卡片1: 交易决策区
    # =====================
    elements1 = []
    decision_lines = [
        "**综合结论**",
        "",
        f"资金面(30%) {_score_icon(cap_s)} **{cap_s:+.2f}** {cap_summ}",
        f"基本面(40%) {_score_icon(fun_s)} **{fun_s:+.2f}** {fun_summ}",
        f"政策面(10%) {_score_icon(pol_s)} **{pol_s:+.2f}** {pol_summ}",
        f"全球市场(20%) {_score_icon(glb_s)} **{glb_s:+.2f}** {glb_summ}",
        f"**综合加权 {_score_icon(comp_s)} {comp_s:+.2f} · {comp_l}**",
        "",
        "---",
        "",
        f"**建议仓位：{pos_range}**",
        f"*{pos_reason}*",
    ]
    elements1.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(decision_lines)}})

    # 风险点
    if risks:
        risk_lines = ["**⚠️ 主要风险点**", ""]
        for r in risks:
            risk_lines.append(f"- {r}")
        elements1.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(risk_lines)}})

    # 关注事项
    if watchlist:
        watch_lines = ["**📌 近期关注事项**", ""]
        for w in watchlist:
            watch_lines.append(f"- {w}")
        elements1.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(watch_lines)}})

    # 卡片1: 交易决策区
    cards.append({
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": f"📋 交易决策  {now}"}, "template": "indigo"},
            "elements": elements1,
        }
    })

    # =====================
    # 卡片2: 资金面详情
    # =====================
    elements2 = []
    cap_block_text = _cap_kpi_block(cap_dim)
    elements2.append({"tag": "div", "text": {"tag": "lark_md", "content": cap_block_text}})

    cards.append({
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": f"🏦 资金面详情  {now}"}, "template": "green"},
            "elements": elements2,
        }
    })

    # =====================
    # 卡片3: 基本面详情
    # =====================
    elements3 = []
    fun_block_text = _fun_kpi_block(fun_dim)
    elements3.append({"tag": "div", "text": {"tag": "lark_md", "content": fun_block_text}})

    cards.append({
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": f"📊 基本面详情  {now}"}, "template": "green"},
            "elements": elements3,
        }
    })

    # =====================
    # 卡片4: 政策面详情
    # =====================
    elements4 = []
    pol_block_text = _policy_kpi_block(pol_dim)
    elements4.append({"tag": "div", "text": {"tag": "lark_md", "content": pol_block_text}})

    cards.append({
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": f"🗄️ 政策面详情  {now}"}, "template": "blue"},
            "elements": elements4,
        }
    })

    # =====================
    # 卡片5: 全球市场 + 图片
    # =====================
    elements5 = []
    glb_block_text, glb_img_key = _glb_kpi_block(glb_dim)
    elements5.append({"tag": "div", "text": {"tag": "lark_md", "content": glb_block_text}})
    # 如果有图片，添加飞书卡片图片元素
    if report_data.get("fund_watch"):
        elements5.append({"tag": "div", "text": {"tag": "plain_text", "content": report_data["fund_watch"]}})
    if glb_img_key:
        elements5.append({"tag": "img", "img_key": glb_img_key})

    cards.append({
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": f"🌏 全球估值  {now}"}, "template": "orange"},
            "elements": elements5,
        }
    })

    # =====================
    # 卡片6: 持仓监控
    # =====================
    # 从 report_data 中获取持仓报告（由 main.py 在 report_data 中传入）
    position_report = report_data.get("position_report")
    if position_report:
        position_card = build_position_card(position_report)
        cards.append(position_card)

    # =====================
    # 卡片7: 选股建议
    # =====================
    # 从 report_data 中获取选股报告（由 main.py 在 report_data 中传入）
    selector_report = report_data.get("selector_report")
    if selector_report:
        selector_card = build_selector_card(selector_report)
        cards.append(selector_card)

    return cards
