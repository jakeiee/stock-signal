# 数据源治理与运行机制

本文档说明项目的数据源如何登记、调度、检查与维护，以及新增或调整数据源的完整流程。

权威来源：
- 数据源元数据：`data_access/source_registry.py`
- 调度逻辑：`data_access/source_scheduler.py`
- 健康检查：`tools/source_healthcheck.py`
- 架构边界：`.codebuddy/rules/04-PROJECT-ARCHITECTURE.md`
- 数据接入规范：`.codebuddy/rules/02-DATA-SOURCES.md`

---

## 一、整体运行机制

### 1.1 分层与数据流

```text
外部数据源（东财 / 新浪 / 中证 / Wind / AkShare / xalpha / 统计局 …）
    ↓
data_access/                     ← 唯一允许接触外部数据源的一层
    ├── source_registry.py       ← 数据源元数据（状态、优先级、范围、时效）
    ├── source_scheduler.py      ← 按优先级调度与降级
    ├── contracts.py             ← 统一返回契约 DataResult
    ├── market/                  ← 行情、估值、宏观
    ├── dividend/                ← 红利专用
    └── signal_history.py        ← 回测历史序列与 as-of 切片
    ↓
market_monitor / dividend_monitor / signals    ← 业务判断与信号计算
    ↓
backtesting / tools.harness / scripts          ← 回测、编排、实验
    ↓
outputs/                                       ← 可再生结果
```

依赖方向不可逆：`data_access` 不得导入任何业务包或回测包。

### 1.2 单次取数的完整链路

```text
业务层调用 data_access 取数函数
    ↓
source_scheduler.resolve(metric, providers)
    ↓
查注册表 → 按 priority 升序排列候选源
    ↓
逐个尝试：
    ├─ 源状态为 blocked/deprecated → 跳过并记录原因（不调用）
    ├─ 调用成功且非 None → 采用，记录轨迹，返回
    └─ 抛异常或返回 None → 记录失败原因，继续下一个
    ↓
全部失败 → 返回明确 error
           （若指标在 UNAVAILABLE_METRICS 登记，附带已知原因）
    ↓
调用方决定：中止 / 降级到显式声明的缓存（必须标注来源）
```

关键约束：
- **不得静默失败**：取数失败必须写 `error`，不能用空数据或 0 冒充正常结果；
- **不得用陈旧缓存冒充当前数据**：缓存回退必须标注 `from_cache` / `stale_cache`；
- **经验默认值不是观测值**：保底值必须标注为假设，不得参与声称实证的结论。

### 1.3 统一返回契约

所有取数入口返回 `DataResult`（`data_access/contracts.py`）：

| 字段 | 含义 |
|---|---|
| `payload` | 业务数据（df / rows / prices …） |
| `source` | 实际采用的数据源标识 |
| `fetched_at` | 抓取时间 |
| `data_date` | 数据本身的日期 |
| `is_stale` / `from_cache` / `stale_cache` | 时效标记 |
| `error` | 错误描述；`None` 即 `available` |
| `missing_fields` | 缺失字段列表 |

---

## 二、数据源注册表

### 2.1 元数据字段

每个数据源在 `SOURCES` 中登记以下字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `key` | 是 | 唯一标识，代码引用用 |
| `name` / `provider` / `category` | 是 | 名称、提供方、分类（market/valuation/macro/alternative） |
| `status` | 是 | 见下方状态枚举 |
| `metrics` | 是 | 覆盖的指标标识 |
| `priority` | 是 | 1 主源，2/3 备用；**每指标不超过 3 个源** |
| `scope` | 是 | 覆盖的市场、字段、频率限制 |
| `module` | 是 | 接入代码位置 |
| `verified_at` | 是 | 最近一次实测可用性日期，**状态变更必须同步更新** |
| `note` | 建议 | 失效原因、使用限制、置信度说明 |
| `data_as_of` | manual 源必填 | 数据实际日期 |
| `max_age_days` | manual 源必填 | 允许的最大陈旧天数 |
| `stale_note` | 过期源必填 | 补录方式与影响说明 |

### 2.2 状态枚举

| 状态 | 含义 | 是否可取数 |
|---|---|---|
| `active` | 正常服务 | 是 |
| `degraded` | 部分可用（限流、字段缺失、间歇失败） | 是 |
| `manual` | 人工录入，无自动抓取 | 是 |
| `blocked` | 被网络策略/证书/鉴权阻断 | 否 |
| `deprecated` | 接口已废弃，不再返回数据 | 否 |
| `archived` | 已归档停用，仅保留历史 | 否 |

