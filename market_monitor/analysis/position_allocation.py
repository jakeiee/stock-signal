"""仓位管理的目标权重计算、止损与再平衡建议。

从 PositionManager 拆出的 mixin，方法仍通过 self 协作。
"""

from datetime import datetime
from market_monitor.analysis.position_defaults import LOSS_DOLLAR_COST_AVGING
from market_monitor.analysis.position_types import AllocationSummary
from market_monitor.analysis.position_types import Market
from market_monitor.analysis.position_types import Style
from market_monitor.analysis.position_types import TrendDirection
from typing import Dict
from typing import List
from typing import Optional


class PositionAllocationMixin:
    def calculate_dollar_cost_averaging(self, loss_pct: float) -> float:
        """
        计算定投补仓比例

        Args:
            loss_pct: 亏损比例（正数）

        Returns:
            建议加仓比例（相对于原仓位）
        """
        # 找到最近的亏损档位
        for threshold, scale in sorted(LOSS_DOLLAR_COST_AVGING.items(), reverse=True):
            if loss_pct >= threshold:
                return scale
        return 0.0  # 亏损太小，不建议加仓

    def calculate_market_target_weight(
        self,
        market: Market,
        valuation_percentile: float,
        trend: TrendDirection = TrendDirection.NEUTRAL,
        active_market_cap_signal: str = "neutral",
    ) -> float:
        """
        计算单一市场的目标仓位

        Args:
            market: 市场枚举
            valuation_percentile: 估值百分位
            trend: 趋势方向
            active_market_cap_signal: 活跃市值信号（仅A股使用）：bullish/neutral/bearish

        Returns:
            目标仓位比例
        """
        config = self.market_configs.get(market)
        if not config:
            return 0.0

        # 基础仓位
        base_weight = config.max_allocation

        # 估值调整系数
        valuation_coef = self.get_valuation_coef(valuation_percentile)

        # 趋势系数
        trend_coef = self.get_trend_coef(trend)

        # 活跃市值调整系数（仅A股）
        active_coef = 1.0
        if market == Market.A_STOCK:
            active_coef = self.get_active_market_cap_coef(active_market_cap_signal)

        # 计算目标仓位
        target_weight = base_weight * valuation_coef * trend_coef * active_coef

        # 限制在0到最大仓位之间
        target_weight = max(0.0, min(target_weight, config.max_allocation))

        return round(target_weight, 4)

    def get_market_allocation(
        self,
        valuations: Dict[Market, float],
        trends: Optional[Dict[Market, TrendDirection]] = None,
        active_market_cap_signals: Optional[Dict[Market, str]] = None,
    ) -> Dict[str, Dict]:
        """
        获取多市场配置建议

        Args:
            valuations: 各市场估值百分位 {Market: percentile}
            trends: 各市场趋势方向（可选）
            active_market_cap_signals: 各市场活跃市值信号 {Market: signal}（仅A股使用）：bullish/neutral/bearish

        Returns:
            市场配置结果
        """
        if trends is None:
            trends = {m: TrendDirection.NEUTRAL for m in valuations.keys()}
        if active_market_cap_signals is None:
            active_market_cap_signals = {}

        # 先计算各市场的基础目标仓位
        raw_weights = {}
        for market, percentile in valuations.items():
            trend = trends.get(market, TrendDirection.NEUTRAL)
            config = self.market_configs.get(market)
            if not config:
                continue

            # 基础仓位
            base_weight = config.max_allocation

            # 估值调整系数
            valuation_coef = self.get_valuation_coef(percentile)

            # 趋势系数
            trend_coef = self.get_trend_coef(trend)

            # 活跃市值调整系数（仅A股）
            active_coef = 1.0
            active_signal = active_market_cap_signals.get(market, "neutral")
            if market == Market.A_STOCK:
                active_coef = self.get_active_market_cap_coef(active_signal)

            # 计算目标仓位（未限制）
            raw_weight = base_weight * valuation_coef * trend_coef * active_coef

            raw_weights[market] = {
                "name": config.name,
                "valuation_percentile": percentile,
                "valuation_level": self.get_valuation_level(percentile).value,
                "trend": trend.value,
                "base_weight": config.max_allocation,
                "valuation_coef": valuation_coef,
                "trend_coef": trend_coef,
                "active_market_cap_coef": active_coef,
                "raw_weight": raw_weight,
            }

        # 计算总权重并进行归一化
        total_raw = sum(w["raw_weight"] for w in raw_weights.values())

        # 最大权益仓位（保留20%现金）
        max_equity = 0.80

        # 归一化并限制最大仓位
        market_results = {}
        if total_raw > max_equity:
            # 需要归一化
            for market, data in raw_weights.items():
                # 按比例分配，但不超过单市场最大仓位
                normalized_weight = data["raw_weight"] / total_raw * max_equity
                data["target_weight"] = min(normalized_weight, self.market_configs[market].max_allocation)
                data["adjustment"] = data["target_weight"] - data["base_weight"]
        else:
            # 直接使用原始计算值，但限制最大仓位
            for market, data in raw_weights.items():
                data["target_weight"] = min(data["raw_weight"], self.market_configs[market].max_allocation)
                data["adjustment"] = data["target_weight"] - data["base_weight"]

        market_results = {market.value: data for market, data in raw_weights.items()}

        # 计算汇总
        total_equity = sum(w["target_weight"] for w in market_results.values())
        cash_weight = max(0.0, 1.0 - total_equity)

        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "market_allocations": market_results,
            "total_equity_ratio": round(total_equity, 4),
            "cash_ratio": round(cash_weight, 4),
            "total_ratio": round(total_equity + cash_weight, 4),
        }

    def get_style_allocation(
        self,
        high_elasticity_pct: float = 0.0,
        high_dividend_pct: float = 0.0,
        balanced_pct: float = 0.0,
    ) -> Dict[str, Dict]:
        """
        获取风格配置建议

        Args:
            high_elasticity_pct: 高弹性风格当前占比
            high_dividend_pct: 高分红风格当前占比
            balanced_pct: 均衡风格当前占比

        Returns:
            风格配置结果
        """
        style_results = {}

        for style, config in self.style_configs.items():
            current = locals().get(f"{style.value}_pct", 0.0)
            target = config.max_allocation
            adjustment = target - current

            style_results[style.value] = {
                "name": config.name,
                "description": config.description,
                "volatility_level": config.volatility_level,
                "current_weight": current,
                "max_weight": config.max_allocation,
                "target_weight": target,
                "adjustment": adjustment,
            }

        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "style_allocations": style_results,
        }

    def calculate_stop_loss(
        self,
        current_loss_pct: float,
        current_weight: float,
        total_value: float,
    ) -> Dict:
        """
        计算止损建议

        Args:
            current_loss_pct: 当前亏损比例（正数）
            current_weight: 当前持仓权重
            total_value: 组合总市值

        Returns:
            止损建议
        """
        action, reduce_scale = self.get_stop_loss_action(-current_loss_pct)

        # 计算定投补仓建议
        dca_scale = self.calculate_dollar_cost_averaging(current_loss_pct)
        dca_amount = current_weight * dca_scale * total_value if dca_scale > 0 else 0

        # 计算建议持仓
        if action == "reduce":
            suggested_weight = current_weight * (1 - reduce_scale)
        elif action == "quit":
            suggested_weight = 0.0
        else:
            suggested_weight = current_weight

        return {
            "current_loss_pct": current_loss_pct,
            "current_weight": current_weight,
            "action": action,
            "suggested_weight": suggested_weight,
            "adjustment": suggested_weight - current_weight,
            "reduce_scale": reduce_scale if action == "reduce" else None,
            "dca_recommendation": {
                "scale": dca_scale,
                "amount": round(dca_amount, 2),
                "description": f"亏损{current_loss_pct*100:.0f}%时建议加仓{dca_scale*100:.0f}%" if dca_scale > 0 else "无需加仓",
            },
            "risk_alert": current_loss_pct >= 0.15,  # 亏损15%以上触发风险警告
        }

    def suggest_rebalance(
        self,
        positions: List[Dict],
        valuations: Dict[str, Dict],
        trend_indicators: Optional[Dict[str, TrendDirection]] = None,
    ) -> AllocationSummary:
        """
        生成调仓建议

        Args:
            positions: 当前持仓列表 [{code, name, market, style, weight, loss_pct}]
            valuations: 各持仓估值数据 {code: {percentile, metric}}
            trend_indicators: 各持仓趋势指标 {code: TrendDirection}

        Returns:
            调仓汇总
        """
        if trend_indicators is None:
            trend_indicators = {}

        rebalance_items = []
        total_value = sum(p.get("value", 0) for p in positions)

        for pos in positions:
            code = pos.get("code", "")
            market_str = pos.get("market", Market.A_STOCK.value)

            # 解析市场
            try:
                market = Market(market_str)
            except ValueError:
                market = Market.A_STOCK

            # 获取估值
            val_data = valuations.get(code, {})
            percentile = val_data.get("percentile", 50.0)

            # 获取趋势
            trend = trend_indicators.get(code, TrendDirection.NEUTRAL)

            # 计算目标仓位
            target = self.calculate_market_target_weight(market, percentile, trend)
            current = pos.get("weight", 0.0)
            adjustment = target - current

            # 计算止损
            loss_pct = pos.get("loss_pct", 0.0)
            stop_loss = self.calculate_stop_loss(loss_pct, current, total_value)

            rebalance_items.append({
                "code": code,
                "name": pos.get("name", ""),
                "market": market.value,
                "style": pos.get("style", ""),
                "current_weight": round(current, 4),
                "target_weight": round(target, 4),
                "adjustment": round(adjustment, 4),
                "valuation_percentile": percentile,
                "valuation_level": self.get_valuation_level(percentile).value,
                "trend": trend.value,
                "loss_pct": loss_pct,
                "stop_loss_action": stop_loss["action"],
                "suggested_weight": stop_loss["suggested_weight"],
            })

        # 按调整幅度排序
        rebalance_items.sort(key=lambda x: abs(x["adjustment"]), reverse=True)

        # 计算每个市场的总目标仓位并限制在最大值内
        market_total_target = {}
        for item in rebalance_items:
            market = item["market"]
            market_total_target[market] = market_total_target.get(market, 0) + item["target_weight"]

        # 对超过市场最大仓位的标的进行缩减
        for market, total in market_total_target.items():
            try:
                market_enum = Market(market)
                max_alloc = self.market_configs[market_enum].max_allocation
            except (ValueError, KeyError):
                max_alloc = 0.30  # 默认30%

            if total > max_alloc:
                # 按比例缩减该市场的所有标的
                scale = max_alloc / total
                for item in rebalance_items:
                    if item["market"] == market:
                        item["target_weight"] = round(item["target_weight"] * scale, 4)
                        item["adjustment"] = round(item["target_weight"] - item["current_weight"], 4)

        # 如果总权益仓位超过上限，对所有目标仓位进行归一化
        max_equity_ratio = 0.80
        total_target_before_scale = sum(item["target_weight"] for item in rebalance_items)
        if total_target_before_scale > max_equity_ratio:
            scale_factor = max_equity_ratio / total_target_before_scale
            for item in rebalance_items:
                item["target_weight"] = round(item["target_weight"] * scale_factor, 4)
                item["adjustment"] = round(item["target_weight"] - item["current_weight"], 4)

        # 重新排序
        rebalance_items.sort(key=lambda x: abs(x["adjustment"]), reverse=True)

        # 汇总统计：基于当前持仓的市值比例计算目标仓位
        market_current = {}
        market_target = {}
        style_current = {}
        style_target = {}
        rebalance_needed = any(abs(item["adjustment"]) > 0.02 for item in rebalance_items)

        for item in rebalance_items:
            market = item["market"]
            style = item.get("style", "")
            current = item["current_weight"]
            target = item["target_weight"]

            # 市场统计（相对于权益仓位）
            market_current[market] = market_current.get(market, 0) + current
            market_target[market] = market_target.get(market, 0) + target

            # 风格统计
            if style:
                style_current[style] = style_current.get(style, 0) + current
                style_target[style] = style_target.get(style, 0) + target

        # 计算总和
        total_current = sum(market_current.values()) or 1.0
        total_target = sum(market_target.values()) or 1.0

        # 计算相对比例（确保总和为100%）
        market_summary = {}
        for market in set(list(market_current.keys()) + list(market_target.keys())):
            if total_target > 0:
                market_summary[market] = market_target.get(market, 0) / total_target
            else:
                market_summary[market] = 0

        style_summary = {}
        for style in set(list(style_current.keys()) + list(style_target.keys())):
            if total_target > 0:
                style_summary[style] = style_target.get(style, 0) / total_target
            else:
                style_summary[style] = 0

        # 计算最终的总权益仓位（实际目标仓位的总和）
        final_equity_ratio = sum(item["target_weight"] for item in rebalance_items)
        final_cash_ratio = 1.0 - final_equity_ratio

        # 将实际目标权重存储到summary中（用于显示组合占比）
        for i, item in enumerate(rebalance_items):
            rebalance_items[i]["portfolio_weight"] = item["target_weight"]

        # 计算市场配置（相对比例）
        if total_target > 0:
            market_alloc_summary = {m: t / total_target for m, t in market_target.items()}
        else:
            market_alloc_summary = {}

        return AllocationSummary(
            generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            total_value=total_value,
            market_allocations=market_alloc_summary,
            style_allocations=style_summary,
            total_equity_ratio=final_equity_ratio,
            cash_ratio=final_cash_ratio,
            rebalance_needed=rebalance_needed,
            rebalance_items=rebalance_items,
        )

    def generate_report(self, summary: AllocationSummary) -> str:
        """
        生成文本报告

        Args:
            summary: 配置汇总

        Returns:
            格式化的文本报告
        """
        lines = []
        lines.append("=" * 80)
        lines.append(f"📊 仓位管理报告 - {summary.generated_at}")
        lines.append("=" * 80)

        # 市场配置（基于汇总数据，显示权益仓位占比）
        lines.append("\n📈 市场配置建议（权益仓位内部分布）")
        lines.append("-" * 60)

        if summary.market_allocations:
            for market_id, ratio in summary.market_allocations.items():
                config = self.market_configs.get(Market(market_id)) if market_id in [m.value for m in Market] else None
                name = config.name if config else market_id
                # 组合占比 = 权益占比 × 总权益仓位
                portfolio_weight = ratio * summary.total_equity_ratio
                lines.append(
                    f"  {name:<20} 权益占比: {ratio*100:>6.1f}%  "
                    f"(组合占比: {portfolio_weight*100:.1f}%)"
                )
        else:
            for market, config in self.market_configs.items():
                lines.append(
                    f"  {config.name:<20} 权益占比: {'--':>6}  "
                    f"(组合占比: --)"
                )

        # 风格配置（显示权益仓位内部分布）
        lines.append("\n🎯 风格配置建议（权益仓位内部分布）")
        lines.append("-" * 60)
        if summary.style_allocations:
            for style_id, ratio in summary.style_allocations.items():
                config = self.style_configs.get(Style(style_id)) if style_id in [s.value for s in Style] else None
                name = config.name if config else style_id
                target_weight = ratio * summary.total_equity_ratio
                lines.append(
                    f"  {name:<20} 权益占比: {ratio*100:>6.1f}%  "
                    f"(组合占比: {target_weight*100:.1f}%)"
                )
        else:
            for style, config in self.style_configs.items():
                lines.append(
                    f"  {config.name:<20} 权益占比: {'--':>6}  "
                    f"(组合占比: --)"
                )

        # 汇总
        lines.append("\n📋 组合汇总")
        lines.append("-" * 60)
        lines.append(f"  权益仓位: {summary.total_equity_ratio*100:.1f}%")
        lines.append(f"  现金仓位: {summary.cash_ratio*100:.1f}%")

        # 调仓建议
        if summary.rebalance_needed:
            lines.append("\n⚠️ 调仓建议")
            lines.append("-" * 60)
            lines.append(f"{'代码':<8} {'名称':<12} {'当前':<8} {'目标':<8} {'调整':<8} {'止损'}")
            lines.append("-" * 60)
            for item in summary.rebalance_items[:10]:
                adj_sign = "+" if item["adjustment"] >= 0 else ""
                lines.append(
                    f"{item['code']:<8} {item['name']:<12} "
                    f"{item['current_weight']*100:>6.1f}% {item['target_weight']*100:>6.1f}% "
                    f"{adj_sign}{item['adjustment']*100:>5.1f}% {item['stop_loss_action']}"
                )

        lines.append("\n" + "=" * 80)
        return "\n".join(lines)
