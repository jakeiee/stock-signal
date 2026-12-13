# 项目治理指南

## 目标

治理规则用于保持以下边界稳定：

- 数据接入统一进入 `data_access`；
- 历史模拟统一进入 `backtesting`；
- 正式业务代码、研究脚本、配置、缓存和输出分离；
- Webhook、API Key、Cookie 等敏感值不进入版本库；
- 每次逻辑修改执行针对性检查，阶段结束执行完整验证。

项目结构以 `.codebuddy/rules/04-PROJECT-ARCHITECTURE.md` 为准，数据接入要求以 `.codebuddy/rules/02-DATA-SOURCES.md` 为准。

数据源的登记、调度、检查与维护流程（含新增/调整/删除数据源的完整步骤、运行机制、置信度分级与常见陷阱）见 `docs/data-source-governance.md`。数据源元数据以 `data_access/source_registry.py` 为权威来源。

## 模块编排

`tools/harness` 提供步骤化执行框架：

- `core.py`：Harness 容器；
- `context.py`：执行上下文；
- `step.py`：Step 和配置；
- `executor.py`：串行/并行执行器；
- `module_registry.py`：模块发现和注册；
- `market_harness.py`：市场监控编排；
- `dividend_harness.py`：红利监控编排。

默认自动发现模块：

```text
dividend_monitor
market_monitor
```

包级模块类负责返回 Harness 步骤，Harness 文件不重复定义或自注册业务模块。

```python
from tools.harness import get_module_registry

registry = get_module_registry()
registry.auto_discover()
print(registry.list_modules())
```

## 数据接入治理

新增数据需求时：

1. 定义字段、频率、时滞和历史覆盖要求；
2. 比较主数据源与至多一个备用源；
3. 在 `data_access` 中实现获取、校验、标准化和缓存；
4. 返回来源、数据日期、抓取时间、复权方式和缓存状态；
5. 为成功、空结果、字段变化和缓存降级增加测试；
6. 业务层只调用数据层接口。

禁止在 `market_monitor`、`dividend_monitor`、`signals` 或 `backtesting` 中新增第三方市场数据客户端。当前遗留直接调用应逐步下沉，不能作为新代码模板。

## 回测治理

### 组合回测

通用组合模拟位于 `backtesting/portfolio`。调用方负责准备数据和实验参数，核心引擎负责：

- 时间对齐；
- 再平衡和交易成本；
- 组合权益曲线；
- 收益、波动、最大回撤和滚动指标。

### 信号回测

历史信号验证位于 `backtesting/signals/engine.py`，数据由 `data_access.signal_history` 提供，信号按 `signals.replay` 的 as-of 语义重放。

`signals/snapshot_evaluator.py` 只登记当前快照，不得称为完整回测。研究输出默认只写入 `outputs/`；实盘权重仅在显式执行 `python backtesting/signals/engine.py --publish-weights` 时更新 `config/signal_weights.json`。

### 实证要求

- 信号计算日期和交易日期分离，避免同收盘价交易；
- 估值分位、移动窗口和标准化只能使用当时可见的数据；
- 披露交易成本、复权方式、币种和样本变化；
- 最大回撤必须由完整权益路径计算，不能线性拆分；
- 参数选择必须与替代方案同窗比较；
- 研究假设、用户偏好和实证结果必须分别标注。

## 修改与检查流程

修改前：

```bash
git status --short --branch
```

每次逻辑修改后运行最小相关测试，例如：

```bash
PYTHONPATH=. .venv/bin/python -m unittest tests.test_portfolio_backtest
```

架构调整后运行：

```bash
PYTHONPATH=. .venv/bin/python -m unittest tests.test_architecture_boundaries
PYTHONPATH=. .venv/bin/python -m compileall -q \
  data_access backtesting market_monitor dividend_monitor signals scripts tools
```

阶段结束运行：

```bash
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests
.venv/bin/python -m market_monitor --check
.venv/bin/python dividend_monitor/main.py --check
.venv/bin/python -m market_monitor.report.portfolio_professional --check
.venv/bin/python -m market_monitor.portfolio_selection_workflow --check
.venv/bin/python -m pip check
```

测试失败时先定位并修复根因。不得通过跳过测试、删除用户文件、强制重置或绕过 Git Hook 处理失败。

## 配置和敏感信息

- 可版本化配置放入 `config/`；
- 本地环境变量参考 `.env.example`；
- GitHub 生产凭据放入对应 Environment Secrets；
- 飞书机器人密钥使用 `FEISHU_WEBHOOK`；
- 空 Webhook 必须跳过发送，不能发起网络请求；
- 对话、日志或命令历史中暴露过的 Webhook 必须作废并重新生成。

## 生成文件

- `outputs/`：报告、图表、回测结果；
- `cache_data/`：可重新下载的缓存；
- `data/history/`：信号历史缓存；
- `docs/research/`：需要保留的研究依据；
- `scripts/research/`：一次性研究代码。

生成结果不能反向成为生产代码依赖；需要进入实盘的参数必须经过验证后写入 `config/`。

## 架构防回退

`tests/test_architecture_boundaries.py` 检查：

- 共享数据和回测包存在；
- 旧 `data_access.market`、`data_access.dividend`、`backtesting.portfolio` 等路径不再使用；
- `data_access` 不反向依赖业务包；
- 单日快照工具与真实历史回测保持命名区分。
