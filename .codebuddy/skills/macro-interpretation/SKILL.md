---
name: macro-interpretation
version: 1.0.0
description: "宏观数据官方解读获取与结构化提炼。当用户需要 CPI/PPI、PMI、GDP、居民收入的官方解读、原因分析、趋势判断，或需要把统计局/央行官网解读文章整理成结构化要点时触发。本技能替代项目中已删除的 stats_interpretation_fetcher 与 *_interpretation.py 抓取模块。"
---

# 宏观数据官方解读

本技能用于获取并结构化官方宏观解读，替代项目中已删除的网页抓取模块。

## 为什么改成 skill

原实现 `data_access/market/stats_interpretation_fetcher.py` 与四个
`*_interpretation.py` 模块存在以下问题，2026-12-06 核查后已删除：

- **抓取已完全失效**：统计局解读列表页与详情页全部返回 404，
  `update_cpi_ppi_cache()` 实测返回 `无法获取最新页面`。
- **解析结果被污染**：`data/cpi_ppi_interpretation.csv` 中 title 字段
  混入页面导航文本（`EN\n搜索\n首页\n机构\n新闻...`），key_points 为
  正则截断的残缺片段。
- **正则解析不可维护**：页面结构一变即静默产出错误内容，且无校验。

解读属于**非结构化文本**，本质不适合作为数据层指标。改为 skill 后由
Agent 按需实时获取与提炼，不落库、不参与信号计算，避免污染数据链路。

## 数据来源

| 指标 | 官方解读入口 |
|---|---|
| CPI/PPI | https://www.stats.gov.cn/sj/sjjd/ |
| PMI | https://www.stats.gov.cn/sj/zxfb/ |
| GDP | https://www.stats.gov.cn/sj/sjjd/ |
| 居民收入 | https://www.stats.gov.cn/sj/sjjd/ |
| 货币政策 | http://www.pbc.gov.cn/ |

## 使用流程

1. **确认数据期**：先明确用户要哪一期（如「2026 年 11 月 CPI」）。
2. **获取解读原文**：用 WebFetch 抓取上述入口，定位当期解读文章。
   优先使用统计局官网；官网不可达时可用权威财经媒体转载，但必须注明来源。
3. **提炼结构化要点**，按以下字段输出：

```text
指标：CPI/PPI（或 PMI / GDP / 居民收入）
数据期：2026-11
发布日期：2026-12-09
核心数据：CPI 同比 +0.7%，环比 0.0%；PPI 同比 +5.7%
官方解读：<一句话概括官方给出的原因>
关键要点：
  - <要点1>
  - <要点2>
来源：<URL>
```

4. **交叉校验**：解读中提到的数值应与项目结构化数据一致。
   项目内权威数值来源：
   - CPI/PPI/PMI：`data_access/market/fundamental_supply_demand.py`
   - GDP：`data_access/market/fundamental_gdp.py`
   - 居民收入：`data_access/market/fundamental_income.py`
   - M1/M2：`data_access/market/fundamental_liquidity.py`

   若解读数值与结构化数据不一致，**以结构化数据为准**，并明确指出差异。

## 硬性约束

- **不得把解读文本写入 `data/` 或 `cache_data/`**：解读是文本素材，
  不是可回测的数据序列。
- **不得用解读内容参与信号计算或评分**：信号只用结构化数值。
- **必须标注来源与日期**：无来源的解读不得输出。
- **抓取失败时明确说明**：不得凭记忆编造解读内容。
- 统计局官网可能间歇性返回 403/404，此时说明情况并询问是否改用
  权威媒体转载，不要静默降级。

## 与项目数据层的边界

本技能**不替代**结构化数据源。分工如下：

| 需求 | 使用 |
|---|---|
| CPI/PPI/PMI/GDP/收入的**数值** | `data_access/market/fundamental_*.py` |
| 这些指标的**官方原因解读** | 本技能 |
| 报告中的**一句话解读** | 本技能提炼后，由报告模块渲染 |

若将来需要在报告中自动附带解读，应由报告层在生成时调用本技能，
而不是把解读重新塞回 `data_access` 变成数据源。
