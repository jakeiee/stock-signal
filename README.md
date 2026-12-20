# stock-signal

ETF 组合研究、市场监控、红利监控和多层信号验证系统。项目将业务监控、共享数据接入、历史回测、研究脚本和生成结果分开管理。

## ETF V3 长期配置与提款研究

[使用说明、回测口径和本地账户模板](docs/research/etf_v3.md)。独立比较 40% 至 80% 权益、四种提款规则及原四组权重。仅作研究，保留 V2 纸面账本。

```bash
.venv/bin/python scripts/research_etf_v3.py --refresh --output outputs/v3-first
```

### V3.1 长期危机与场内复核

[研究协议与首轮结果](docs/research/etf_v31_crisis.md)覆盖 2008 年等六次冲击。运行后打开输出目录中的 `compare.html` 比较回撤、恢复时间和提款后的购买力，或查阅 `report.md` 中的场内对照。

```bash
.venv/bin/python scripts/research_etf_crisis.py --refresh --cache cache_data/v31 --output outputs/crisis-first
```

### V3.2 低权益组合与弹性提款

[研究口径与首轮结果](docs/research/etf_v32.md)覆盖 30%、35%、40% 权益，比较红利低波、黄金和股票风险贡献。打开输出目录中的 `compare.html` 可查看相同起点的五年对照，以及少提款和改变提款时间各自对余额的影响。

```bash
.venv/bin/python scripts/research_etf_resilience.py --refresh --output outputs/resilience-first
```

### V3.3 双组合模拟账本与月报

[使用说明与规则](docs/research/etf_v33.md)包括 30%、35% 权益两组独立模拟、现金提款覆盖、回撤提醒和本地决策记录。运行 `update` 手动更新前向账本，首次建仓后打开 `var/etf_v33/report.html`。使用 `replay` 可立即查看历史月报。两个入口均不下单，不改 V2。

```bash
.venv/bin/python scripts/track_etf_v33.py update
.venv/bin/python scripts/track_etf_v33.py replay --output outputs/v33-history
```

### V3.4 自动模拟月报与本地资金规划

[使用与隐私说明](docs/research/etf_v34.md)。主线工作流在工作日北京时间 22:20 更新独立模拟账本。飞书默认只生成预览。个人持仓只在本地录入，支持对照新增资金分配与完整再平衡。以下命令使用虚构示例。

```bash
.venv/bin/python scripts/plan_etf_v34.py docs/examples/etf_v34.csv --deposit 10000
```

### V3.5 个人资产驾驶舱

用浏览器打开 V3.3 报告目录或 V3.4 自动账本存档中的 `dashboard.html`。可比较长期收益、提款预算、现金覆盖、压力损失和未来 12 个月的再平衡计划。支持在浏览器本地导入个人持仓，无需上传。[使用说明](docs/research/etf_v35.md) · [CSV 示例](docs/examples/etf_v35.csv)

```bash
.venv/bin/python scripts/track_etf_v33.py replay --output outputs/v35-history
```

### V3.6 持仓过渡计划

在同一份离线 `dashboard.html` 中打开“过渡计划”，载入虚构样例或导入本地持仓。比较只用新增资金、一次调整、分 3 / 6 / 12 个月调整的费用与压力损失。可下载逐月复核计划和自选冷静期清单。[计算规则和示例](docs/research/etf_v36.md)

### V3.7 持仓诊断

打开驾驶舱的“持仓诊断”，复核最大回撤期间的盈亏来源、当前集中度和分组压力损失。可在本地导入同一披露日的成分表，查看已知重叠下限和共同证券敞口。[使用与对账说明](docs/research/etf_v37.md) · [虚构账户](docs/examples/etf_v37.csv) · [成分示例](docs/examples/etf_v37_components.csv)

### V3.8 回撤预算与季度复核

在离线驾驶舱打开“回撤预算”，填入可承受的损失金额和未来首年净提款。对照 30% 与 35% 权益组合的压力损失，查看现金首次不足月份、情景内的权益比例和未来四次复核计划。[计算口径和示例](docs/research/etf_v38.md)

