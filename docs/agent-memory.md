# Agent Project Memory (`stock-signal`)

> 本文件记录本项目的结构化偏好、环境事实与协作约定。每条均带核验日期与权威源，变更时须同步更新对应配置文件。

## 1. 用户投研与内容偏好
- **核心能力圈**：75% 核心底仓（短融/5Y国债、沪深300、红利低波、低溢价标普500 QDII）+ 25% 月频 10M 均线卫星 + 黄金/QDII 套利（`source_of_truth`: `config/target_portfolio.json`，`last_verified_at`: `2026-12-27`）。
- **文章信源偏好与规则前置经典书单模式**：当前阶段表 1（进修轨）采取**规则前置 + 高分经典书籍策略拆解模式**——优先从权威书单 `config/classic_books.json`（12 本聚焦指数基金/债券/资产配置/周期与风控通识的名著，每本经真实核验满足 `豆瓣 >= 8.0` 或 `Goodreads >= 4.0` 且具备 `>= 10 年` 跨牛熊实证）挑选未拆解章节模块，必须给出可执行 `executable_rules` 并经 11 大主流指数本土实证检验；与后台 L0 持仓风控轨物理隔离，法定格式文件（基金合同/托管协议/招募说明书）与 L0 官方公告绝不进入表 1 阅读收件箱（`source_of_truth`: `config/classic_books.json` & `.agents/skills/daily-research-scout/SKILL.md`，`last_verified_at`: `2026-12-30`）。
- **11 大中港美主流指数横评发现基准池**：Stage 2 反方实测与简报可视化内置 `MAINSTREAM_BENCHMARK_POOL`（A 股 7 只：`510300` 沪深300 / `512890` 红利低波 / `159915` 创业板指 / `588000` 科创50 / `510500` 中证500 / `512100` 中证1000 / `563300` 中证2000；港股 2 只：`159920` 恒生指数 / `513180` 恒生科技；美股 2 只：`513500` 标普500 / `513100` 纳指100），100% 经 `SettlementSeriesProvider(adjust="hfq")` 取数，用于同规则横向评估策略适配度、自动发现未持仓/非卫星池高适配候选指数，并严格标注短样本月数绝不插值（`source_of_truth`: `research_loop/brief_charts.py`，`last_verified_at`: `2026-12-30`）。
- **上游发现与下游核验分工（路径 1）**：上游文章全网发现、高信噪筛选与中文结构化精读采用路径 1（Workspace Skill `.agents/skills/daily-research-scout/SKILL.md` + 安全桥接器 `scripts/scout_ingest_to_feishu.py`，强制经写防火墙写入飞书表 1，严禁裸调 `lark-cli` 绕过）；下游定量事实核验（Stage 2）、行动提案/监测（Stage 3~4）与结算复盘进化（Stage 5 / SRS）由 `research_loop/` 确定性程序承接（`source_of_truth`: `scripts/scout_ingest_to_feishu.py`，`last_verified_at`: `2026-12-27`）。
- **LLM 策略与原生脱敏红队**：MVP/V1/V2 默认纯确定性零外部 LLM Key 运行；Stage 2 红队已原生支持 `AGENT_NATIVE_REDTEAM`（Antigravity 内置模型直接输出结构化脱敏红队审校，支持单步 JSON 传入与 `--attach-redteam` 两步真数据注入，无需配置外部 LLM Key；未传入时向后兼容回退为 `LLM_DISABLED_BY_CONFIG`，`source_of_truth`: `research_loop/stage2_verify.py` & `scripts/scout_ingest_to_feishu.py`，`last_verified_at`: `2026-12-30`）。本机 `~/.zshrc` 已配阿里云百炼 `DASHSCOPE_API_KEY`（未写入仓库），未来如需无人值守自动精读翻译可启用百炼或 Google AI Studio 官方 `GEMINI_API_KEY`（不可尝试绕过消费端 Gemini App 网页鉴权）。
- **递归进化质量闭环（20 年双层实证 + 分周期/滚动 5Y + `brief_linter` 8 项代码硬门禁）**：策略/配置类简报采用双层实证架构——主层为 20 年全收益指数层（`idxtr:*`，锚 `idxtr:cn_bond` 中证全债全收益，覆盖 2004-12~2026-12 完整穿越 2008 全球危机、5 大宏观周期切片与 205 个滚动 5Y 年化窗口，每只指数明确披露 `return_basis`/币种/R-003 发布日），对照层为 12.25 年实盘 ETF 落地摩擦层（锚 `etf:511010`，晚上市 ETF 隔离在 `SHORT_SAMPLE_WARN` 补充窗）；所有组合 100% 透明披露「真固收 + 纯权益 + 商品/黄金 = 100%」与单标的精确权重，效率前沿严格拆开纯股票（不含黄金）与含黄金多资产；每次交付前必须通过 `research_loop/brief_linter.py`（`LINT-01`~`LINT-08`，`--strict-lint` 8/8 PASS）+ 四联 PNG 视觉核验 + 独立挑刺审校（`source_of_truth`: `data_access/market/long_horizon_indices.py` & `research_loop/brief_linter.py` & `research_loop/brief_charts.py` & `.agents/rules/stock-signal-guardrails.md`，`last_verified_at`: `2027-01-01`）。

