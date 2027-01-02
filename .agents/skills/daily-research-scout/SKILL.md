---
name: daily-research-scout
description: 规则前置经典书单拆解与每日投研精选：优先从高分经典投资名著（config/classic_books.json）拆解跨牛熊周期的指数基金/债券策略与风控通识，经 11 大中港美主流指数本土实证横评，并通过安全桥接脚本经写权限防火墙入库飞书表 1 及自动触发下游 Stage 2 定量核验。
---

# 规则前置·高分经典书籍策略拆解与安全入库 SOP（路径 1）

> 架构分工：**AI 负责规则前置的高分经典书籍章节策略拆解、反方红队压力测试与高质量中文结构化精读**；**确定性程序（`scripts/scout_ingest_to_feishu.py` + `research_loop/`）负责黑名单兜底、三层去重、飞书写权限防火墙、11 大中港美主流指数横评与 Stage 2~5 定量核验闭环**。

## 适用场景
- 用户要求“按规则前置模式从经典书单拆解指数基金/债券/资产配置策略并做 11 大指数实证入飞书表 1”
- 例行投研进修、特定经典章节策略量化拆解（红利低波、宽基估值、债券久期、股债再平衡、趋势跟踪、QDII 折溢价、行为纪律等）

---

## Step 0：规则前置硬约束（动工前逐条核对，违背即一票否决）

1. **高评分经典书籍硬门禁（当前阶段书籍优先）**：
   - 当前阶段**只从高评分经典书籍拆解**策略与通识框架，必须满足 **`豆瓣 >= 8.0` 或 `Goodreads >= 4.0`**；
   - 优先从权威书单 [`config/classic_books.json`](../../config/classic_books.json) 中挑选 `status != "completed"` 的未拆解 `testable_modules`（单次拆解 1~2 个可量化模块，做深做透，宁缺毋滥）；
   - 严禁未经评分核验随意收录低分畅销书、热点口水文、情绪预测帖或短期业绩榜单。
2. **跨牛熊实证门槛（前置落实 R-005 / R-007）**：
   - 所拆策略或通识必须具备 **`>= 10 年` 且跨 `>= 2 轮` 完整牛熊周期**的实证基础；
   - 严禁将单一牛市（<3 年）或新编制指数回测包装成通用规律（前置落实 R-003 / R-005 / R-007）。
3. **规则可执行 + 11 大主流指数本土实证检验**：
   - 每篇拆解**必须**产出不看原书也能照做的 `executable_rules`（含明确触发条件、执行时点、仓位/避险归宿）；
   - 必须经 Stage 2 `research_loop/brief_charts.py` 的 **11 大中港美主流指数发现基准池**（`MAINSTREAM_BENCHMARK_POOL`：A 股 7 只 `510300/512890/159915/588000/510500/512100/563300` + 港股 2 只 `159920/513180` + 美股 2 只 `513500/513100`，100% 经 `SettlementSeriesProvider(adjust="hfq")`）做本土实证横评，如实区分高度适配、防守适配、不适配与样本偏短，自动提炼未持仓/非卫星池候选适配指数。
4. **双轨物理隔离（进修轨 vs 持仓风控轨）**：
   - **表 1 书籍策略进修轨**：仅收纳经规则前置门控的高分经典书籍策略拆解与跨周期配置框架，用于升级方法论与发现更优候选标的；
   - **后台 L0 持仓风控轨**：基金法定公告、实时估值分位、QDII 溢价与 10M 趋势告警归属后台风控监测链（`stage4_drift` / 监控脚本），**严禁把 L0 行政公告或碎片行情噪音混入表 1 阅读收件箱**。

---

## 6 步闭环 SOP

