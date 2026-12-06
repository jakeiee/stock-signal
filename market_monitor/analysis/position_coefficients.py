"""仓位管理的系数查询与信号读取（估值分档、止损动作、活跃市值信号）。

从 PositionManager 拆出的 mixin，方法仍通过 self 协作。
"""

from market_monitor.analysis.position_defaults import CONFIG_FILE_PATH
from market_monitor.analysis.position_types import ValuationLevel
from typing import Optional
from typing import Tuple
import os


class PositionCoefficientsMixin:
    def print_coefficients(self) -> None:
        """
        打印当前生效的仓位系数配置
        """
        config = self.get_config_coefficients()

        print("\n" + "=" * 60)
        print("📊 仓位系数配置")
        print("=" * 60)

        # 估值系数
        if "valuation_coefficients" in config:
            print("\n📈 估值系数（基于估值百分位）:")
            print("-" * 50)
            for level, data in config["valuation_coefficients"].items():
                coef = data.get("coefficient", 1.0)
                action = data.get("action", "")
                if "threshold_max" in data:
                    threshold = f"<{data['threshold_max']}%"
                else:
                    threshold = f">{data.get('threshold_min', 0)}%"
                print(f"  {level:>15} | 系数: {coef:.2f} | {threshold:>8} | {action}")

        # 趋势系数
        if "trend_coefficients" in config:
            print("\n📉 趋势系数（基于知行信号）:")
            print("-" * 50)
            for trend, data in config["trend_coefficients"].items():
                coef = data.get("coefficient", 1.0)
                cond = data.get("condition", "")
                print(f"  {trend:>10} | 系数: {coef:.2f} | {cond}")

        # 活跃市值系数（仅A股）
        if "market_configs" in config and "a_stock" in config["market_configs"]:
            a_stock = config["market_configs"]["a_stock"]
            if "active_market_cap_coefficients" in a_stock:
                print("\n💹 活跃市值系数（A股专用）:")
                print("-" * 50)
                for signal, data in a_stock["active_market_cap_coefficients"].items():
                    coef = data.get("coefficient", 1.0)
                    desc = data.get("description", "")
                    print(f"  {signal:>10} | 系数: {coef:.2f} | {desc}")

        # 止损规则
        if "stop_loss_rules" in config:
            print("\n🛑 止损规则:")
            print("-" * 50)
            for level, data in config["stop_loss_rules"].items():
                threshold = data.get("loss_threshold", 0) * 100
                action = data.get("action", "")
                desc = data.get("description", "")
                print(f"  {level:>10} | 亏损>{threshold:>5.1f}% | {action:>8} | {desc}")

        # 定投补仓规则
        if "dollar_cost_averaging" in config:
            print("\n💰 定投补仓规则:")
            print("-" * 50)
            for level, data in config["dollar_cost_averaging"].items():
                threshold = data.get("loss_threshold", 0) * 100
                add_scale = data.get("add_scale", 0) * 100
                desc = data.get("description", "")
                print(f"  亏损>{threshold:>5.1f}% → 加仓{add_scale:>5.0f}% | {desc}")

        print("\n" + "=" * 60)
        print(f"配置文件路径: {CONFIG_FILE_PATH}")
        print("=" * 60 + "\n")

    def get_valuation_level(self, percentile: float) -> ValuationLevel:
        """
        根据估值百分位获取估值水平

        Args:
            percentile: 估值百分位 (0-100)

        Returns:
            估值水平枚举
        """
        if percentile < 20:
            return ValuationLevel.EXTREMELY_LOW
        elif percentile < 40:
            return ValuationLevel.LOW
        elif percentile < 60:
            return ValuationLevel.FAIR
        elif percentile < 80:
            return ValuationLevel.HIGH
        else:
            return ValuationLevel.EXTREMELY_HIGH

    def get_stop_loss_action(self, loss_pct: float) -> Tuple[str, float]:
        """
        根据亏损比例获取止损动作

        Args:
            loss_pct: 亏损比例（负数表示盈利）

        Returns:
            (动作描述, 加仓比例)
        """
        for rule in self.stop_loss_rules:
            if loss_pct <= -rule.loss_pct:
                return rule.action, rule.position_scale
        return "hold", 0.0

    def get_latest_active_market_cap_signal(self, csv_path: str) -> Tuple[str, Optional[str], Optional[float]]:
        """
        从CSV文件获取最新活跃市值信号（同步市场监控逻辑）

        入场/持有/离场周期判断逻辑：
        - chg_pct >= 4.0%：入场信号
        - chg_pct <= -2.3%：离场信号
        - 上一个明显信号为入场 → 多头区间(bullish)
        - 上一个明显信号为离场 → 空头区间(bearish)

        Args:
            csv_path: CSV文件路径

        Returns:
            (zone_type, active_cap, chg_pct): 区间类型、最新市值、涨跌幅
                zone_type: bullish/neutral/bearish
                active_cap: 最新的active_cap值（亿元）
                chg_pct: 涨跌幅百分比
        """
        try:
            import pandas as pd
            if not os.path.exists(csv_path):
                return "neutral", None, None
            
            df = pd.read_csv(csv_path)
            if df.empty or len(df) < 2:
                return "neutral", None, None
            
            latest = df.iloc[-1]
            prev = df.iloc[-2]
            
            # 计算涨跌幅
            chg_pct = float(latest["chg_pct"]) if latest.get("chg_pct") is not None else None
            active_cap = float(latest["active_cap"]) if latest.get("active_cap") is not None else None
            
            # 查找最近一个明显信号（入场 >=4% 或 离场 <=-2.3%）
            last_clear_signal = None
            for idx in range(len(df) - 1, -1, -1):
                row = df.iloc[idx]
                cap_chg = float(row["chg_pct"]) if row.get("chg_pct") is not None else None
                if cap_chg is None:
                    continue
                if cap_chg >= 4.0:
                    last_clear_signal = "entry"
                    break
                elif cap_chg <= -2.3:
                    last_clear_signal = "exit"
                    break
            
            # 判断当前区间类型
            if last_clear_signal == "entry":
                zone_type = "bullish"  # 多头区间
            elif last_clear_signal == "exit":
                zone_type = "bearish"  # 空头区间
            else:
                zone_type = "neutral"  # 无明显信号
            
            return zone_type, active_cap, chg_pct
                
        except Exception:
            return "neutral", None, None
