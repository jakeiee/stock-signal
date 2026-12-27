---
description: stock-signal 架构分层、飞书双模防火墙、CI 洁净检出与用户视角交付验收硬红线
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
