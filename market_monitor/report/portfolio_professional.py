#!/usr/bin/env python3
"""
专业版ETF持仓分析报告生成器

精简版专业报告，包含：
- 持仓概览与信号分布
- 持仓明细（知行信号、技术指标、盈亏）
- 板块分布
- 操作建议
- 风险提示

使用方法：
    python3 -m market_monitor.report.portfolio_professional
"""

import sys
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

# 加载 .env 文件（确保 CODEBUDDY_API_KEY 等变量可用）
def _load_env():
    env_path = PROJECT_ROOT / '.env'
    if not os.path.exists(env_path):
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
    except ImportError:
        with open(env_path, 'r') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, _, value = line.partition('=')
                    key, value = key.strip(), value.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = value
_load_env()

import json
import subprocess
import re
import numpy as np
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

import pandas as pd
import warnings
warnings.filterwarnings('ignore')

from market_monitor.report.feishu_doc_blocks import (
    build_doc_blocks,
    build_simple_table,
    make_heading_block,
    make_rich_text_block,
    make_sep_block,
    make_text_block,
    parse_html_table,
    parse_inline_text,
)
from market_monitor.report.portfolio_analysis import analyze_etf, calculate_technical
from market_monitor.report.portfolio_format import PortfolioFormatMixin
from market_monitor.report.portfolio_valuation import PortfolioValuationMixin
from market_monitor.report.portfolio_sections import PortfolioSectionsMixin
from market_monitor.report.portfolio_position_blocks import PortfolioPositionBlocksMixin
from market_monitor.report.portfolio_publish import PortfolioPublishMixin
from market_monitor.report.portfolio_data import get_etf_nav, get_index_data, get_realtime_price


# 仓位管理模块
from market_monitor.analysis.position_manager import PositionManager, Market

# 估值数据源
from data_access.market.valuation import fetch_market_valuation
from data_access.market.hk_valuation import fetch_hk_valuation
from data_access.market.hk_tech_valuation import fetch_hk_tech_valuation
from data_access.market.shiller_api import fetch_us_cape_valuation

# 统一ETF映射（从唯一数据源导入）
from market_monitor.etf_index_mapping import (
    lookup_by_etf_code as _lookup_etf, is_unsupported_index,
)

# 知行趋势线（唯一指标计算源）— 替代本文件中所有重复计算
from market_monitor.analysis.zhixing import compute_all_indicators as _compute_indicators
from market_monitor.analysis.zhixing import get_trend_status as _get_trend_status
from market_monitor.analysis.zhixing import comprehensive_score as _comprehensive_score

# ── 数据获取 ──────────────────────────────────────────────────────────────────





# ── 信号兼容映射（三级→五级） ─────────────────────────────────────────────────
# 旧的 STRONG/WATCH/DANGER 统一到五级信号体系
_SIGNAL_COMPAT = {"STRONG": "BUY", "WATCH": "HOLD_BULL", "DANGER": "HOLD_BEAR"}







