"""持仓报告的实时估值抓取、仓位管理计算与指数代码补全。

从 ProfessionalETFReportGenerator 拆出的 mixin，方法仍通过 self 协作。
"""
from data_access.market.hk_tech_valuation import fetch_hk_tech_valuation
from data_access.market.hk_valuation import fetch_hk_valuation
from data_access.market.shiller_api import fetch_us_cape_valuation
from data_access.market.valuation import fetch_market_valuation
from market_monitor.analysis.position_manager import Market
from market_monitor.analysis.position_manager import PositionManager
from typing import Optional
import os
import subprocess


class PortfolioValuationMixin:
    def _fetch_realtime_valuations(self) -> dict:
        """
        实时获取各市场估值百分位。

        Returns:
            {
                "a_stock": {"percentile": float, "source": str, "error": str|None},
                "hk_stock": {"percentile": float, "source": str, "error": str|None},
                "us_stock": {"percentile": float, "source": str, "error": str|None},
            }
        """
        results = {}

        # 1. A股估值 - 万得全A PE/PB百分位
        print("  [仓位管理] 查询A股估值...")
        try:
            a_data = fetch_market_valuation()
            if a_data.get("error") or not a_data.get("data"):
                results["a_stock"] = {"percentile": None, "source": "N/A", "error": a_data.get("error", "无数据")}
            else:
                data = a_data["data"]
                # 综合PE和PB百分位（PE权重更高）
                pe_pct = data.get("pe_pct") or 50.0
                pb_pct = data.get("pb_pct") or 50.0
                # 如果只有PE百分位，PB百分位缺失，则使用PE百分位
                if data.get("pe_pct") is not None and data.get("pb_pct") is not None:
                    composite_pct = pe_pct * 0.6 + pb_pct * 0.4
                else:
                    composite_pct = pe_pct or 50.0
                results["a_stock"] = {
                    "percentile": composite_pct,
                    "source": f"万得全A (PE={data.get('pe')}, PB={data.get('pb')})",
                    "error": None,
                }
                print(f"           A股: PE百分位={data.get('pe_pct')}%, PB百分位={data.get('pb_pct')}%, 综合={composite_pct:.1f}%")
        except Exception as e:
            results["a_stock"] = {"percentile": None, "source": "N/A", "error": str(e)}
            print(f"           A股估值获取失败: {e}")

        # 2. 港股估值 - 恒生科技指数
        print("  [仓位管理] 查询港股估值...")
        try:
            hk_data = fetch_hk_tech_valuation()
            if hk_data.get("error") or not hk_data.get("pe"):
                # 降级到恒生指数
                hk_data = fetch_hk_valuation()
                if hk_data.get("error") or not hk_data.get("pe"):
                    results["hk_stock"] = {"percentile": None, "source": "N/A", "error": "获取失败"}
                else:
                    pct = hk_data.get("pct_10y") or 50.0
                    results["hk_stock"] = {
                        "percentile": pct,
                        "source": f"恒生指数 (PE={hk_data.get('pe')}, 10年分位={pct}%)",
                        "error": None,
                    }
                    print(f"           港股: PE={hk_data.get('pe')}, 10年分位={pct}%")
            else:
                # 使用恒生科技指数
                pe_pct = hk_data.get("pe_percentile") * 100 if hk_data.get("pe_percentile") else 50.0
                pb_pct = hk_data.get("pb_percentile") * 100 if hk_data.get("pb_percentile") else 50.0
                # 综合PE和PB百分位
                composite_pct = pe_pct * 0.6 + pb_pct * 0.4
                results["hk_stock"] = {
                    "percentile": composite_pct,
                    "source": f"恒生科技 (PE={hk_data.get('pe')}, PB={hk_data.get('pb')}, 综合={composite_pct:.1f}%)",
                    "error": None,
                }
                print(f"           港股: 恒生科技 PE={hk_data.get('pe')}, PE分位={pe_pct:.1f}%, PB分位={pb_pct:.1f}%, 综合={composite_pct:.1f}%")
        except Exception as e:
            results["hk_stock"] = {"percentile": None, "source": "N/A", "error": str(e)}
            print(f"           港股估值获取失败: {e}")

        # 3. 美股估值 - S&P 500 CAPE
        print("  [仓位管理] 查询美股估值...")
        try:
            us_data = fetch_us_cape_valuation()
            if us_data.get("error") or not us_data.get("cape"):
                results["us_stock"] = {"percentile": None, "source": "N/A", "error": us_data.get("error", "获取失败")}
            else:
                pct = us_data.get("cape_10y_pct") or 50.0
                results["us_stock"] = {
                    "percentile": pct,
                    "source": f"标普500 CAPE (CAPE={us_data.get('cape')}, 10年分位={pct}%)",
                    "error": None,
                }
                print(f"           美股: CAPE={us_data.get('cape')}, 10年分位={pct}%")
        except Exception as e:
            results["us_stock"] = {"percentile": None, "source": "N/A", "error": str(e)}
            print(f"           美股估值获取失败: {e}")

        return results

    def _calculate_position_manager(self) -> dict:
        """
        计算仓位管理建议（结果缓存，避免报告+卡片重复3次API调用）。

        Returns:
            包含详细系数计算的仓位管理结果
        """
        if hasattr(self, '_pm_cached'):
            return self._pm_cached
        
        if not self.results:
            return {"error": "无持仓数据"}

        try:
            pm = PositionManager()

            # 从持仓数据中推断市场分布
            # 港股相关ETF：513180(恒生科技), 159202(恒生互联网), 159217(港股创新药)
            # A股相关ETF：159852(软件), 159869(游戏), 562500(机器人)
            # 香港证券ETF：513090 归入港股
            hk_etfs = {"513180", "159202", "159217", "513090"}
            a_etfs = {"159852", "159869", "562500"}

            # 优先使用 market_value 字段，否则用 shares * cost_price 估算
            # 注意：持仓数据中 code 字段可能在 analyze_etf 后变成 etf_code
            hk_value = 0
            a_value = 0
            us_value = 0
            for r in self.results:
                code = r.get('code') or r.get('etf_code', '')
                if r.get('market_value'):
                    mv = r['market_value']
                else:
                    # 估算市值
                    shares = r.get('shares', 0)
                    current_price = r.get('current_price') or r.get('price', 0)
                    mv = shares * current_price
                
                if code in hk_etfs:
                    hk_value += mv
                elif code in a_etfs:
                    a_value += mv
            
            total_value = hk_value + a_value + us_value

            # 当前各市场实际仓位比例
            current_hk_ratio = hk_value / total_value if total_value else 0
            current_a_ratio = a_value / total_value if total_value else 0
            current_us_ratio = us_value / total_value if total_value else 0
            current_cash_ratio = 0  # 假设无现金，若有需单独计算

            # 根据持仓分布估算趋势信号
            buy_count = sum(1 for r in self.results if r.get('signal') == 'BUY')
            bull_count = sum(1 for r in self.results if r.get('signal') == 'HOLD_BULL')
            bear_count = sum(1 for r in self.results if r.get('signal') == 'HOLD_BEAR')

            # 整体趋势判断
            if bear_count >= len(self.results) * 0.6:
                overall_trend = "bearish"
            elif buy_count >= len(self.results) * 0.4:
                overall_trend = "bullish"
            else:
                overall_trend = "neutral"

            # 实时获取各市场估值百分位
            print("\n📊 实时估值查询:")
            valuation_data = self._fetch_realtime_valuations()

            # 构建估值字典（使用默认值50%作为兜底）
            default_val = 50.0
            valuations = {
                Market.A_STOCK: valuation_data.get("a_stock", {}).get("percentile") or default_val,
                Market.HK_STOCK: valuation_data.get("hk_stock", {}).get("percentile") or default_val,
                Market.US_STOCK: valuation_data.get("us_stock", {}).get("percentile") or default_val,
            }

            # 趋势方向
            from market_monitor.analysis.position_manager import TrendDirection
            trends = {
                Market.A_STOCK: TrendDirection.NEUTRAL,
                Market.HK_STOCK: TrendDirection(overall_trend) if overall_trend != "neutral" else TrendDirection.NEUTRAL,
                Market.US_STOCK: TrendDirection.NEUTRAL,
            }

            active_signals = {
                Market.A_STOCK: "neutral",
            }

            result = pm.get_market_allocation(valuations, trends, active_signals)

            # 添加估值数据来源信息
            result["valuation_sources"] = {
                "a_stock": valuation_data.get("a_stock", {}),
                "hk_stock": valuation_data.get("hk_stock", {}),
                "us_stock": valuation_data.get("us_stock", {}),
            }
            
            # 添加当前持仓对比信息
            market_alloc = result.get("market_allocations", {})

            # 实际持仓比例映射（基于市场ID）
            current_weights_map = {
                Market.A_STOCK.value: current_a_ratio,
                Market.HK_STOCK.value: current_hk_ratio,
                Market.US_STOCK.value: current_us_ratio,
            }

            # 计算当前市值对应的目标市值
            for market_id, data in market_alloc.items():
                # base_weight 显示实际持仓比例
                actual_weight = current_weights_map.get(market_id, 0)
                data["base_weight"] = actual_weight
                data["current_weight"] = actual_weight

                # 计算调整方向和金额
                target_w = data.get("target_weight", 0)
                current_w = data.get("current_weight", 0)
                data["weight_diff"] = target_w - current_w

                # 调整方向
                if data["weight_diff"] > 0.02:
                    data["action"] = "增配"
                elif data["weight_diff"] < -0.02:
                    data["action"] = "减配"
                else:
                    data["action"] = "持稳"
            
            # 添加额外信息
            result["analysis"] = {
                "total_value": total_value,
                "hk_value": hk_value,
                "a_value": a_value,
                "current_hk_ratio": current_hk_ratio,
                "current_a_ratio": current_a_ratio,
                "current_us_ratio": current_us_ratio,
                "signal_distribution": {
                    "buy": buy_count,
                    "bull": bull_count,
                    "bear": bear_count,
                },
                "overall_trend": overall_trend,
            }
            
            self._pm_cached = result
            return result
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._pm_cached = {"error": str(e)}
            return {"error": str(e)}

    @classmethod
    def _llm_find_xa_code(cls, index_name: str) -> Optional[str]:
        """用 LLM 推断 xalpha 指数代码（缓存结果避免重复调用）"""
        if not hasattr(cls, '_xa_llm_cache'):
            cls._xa_llm_cache = {}
        if index_name in cls._xa_llm_cache:
            return cls._xa_llm_cache[index_name]
        
        prompt = f"""你是xalpha库的专家。已知xalpha支持以下代码格式：
- ZZ+数字 = 中证指数（如 ZZ930601=中证软件, ZZ000922=中证红利）
- SZ+数字 = 深证指数（如 SZ399673=创业板50）
- SH+数字 = 上证指数（如 SH000688=科创50）
- GZ+数字 = 国证指数（如 GZ987018=恒生医疗保健）
- HK+字母 = 港股指数（如 HKHSTECH=恒生科技, HKHSIII=恒生互联网）
- ZZH+数字 = 中证定制（如 ZZH30590=中证机器人）

请推断指数"{index_name}"的xalpha代码。只回复代码，如果无法确定回复UNKNOWN。"""
        try:
            result = subprocess.run(
                ["codebuddy", "--permission-mode", "bypassPermissions", "-p", prompt],
                capture_output=True, text=True, timeout=15,
                env={k: v for k, v in os.environ.items() if k != 'CODEBUDDY_API_KEY'}
            )
            code = result.stdout.strip().split('\n')[0].strip()
            if code and code != 'UNKNOWN' and len(code) > 3:
                cls._xa_llm_cache[index_name] = code
                print(f"    🤖 LLM 推断: {index_name} → {code}")
                return code
        except Exception:
            pass
        cls._xa_llm_cache[index_name] = None
        return None

