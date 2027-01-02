# Agent Project Memory (`stock-signal`)

> 本文件记录本项目的结构化偏好、环境事实与协作约定。每条均带核验日期与权威源，变更时须同步更新对应配置文件。

## 1. 用户投研与内容偏好
- **核心能力圈与双书合一行动蓝图**：75% 核心底仓（45% 真固收按 `CN10Y` 三档久期阶梯管理 + 30% 永续宽基核心，美股 QDII 高溢价时停泊短融 `511360` 并评估低溢价欧日备选 `513030`/`513520`）+ 25% 月频 10M 均线卫星（高波深熊如 `513180` 仅限卫星轨）+ 独立可选商品/黄金分桶（`518880`，上限 `0%–10%` 严禁挤占真固收或混入纯权益）；实盘观察期（`2026-12-27` 至 `2027-01-31`）保持锁定，期满后按 Step 1 → Step 2 → Step 3 路线图分步执行（`source_of_truth`: `config/target_portfolio.json` `blueprint_revision=dual-book-v1.1-2027-01-02`，`last_verified_at`: `2027-01-02`）。
- **文章信源偏好与规则前置经典书单模式**：当前阶段表 1（进修轨）采取**规则前置 + 高分经典书籍策略拆解模式**——优先从权威书单 `config/classic_books.json`（12 本聚焦指数基金/债券/资产配置/周期与风控通识的名著，每本经真实核验满足 `豆瓣 >= 8.0` 或 `Goodreads >= 4.0` 且具备 `>= 10 年` 跨牛熊实证）挑选未拆解章节模块，必须给出可执行 `executable_rules` 并经主流指数本土实证检验；与后台 L0 持仓风控轨物理隔离，法定格式文件（基金合同/托管协议/招募说明书）与 L0 官方公告绝不进入表 1 阅读收件箱（`source_of_truth`: `config/classic_books.json` & `.agents/skills/daily-research-scout/SKILL.md`，`last_verified_at`: `2026-12-30`）。
- **11 大中港美主流指数横评发现基准池**：Stage 2 反方实测与简报可视化内置 `MAINSTREAM_BENCHMARK_POOL`（A 股 7 只：`510300` 沪深300 / `512890` 红利低波 / `159915` 创业板指 / `588000` 科创50 / `510500` 中证500 / `512100` 中证1000 / `563300` 中证2000；港股 2 只：`159920` 恒生指数 / `513180` 恒生科技；美股 2 只：`513500` 标普500 / `513100` 纳指100），100% 经 `SettlementSeriesProvider(adjust="hfq")` 取数，用于同规则横向评估策略适配度、自动发现未持仓/非卫星池高适配候选指数，并严格标注短样本月数绝不插值（`source_of_truth`: `research_loop/brief_charts.py`，`last_verified_at`: `2026-12-30`）。
- **上游发现与下游核验分工（路径 1）**：上游文章全网发现、高信噪筛选与中文结构化精读采用路径 1（Workspace Skill `.agents/skills/daily-research-scout/SKILL.md` + 安全桥接器 `scripts/scout_ingest_to_feishu.py`，强制经写防火墙写入飞书表 1，严禁裸调 `lark-cli` 绕过）；下游定量事实核验（Stage 2）、行动提案/监测（Stage 3–4）与结算复盘进化（Stage 5 / SRS）由 `research_loop/` 确定性程序承接（`source_of_truth`: `scripts/scout_ingest_to_feishu.py`，`last_verified_at`: `2026-12-27`）。
- **LLM 策略与原生脱敏红队**：MVP/V1/V2 默认纯确定性零外部 LLM Key 运行；Stage 2 红队已原生支持 `AGENT_NATIVE_REDTEAM`（Antigravity 内置模型直接输出结构化脱敏红队审校，支持单步 JSON 传入与 `--attach-redteam` 两步真数据注入，无需配置外部 LLM Key；未传入时向后兼容回退为 `LLM_DISABLED_BY_CONFIG`，`source_of_truth`: `research_loop/stage2_verify.py` & `scripts/scout_ingest_to_feishu.py`，`last_verified_at`: `2026-12-30`）。本机 `~/.zshrc` 已配阿里云百炼 `DASHSCOPE_API_KEY`（未写入仓库），未来如需无人值守自动精读翻译可启用百炼或 Google AI Studio 官方 `GEMINI_API_KEY`（不可尝试绕过消费端 Gemini App 网页鉴权）。
- **递归进化质量闭环（统一母本基准 + 6 槽位跨书总纲 + `brief_linter` 10 项硬门禁 + Step 6 闭环）**：
  - **跨书共用实证母本基准**：`config/target_portfolio.json` 新增 `empirical_benchmark_anchor`（5 大跨市场纯权益 `510300`/`512890`/`513500`/`513030`/`513520` + 独立黄金 `518880` 参考 `5%`/上限 `0%–10%` + 人民币真固收阶梯 `511360`/`511010`/`511260` 禁 `511090` + `SLOT-1` 至 `SLOT-6` 定义），由 `research_loop/brief_charts.py` `_load_empirical_benchmark_anchor()` 动态加载（离线缺失回退内置常量）。
  - **6 槽位投资总纲与 12 本书台账闭环**：`docs/investment-playbook.md` 连通 `SLOT-1` 至 `SLOT-6` 总图、5 大可复用实证原型映射与已拆书台账；`config/classic_books.json` 全部 12 本书已标注 `target_slots` 与 `recommended_study_mode`，其中 2 本（《有效资产管理》`reczz28rpcL0ywTd` → `R-011`/`R-012`、《债券市场分析与策略》`reczz28sZyZh0ia8` → `R-013`）已正式回写 `status="completed"` 与结构化闭环元数据，并由 `research_loop/playbook_sync.py`（联动 `scripts/check_agent_governance.py` `GOV-06`）强制机检零漂移。
  - **多模式双层实证与债券专属 `mode=bond_duration`**：资产配置采用 20+ 年全收益指数层（`idxtr:*`）+ 12.25 年 ETF 摩擦层；债券类路由至 4 层实证引擎（久期凸性/曲线 4 形态 + 24 年中债 `H11001`/`H11006` + 母本 55% 跨市场核心权益下替换 45% 固收含独立 5% 黄金对照 + 22 年中美债跨币种实证）。
  - **10/10 机检门禁与 Step 6 收口**：每次交付前须通过 `research_loop/brief_linter.py` 全套 **10 项硬门禁（`LINT-01` 至 `LINT-10`）**（新增 `LINT-10` 校验第 5 节末尾「④ 体系合流决策卡」的槽位映射、四选一明确结论定档、跨书护栏关系与回写清单），并严格执行 `.agents/skills/daily-research-scout/SKILL.md` 新增 **Step 6 跨书闭环**、4 联 PNG 视觉核验与独立挑刺审校（`source_of_truth`: `research_loop/brief_linter.py` & `research_loop/playbook_sync.py` & `docs/investment-playbook.md` & `config/classic_books.json`，`last_verified_at`: `2027-01-02`）。

