# Golden Pit 事件驱动层 / 保底权重 — 实现与验证

> 实现日期：2026-07-19 ｜ 目标：让 golden_pit 这一"高 IC 但被优化器清零"的稀有事件信号，真正作用于仓位。

## 一、要解决的问题

golden_pit 在 `opt_weights.json` 中权重 = 0：稠密 walk-forward 优化器在滚动 1 年训练窗里几乎 0 触发（6.5 年全样本仅 2 次 GOLDEN_PIT、31 次 PENDING）→ 该信号列近似常数 → 被压到 0，对实盘零贡献。但它单信号 IC 最高（+0.098）、触发后方向全正。

**结论**：不能用"调权重"解决（优化器学不会用年触发 0.3 次的信号），必须换机制——**事件驱动层**。

## 二、机制设计

在合成层（`composite = Σ wᵢ·tiltᵢ·confᵢ`）之上，**当 golden_pit 真正触发时，绕过优化器 0 权重，直接给 composite 加一个保底倾斜**：

| 判定 | 保底加成（overlay） | 含义 |
|---|---|---|
| GOLDEN_PIT | **+0.60** | 确认黄金坑（超卖+逻辑未破）→ 强低吸 |
| PENDING_CONFIRMATION | **+0.30** | 超卖待确认 → 温和低吸 |
| VALUE_TRAP | **−0.50** | 逻辑松动 → 反向（防接飞刀） |
| NOT_OVERSOLD / 其他 | 0 | 不触发，不动 |

仓位公式不变：`position = clip(BASE + BETA·composite, FLOOR=0.2, CAP=0.8)`。
保底加成经 BETA=0.3 放大：GOLDEN_PIT 触发日仓位 +0.18（被 CAP 0.8 截断），VALUE_TRAP −0.15。

映射集中定义在 `signals/replay.py::GOLDEN_PIT_OVERLAY`（单一事实来源，live 与回测共用）。

## 三、代码改动

1. **`signals/replay.py`**：新增 `GOLDEN_PIT_OVERLAY` 字典 + `golden_pit_overlay(verdict, available)` 辅助函数。
2. **`signals/l3/position_manager.py`**：
   - `_weighted_synthesis` 在合成后调用 `_apply_golden_pit_overlay()`，把加成写入 `composite` 与 `per_signal["golden_pit"]`（标记 `used=True, note="事件驱动层·保底权重"`），返回 `golden_pit_overlay` 标志。
   - `_rule_based` 修正旧矛盾：原来 golden pit 触发会"降至 40%"，与博主"低吸"方法论相反 → 改为"不额外减仓，加仓由事件层处理"；VALUE_TRAP 仍降仓至 30%（规则法保守）。
3. **`backtesting/signals/engine.py`**：
   - `build_panel` 记录 `golden_pit_verdict` 列。
   - `walk_forward` 在测试窗对触发日施加相同保底加成（与 live 一致）。
   - 新增 `_golden_pit_oos_study()`：统计测试期触发日 vs 非触发日的未来收益与仓位，作为 OOS 验证。

## 四、验证结果

### A. 单测（live 合成，`tests/test_gp_overlay.py`）
| 判定 | composite | 仓位 | 事件层 |
|---|---|---|---|
| NOT_OVERSOLD | +0.3285 | 60% | 否 |
| PENDING | +0.6285 | 69% | 是（+0.30） |
| GOLDEN_PIT | +0.9285 | 78% | 是（+0.60） |
| VALUE_TRAP | −0.1715 | 45% | 是（−0.50） |

断言通过：GOLDEN_PIT 比 NOT_OVERSOLD 仓位 **+18%**，确认绕过优化器 0 权重生效。

### B. 样本外回测（walk-forward 2020-01 ~ 2026-07-10，含事件层）
- 策略夏普 **0.130** vs 基准 0.122（上一版无事件层 0.125 → 微升）；最大回撤 −15.65% vs 基准 −35.19%（上一版 −16.33% → 略优）。
- **golden_pit 事件层 OOS 验证（测试期 1323 日）**：
  - 触发日 **28** 天（占 2.1%）；
  - 触发日未来收益 **+2.62%** vs 非触发 **+0.06%** → 事件层精准命中高收益日；
  - 触发日平均仓位 **0.638** vs 非触发 **0.482** → 正确加仓；
  - 分判定：GOLDEN_PIT n=1 → 收益 +4.40%、仓位 0.80（封顶）；PENDING n=27 → 收益 +2.55%、仓位 0.632。

## 五、结论与边界

- ✅ 已实现并验证：golden_pit 从"对实盘零贡献"变为**触发日自动加仓 13~18 个百分点**，且这些触发日恰是样本外高收益日（+2.6% vs +0.06%）。
- ✅ 与回测框架一致：live 合成与 walk-forward 使用同一 `GOLDEN_PIT_OVERLAY`，OOS 不含未来函数（verdict 由 as_of 当日历史+博主逻辑判定）。
- ⚠️ 仍属稀有机会：年触发约 2% 交易日，对组合年化夏普是"锦上添花"而非主驱动；主驱动仍是 volume_pivot + emotional_logic。
- ⚠️ 保底加成幅度（+0.6/+0.3/−0.5）为方法论经验值，非回测优化得出；如需更激进/保守可改 `GOLDEN_PIT_OVERLAY`。
- 相关文件：`docs/research/golden_pit_backtest_review.md`（回测现状复盘）、`scripts/research/diag_golden_pit.py`（触发频率诊断）、`tests/test_gp_overlay.py`（单测）。
