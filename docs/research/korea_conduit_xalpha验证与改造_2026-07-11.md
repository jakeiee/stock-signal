# korea_conduit 信号 KOSPI 数据源验证与改造（xalpha）

> 日期：2026-07-11 ｜ 验证人：量化信号系统自动化验证

## 一、用户诉求
用户希望 `korea_conduit`（韩股→A股半导体传导）信号**改用项目已接入的 `xalpha` 包**获取 KOSPI 数据，
以绕开原有东财源周末限流导致的降级。

## 二、xalpha 取 KOSPI 可行性实测 ❌（当前网络不可用）

xalpha 0.12.3 语法上**支持** KOSPI，两种代码格式：
- `YH-^KS11` —— 走雅虎财经（`query1.finance.yahoo.com`）
- `indices/kospi` —— 走 investing.com（`cn.investing.com`）

但实测两者底层境外源在**当前沙箱网络均被墙**：
```
Fails at fetching url: https://query1.finance.yahoo.com/v8/finance/chart/^KS11 ... after 5 tries.
Fails at fetching url: https://cn.investing.com/indices/kospi. Try again. ... after 5 tries.
```
→ `xalpha 无法取 KOSPI`。**结论：代码路径正确，但运行时依赖的境外数据源被墙，当前不可用。**

## 三、替代源排查（寻找周末可用的国内源）

| 候选源 | 测试结果 | 结论 |
|------|------|------|
| xalpha `YH-^KS11`（雅虎） | 被墙 | ❌ 当前网络不可用 |
| xalpha `indices/kospi`（investing） | 被墙 | ❌ 当前网络不可用 |
| 东财 `stock_zh_index_daily_em("kospi")` | 周六 EMPTY（限流） | ⚠️ 工作日可用，周末降级 |
| 东财 `index_global_hist_em("韩国KOSPI")` | 周六 ConnectionError | ⚠️ 同厂，周末限流 |
| 腾讯 `web.ifzq.gtimg.cn` K线 | `No dispatch info found`（接口失效） | ❌ |
| 新浪 `stock_zh_index_daily("int_kospi")` | KeyError 'date'（无效代码） | ❌ |

**核心结论：当前中国大陆网络环境无「周末可用」的 KOSPI 数据源。**
周末降级是合理现状（周末本无新交易数据），但工作日东财源可正常取数。

## 四、改造方案（已落地）

将 `fetch_kospi_data` 升级为**双源容错**，落实用户"从 xalpha 取"的意图，同时保留东财兜底：

**1. `market_monitor/analysis/korea_conduit.py`**
- 新增 `_fetch_xalpha_kospi(days)`：xalpha `YH-^KS11` 取数并标准化为 `{date, close, change_pct}`。
- `fetch_kospi_data(days, prefer_xalpha=PREFER_XALPHA)`：
  - **xalpha 优先**（带 `concurrent.futures` 10s 超时保护，避免被墙时拖垮 pipeline）；
  - 失败/超时时**回退东财** `stock_zh_index_daily_em("kospi")`；
  - 两者皆失败 → 返回空 DataFrame，上层 `analyze` 降级 `NO_DATA`（绝不伪造「无传导」）。
- 模块级开关 `PREFER_XALPHA = False`：当前网络被墙，默认关闭 xalpha 避免无谓 10s 卡顿；
  **用户部署环境若可访问雅虎/investing（如配代理），将其置 `True` 即自动走 xalpha**。
- 模块级 `LAST_KOSPI_SOURCE` 记录实际采用的数据源（xalpha / eastmoney / none），供透传。

**2. `signals/l2/korea_conduit_signal.py`**
- `analyze` 的 `data_source` 改为动态透传 `LAST_KOSPI_SOURCE`，例如：
  - 走 xalpha：`xalpha(YH-^KS11)|新浪科创50`
  - 走东财：`eastmoney(kospi)|新浪科创50`
  - 不可用：`none(不可用)|新浪科创50`

## 五、验证结果

| 场景 | 表现 |
|------|------|
| 默认 `PREFER_XALPHA=False`（周六） | `signal=NO_DATA`, `data_unavailable=True`, `data_source=none(不可用)｜新浪科创50` —— 行为与改造前一致，未破坏 |
| 临时 `PREFER_XALPHA=True`（当前被墙） | `fetch_kospi_data` 返回 0 行，`LAST_KOSPI_SOURCE=none`，**未崩溃** → xalpha 超时安全回退东财，双源容错生效 |
| xalpha 代码格式 | `YH-^KS11` 正确命中 vinfo 雅虎分支（路径 OK，仅缺网络） |

## 六、用户操作指引

- **当前沙箱/无代理环境**：无需改动，`korea_conduit` 工作日自动走东财、周末优雅降级（与改造前一致）。
- **若部署环境可访问雅虎或 investing.com（如配代理）**：
  将 `market_monitor/analysis/korea_conduit.py` 顶部 `PREFER_XALPHA = False` 改为 `True`，
  `korea_conduit` 即自动改用 xalpha 取 KOSPI，实现用户"从 xalpha 包获取"的目标。
- 半导体代理端（科创50 `sh000688`）仍走新浪 L1 源，未改动，运行正常。

---
附：探测脚本 `scripts/research/probe_xalpha_kospi.py`、`scripts/research/probe_xalpha_kospi2.py`、改造验证 `scripts/research/probe_korea_xalpha.py`。
