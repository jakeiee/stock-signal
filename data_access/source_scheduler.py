"""数据源调度器 —— 按注册表优先级自动选择并降级。

背景：注册表 `source_registry.py` 解决了「有哪些源、什么状态、什么优先级」，
但取数代码仍在各模块手写 try/except 降级链（20 余处），导致：
  - 链路顺序与注册表脱节，注册表改了优先级但代码不生效；
  - 每次失败都要重复写降级、缓存回退和错误拼接逻辑；
  - 无法统一观测「某指标最终用了哪个源、跳过了哪些源」。

本模块提供 `resolve()`：按注册表 priority 依次尝试候选取数函数，
返回首个成功结果，并记录完整尝试轨迹。

设计约束：
  - 只做调度，不改变各数据源的取数实现；
  - 候选函数由调用方提供，注册表只决定「顺序」与「是否可用」；
  - 全部失败时必须返回明确错误，绝不静默返回空数据；
  - 不读取陈旧缓存冒充正常数据（缓存回退由调用方显式声明）。
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from data_access.source_registry import (
    DataSource,
    UNAVAILABLE_METRICS,
    get_sources_for,
)


@dataclass(frozen=True)
class Attempt:
    """单次取数尝试的记录。"""

    source_key: str
    priority: int
    status: str
    ok: bool
    error: Optional[str] = None

    def describe(self) -> str:
        if self.ok:
            return f"p{self.priority} {self.source_key}({self.status}) ✓"
        return f"p{self.priority} {self.source_key}({self.status}) ✗ {self.error}"


@dataclass
class Resolution:
    """调度结果。

    Attributes:
        metric: 指标标识。
        value: 成功时的返回值；失败为 None。
        source_key: 最终采用的源 key；失败为 None。
        attempts: 完整尝试轨迹（含被跳过的源）。
        error: 全部失败时的错误描述。
    """

    metric: str
    value: Any = None
    source_key: Optional[str] = None
    attempts: List[Attempt] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.value is not None

    def trace(self) -> str:
        """生成可读的调度轨迹，用于日志与报告。"""
        if not self.attempts:
            return f"{self.metric}: 无候选数据源"
        lines = [f"{self.metric}: " + " → ".join(a.describe() for a in self.attempts)]
        if self.ok:
            lines.append(f"  采用 {self.source_key}")
        else:
            lines.append(f"  全部失败: {self.error}")
        return "\n".join(lines)


def resolve(
    metric: str,
    providers: Dict[str, Callable[[], Any]],
    *,
    strict_registry: bool = True,
) -> Resolution:
    """按注册表优先级依次尝试候选取数函数。

    Args:
        metric: 指标标识，必须在注册表中登记。
        providers: {source_key: 无参取数函数}。只需提供实际实现了的源，
            注册表中登记但未提供函数的源会被记为「未实现」并跳过。
        strict_registry: 为 True 时，候选顺序与可用性完全由注册表决定；
            为 False 时，允许按 providers 的插入顺序尝试（用于过渡期）。

    Returns:
        Resolution：首个成功的结果与完整尝试轨迹。

    Raises:
        KeyError: strict_registry=True 且 metric 未在注册表登记时。
    """
    registered = get_sources_for(metric)
    if strict_registry and not registered:
        raise KeyError(
            f"指标 {metric} 未在 data_access.source_registry 中登记，"
            f"请先登记数据源再调度"
        )

    attempts: List[Attempt] = []
    errors: List[str] = []

    # 候选顺序：严格模式只允许注册表 provider；宽松模式才追加未登记 provider。
    ordered: List[Tuple[Optional[DataSource], str]] = []
    seen = set()
    for src in registered:
        if src.key in providers:
            ordered.append((src, src.key))
            seen.add(src.key)
    if not strict_registry:
        for key in providers:
            if key not in seen:
                ordered.append((None, key))

    for src, key in ordered:
        priority = src.priority if src else 99
        status = src.status if src else "unregistered"

        if src is not None and not src.usable:
            reason = f"注册表状态为 {src.status}，跳过"
            attempts.append(Attempt(key, priority, status, False, reason))
            errors.append(f"{key}: {reason}")
            continue

        fn = providers[key]
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 - 调度器需捕获全部取数异常
            reason = f"{type(exc).__name__}: {exc}"
            attempts.append(Attempt(key, priority, status, False, reason))
            errors.append(f"{key}: {reason}")
            continue

        if value is None:
            reason = "返回 None（视为取数失败）"
            attempts.append(Attempt(key, priority, status, False, reason))
            errors.append(f"{key}: {reason}")
            continue

        attempts.append(Attempt(key, priority, status, True))
        return Resolution(metric=metric, value=value, source_key=key,
                          attempts=attempts)

    unavailable_note = UNAVAILABLE_METRICS.get(metric)
    error = "；".join(errors) if errors else "无候选数据源"
    if unavailable_note:
        error = f"{error}｜已知无源原因：{unavailable_note}"

    return Resolution(metric=metric, attempts=attempts, error=error)


def usable_chain(metric: str) -> List[str]:
    """返回某指标当前可用的源 key 顺序，便于日志与文档。"""
    return [s.key for s in get_sources_for(metric) if s.usable]


def describe_metric(metric: str) -> str:
    """生成某指标的完整链路说明（主备、状态、范围）。"""
    srcs = get_sources_for(metric)
    if not srcs:
        return f"{metric}: 未登记"
    lines = [f"{metric}:"]
    for src in srcs:
        mark = "✓" if src.usable else "✗"
        lines.append(
            f"  {mark} p{src.priority} {src.key} [{src.status}] "
            f"{src.name} — {src.scope}"
        )
    note = UNAVAILABLE_METRICS.get(metric)
    if note:
        lines.append(f"  已知无源: {note}")
    return "\n".join(lines)