### 第 1 步：经典书单选题、原型路由与避重（锚定 `config/classic_books.json` 与 `docs/investment-playbook.md`）
1. **优先读取权威书单与 6 槽位总纲**：读取 [`config/classic_books.json`](../../config/classic_books.json) 与 [`docs/investment-playbook.md`](../../docs/investment-playbook.md)，确认目标书籍满足 `豆瓣 >= 8.0` 或 `Goodreads >= 4.0` 且 `min_cycle_years >= 10`，优先挑选 `status != "completed"` 的未拆解 `testable_modules`，并核对本书对应的 `target_slots`（`SLOT-1` 至 `SLOT-6`）与 `recommended_study_mode`。
2. **锚定统一实证母本基准与 5 大可复用原型**（见 `config/target_portfolio.json` `empirical_benchmark_anchor`）：
   - **共用母本基准**：5 大跨市场纯权益（`510300` 沪深300 / `512890` 红利低波 / `513500` 标普500 / `513030` 德国DAX / `513520` 日经225）+ 独立商品/黄金分桶（`518880`，参考 `5%`、区间 `0%–10%`）+ 人民币真固收阶梯池（`511360` 短融 / `511010` 5Y 国债 / `511260` 10Y 国债，严禁 `511090` 30Y 国债与美债 QDII 混入压舱石）。
   - **5 大可复用实证原型映射**（不再为一本书单写一套引擎）：
     - `rebalance_portfolio`（已上线）：大类股债配置/痛感线/效率前沿/再平衡（如《有效资产管理》《股市长线法宝》《资产配置手册》《漫步华尔街》《机构投资的创新之路》）；
     - `bond_duration`（已上线）：债券久期/凸性/曲线 4 形态/固收替换/中美债跨币种实证（如《债券市场分析与策略》）；
     - `trend_10m`（已上线）：月频 10M 均线趋势止损与左尾截断（如《反脆弱》）；
     - `valuation_timing`（规划中）：5Y 滚动 PB/PE2/ERP 估值分批买卖与周期钟摆（如《周期》《聪明的投资者》《指数基金投资指南》《投资最重要的事》）；
     - `cost_drag_audit`（规划中）：博格收益分解与费率/折溢价/红利税复利侵蚀审计（如《投资的常识》）。
   - **横向发现基准**：11 大中港美主流指数（`MAINSTREAM_BENCHMARK_POOL`），用于检验书本策略在中/港/美不同市场与风格上的适配边界，打破现持仓信息茧房。
3. **如用户显式要求补充海外经典论文/深度博客**（作为经典书单模块的一手实证补充），仅允许检索具备 10 年+ 实证数据的 Tier A 信源（Elm Wealth、Alpha Architect、Early Retirement Now、Vanguard / Morningstar 实证研究、A Wealth of Common Sense 等），且必须标注与经典书单模块的对应关系。
4. **避开已入表重复条目**：
   - 如本地存在 `var/research_loop.db`，先快速查询最近已入库标题/URL 避重（脚本也会执行 L1 URL / L2 正文 SHA-256 / L3 14 天 SimHash 三层去重兜底）：
     ```bash
     .venv/bin/python -c "import sqlite3; c=sqlite3.connect('var/research_loop.db'); print('\n'.join(f'{r[0]} | {r[1]}' for r in c.execute('SELECT published_at, title FROM articles ORDER BY fetched_at DESC LIMIT 25'))); c.close()"
     ```

### 第 2 步：宁缺毋滥筛选门控（单次 2~4 篇）
1. **一票否决（严禁入选）**：
   - 法定格式与行政公告：基金合同、托管协议、招募说明书、基金产品资料概要、发售/上市/资产净值公告、节假日休市安排；
   - 情绪标题党与营销软文：无数据纯情绪口号（“震惊/闭眼抄底/暴涨预警”）、导流加微信/私域群/知识星球/卖课软广；
   - 零信息增量快讯：仅复述当日涨跌幅而无框架、无历史样本、无逻辑推演的口水资讯。
