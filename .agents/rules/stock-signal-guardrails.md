---
description: stock-signal 架构分层、飞书双模防火墙、CI 洁净检出、用户视角验收、简报 10 项机检与跨书闭环治理硬红线
---

# stock-signal 工程与交付红线

## 1. 分层与数据契约红线
- `data_access/` 严禁反向导入任何业务包（`market_monitor`/`dividend_monitor`/`signals`/`decision_ops`/`backtesting`/`research_loop`）；业务包严禁直连三方行情客户端（`akshare`/`tushare`/`baostock`/`xalpha`/`WindPy`）。
- `data_access/` 下每个新增模块必须在 `tests/test_data_access_contracts.py` 明确登记为 `MIGRATED_MODULES`（对外 `fetch_*`/`get_*` 必标 `-> DataResult`）或 `INFRASTRUCTURE_MODULES`。
- 所有 SQLite 连接必须使用 `@contextmanager` 或 `contextlib.closing` 确保关闭，杜绝 Python 3.13 `ResourceWarning`。
- **检测命令**：`PYTHONPATH=. .venv/bin/python -W error::ResourceWarning -m unittest tests.test_architecture_boundaries tests.test_data_access_contracts`

## 2. 飞书多维表格双模与写权限防火墙红线
- 修改任何飞书 Bitable 写入逻辑前，必须先实查目标表的真实字段 `type` 与单选/多选精确字面量（例如表 3 `审批与生命周期` 为 `草案待审`/`已注入生效`/`升维为代码校验`，非 `待评审`/`已生效`）。
- 必须同时兼容 `LarkCliAdapter` 与 `OpenApiAdapter`：`type=15`（Url）在 OpenAPI 下必须传 `{"link", "text"}`；`type=18/21`（关联列）在 OpenAPI 下传 `["recXXX"]`、在 `lark-cli` 下传 `[{"id": "recXXX"}]`。
- 严禁绕过 `DecisionSyncService` 写防火墙；任何人类列与表 3 `已注入生效` 状态物理不可写，已有非空人工内容禁止覆写。
- **检测命令**：`PYTHONPATH=. .venv/bin/python -m unittest tests.test_decision_ops` 且 `PYTHONPATH=. .venv/bin/python scripts/sync_feishu_decisions.py --check`

## 3. 安全提交与 CI 洁净检出红线
- 严禁使用 `git add -A` / `git add .`；严禁提交含真实凭证/私密数据的文件（`.env`、`data/weread_cookie.json`、`data/weread_session.json`、`config/holdings.json`、`*.zip`、`*.docx`、`var/`、`cache_data/`、`outputs/`）。
- 推送前必须在 `git archive HEAD` 洁净目录中验证单测与 `--check`，不得把本地未跟踪或 `.gitignore` 文件当作云端必填项。
- **检测命令**：`git diff --cached` 零密钥/Cookie/`/Users/` 绝对路径 + `git archive HEAD` 洁净单测全绿。

## 4. 用户视角体验与信噪比验收红线（闭环交付门禁）
- 凡涉及写入飞书视图、日报/摘要卡或研究报告的功能，验收**不得只看 `exit 0`**，必须以最终用户视角抽检目标视图最近 3 条真实记录：
  1. 关键展示列（如 `核心主张`、`可保留的证据`、`反例与局限`、原文链接）非空且无裸 URL/导语垃圾；
  2. 内容信噪比符合用户偏好（如法定基金合同/托管协议不得混入策略干货阅读收件箱）。
- 任何用户纠偏触发后，必须同步补齐回归单测并将新约束沉淀回规则或配置。

