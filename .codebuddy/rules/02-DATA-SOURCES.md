# 数据接入与加工规范

## 目标边界

所有市场数据通过顶层 `data_access/` 接入：

```text
外部提供商
  ↓
data_access/market 或 data_access/dividend
  ↓
校验、标准化、缓存和来源元数据
  ↓
market_monitor / dividend_monitor / signals / backtesting
```

业务层不得新增对 AkShare、xalpha、Tushare、Baostock 或市场数据 HTTP 接口的直接调用。飞书、文档和报告上传属于输出传输，不受该条限制。

## 包职责

- `data_access/market/`：市场行情、ETF、估值、宏观、政策和公开指数数据。
- `data_access/dividend/`：红利监控使用的中证、Wind 录制和利率数据。
- `data_access/signal_history.py`：信号历史序列、`data/history/` 缓存和 as-of 切片。
- `data/`：必要输入和本地历史数据。
- `cache_data/`：可重新下载的短期缓存。

`data_access` 不得导入 `market_monitor`、`dividend_monitor`、`signals` 或 `backtesting`。通用数据标准化放在数据层，投资判断和信号计算留在业务层。

## 接入流程

1. 定义数据用途、频率、字段和可接受时滞。
2. 调研无需注册或项目已授权的数据源。
3. 比较稳定性、历史覆盖、复权口径、更新时间和限流方式。
4. 确定主数据源和至多一个备用源。
5. 在 `data_access` 中实现获取、字段校验、标准化和缓存。
6. 返回或记录来源、抓取时间、数据日期、复权方式和是否来自陈旧缓存。
7. 为正常数据、字段变化、空结果、缓存回退和失败场景增加测试。
8. 业务层只调用稳定的数据层接口。

## 降级规则

```text
新鲜缓存 → 主数据源 → 备用数据源 → 明确标记的陈旧缓存 → 不可用
```

- 不得把抓取失败静默转换为正常市场数据。
- 不得伪造缺失历史序列或用零值冒充真实观测。
- 经验默认值必须标注为假设，不能参与声称为实证的回测结论。
- 使用陈旧缓存时必须携带 `stale_cache` 或等价状态。
- 回测数据不可用时，对应信号应标记 `available=False`，而不是产生虚假倾斜。

## 数据标准

历史价格至少统一为：

```text
date, close
```

按需要增加：

```text
open, high, low, volume, amount, source, fetched_at, adjustment
```

要求：

- 日期转换为无时区的交易日期并升序排列；
- 数值字段强制转为数值类型；
- 删除无效和非正价格；
- 同一日期只保留一条记录；
- 明确前复权、后复权、累计净值或总收益口径；
- 跨币种比较前统一币种，并记录汇率来源；
- 任何前向收益或估值分位计算不得使用未来数据。

## 当前迁移状态

已完成：

- `market_monitor/data_sources/` → `data_access/market/`；
- `dividend_monitor/data_sources/` → `data_access/dividend/`；
- 原历史数据提供器已迁移为 `data_access/signal_history.py`；
- 业务和测试导入已切换到新路径；
- `tests/test_architecture_boundaries.py` 阻止旧包路径恢复。

待完成：

- 将旧分析、报告和 Harness Step 中直接使用 AkShare、xalpha、Tushare 的代码继续下沉到 `data_access`；
- 收敛重复的 CSV/JSON 缓存读写；
- 为所有数据结果统一来源和时效元数据。

## 禁止事项

- 在业务模块新增第三方市场数据客户端导入；
- 在分析函数中同时完成下载、缓存、特征计算和投资判断；
- 同一数据维护超过两个无明确优先级的数据源；
- 用本地绝对路径定位缓存；
- 将 API Key、Webhook、Cookie 或访问令牌写入代码、配置或文档；
- 因数据缺失而改变回测样本，却不在结果中披露样本变化。