2. **高优入选标准（单次严格精选 2~4 篇，宁缺毋滥）**：
   - 具备清晰实证数据、历史样本区间、可复核口径或深刻且可落地的资产配置/行为纪律洞察；
   - 论点可证伪，与用户 75/25 组合或动态生效护栏库（`cache_data/active_guardrails.json`，当前 `R-001` 至 `R-013`）直接相关（哪怕观点与现持仓相反，只要论证扎实更应入选作为红队视角）。

### 第 3 步：中文结构化精读（输出标准 JSON 数组至 `/tmp/scout_batch.json`）
对筛选出的每篇文章通读原文（英文原文必须高质量中译提炼，保留关键金融指标与样本数字），生成 **JSON 数组**写入 `/tmp/scout_batch.json`。

#### 字段规范
| 字段 | 必填 | 约束与格式 |
| :--- | :--- | :--- |
| `title` | 是 | 中文原文保留清晰标题；**英文文章统一采用 `中文译题（Original Title）`** |
| `author` | 推荐 | 作者、博客名或研究机构（不可留空泛称） |
| `published_at` | 推荐 | 标准化日期 `YYYY-MM-DD` |
| `external_url` | 是 | 真实可访问的 `http://` 或 `https://` 权威出处链接（经典书单拆解填 `config/classic_books.json` 中对应书籍的豆瓣/Goodreads 链接或一手研究原文 URL，严禁编造） |
| `source_key` | 推荐 | 经典书单拆解统一用 `classic_book_study`（外部实证文章用 `ai_scout_<site>`，默认 Tier `A`） |
| `topic` | 是 | **严格命中表 1 13 个合法单选值之一**：`债券` / `基金筛选` / `宽基` / `红利` / `海外投资` / `定投` / `量化` / `港股` / `资产配置` / `黄金` / `市场信号` / `科技` / `其他` |
| `stance` | 推荐 | `BULLISH` \| `BEARISH` \| `NEUTRAL` \| `HEDGE` \| `FRAMEWORK` |
| `horizon` | 推荐 | `SHORT` \| `MEDIUM` \| `LONG` \| `EVERGREEN` |
| `ai_gate_score` | 推荐 | `3.5` ~ `5.0`（保留 1~2 位小数，按实证密度与组合相关性客观打分） |
| `core_thesis` | 是 | 中文核心主张（1~3 句高密度结论，禁止夹带裸 URL 或免责客套语） |
| `executable_rules` | 是（强烈要求） | 字符串数组：提炼原文的**具体可执行操作规则/方法步骤**（哪怕读者没看过原文也能直接看懂并照做，例如“每月末收盘：价格 > 10个月均线 → 持有股票；价格 ≤ 10个月均线 → 切回短融 511360”） |
| `claim_comparisons` | 可选 | 对照数组（每项含 `claim` / `live_data` / `verdict` / `implication`），用于简报第 2 节将原文观点与本组合一手实盘数据逐条核对；不传时由 Stage 2 自动生成 |
| `retained_evidence` | 是 | 中文可保留的证据（硬数字、样本区间、核心论据；桥接脚本会自动确保内嵌 `原文链接: <external_url>`） |
| `counterexamples_limits` | 是 | 中文红队反例与局限（**主动对照 `cache_data/active_guardrails.json` 动态生效护栏（当前 `R-001` 至 `R-013`）**核查口径、样本外推与适用边界） |
| `falsification_condition` | 是 | 中文改判/证伪条件（给出可观测的定量阈值或逻辑失效条件） |
| `next_check` | 是 | 中文下一步核查动作（对照组合目标桶、核查 Stage 2 简报、完成 R0 分诊） |
| `body_excerpt` | 推荐 | 供下游确定性标的映射（`pretag_article`）、护栏冲突检测与 Stage 2 定量核验使用的摘要与硬数字段落（建议显式带上关联 ETF 代码/指标名，如 `510300`、`512890`、`511010`、`513500`、`US10Y`、`CN10Y`、股息率/PE2/CAPE/溢价率/最大回撤） |
| `redteam_review` | 可选（单步模式） | Agent 原生脱敏红队（`AGENT_NATIVE_REDTEAM`）结构化审校对象；支持在 Step 3 单步内联传入，或**优先在 Step 4 拿到 Stage 2 真实定量数据后**用 `--attach-redteam` 两步注入，无需外部 LLM API Key |

