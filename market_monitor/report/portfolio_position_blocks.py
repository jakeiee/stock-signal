"""仓位管理结果的 XML 与飞书区块渲染。

从 ProfessionalETFReportGenerator 拆出的 mixin，方法仍通过 self 协作。

估值分位的适用性说明（2026-12-06 阶段 1-3 实证）：
  标普500 CAPE 1881-2026（1752 个月）实证显示，分位与未来收益的秩相关
  随期限单调增强：1年 −0.012（不显著）、3年 +0.066（反向）、
  5年 +0.020（不显著）、10年 −0.094（年代不稳）、15年 −0.356、
  20年 −0.509。均值每年上移约 0.0855 倍，半衰期 3.5–6 年。
  → 估值分位只对 15 年以上持有期有参考意义，不可用于短期择时。
"""

# 渲染到报告中的估值适用性提示
VALUATION_APPLICABILITY_NOTE = (
    "⚠️ 估值分位仅对15年以上持有期有参考意义；1-5年无预测力（3年期实证反向）。"
    "均值每年上移约0.09倍，固定阈值不适用，勿用于择时。"
)


class PortfolioPositionBlocksMixin:
    def _build_pm_xml_block(self, pm_result: dict, style: str = "market") -> str:
        """
        构建仓位管理XML区块 - 简洁展示建议仓位与当前仓位对比。

        Args:
            pm_result: 仓位管理计算结果
            style: 展示样式
                - "compact": 简洁总览 + 调整方向
                - "market": 分市场当前 vs 建议对比
                - "action": 聚焦行动建议（增配/减配）
        """
        if not pm_result or "error" in pm_result:
            return ""

        total_equity = pm_result.get("total_equity_ratio", 0) * 100
        cash_ratio = pm_result.get("cash_ratio", 0) * 100
        total_value = pm_result.get("analysis", {}).get("total_value", 0)

        # 映射表
        val_level_map = {
            "extremely_low": "极度低估",
            "low": "低估",
            "fair": "合理",
            "high": "偏高",
            "extremely_high": "极度偏高",
        }
        trend_map = {
            "bullish": "🟢上涨",
            "bearish": "🔴下跌",
            "neutral": "🟡中性",
        }

        # 收集市场数据
        market_alloc = pm_result.get("market_allocations", {})
        market_details = []
        for market_id, data in market_alloc.items():
            name = data.get("name", market_id)
            val_level = data.get("valuation_level", "")
            val_label = val_level_map.get(val_level, val_level) if val_level else "?"
            val_pct = data.get("valuation_percentile", 0)
            trend = data.get("trend", "neutral")
            trend_icon = trend_map.get(trend, "🟡")
            target_w = data.get("target_weight", 0) * 100
            current_w = data.get("current_weight", 0) * 100
            diff = data.get("weight_diff", 0) * 100
            action = data.get("action", "持稳")

            market_details.append({
                "name": name,
                "val_label": val_label,
                "val_pct": val_pct,
                "trend_icon": trend_icon,
                "target_w": target_w,
                "current_w": current_w,
                "diff": diff,
                "action": action,
            })

        # ── 样式1: 简洁总览 ─────────────────────────────────────────────────────
        if style == "compact":
            xml = f"""
<h2>仓位管理建议</h2>

<table>
  <thead><tr><th>指标</th><th>当前</th><th>建议</th><th>调整</th></tr></thead>
  <tbody>
    <tr><td>权益仓位</td><td>{100 - cash_ratio:.0f}%</td><td>⚖️ {total_equity:.0f}%</td><td>{total_equity - (100 - cash_ratio):+.0f}%</td></tr>
    <tr><td>现金/债券</td><td>{cash_ratio:.0f}%</td><td>💵 {cash_ratio:.0f}%</td><td>—</td></tr>
  </tbody>
</table>

<h2>📊 各市场仓位对比</h2>
<table>
  <thead><tr><th>市场</th><th>当前仓位</th><th>目标仓位</th><th>调整比例</th><th>方向</th></tr></thead>
  <tbody>
"""
            for m in market_details:
                diff_emoji = "📈" if m['diff'] > 2 else ("📉" if m['diff'] < -2 else "➖")
                adjust_str = f"+{m['diff']:.1f}%" if m['diff'] > 0 else f"{m['diff']:.1f}%"
                xml += f"""    <tr>
      <td>{m['name']}</td>
      <td>{m['current_w']:.1f}%</td>
      <td><b>{m['target_w']:.1f}%</b></td>
      <td>{adjust_str}</td>
      <td>{diff_emoji} {m['action']}</td>
    </tr>
"""
            xml += "  </tbody>\n</table>"
            return xml

        # ── 样式2: 市场明细对比 ───────────────────────────────────────────────
        elif style == "market":
            xml = f"""
<h2>仓位管理建议</h2>

<h2>📊 各市场仓位对比</h2>
<table>
  <thead><tr><th>市场</th><th>估值</th><th>趋势</th><th>当前仓位</th><th>目标仓位</th><th>调整比例</th></tr></thead>
  <tbody>
"""
            for m in market_details:
                diff_str = f"+{m['diff']:.1f}%" if m['diff'] >= 0 else f"{m['diff']:.1f}%"
                xml += f"""    <tr>
      <td>{m['name']}</td>
      <td>{m['val_label']} ({m['val_pct']:.0f}%)</td>
      <td>{m['trend_icon']}</td>
      <td>{m['current_w']:.1f}%</td>
      <td><b>{m['target_w']:.1f}%</b></td>
      <td>{diff_str}</td>
    </tr>
"""
            xml += f"""  </tbody>
</table>

<p><b>{VALUATION_APPLICABILITY_NOTE}</b></p>

<h2>📌 目标仓位总览</h2>
<table>
  <thead><tr><th>类型</th><th>建议比例</th></tr></thead>
  <tbody>
    <tr><td>权益仓位</td><td>⚖️ {total_equity:.0f}%</td></tr>
    <tr><td>现金/债券</td><td>💵 {cash_ratio:.0f}%</td></tr>
  </tbody>
</table>"""
            return xml

        # ── 样式3: 行动聚焦 ───────────────────────────────────────────────────
        else:  # action
            xml = f"""
<h2>仓位调整建议</h2>

<table>
  <thead><tr><th>市场</th><th>当前仓位</th><th>目标仓位</th><th>调整比例</th><th>操作建议</th></tr></thead>
  <tbody>
"""
            for m in market_details:
                if m['diff'] > 2:
                    op = "📈 增配"
                elif m['diff'] < -2:
                    op = "📉 减配"
                else:
                    op = "➖ 持稳"

                if abs(m['diff']) > 5:
                    priority = "⭐"
                else:
                    priority = ""

                # 调整比例格式化
                if m['diff'] > 0:
                    adjust_ratio_str = f"+{m['diff']:.1f}%"
                else:
                    adjust_ratio_str = f"{m['diff']:.1f}%"

                xml += f"""    <tr>
      <td>{m['name']}</td>
      <td>{m['current_w']:.1f}%</td>
      <td><b>{m['target_w']:.1f}%</b></td>
      <td>{adjust_ratio_str}</td>
      <td>{op} {priority}</td>
    </tr>
"""
            xml += """  </tbody>
</table>

<p><em>* 当前仓位基于持仓市值计算，建议仓位基于模型配置</em></p>
<p><em>* ⭐ 表示调整幅度较大，建议优先处理</em></p>
"""
            return xml

    def _build_pm_feishu_block(self, pm_result: dict, style: str = "action") -> str:
        """
        构建仓位管理飞书卡片区块 - 简洁展示建议仓位与当前仓位对比。

        Args:
            pm_result: 仓位管理计算结果
            style: 展示样式
                - "compact": 简洁总览 + 调整方向
                - "market": 分市场当前 vs 建议对比
                - "action": 聚焦行动建议（增配/减配）
                - "mini": 迷你卡片（小巧紧凑）
        """
        if not pm_result or "error" in pm_result:
            return ""

        total_equity = pm_result.get("total_equity_ratio", 0) * 100
        cash_ratio = pm_result.get("cash_ratio", 0) * 100

        # 映射表
        val_level_map = {
            "extremely_low": "极度低估",
            "low": "低估",
            "fair": "合理",
            "high": "偏高",
            "extremely_high": "极度偏高",
        }
        trend_map = {
            "bullish": "🟢上涨",
            "bearish": "🔴下跌",
            "neutral": "🟡中性",
        }

        # 收集市场数据
        market_alloc = pm_result.get("market_allocations", {})
        market_details = []
        for market_id, data in market_alloc.items():
            name = data.get("name", market_id)
            val_level = data.get("valuation_level", "")
            val_label = val_level_map.get(val_level, val_level) if val_level else "?"
            val_pct = data.get("valuation_percentile", 0)
            trend = data.get("trend", "neutral")
            trend_icon = trend_map.get(trend, "🟡")
            target_w = data.get("target_weight", 0) * 100
            current_w = data.get("current_weight", 0) * 100
            diff = data.get("weight_diff", 0) * 100
            action = data.get("action", "持稳")

            market_details.append({
                "name": name,
                "val_label": val_label,
                "val_pct": val_pct,
                "trend_icon": trend_icon,
                "target_w": target_w,
                "current_w": current_w,
                "diff": diff,
                "action": action,
            })

        # ── 样式1: 简洁总览 ─────────────────────────────────────────────────────
        if style == "compact":
            lines = []
            lines.append("**📊 仓位管理建议**")
            lines.append(f"⚖️ 权益建议 **{total_equity:.0f}%** | 💵 现金 **{cash_ratio:.0f}%**")
            lines.append("")
            lines.append("**📈 各市场调整方向**")
            lines.append("| 市场 | 当前 | 目标 | 调整比例 | 方向 |")
            lines.append("|:---|:---:|:---:|:---:|:---|")
            for m in market_details:
                arrow = "↑" if m['diff'] > 2 else ("↓" if m['diff'] < -2 else "—")
                adjust_str = f"+{m['diff']:.0f}%" if m['diff'] > 0 else f"{m['diff']:.0f}%"
                lines.append(f"| {m['name']} | {m['current_w']:.0f}% | {m['target_w']:.0f}% | {adjust_str} | {arrow} {m['action']} |")
            return "\n".join(lines)

        # ── 样式2: 市场明细对比 ─────────────────────────────────────────────────
        elif style == "market":
            lines = []
            lines.append("**📊 各市场仓位对比**")
            lines.append("| 市场 | 估值 | 趋势 | 当前 | 目标 | 调整比例 |")
            lines.append("|:---|:---:|:---|:---:|:---:|:---:|")
            for m in market_details:
                diff_str = f"+{m['diff']:.1f}%" if m['diff'] >= 0 else f"{m['diff']:.1f}%"
                lines.append(
                    f"| {m['name']} | {m['val_label']} | {m['trend_icon']} | {m['current_w']:.1f}% | **{m['target_w']:.1f}%** | {diff_str} |"
                )
            lines.append("")
            lines.append(VALUATION_APPLICABILITY_NOTE)
            return "\n".join(lines)

        # ── 样式3: 行动聚焦（默认）──────────────────────────────────────────────
        elif style == "action":
            lines = []
            lines.append("**📊 仓位调整建议**")
            lines.append("")
            for m in market_details:
                if m['diff'] > 2:
                    op = "📈增配"
                    adjust_desc = f"建议增配至 **{m['target_w']:.0f}%**（+{m['diff']:.0f}%）"
                elif m['diff'] < -2:
                    op = "📉减配"
                    adjust_desc = f"建议减配至 **{m['target_w']:.0f}%**（{m['diff']:.0f}%）"
                else:
                    op = "➖持稳"
                    adjust_desc = f"维持当前 **{m['target_w']:.0f}%**"
                lines.append(
                    f"• **{m['name']}**: {adjust_desc} {op}"
                )
            lines.append("")
            lines.append(f"⚖️ 目标仓位：权益 **{total_equity:.0f}%** / 现金 **{cash_ratio:.0f}%**")
            return "\n".join(lines)

        # ── 样式4: 迷你卡片 ─────────────────────────────────────────────────────
        else:  # mini
            lines = []
            lines.append("**仓位调整速览**")
            for m in market_details:
                if m['diff'] > 2:
                    icon = "🟢"
                    action_text = "可增配"
                elif m['diff'] < -2:
                    icon = "🔴"
                    action_text = "可减配"
                else:
                    icon = "⚪"
                    action_text = "持稳"
                lines.append(f"{icon} **{m['name']}**: {m['current_w']:.0f}%→{m['target_w']:.0f}% ({m['diff']:+.0f}%) {action_text}")
            return "\n".join(lines)

