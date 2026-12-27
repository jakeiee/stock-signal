---
name: feishu-bitable-ops
description: 飞书多维表格（Base）双模集成、字段探查、写权限防火墙更新与 OpenAPI/lark-cli 排障标准操作流程（SOP）。
---

# 飞书多维表格双模运维 SOP

## 适用场景
新增/修改飞书表 1（`articles`）、表 2（`decisions`）、表 3（`rules`）字段映射、写策略，或排查云端 OpenAPI 写入报错（如 `1254068 URLFieldConvFail`、`DatetimeFieldConvFail`）时加载。

## 4 步闭环流程
1. **实表探查（先看真值，不靠猜）**：
   - 运行 `lark-cli base +field-list` 或 `OpenApiAdapter.list_fields` 获取精确 `field_id`、`type`（特别留意 `type=5` DateTime、`type=15` Url、`type=18/21` Link、`type=3/4` Select/MultiSelect）与所有选项精确字面量。
2. **同步配置与写防火墙**：
   - 更新 `config/decision_sync.json` 的 `field_map.<table_key>` 与 `table_write_policies.<table_key>`（严格划分 `create_only_draft_fields` / `script_fill_if_empty_fields` / `script_exclusive_fields` / `human_immutable_fields`）。
3. **双模单元测试与实机校验**：
   - 校验 `decision_ops/feishu_bitable.py` 对 `openapi` 与 `lark-cli` 两种格式转换；
   - 运行 `PYTHONPATH=. .venv/bin/python -m unittest tests.test_decision_ops tests.test_research_loop`；
   - 运行 `PYTHONPATH=. .venv/bin/python scripts/sync_feishu_decisions.py --check` 与 `scripts/run_research_loop.py --check --adapter openapi`。
4. **用户视角视图抽检（不可跳过）**：
   - 写入后按目标 `view_id`（如 `articles.views.inbox`）只读抽查最近 3 条记录，确认可见列填充完整、内容无噪音、存量人类列 0 覆写。

## 常见报错速查
- `code=1254068 URLFieldConvFail`：OpenAPI `type=15` Url 列必须传 `{"link": "https://...", "text": "..."}`，且须过滤非 `http(s)://` 链接。
- `WriteFirewallViolation`：检查是否误把 `script_fill_if_empty_fields` 写入非空存量行，或试图写入 `human_immutable_fields` / 表 3 非 `"草案待审"` 状态。