#### 原生脱敏红队 `redteam_review` JSON Schema
执行 Agent 须亲自扮演「脱敏红队」（`blind_author=true`，**严禁因作者名/机构背书而放水**），结合 Stage 2 实盘一手数据对论点做反方压力测试：
```json
{
  "model_source": "AGENT_NATIVE_REDTEAM",
  "blind_author": true,
  "confidence_grade": "中高",
  "summary": "一句话脱敏红队结论（直接点破核心边界与是否满足实盘触发条件）",
  "steelman_bear_case": "站在最强反方视角构造严密的反驳论证，挑战原文隐含假设与外推前提",
  "base_rate_check": "结合历史长周期基准率与 Stage 2 实盘数据（PE2/股息率/CN10Y/US10Y/1Y与5Y收益回撤）校准胜率与赔率",
  "blind_spots": [
    "核心盲区与口径陷阱 1（例如回测含幸存者/改规偏差、跨市场币种/利率错配、费用税负漏算）",
    "核心盲区与口径陷阱 2"
  ],
  "spot_check_targets": [
    "一手源抽检靶点 1（可复核的官方指数口径、实盘指标或具体历史极值）",
    "一手源抽检靶点 2"
  ],
  "system_delta": {
    "target_slots": ["SLOT-2"],
    "relation_type": "参数细化",
    "cross_book_relation": "【参数细化】联动现行护栏（R-001 至 R-013）与前置已拆书籍，说明强化/细化/修正/证伪落点",
    "decision_tier": "A-沉淀新规则并更新目标蓝图",
    "related_rules": ["R-008", "R-009", "R-013"],
    "related_books": ["《有效资产管理》"],
    "writeback_checklist": [
      "config/classic_books.json：回写本书 status=completed 与闭环元数据",
      "docs/investment-playbook.md：更新目标槽位与已拆书籍台账",
      "飞书表 3：提交草案待审规则（A/B 级）；config/target_portfolio.json：更新蓝图 diff（A 级）"
    ]
  }
}
```

#### JSON 输出模板（示例）
```json
[
  {
    "title": "用TIPS阶梯与国债久期平衡提升股债组合安全提取率（Can a TIPS Ladder Improve Safe Withdrawal Rates?）",
    "author": "Early Retirement Now",
    "published_at": "2026-12-20",
    "external_url": "https://earlyretirementnow.com/example-tips-duration/",
    "source_key": "ai_scout_web",
    "topic": "资产配置",
    "stance": "HEDGE",
    "horizon": "LONG",
    "ai_gate_score": 4.4,
    "core_thesis": "在美股 CAPE 处于高位区间时，将固收底仓按短中久期国债与通胀保护债券做阶梯化配置，可在不显著牺牲长期复利的前提下降低组合最大回撤并提升安全提取率。",
    "executable_rules": [
      "将固收底仓拆分为短期现金（511360）与中久期国债/通胀保护债（511010）阶梯，避免单一长久期暴露",
      "仅在美股高估值起点且场内 QDII 溢价 <=2% 时维持核心定投，未达标资金停泊短融 511360"
    ],
    "retained_evidence": "1926-2026 年滚动回测显示，60/40 组合中引入 20% 阶梯久期国债（对标 US10Y / 511010）配合低费率标普500（513500），高估值起点下最大回撤由 34.5% 降至 21.8%，安全提取率提升约 0.45%。",
    "counterexamples_limits": "1. 样本以美国百年股债相关性为主，高通胀滞胀期股债同跌会削弱久期保护（对照 R-009）；2. 国内投资者持有标普500 QDII（513500）需额外严控场内溢价 <=2%（超 5% 一票否决，R-002）。",
    "falsification_condition": "若 US10Y 实际利率持续突破上沿且股债 3 年滚动相关性转正超 0.4，或 513500 场内静态溢价 >=5%，则该久期对冲与美股配比假设需重新校准。",
    "next_check": "1. 核对 Stage 2 简报中 513500 QDII 溢价与 US10Y/CN10Y 最新一手点位；2. 对照 75/25 目标底仓短融+5Y国债久期结构完成 R0 分诊。",
    "body_excerpt": "基于 1926-2026 历史数据回测，在标普500（513500）CAPE 32.5、US10Y 收益率波动环境下，结合国债ETF（511010）与短融（511360）构建阶梯固收底仓，最大回撤由 34.5% 收敛至 21.8%，年化提取率提升 0.45%。需警惕通胀冲击与汇率、QDII 溢价率风险。"
  }
]
```