## 5. 投研简报递归进化机检门禁（`brief_linter` 10 项硬约束）
- 凡生成或刷新 Stage 2 投研核验简报（尤其是经典书单拆解、多资产配置与债券久期 `mode=bond_duration` 策略类简报），必须通过确定性机检 `research_loop.brief_linter.lint_research_brief` 全 10 项门禁（`LINT-01`~`LINT-10`）：
  1. `LINT-01`：必须含非空 `executable_rules`，且清晰隔离原书原始规则与本土化实盘约束（不得偷梁换柱）；
  2. `LINT-02`：主策略回测窗口须 `>= 120` 个月（10 年，落实 R-007；长周期跨牛熊主层优先用 20 年全收益指数 `idxtr:*` 穿越 2008 危机，12+ 年实盘 ETF 层默认固收锚用 `etf:511010`，债券长周期采用中国债市全收益层），严禁被晚上市 ETF（如 `511360`/`513180`/`512890`）静默截断；晚上市标的须隔离在补充短样本窗并显式标 `SHORT_SAMPLE_WARN`；
  3. `LINT-03`：策略类简报（再平衡/均线/配置/风险平价/债券久期）`counterfactual_study.mode` 禁止退化为 `asset_compare` 单资产表（须切至 `rebalance_portfolio`、`trend_10m` 或 `bond_duration`）；
  4. `LINT-04`：配置/再平衡/债券久期类简报正文必须展示明确的内部权重分配与痛感线/效率前沿/久期凸性回本年数参数由来；
  5. `LINT-05`：读者体验与零冗余（无独立重复 R-002 章节、`SpecV1` 折叠在 `<details>` 内、摘要无裸 URL、多资产框架 TL;DR 禁单只高波标的冒充主标的、各节结论块含明确决策含义、原生红队禁现 `LLM_DISABLED_BY_CONFIG`、PNG 对比图实存非空且需视觉核验无遮挡乱码）；
  6. `LINT-06`：数据溯源完整性（`DATA_UNAVAILABLE` 严禁填 0）；
  7. `LINT-07`：组合大类与内部权重 100% 明示（每条实测组合必须显式声明 `真固收 X% + 纯权益 Y% + 商品/黄金 Z% = 100%` 与单标的精确权重），效率前沿严格拆开「纯股票（不含黄金）」与「含黄金多资产」，严禁把含黄金组合标成“100%权益”或“6大跨市场核心”；
  8. `LINT-08`：分宏观/债熊周期切片（`regime_breakdown_rows`）+ 滚动 5Y (60M) 年化分布（`rolling_5y_stats`：中位数/25%~75%分位/最差5年/正收益胜率）门禁，禁止仅给单一点对点 CAGR；
  9. `LINT-09`：Markdown 删除线排版与债券话题隔离门禁（正文与表行在代码块外同段落禁现 `>= 2` 个成对 ASCII `~` 防止 GFM 误渲染删除线；债券主题 `mode=bond_duration` / `topic=债券` 简报严禁出现“纯股票 5 市场”“原书胆小鬼”“懒人四资产”等权益前沿串台词，且严禁被 `513500`/`513100` 权益 QDII 溢价误触发 R-002 VETO）；
  10. `LINT-10`：跨书体系合流与明确结论定档门禁（正文第 5 节末尾必含「④ 体系合流决策卡」，命中合法槽位 `SLOT-1` 至 `SLOT-6`、明确四选一结论定档 `A-`/`B-`/`C-`/`D-`、标注跨书/护栏关系并列清闭环回写清单）。
- **检测命令**：`PYTHONPATH=. .venv/bin/python scripts/scout_ingest_to_feishu.py --attach-redteam /tmp/today_redteam.json --strict-lint --json`（10/10 PASS 方可交付）且新发现的缺陷必须沉淀为代码门禁与单测。

## 6. 跨书闭环与规则一致性门禁
- 跨书共用实证母本基准以 `config/target_portfolio.json`（`empirical_benchmark_anchor`）为单一事实来源，书单状态与闭环元数据沉淀于 `config/classic_books.json`，6 槽位投资总纲与台账沉淀于 `docs/investment-playbook.md`，结构化项目事实沉淀于 `docs/agent-memory.md`。
- 每次拆书收口或变更简报门禁后，必须保证规则文档与 `research_loop/brief_linter.py`（`LINT-01`~`LINT-10`）零漂移，且通过 `research_loop/playbook_sync.py` 跨书闭环一致性机检。
- **检测命令**：`PYTHONPATH=. .venv/bin/python -m research_loop.playbook_sync --check --json` 且 `PYTHONPATH=. .venv/bin/python -W error::ResourceWarning -m unittest tests.test_research_loop`
