# 项目架构规则

## 顶层分层

```text
stock-signal/
├── data_access/              # 共享数据接入、标准化、缓存和历史切片
├── backtesting/              # 组合与信号历史验证
├── market_monitor/           # 市场监控、投资策略和报告
├── dividend_monitor/         # 红利指数分析和报告
├── signals/                  # 在线信号定义、重放和仓位合成
├── tools/harness/            # 任务步骤编排
├── scripts/                  # 分析、诊断、维护和研究入口
├── config/                   # 可版本化运行配置
├── tests/                    # 单元、入口和架构边界测试
├── docs/                     # 治理说明与研究记录
├── data/                     # 必要输入和历史数据
├── cache_data/               # 可再生缓存
└── outputs/                  # 可再生结果
```

## 允许的依赖方向

```text
data_access
    ↑
market_monitor / dividend_monitor / signals
    ↑
backtesting / tools.harness / scripts
    ↑
reports and outputs
```

具体规则：

1. `data_access` 不得依赖任何业务包或回测包。
2. `backtesting/portfolio` 只接收已准备好的价格、收益、权重和配置，不主动抓取网络数据。
3. `backtesting/signals` 可以调用 `signals.replay` 重放信号，但历史数据由 `data_access` 提供。
4. `market_monitor` 和 `dividend_monitor` 不得依赖 `scripts`。
5. `scripts` 是组合入口，不得被生产业务模块当作基础库。
6. `outputs`、`cache_data` 和研究探针不得成为生产运行依赖。

## 数据层

### `data_access/market`

负责市场行情、ETF、估值、宏观、政策和公开指数数据的接入与校验。原 `market_monitor/data_sources` 已迁入此处。

### `data_access/dividend`

负责红利监控使用的中证、Wind 录制和利率数据。原 `dividend_monitor/data_sources` 已迁入此处。

### `data_access/signal_history.py`

负责信号回测历史数据、`data/history/` 缓存、按日期切片和不可用状态。业务信号不得自行复制这套缓存逻辑。

通用标准化属于数据层；信号、估值判断、仓位和投资建议属于业务层。

## 回测层

### `backtesting/portfolio`

可复用的资产配置回测核心：

- `portfolio.py`：固定权重、再平衡、交易成本和组合指标；
- `dynamic.py`：动态目标权重；
- `conditional.py`：条件因子和目标权重；
- `valuation.py`：估值与未来收益关系验证；
- `monthly_exposure.py`：月度估值暴露、目标波动和同起点策略比较；
- `risk_parity.py`：风险平价；
- `withdrawal.py`：提款压力测试；
- `accumulation.py`：累积与定投规则；
- `signals.py`：组合择时信号；
- `splice.py`：历史序列拼接；
- `etf_share_events.py`：ETF 份额事件研究。

### `backtesting/signals/engine.py`

负责按历史日期重放 L2 信号、构建前向收益面板、计算 IC/胜率，并执行 Walk-forward 样本外权重优化。

### `signals/snapshot_evaluator.py`

只运行当前信号并登记待验证预测。它不遍历历史数据，不得称为历史回测，也不得用其等权占位结果替代 `backtesting/signals/engine.py` 的结果。

## 业务模块

### `market_monitor`

- `analysis/`：资金面、趋势和市场状态判断；
- `investment/`：模型组合、投资政策、四组纸面组合配置校验与账本更新服务；
- `report/`：终端、飞书和持仓报告；
- `main.py`：市场监控入口；
- `portfolio_selection_workflow.py`：组合筛选流程。

### `dividend_monitor`

- `analysis/`：估值、KDJ 和仓位判断；
- `report/`：终端和飞书输出；
- `main.py`：红利监控入口。

### `signals`

- `l1/`：标准化输入协议，不能直接成为另一个数据接入层；
- `l2/`：原子信号；
- `l3/`：信号合成和仓位管理；
- `l4/`：经历史验证的模型扩展；
- `replay.py`：as-of 历史重放；
- `registry.py`：信号注册；
- `snapshot_evaluator.py`：当前快照登记。

## 纸面组合边界

- `config/paper_portfolios.json` 是四组研究账户的唯一权威配置；
- `data_access/market/paper_portfolio.py` 负责报价与基金事件；
- `data_access/paper_ledger.py` 负责SQLite持久化；
- `market_monitor/investment/paper_portfolio_service.py` 负责调仓、归因、漂移和对账；
- `scripts/update_paper_portfolios.py` 只编排以上模块，不得连接券商或依赖研究脚本；
- 运行数据库位于 `var/`，历史研究缓存位于 `cache_data/`，两者都不作为生产配置提交。

## Harness

`tools/harness` 只负责步骤编排、执行上下文、重试和输出顺序。Harness Step 可以调用业务服务或 `data_access`，但不应再实现一套独立数据层、信号算法或回测算法。

模块注册入口只有：

- `dividend_monitor.DividendModule`；
- `market_monitor.MarketModule`。

`ModuleRegistry.auto_discover()` 默认只扫描这两个包。

## 文件放置规则

- 可复用数据获取：`data_access/`；
- 可复用历史模拟：`backtesting/`；
- 正式业务逻辑：对应业务包；
- 一次性运行和参数网格：`scripts/`；
- 一次性探针：`scripts/research/`；
- 固定研究结论：`docs/research/`；
- 可版本化配置：`config/`；
- 可再生结果：`outputs/`；
- 可再生缓存：`cache_data/` 或 `data/history/`。

禁止把 Python 业务代码放入 `data/`，也禁止从 `outputs/` 或研究脚本导入生产逻辑。

## 验证要求

每次架构修改后至少运行：

```bash
PYTHONPATH=. .venv/bin/python -m unittest tests.test_architecture_boundaries
PYTHONPATH=. .venv/bin/python -m compileall -q \
  data_access backtesting market_monitor dividend_monitor signals scripts tools
```

阶段结束后运行完整测试、四个正式入口的 `--check` 和 `pip check`。

## 当前技术债

部分旧数据适配器尚未统一为 `DataResult`，报告发送模块仍保留各自的外部写入实现。行情和持仓取数不得回流到业务分析层；新增适配器必须登记到 `source_registry`，严格调度模式不得执行未登记provider。