### 第 4 步：安全入库与下游确定性闭环（严禁绕过写防火墙）
> **硬红线**：
> - **严禁裸调 `lark-cli` 或飞书 OpenAPI 直接写表 1**！所有表 1 写入必须经 `scripts/scout_ingest_to_feishu.py` 调用 `DecisionSyncService.upsert_article_record(..., strict=True)` 过写权限防火墙；
> - **严禁触碰任何人类不可写列**：`R0分诊动作`、`分诊完成`、`评估进度`、`评估日期`、`我的初判`、`我的结论`、`AI 参考评读`；
> - 存量非空的人工单元格 100% 保护不覆写。

1. （可选）先干跑预演确认 0 异常（`--dry-run` 严格 0 写飞书表 1 且采用只读临时快照，0 污染生产 `var/research_loop.db`；推荐附带 `--live-qdii` 以在本地 QDII 影子日志缺数或超过 3 天陈旧时自动实时校验 R-002 溢价）：
   ```bash
   PYTHONPATH=. .venv/bin/python scripts/scout_ingest_to_feishu.py --input /tmp/scout_batch.json --dry-run --run-verify --live-qdii --json
   ```
2. 正式安全入表并触发本批新文 Stage 2 定量核验（推荐附带 `--live-qdii`）：
   ```bash
   PYTHONPATH=. .venv/bin/python scripts/scout_ingest_to_feishu.py --input /tmp/scout_batch.json --run-verify --live-qdii --json
   ```
   - 桥接器会自动完成：必填校验 → `gating.py` 法定文件/营销软文黑名单硬拦截 → L1/L2/L3 三层去重 → 落库 `var/research_loop.db` → `stage1_triage` 标的映射与护栏冲突检测 → 保留 Skill 中文 5 列（并确保 `可保留的证据` 含 `原文链接: <url>`）经写防火墙写入飞书表 1 → 仅对本批通过的文章触发 Stage 2 `verify_theses` 产出 `outputs/research_briefs/<article_id>.md`。
3. **两步真数据脱敏红队注入（强烈推荐，零重复写飞书表 1，默认自动生成反方实测数据表与 PNG 对比图）**：
   - 若 Step 3 未内联 `redteam_review`，读取刚生成的 `outputs/research_briefs/<article_id>.md` 中的真实定量核验数据（`latest`、`return_1y`/`5y`、`mdd_1y`/`5y`、PE2/股息率/CN10Y/US10Y、动态生效护栏 `cache_data/active_guardrails.json`（当前 `R-001` 至 `R-013`）结论与 `DATA_UNAVAILABLE` 缺失项）；
   - 由当前 Agent 亲自扮演脱敏红队（`blind_author: true`），输出 `{ "<article_id>": { "executable_rules": [...], "claim_comparisons": [...], "redteam_review": {...} } }`（也可简写为 `{ "<article_id>": { ...redteam_review... } }`）至 `/tmp/today_redteam.json`；
   - 执行两步注入命令刷新本地 `var/research_loop.db`、重渲染 5+1 主线 Markdown 简报，并自动基于 `SettlementSeriesProvider (hfq)` 生成反方历史实测对比图至 `outputs/research_briefs/charts/<article_id>_counterfactual.png`（**绝不重复写入飞书表 1**；强烈建议携带 `--strict-lint` 启动 10 项机检硬门禁；需要跳过画图时可加 `--no-chart`）：
     ```bash
     PYTHONPATH=. .venv/bin/python scripts/scout_ingest_to_feishu.py --attach-redteam /tmp/today_redteam.json --strict-lint --json
     ```
   - 核实简报中已显示 `AGENT_NATIVE_REDTEAM`、无 `LLM_DISABLED_BY_CONFIG`，且对比图清晰可读，随后清理 `/tmp/today_redteam.json`。