## 2. 仓库拓扑与敏感文件边界
- **分支约定**：本地开发分支为 `main`，GitHub 远端默认分支（GHA `schedule` 生效分支）为 `origin/master`（通过隔离 worktree cherry-pick 同步，严禁 `--force`）。
- **云端定时调度状态**：`research-loop.yml` 云端 `schedule` 定时触发当前已暂停（待上游 AI 发现/精读链路定型后再恢复），保留 `workflow_dispatch` 手动触发（`source_of_truth`: `.github/workflows/research-loop.yml`，`last_verified_at`: `2026-12-27`）。
- **严禁提交的本地文件**：`.env`、`data/weread_cookie.json`、`data/weread_session.json`（含真实 `wr_skey`/`wr_rt` Cookie）、`config/holdings.json`（真实持仓）。
- **网络约束**：本机代理下东财 `push2his.eastmoney.com` 间歇不可达（fail-closed 返回 `DATA_UNAVAILABLE`）；云端 Ubuntu GHA 无微信读书 Cookie（`weread_hulu` 优雅降级）。

## 3. 飞书三表工作台约定
- Base Token：`FI9kbXZO2aGXnOs3b0ccdkfYnmg`（`source_of_truth`: `config/decision_sync.json`）。
- 表 1 `articles`（`tblpqvJgbNn6OHYD`）：`待分诊收件箱` 视图优先依赖 `核心主张`/`可保留的证据`/`反例与局限`/`改判条件`/`下一步核查` 等展示列；新建行仅填充空单元格，严禁覆写已有人工内容与人类列（`R0分诊动作`/`评估进度`/`我的初判`/`我的结论`/`AI 参考评读`）。
- 表 3 `rules`（`tblhPjPdxhNUYt2g`）：脚本仅可经 `DecisionSyncService` 写防火墙创建 `审批与生命周期="草案待审"` 的候选补丁；人工审批为 `已注入生效` / `升维为代码校验` 后经 `--sync-guardrails` 只读导出至 `cache_data/active_guardrails.json`。当前表 3 共 **13/13 条规则全部已注入生效**（`source_of_truth`: `cache_data/active_guardrails.json`，`last_verified_at`: `2027-01-02`）：
  - `R-001` 至 `R-010`（既有基础实证护栏）、`R-011`（`reczz28sZf4jsvd6`）与 `R-012`（`reczz28sZf7IHgMK`，《有效资产管理》沉淀）；
  - `R-013 真固收CN10Y分档久期阶梯与超长债/美债QDII禁入压舱石铁律`（`reczz28snh830xeW`，《债券市场：分析与策略》沉淀）已由人工审批为 `已注入生效` 并同步写入 `cache_data/active_guardrails.json`（`active_count=13`）。