### 2.3 已知无源指标

`UNAVAILABLE_METRICS` 登记「已排查确认无任何可用源」的指标及原因。作用：
- 避免校验器把已知失效当成遗漏反复告警；
- 强制取数入口明确返回 error。

修复或找到替代源后，**必须**从该字典移除并更新对应 `DataSource` 状态。

### 2.4 查询接口

```python
from data_access.source_registry import (
    get_source, get_sources_for, chain_for,
    validate, summary, stale_sources, freshness_report,
)

get_source("sina_index")           # 单个源元数据
get_sources_for("cn_10y")          # 某指标全部源（按优先级）
chain_for("cn_10y")                # 某指标当前可用链路
validate()                         # 一致性自检，返回问题列表
stale_sources()                    # 数据已过期的源
freshness_report()                 # 数据新鲜度报告
```

---

## 三、新增数据源流程

### 步骤 1：调研（不写代码）

按 `.codebuddy/rules/project.md` 要求，先调研并打印对比结果：

| 维度 | 评估内容 |
|---|---|
| 稳定性 | 是否需注册、限流方式、失败率 |
| 历史覆盖 | 起始日期、是否含完整历史 |
| 口径 | 前复权/后复权、累计净值、总回报 |
| 更新时滞 | 盘中/收盘后/次日 |
| 字段完整性 | 是否满足指标所需字段 |

**同一指标最多 3 个源**，且必须明确优先级。

### 步骤 2：登记注册表

在 `SOURCES` 中新增 `DataSource`，填全所有必填字段。同一指标新增源时注意调整现有源的 `priority`。

### 步骤 3：在 data_access 实现

- 落盘路径统一用 `data_access.paths`，禁止模块内拼相对路径；
- 返回 `DataResult`，失败写 `error`；
- 缓存写入必须**按日期合并**，禁止覆写（参见 `global_mkt._wind_save_csv` 的历史教训）；
- 敏感值只读环境变量。

### 步骤 4：接入调度器

在取数入口用 `resolve()` 组合主备源，不再手写 try/except 降级链：

```python
from data_access.source_scheduler import resolve

resolution = resolve("metric_name", {
    "primary_source_key": lambda: _fetch_primary(timeout),
    "backup_source_key": lambda: _fetch_backup(timeout),
})
print(resolution.trace())
if resolution.ok:
    return {"data": resolution.value, "error": None}
return {"data": None, "error": resolution.error}
```

### 步骤 5：补健康检查探测

在 `tools/source_healthcheck.py` 的 `PROBES` 中新增对应探测函数，返回 `(ok, detail)`。

### 步骤 6：补测试并验证

```bash
PYTHONPATH=. .venv/bin/python -m unittest tests.test_source_registry
PYTHONPATH=. .venv/bin/python -m unittest tests.test_source_scheduler
PYTHONPATH=. .venv/bin/python -m unittest tests.test_source_healthcheck
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck -m <新指标>
```

---

## 四、维护与调整数据源

### 4.1 日常检查

```bash
# 完整探测（联网，约 1-2 分钟）
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck

# 只看注册表静态状态（不联网）
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck --offline

# 只查指定指标
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck -m cn_10y -m hsi_valuation

# JSON 输出（供 CI 消费）
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck --json
```

退出码：

| 码 | 含义 |
|---|---|
| 0 | 全部可用 |
| 1 | 存在与注册表不一致，或意外失败 → 需人工处理 |
| 2 | 仅已知无源指标失败 → 预期内 |

CI：`.github/workflows/source-healthcheck.yml` 每个交易日 18:20 自动运行，结果写入 Job Summary。

### 4.2 状态变更

发现接口失效时：

1. **先排查根因**——是环境限制（代理/证书）还是接口变更？不要直接换源；
2. 在注册表更新 `status`、`verified_at`、`note`（写明失效原因与实测证据）；
3. 若该指标已无任何可用源，登记到 `UNAVAILABLE_METRICS`；
4. 若找到替代源，按「新增数据源流程」接入，并从 `UNAVAILABLE_METRICS` 移除。

### 4.3 调整优先级

修改 `priority` 后**必须**重新验证调度行为：