### 第 4.5 步：递归进化机检门禁 + 独立挑刺审校（交付前硬卡点）
> **硬红线**：任何简报在向用户汇报前，必须先后通过 **确定性机检（`brief_linter` 10/10 PASS）**、**四联图表肉眼视觉核验** 与 **独立视角挑刺** 三道关口：
1. **确定性 10 项硬门禁机检（`research_loop/brief_linter.py`）**：
   - 运行 `--strict-lint` 或直接调用 `lint_research_brief(brief, md, require_native_redteam=True, require_chart=True)`，必须达到 **10/10 PASS**：
     - `LINT-01`：`executable_rules` 非空且明确区分原书原始规则与中国本土化实盘约束；
     - `LINT-02`：主策略回测窗口 `>= 120` 个月（落实 R-007；20 年跨多轮牛熊主层采用 `idxtr:*` 全收益指数覆盖 2008 危机，12+ 年实盘 ETF 对照层默认固收锚用 `511010`，晚上市 ETF 如 `512890`/`513180`/`513520`/`563300` 严格隔离至补充窗并标 `SHORT_SAMPLE_WARN`，严禁静默截断主窗）；
     - `LINT-03`：策略类简报禁止停留在 `asset_compare` 单资产表；
     - `LINT-04`：配置/再平衡/债券久期类简报正文必须含内部权重分配明细与痛感线/效率前沿/久期凸性回本年数参数由来；
     - `LINT-05`：无独立重复 R-002 章节、`SpecV1` JSON 折叠在 `<details>` 内、TL;DR 与核心理念无裸 URL、禁现 `LLM_DISABLED_BY_CONFIG`、PNG 对比图真实存在且非空；
     - `LINT-06`：全表 `DATA_UNAVAILABLE` 严禁填 `0`；
     - `LINT-07`：组合大类与单标的精确权重 100% 明示（`真固收 + 纯权益 + 商品/黄金 = 100%`），效率前沿严格拆开「纯股票（不含黄金）」与「含黄金多资产」，严禁把含黄金组合标成“100%权益”或“6大跨市场核心”；
     - `LINT-08`：策略类长周期简报必须同时包含分宏观/债熊周期切片（`regime_breakdown_rows`）与滚动 5Y 年化分布（`rolling_5y_stats`：中位数/最差5年/胜率），禁止仅给单一点对点 CAGR；
     - `LINT-09`：代码块外同段落/同表行禁现 `>= 2` 个 ASCII `~` 防止 GFM 误渲染删除线；债券主题（`mode=bond_duration`）禁现权益前沿串台词或被 `513500`/`513100` 溢价误触发 R-002 VETO；
     - `LINT-10`：正文第 5 节末尾必须包含「④ 体系合流决策卡」，精确命中合法槽位（`SLOT-1` 至 `SLOT-6`）、明确四选一结论定档（`A-`/`B-`/`C-`/`D-`）、标出跨书与护栏关系（`强化验证`/`参数细化`/`修正冲突`/`证伪淘汰`）并列出闭环回写清单。