class ProfessionalETFReportGenerator(PortfolioFormatMixin, PortfolioValuationMixin, PortfolioSectionsMixin, PortfolioPositionBlocksMixin, PortfolioPublishMixin):
    """专业版ETF持仓分析报告生成器"""

    # 仓位展示样式常量
    PM_STYLE_COMPACT = "compact"    # 简洁总览
    PM_STYLE_MARKET = "market"      # 市场明细
    PM_STYLE_ACTION = "action"      # 行动聚焦（默认）

    def __init__(self, results: List[Dict], pm_style: str = None, enable_selection: bool = False):
        self.results = results
        beijing_tz = timezone(timedelta(hours=8))
        self.now = datetime.now(beijing_tz)
        self.report_time = self.now.strftime("%Y-%m-%d %H:%M")
        self.report_date = self.now.strftime("%Y-%m-%d")
        # 仓位展示样式，默认使用行动聚焦
        self.pm_style = pm_style or self.PM_STYLE_ACTION
        # 是否启用选股推荐模块
        self.enable_selection = enable_selection
        self._selection_cache = None  # 缓存选股结果，避免重复计算













    
    



    def generate(self, llm_text: str = None) -> str:
        """生成完整报告"""
        self._llm_text = llm_text  # 缓存供子方法使用
        total = len(self.results)
        avg_score = sum(r.get('pattern_score', 0) for r in self.results) / total if total else 0

        buy_list = [r for r in self.results if r.get('signal') == 'BUY']
        bull_list = [r for r in self.results if r.get('signal') == 'HOLD_BULL']
        neutral_list = [r for r in self.results if r.get('signal') == 'HOLD_NEUTRAL']
        bear_list = [r for r in self.results if r.get('signal') == 'HOLD_BEAR']

        buy_count, bull_count, neutral_count, bear_count = len(buy_list), len(bull_list), len(neutral_list), len(bear_list)
        buy_pct = buy_count / total * 100 if total else 0
        bull_pct = bull_count / total * 100 if total else 0
        neutral_pct = neutral_count / total * 100 if total else 0
        bear_pct = bear_count / total * 100 if total else 0

        # 计算整体盈亏
        total_profit = sum(r.get('profit_pct', 0) for r in self.results) / total if total else 0
        
        # 权重
        total_weight = sum(r.get('weight', 0) for r in self.results)
        
        # 整体评估（v2：描述性，不再显示 -12/100 这种无意义的数字）
        status = "整体偏弱" if bear_count > buy_count else "整体偏强" if buy_count > bear_count else "分化明显"
        
        # 反转信号统计
        reversal_etfs = [r for r in self.results if r.get('reversal_score', 0) >= 10]
        if reversal_etfs:
            reversal_names = "、".join([r.get('etf_name', '') for r in reversal_etfs[:3]])
            reversal_note = f"；{len(reversal_etfs)}只ETF出现底部信号（{reversal_names}）"
        else:
            reversal_note = ""

        # 计算总盈亏
        total_market_value = sum(r.get('market_value', 0) for r in self.results)
        complete = bool(self.results) and all(r.get('market_value', 0) > 0 for r in self.results)
        total_cost_value = sum(r.get('cost_value', 0) for r in self.results)
        total_profit_value = total_market_value - total_cost_value
        total_profit_pct = (total_profit_value / total_cost_value * 100) if total_cost_value > 0 else 0

        # 持仓明细表格 - 按市值降序排列
        sorted_results = sorted(self.results, key=lambda x: x.get('market_value', 0), reverse=True)
        position_rows = ""
        for r in sorted_results:
            sig = r.get('signal', '')
            sig_emoji = {"BUY": "🟢", "HOLD_BULL": "🟡", "HOLD_NEUTRAL": "⚪", "HOLD_BEAR": "🔴", "SELL": "🛑"}.get(sig, "⚪")
            
            zx_emoji, zx_desc = self._zx_signal(r)
            rsi_str, rsi_status = self._rsi_status(r.get('rsi14', 50))
            kdj_str, kdj_status = self._kdj_status(r)
            macd_str, macd_status = self._macd_status(r)
            pos_desc, pos_str = self._pos_status(r.get('price_pos_60d', 50))
            
            profit_pct = r.get('profit_pct', 0)
            action = self._get_action(r)
            
            # 格式化盈亏：仅显示比例
            profit_str = ("🟢 " if profit_pct >= 0 else "🔴 ") + f"{profit_pct:+.2f}%"
            
            # 评估摘要（v2：描述性替代数字评分）
            summary_text = r.get('summary', '')
            if not summary_text:
                score = r.get('pattern_score', 0)
                summary_text = f"评分{score:.0f}" if score > 0 else f"评分{score:.0f}"
            
            weight_text = (f"{r['market_value']/total_market_value:.1%}"
                           if complete else "待核对")
            position_rows += f"""<tr>
  <td>{r.get('etf_code', '')}</td>
  <td>{self._escape(r.get('etf_name', ''))}</td>
  <td>{weight_text}</td>
  <td>{profit_str}</td>
  <td>{zx_emoji}</td>
  <td>{self._escape(summary_text[:35])}</td>
  <td>{rsi_str}</td>
  <td>{kdj_str}</td>
  <td>{action}</td>
</tr>"""

        # 风险评估
        risk_items = []
        if bear_count > total // 2:
            risk_items.append(f"多数标的处于空头信号（{bear_count}只，{bear_pct:.0f}%）")
        if reversal_etfs:
            risk_items.append(f"底部信号标的：{len(reversal_etfs)}只（关注反转机会）")
        if any(r.get('rsi14', 0) > 70 for r in self.results):
            risk_items.append("部分标的RSI超买，注意回调风险")
        if any(r.get('rsi14', 0) < 30 for r in self.results):
            risk_items.append("部分标的超卖，存在反弹机会")
        
        risk_content = "；".join(risk_items) if risk_items else "风险整体可控"

        # 操作建议（含具体动作）
        advice_items = []
        for r in sorted_results:
            name = r.get('etf_name', r.get('index_name', '')[:15])
            action = self._get_action(r)
            sig = r.get('signal', '')
            sig_emoji = {"BUY": "🟢", "HOLD_BULL": "🟡", "HOLD_NEUTRAL": "⚪", "HOLD_BEAR": "🔴", "SELL": "🛑"}.get(sig, "⚪")
            advice_items.append(f"{sig_emoji} {name}：{action}")
        
        advice_content = "<ul>" + "".join([f"<li>{item}</li>" for item in advice_items]) + "</ul>" if advice_items else "<p>暂无明确操作建议</p>"

        # 仓位管理建议
        pm_result = self._calculate_position_manager()
        pm_block = self._build_pm_xml_block(pm_result, style=self.pm_style)

        # 选股推荐（可选）
        selection_section = self._generate_selection_section()

        # 生成XML — 5章精简结构
        xml = f"""<title>ETF持仓分析报告 {self.report_date}</title>

<h1>一、持仓概览</h1>

<table>
  <thead><tr><th>指标</th><th>数值</th></tr></thead>
  <tbody>
    <tr><td>持仓数量</td><td>{total} 只ETF</td></tr>
    <tr><td>整体盈亏</td><td>{self._fmt_profit(total_profit_pct)}</td></tr>
    <tr><td>持仓集中度</td><td>{self._concentration()}</td></tr>
  </tbody>
</table>

<h1>二、持仓明细</h1>
<table>
  <thead><tr>
    <th>代码</th>
    <th>名称</th>
    <th>市值占比</th>
    <th>盈亏</th>
    <th>信号</th>
    <th>评估</th>
    <th>RSI</th>
    <th>KDJ</th>
    <th>建议</th>
  </tr></thead>
  <tbody>{position_rows}</tbody>
</table>

<h1>三、短期信号与仓位参考</h1>
<p>{status}{reversal_note}</p>

<h2>信号分布</h2>
<table>
  <thead><tr><th>信号</th><th>数量</th><th>占比</th></tr></thead>
  <tbody>
    <tr><td>🟢 金叉买入</td><td>{buy_count} 只</td><td>{buy_pct:.0f}%</td></tr>
    <tr><td>🟡 多头持有</td><td>{bull_count} 只</td><td>{bull_pct:.0f}%</td></tr>
    <tr><td>⚪ 中性观望</td><td>{neutral_count} 只</td><td>{neutral_pct:.0f}%</td></tr>
    <tr><td>🔴 空头持有</td><td>{bear_count} 只</td><td>{bear_pct:.0f}%</td></tr>
  </tbody>
</table>

<h2>操作建议</h2>
{advice_content}

<h2>风险提示</h2>
<p>{risk_content}</p>
{pm_block}

{selection_section}

<callout emoji="⚠️" background-color="light-yellow" border-color="yellow">
  <p>本报告仅供参考，不构成投资建议。市场有风险，投资需谨慎。</p>
</callout>

<h1>五、AI 解读</h1>
<p>{self._escape(self._llm_text) if self._llm_text else "（未启用 AI 解读，使用 --llm 参数启用）"}</p>

<p>报告时间：{self.report_time} 北京时间</p>"""

        # 异步保存快照到 SQLite（不阻塞报告生成）
        try:
            from market_monitor.portfolio_db import get_db
            db = get_db()
            db.save_snapshot(self.report_date, self.results)
        except Exception:
            pass

        return xml


    

    # ── Block 构建方法 ────────────────────────────────────────────────────────
    
    
    
    

    
    
    