### V3.9 持有研究

打开“持有研究”，对照两组权益配置在新高月和全部起始月的 3、5、10 年持有结果。一次投入与分 3、6、12 个月建仓分别统计回本时间、最深回撤恢复时间和未恢复数量。[样本与复现](docs/research/etf_v39.md)

## 纳指 100 和标普 500 基金监测

市场监控日报同时跟踪场内 513100、513500 和 45 个场外人民币份额的申购条件。用 `python scripts/watch_us_funds.py` 生成本地预览，查看暂停、限额变化和数据异常。[使用与数据口径](docs/us_funds.md)

## 架构

```text
stock-signal/
├── data_access/                 # 共享数据接入与历史数据供给
│   ├── market/                  # 市场、ETF、估值、宏观和政策数据
│   ├── dividend/                # 红利监控专用数据适配
│   └── signal_history.py        # 信号历史序列、缓存和 as-of 切片
├── backtesting/                 # 可复用历史验证系统
│   ├── portfolio/               # 组合、动态权重、估值、提款等回测
│   └── signals/engine.py        # 信号重放与 Walk-forward 验证
├── market_monitor/              # 市场监控、投资策略与报告
│   ├── analysis/
│   ├── investment/
│   └── report/
├── dividend_monitor/            # 红利指数分析与报告
├── signals/                     # 在线信号定义、重放与仓位合成
│   ├── l1/
│   ├── l2/
│   ├── l3/
│   ├── l4/
│   ├── replay.py
│   └── snapshot_evaluator.py    # 当前信号快照登记，不是历史回测
├── scripts/                     # 分析、回测实验、诊断和数据维护入口
│   └── research/                # 一次性研究探针
├── config/                      # 投资、仓位和信号权重配置
├── tests/                       # unittest 回归与架构边界测试
├── docs/                        # 治理说明和研究记录
├── tools/harness/               # market/dividend 执行编排
├── requirements/runtime.txt     # Python 3.13 锁定依赖
├── data/                        # 版本化输入和本地历史数据
├── cache_data/                  # 可再生缓存，不提交
└── outputs/                     # 可再生报告与回测输出，不提交
```

依赖方向：

```text
外部数据源
    ↓
data_access
    ↓
market_monitor / dividend_monitor / signals
    ↓
backtesting / reports / Harness
    ↓
outputs
```

`data_access` 不得反向依赖业务包。通用回测代码放在 `backtesting`；`scripts` 只负责组装实验、参数和输出，不作为其他业务模块的基础库。

## 数据层现状

原 `market_monitor/data_sources`、`dividend_monitor/data_sources` 和 `data_access/signal_history.py` 已迁入共享 `data_access` 包，业务代码统一使用新的包路径。

当前仍有少量历史分析、报告和 Harness Step 直接调用 AkShare、xalpha 或 HTTP 接口。这些是待迁移遗留，不代表新的接入规范；新增市场数据必须先在 `data_access` 中定义稳定接口。飞书 Webhook 等输出接口属于报告传输，不属于市场数据接入。

### 数据源治理

数据源元数据（状态、优先级、覆盖范围、时效）统一登记在 `data_access/source_registry.py`，取数链路由 `data_access/source_scheduler.py` 按优先级调度与降级。

```bash
# 查看注册表静态状态与数据新鲜度（不联网）
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck --offline

# 运行期可用性探测（联网，约 1-2 分钟）
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck

# 只查指定指标
PYTHONPATH=. .venv/bin/python -m tools.source_healthcheck -m cn_10y -m hsi_valuation
```

新增、调整、删除数据源的完整流程，以及运行机制与常见陷阱，见 `docs/data-source-governance.md`。CI 每个交易日自动执行健康检查（`.github/workflows/source-healthcheck.yml`）。

## 回测系统

### 组合回测

`backtesting/portfolio/` 提供：