2. **PNG 对比图视觉核验**：使用 `read_file` 亲眼查看 `outputs/research_briefs/charts/<article_id>_counterfactual.png`，确认中文无方块乱码、曲线零撞色、标签无遮挡重叠、横轴刻度稀疏清晰。
3. **独立挑刺与递归沉淀**：以挑剔读者/独立审校员视角复查简报是否存在隐藏口径漂移、遗漏关键参数由来或可读性瑕疵；一旦发现新共性缺陷，必须**先升级 `brief_linter.py` / `brief_charts.py` / 单测，再重跑至 10/10 PASS**，完成递归进化闭环。

### 第 5 步：用户视角抽检与极简汇报
1. 核对桥接器返回的 JSON 结果：
   - 确认每篇入库文章均返回有效 `record_id`（或明确标注 `DUPLICATE` / `REJECTED` 原因）；
   - 确认 5 个表 1 可见中文列（`核心主张`、`可保留的证据`、`反例与局限`、`改判条件`、`下一步核查`）均非空，0 人类列覆写；
   - 确认 `brief_path`、Stage 2 定量核验 `verdict`（`VERIFIED_PASS` / `WARN` / `VETO` / `DATA_UNAVAILABLE`）及 `llm_redteam_status` 为 `AGENT_NATIVE_REDTEAM`。
2. 向用户输出**极简精选卡片**（每篇包含：标题、主题与方向、中文核心主张、Stage 2 定量核验结论 + 脱敏红队核心反方/抽检靶点、体系合流结论定档及简报链接、原文链接）。
3. 清理临时批处理文件：
   ```bash
   rm -f /tmp/scout_batch.json /tmp/today_redteam.json
   ```

### 第 6 步：体系合流与跨书闭环（强制收口，绝不停在 Step 5 发完卡片！）
> **硬红线**：经典书拆解绝不允许只发简报卡片就草草结束。每次拆书完成后必须完成以下 5 项确定性闭环动作：
1. **核验体系合流决策卡**：确认简报第 5 节 `### ④ 体系合流决策卡（跨书闭环落点）` 明确落点至 `SLOT-1` 至 `SLOT-6` 且完成四选一结论定档（`A-沉淀新规则并更新目标蓝图` / `B-仅沉淀规则草案待审` / `C-强化现有体系（不动仓、不改参）` / `D-证伪或暂不采纳`），已过 `LINT-10` 机检。
2. **回写书单状态与闭环元数据**：更新 [`config/classic_books.json`](../../config/classic_books.json) 中对应书籍为 `"status": "completed"`，并补全 `completed_at`、`article_id`、`brief_id`、`feishu_record_id`、`decision_tier`、`rule_ids`、`portfolio_blueprint_revision`。
3. **更新 6 槽位投资总纲与台账**：在 [`docs/investment-playbook.md`](../../docs/investment-playbook.md) 中更新对应槽位状态/参数与「已拆书籍闭环台账表」（全篇严禁出现成对 ASCII `~`）。
4. **按定档提交审批物（严守防火墙）**：
   - `A` 级：经 `DecisionSyncService` 写防火墙向飞书表 3 提交 `审批与生命周期="草案待审"` 的新规则草案，并向用户提交 `config/target_portfolio.json` 目标蓝图 diff 待审批（观察期锁定期间不动实盘仓位）；
   - `B` 级：仅提交飞书表 3 `草案待审` 规则，不改动 `config/target_portfolio.json` 蓝图权重；
   - `C` / `D` 级：仅登记强化或证伪记录，无参数变更、不动仓、不提交重复规则。
5. **运行跨书闭环机检验收**：
   ```bash
   PYTHONPATH=. .venv/bin/python -m research_loop.playbook_sync --check --json
   ```
   确认母本基准、6 槽位总纲、12 本书槽位与已完成书台账 100% 一致（若本机已启用治理校验器亦可顺带运行）后，方可宣布本次拆书闭环交付。