## 2. 仓库拓扑与敏感文件边界
- **分支约定**：本地开发分支为 `main`，GitHub 远端默认分支（GHA `schedule` 生效分支）为 `origin/master`（通过隔离 worktree cherry-pick 同步，严禁 `--force`）。
- **云端定时调度状态**：`research-loop.yml` 云端 `schedule` 定时触发当前已暂停（待上游 AI 发现/精读链路定型后再恢复），保留 `workflow_dispatch` 手动触发（`source_of_truth`: `.github/workflows/research-loop.yml`，`last_verified_at`: `2026-12-27`）。
- **严禁提交的本地文件**：`.env`、`data/weread_cookie.json`、`data/weread_session.json`（含真实 `wr_skey`/`wr_rt` Cookie）、`config/holdings.json`（真实持仓）。
- **网络约束**：本机代理下东财 `push2his.eastmoney.com` 间歇不可达（fail-closed 返回 `DATA_UNAVAILABLE`）；云端 Ubuntu GHA 无微信读书 Cookie（`weread_hulu` 优雅降级）。

## 3. 飞书三表工作台约定
- Base Token：`FI9kbXZO2aGXnOs3b0ccdkfYnmg`（`source_of_truth`: `config/decision_sync.json`）。
- 表 1 `articles`（`tblpqvJgbNn6OHYD`）：`待分诊收件箱` 视图优先依赖 `核心主张`/`可保留的证据`/`反例与局限`/`改判条件`/`下一步核查` 等展示列；新建行仅填充空单元格，严禁覆写已有人工内容与人类列（`R0分诊动作`/`评估进度`/`我的初判`/`我的结论`/`AI 参考评读`）。
- 表 3 `rules`（`tblhPjPdxhNUYt2g`）：脚本仅可创建 `审批与生命周期="草案待审"` 的候选补丁；人工审批为 `已注入生效` / `升维为代码校验` 后经 `--sync-guardrails` 只读导出至 `cache_data/active_guardrails.json`。已于 `2027-01-01` 经写防火墙幂等提交 2 条基于 22 年全收益实证的规则草案（均为 `草案待审`）：`R-011 真固收痛感锚定、黄金独立分桶与高波赛道禁入核心再平衡`（`reczz28sZf4jsvd6`）与 `R-012 高溢价美股QDII低溢价海外分散备选与观察期禁追高预案`（`reczz28sZf7IHgMK`）；同时 `LINT-05` 已固化多资产框架 TL;DR 适用范围校验（禁单只高波 ETF 冒充主标的）与结论块决策含义（So What）门禁。