- 固定权重和季度再平衡；
- 动态目标权重；
- 条件因子和估值信号；
- 月度估值择时与目标波动暴露（同起点、滞后一月、含成本）；
- 风险平价；
- 滚动提款测试；
- 历史序列拼接；
- ETF 份额事件研究；
- 定投与累积策略。

分析入口位于 `scripts/analyze_*.py`、`scripts/compare_*.py` 和部分 `scripts/backtest_*.py`。

### 四组纸面组合

`config/paper_portfolios.json` 是15%／20%／25%研究档和机械股债对照的唯一机器配置。`scripts/update_paper_portfolios.py` 只更新研究账本，不连接券商或产生真实订单；运行状态保存在忽略版本控制的 `var/paper_portfolios.db`。

```bash
# 仅检查冻结日后是否有完整、不过期的共同报价
.venv/bin/python scripts/update_paper_portfolios.py --check

# 幂等更新四组纸面账户
.venv/bin/python scripts/update_paper_portfolios.py

# 查看账户、最新净值、漂移、归因和最近运行
.venv/bin/python scripts/update_paper_portfolios.py --status
```

工作日自动任务位于 `.github/workflows/paper-portfolios.yml`。它保留账本缓存并上传审计快照；取数、归因对账或事件处理失败时任务失败，不使用旧价伪造更新。

### 信号回测

真实历史信号验证位于 `backtesting/signals/engine.py`：

1. 从 `data_access.signal_history.BacktestData` 获取历史数据；
2. 通过 `signals.replay` 按日期重放信号；
3. 构建信号、可用性和前向收益面板；
4. 计算 IC、方向胜率和板块相对收益；
5. 执行 Walk-forward 样本外权重优化；
6. 默认只将研究结果写入 `outputs/`；只有显式执行 `python backtesting/signals/engine.py --publish-weights` 才会更新生产权重 `config/signal_weights.json`。

`signals/snapshot_evaluator.py` 只运行当前信号并登记待验证预测，不遍历历史日期，不能作为历史回测结果使用。

## 安装

要求 Python 3.13。

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements/runtime.txt
```

环境变量参考 `.env.example`：

```bash
export FEISHU_WEBHOOK="<secret>"
export DASHSCOPE_API_KEY="<secret>"
```

Webhook 和 API Key 只能放在环境变量或 GitHub Environment Secrets 中，不得写入源码、配置文件、日志或文档。

## 正式入口

```bash
# 市场监控
.venv/bin/python -m market_monitor

# 红利监控
.venv/bin/python dividend_monitor/main.py

# 专业持仓报告
.venv/bin/python -m market_monitor.report.portfolio_professional

# 组合筛选流程
.venv/bin/python -m market_monitor.portfolio_selection_workflow
```

离线检查模式不会访问网络、写报告或发送飞书：

```bash
.venv/bin/python -m market_monitor --check
.venv/bin/python dividend_monitor/main.py --check
.venv/bin/python -m market_monitor.report.portfolio_professional --check
.venv/bin/python -m market_monitor.portfolio_selection_workflow --check
```

## 验证

```bash
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests
PYTHONPATH=. .venv/bin/python -m compileall -q \
  data_access backtesting market_monitor dividend_monitor signals scripts tools
.venv/bin/python -m pip check
```

`tests/test_architecture_boundaries.py` 防止旧数据源和回测包路径重新进入代码。

## 目录规则

- `config/`：需要版本控制的运行参数；敏感值除外。
- `data/`：必要输入、历史数据和参考快照。
- `cache_data/`：可重新下载的数据缓存。
- `outputs/`：可重新生成的分析和回测结果。
- `docs/research/`：研究依据和已完成验证记录。
- `scripts/research/`：一次性探针，不作为生产依赖。

更完整的边界说明见 `.codebuddy/rules/04-PROJECT-ARCHITECTURE.md`，数据接入规范见 `.codebuddy/rules/02-DATA-SOURCES.md`。