```bash
PYTHONPATH=. .venv/bin/python -m unittest tests.test_source_scheduler
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck -m <指标>
```

注意：`resolve()` 依赖注册表顺序，优先级调整会立即改变实际取数链路。

### 4.4 人工录入源的数据新鲜度

`manual` 源必须登记 `data_as_of` 与 `max_age_days`。过期后：
- `stale_sources()` 会列出该源；
- 健康检查与 CI Summary 显式标记；
- `stale_note` 必须说明补录方式与过期期间的影响。

补录后更新 `data_as_of` 即可自动解除过期标记。

### 4.5 删除数据源

1. 确认无生产代码依赖（`grep -rn "<key>" --include=*.py`）；
2. 从 `SOURCES` 移除；
3. 若指标因此无源，登记 `UNAVAILABLE_METRICS`；
4. 删除或归档对应模块与数据文件（归档到 `data/deprecated/`）；
5. 更新相关测试清单与规则文档。

---

## 五、置信度分级

| 级别 | 类型 | 允许用途 |
|---|---|---|
| 高 | 结构化数值源（行情、估值、宏观） | 可参与信号计算与回测 |
| 中 | 主观观点标注、LLM 文本解析 | 仅限报告文案与门控，不得用于数值信号或回测收益归因 |
| 低 | 非结构化文本解读、文章 | **不进入数据层**，改用 skill 按需获取 |

已按此分级处理的案例：
- 统计局官方解读抓取（低）→ 删除，改为 `.codebuddy/skills/macro-interpretation`；
- 博主时间线（中）→ 删除，`golden_pit` 门控改人工 config；
- 微信读书文章（低）→ 移出数据源，保留脚本供人工查阅。

---

## 六、常见陷阱

### 6.1 静默返回错误标的

xalpha 对裸代码按**美股个股**解析，会返回看似合理但完全错误的数据：

| 传入 | 实际返回 |
|---|---|
| `DJIA` | 道琼斯Cboe BuyWrite（个股） |
| `GOLD` | Gold.com（个股） |
| `WTI` | W&T海底钻探（个股） |
| `USD` | 半导体2X做多（个股） |

因此 `global_mkt._XA_PROXY` 只接受已验证的指数/ETF 代码，并有测试守卫禁止裸代码进入白名单。

### 6.2 覆写导致历史丢失

`_wind_save_csv` 曾用 `"w"` 模式覆写，把 522 行历史替换为接口返回的 5 行。**所有缓存写入必须按日期合并**。

### 6.3 包装结构误用

`_read_sd_csv()` 曾返回 `{"data": ..., "error": ...}` 包装结构，却被当作 `{period: row}` 使用，导致每次写入追加全 NaN 空行。读取函数应返回纯映射。

### 6.4 用保底值冒充观测

`bond.fetch()` 曾全部失败时返回硬编码 1.70%，使风险溢价基于虚构值计算。现已改为抛出明确错误。

### 6.5 调试输出污染 JSON

各模块的 `print` 与第三方库进度条会污染 stdout，导致 CI 解析 JSON 失败。健康检查的 `--json` 模式会把 stdout 重定向到 stderr。

---

## 七、验证清单

每次数据源相关修改后至少执行：

```bash
# 1. 注册表与调度器
PYTHONPATH=. .venv/bin/python -m unittest tests.test_source_registry
PYTHONPATH=. .venv/bin/python -m unittest tests.test_source_scheduler

# 2. 健康检查逻辑
PYTHONPATH=. .venv/bin/python -m unittest tests.test_source_healthcheck

# 3. 架构边界
PYTHONPATH=. .venv/bin/python -m unittest tests.test_architecture_boundaries

# 4. 全量测试
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests

# 5. 编译检查
PYTHONPATH=. .venv/bin/python -m compileall -q \
  data_access backtesting market_monitor dividend_monitor signals scripts tools

# 6. 正式入口
PYTHONPATH=. .venv/bin/python -m market_monitor --check
PYTHONPATH=. .venv/bin/python dividend_monitor/main.py --check
PYTHONPATH=. .venv/bin/python -m market_monitor.report.portfolio_professional --check
PYTHONPATH=. .venv/bin/python -m market_monitor.portfolio_selection_workflow --check

# 7. 依赖一致性
.venv/bin/python -m pip check
```

阶段结束时额外执行一次完整健康检查：

```bash
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck
```
