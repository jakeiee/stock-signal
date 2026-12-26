"""飞书报告门面。

按职责拆分到 feishu_format / feishu_kpi / feishu_cards /
feishu_portfolio / feishu_send，此处统一导出，调用方导入方式不变。
"""
import requests
import os
from typing import Optional
from ..config import FEISHU_WEBHOOK
from data_access.market.trendonify import fetch_trendonify_valuation
from .valuation_image import generate_valuation_image
from .global_valuation_card import fetch_enhanced_global_valuation

from market_monitor.report.feishu_format import (
    _chg_str,
    _collect_risks,
    _collect_watchlist,
    _fmt,
    _score_icon,
    _score_to_position,
)
from market_monitor.report.feishu_kpi import (
    LLM_INTERPRETER_AVAILABLE,
    parse_cpi_ppi_interpretation,
    parse_gdp_interpretation,
    parse_income_interpretation,
    parse_pmi_interpretation,
    _cap_kpi_block,
    _cap_summary,
    _convert_enhanced_to_img_format,
    _fun_kpi_block,
    _fun_summary,
    _get_cap_data,
    _glb_kpi_block,
    _glb_summary,
    _policy_kpi_block,
)
from market_monitor.report.feishu_cards import (
    _position_card_text,
    _selector_card_text,
    build_card,
    build_cards,
    build_position_card,
    build_selector_card,
    build_summary_card,
)
from market_monitor.report.feishu_portfolio import (
    _portfolio_etf_card_text,
    build_portfolio_etf_card,
    generate_portfolio_etf_md,
)
from market_monitor.report.feishu_send import (
    send,
    send_cards,
    send_portfolio_etf_md,
)


"""
飞书机器人推送（market_monitor）。

卡片结构（与 Markdown 日报对齐，三段式）：
  ① 交易决策区：综合结论 + 建议仓位 + 主要风险点 + 近期关注
  ② 四维度快览：各维度得分 + 标签 + 一句话摘要 + 关键指标
  ③ 指标详情：资金面 / 基本面 / 政策面 / 全球市场

数据逻辑复用 md_report 中的辅助函数，格式转为飞书 lark_md。

解读解析：支持 LLM 自动解析（通义千问）和规则解析双轨模式。
  - LLM_ENABLED=True 且 API 可用时：使用通义千问解析官方解读
  - LLM 不可用时：回退到规则解析
"""