def main():
    import argparse
    
    parser = argparse.ArgumentParser(description="ETF持仓专业分析报告")
    parser.add_argument("--feishu", "-f", action="store_true", help="发送飞书消息")
    parser.add_argument("--positions", "-p", default="market_monitor/positions.json", help="持仓文件路径")
    parser.add_argument("--selection", "-S", action="store_true", 
                        help="启用选股推荐模块（嵌入选股候选到持仓报告中）")
    parser.add_argument("--llm", "-l", action="store_true",
                        help="启用 LLM 自然语言解读（需 CODEBUDDY_API_KEY）")
    parser.add_argument("--pm-style", "-s", 
                        choices=["compact", "market", "action", "all"],
                        default="action",
                        help="仓位展示样式: compact=简洁总览, market=市场明细, action=行动聚焦(默认), all=全部样式")
    parser.add_argument("--check", action="store_true", help="仅检查依赖和本地配置")
    args = parser.parse_args()

    if args.check:
        positions_path = Path(args.positions)
        if not positions_path.is_absolute():
            positions_path = PROJECT_ROOT / positions_path
        required = (
            positions_path,
            PROJECT_ROOT / "config" / "position_config.json",
            PROJECT_ROOT / "config" / "signal_weights.json",
            PROJECT_ROOT / "market_monitor" / "data" / "etf_index_mapping.csv",
        )
        missing = [
            str(path.relative_to(PROJECT_ROOT)) if path.is_relative_to(PROJECT_ROOT) else str(path)
            for path in required
            if not path.exists()
        ]
        if missing:
            raise RuntimeError(f"缺少运行文件: {', '.join(missing)}")
        print("portfolio_professional check passed")
        return

    print(f"\n{'='*60}")
    print(f"📊 ETF持仓专业分析报告")
    print(f"{'='*60}\n")

    # 加载持仓
    positions_path = args.positions
    if os.path.exists(positions_path):
        with open(positions_path, 'r', encoding='utf-8') as f:
            positions = json.load(f)
        print(f"📂 加载持仓: {len(positions)} 只\n")
    else:
        print(f"❌ 持仓文件不存在: {positions_path}")
        return

    # 获取ETF代码列表（从统一映射模块查询）
    etf_codes = [p.get('code', '') for p in positions if _lookup_etf(p.get('code', ''))]
    
    # 获取ETF实时价格（data_access.market.realtime）
    print("📡 获取ETF实时价格...")
    realtime_prices = get_realtime_price(etf_codes)
    print(f"   获取到 {len(realtime_prices)} 只ETF的实时价格\n")

    # 分析每只ETF
    results = []
    for p in positions:
        code = p.get('code', '')
        name = p.get('name', '')

        mapping = _lookup_etf(code)
        if mapping:
            result = analyze_etf(
                etf_code=code,
                etf_name=name or mapping['name'],
                index_code=mapping['xa_code'],
                index_name=mapping['index_name'],
            )
            if result:
                # 合并持仓信息
                result['shares'] = p.get('shares', 0)
                result['cost_price'] = p.get('cost_price', 0)
                
                # 优先使用实时价格
                realtime_price = realtime_prices.get(code, 0)
                cost = result['cost_price']
                
                if realtime_price > 0:
                    result['current_price'] = realtime_price
                    result['price_source'] = '实时'
                else:
                    print(f"  [警告] {code} 无法获取实时价格")
                    continue
                
                current = result['current_price']
                
                # 计算市值和盈亏
                result['market_value'] = current * result['shares']  # 实时市值
                result['cost_value'] = cost * result['shares']  # 成本市值
                result['profit_pct'] = ((current - cost) / cost * 100) if cost > 0 else 0  # 盈亏比例
                result['profit_value'] = result['market_value'] - result['cost_value']  # 盈亏金额
                
                # 获取累计净值作为参考（不参与市值与盈亏计算）
                print(f"  [{code}] {mapping['name']}")
                print(f"         实时价: {current:.3f}, 成本: {cost:.3f}, 市值: {result['market_value']:.0f}元")
                print(f"         盈亏: {result['profit_pct']:+.2f}% ({result['profit_value']:+.0f}元)")

                nav, nav_date = get_etf_nav(code)
                if nav > 0:
                    result['nav'] = nav
                    result['nav_date'] = nav_date
                    result['nav_type'] = 'cumulative'
                    print(f"         累计净值: {nav:.4f} ({nav_date})")

                results.append(result)

    print(f"\n✅ 分析完成: {len(results)} 只ETF\n")

    if not results:
        print("❌ 无有效分析结果")
        return

    # 根据参数确定仓位展示样式
    pm_style = args.pm_style if args.pm_style != "all" else ProfessionalETFReportGenerator.PM_STYLE_ACTION

    # 生成专业版报告
    generator = ProfessionalETFReportGenerator(results, pm_style=pm_style, enable_selection=args.selection)
    
    # 如果选择 all 样式，生成多个版本的报告
    if args.pm_style == "all":
        styles = {
            "compact": "简洁总览版",
            "market": "市场明细版",
            "action": "行动聚焦版"
        }
        print(f"\n📋 仓位展示样式选择: 全部样式 (3个版本)")
        print("=" * 60)
        
        for style_name, style_desc in styles.items():
            print(f"\n【{style_desc}】")
            pm_result = generator._calculate_position_manager()
            if pm_result and "error" not in pm_result:
                # XML版
                xml_block = generator._build_pm_xml_block(pm_result, style=style_name)
                print(xml_block)
                print("-" * 40)
                # 飞书版
                feishu_block = generator._build_pm_feishu_block(pm_result, style=style_name)
                print(feishu_block)
            print()
        print("=" * 60)
        print("💡 请选择一个样式，使用 -s <style> 参数生成正式报告")
        print("   例如: python3 -m market_monitor.report.portfolio_professional -s action")
        return
    
    # LLM 解读（先于文档创建，以便嵌入报告）
    llm_text = None
    if args.llm and results:
        print("\n💡 生成 LLM 自然语言解读...")
        from market_monitor.report.llm_interpreter import generate_interpretation
        llm_text = generate_interpretation(results, date=generator.report_date)
        if llm_text:
            print(f"   ✅ LLM 解读生成成功 ({len(llm_text)} 字符)")
        else:
            print("  ⚠ LLM 解读生成失败")

    doc_id, doc_url = generator.create_doc()

    if doc_url:
        print(f"\n📄 专业版报告已创建: {doc_url}")
    else:
        print("\n⚠ 文档创建失败，以下是报告内容预览:")
        print("-" * 60)
        print(generator.generate()[:2000])
        print("-" * 60)

    # 发送飞书消息
    if args.feishu:
        print()
        generator.send_to_feishu(doc_url)

    print(f"\n{'='*60}\n")


if __name__ == "__main__":
    main()
