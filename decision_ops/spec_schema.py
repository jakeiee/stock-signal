"""客观判定与失效触发器 Machine-Readable Spec v1 解析与强校验。

支持 7 类大类资产确定性算子（可由 ALL / ANY 组合）：
  1. return_pct         标的区间含息复权涨跌幅（默认 adjust="hfq"）
  2. excess_return_pct  标的相对基准超额收益（严禁跨币种裸减）
  3. valuation_pct      估值水平或历史分位
  4. dividend_yield     红利指数股息率或与 CN10Y 利差
  5. macro_rate         中美 10Y 国债收益率或利差
  6. drawdown           自起点或区间峰值的最大回撤（负小数，如 -0.15）
  7. price_level        标的或黄金价格阈值
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

SUPPORTED_VERSION = "1.0"
SUPPORTED_LOGICS = frozenset({"ALL", "ANY"})
SUPPORTED_OPS = frozenset({">", ">=", "<", "<=", "==", "!="})
SUPPORTED_METRICS = frozenset(
    {
        "return_pct",
        "excess_return_pct",
        "valuation_pct",
        "dividend_yield",
        "macro_rate",
        "drawdown",
        "price_level",
    }
)
SUPPORTED_ADJUSTMENTS = frozenset({"hfq", "qfq", "none", "", "cumulative_nav"})
SUPPORTED_DRAWDOWN_MODES = frozenset({"from_entry", "from_peak"})


@dataclass(frozen=True)
class RuleSpec:
    metric: str
    op: str
    threshold: float
    symbol: Optional[str] = None
    benchmark: Optional[str] = None
    series: Optional[str] = None
    adjust: str = "hfq"
    mode: str = "from_entry"
    base_date: Optional[str] = None
    max_staleness_days: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "metric": self.metric,
            "op": self.op,
            "threshold": self.threshold,
        }
        if self.symbol is not None:
            out["symbol"] = self.symbol
        if self.benchmark is not None:
            out["benchmark"] = self.benchmark
        if self.series is not None:
            out["series"] = self.series
        if self.metric in {"return_pct", "excess_return_pct", "drawdown", "price_level"}:
            out["adjust"] = self.adjust
        if self.metric == "drawdown":
            out["mode"] = self.mode
        if self.base_date is not None:
            out["base_date"] = self.base_date
        if self.max_staleness_days is not None:
            out["max_staleness_days"] = self.max_staleness_days
        return out


@dataclass(frozen=True)
class SpecV1:
    version: str
    logic: str
    rules: Tuple[RuleSpec, ...]

    def canonical_json(self) -> str:
        payload = {
            "version": self.version,
            "logic": self.logic,
            "rules": [r.to_dict() for r in self.rules],
        }
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    status: str  # VALID | SPEC_ERROR | EMPTY
    spec: Optional[SpecV1] = None
    errors: Tuple[str, ...] = field(default_factory=tuple)


def _strip_json_code_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return stripped


def _validate_rule(raw: Any, index: int) -> Tuple[Optional[RuleSpec], List[str]]:
    errors: List[str] = []
    prefix = f"rules[{index}]"
    if not isinstance(raw, dict):
        return None, [f"{prefix} 必须为 JSON 对象"]

    metric = str(raw.get("metric", "")).strip()
    if metric not in SUPPORTED_METRICS:
        errors.append(f"{prefix}.metric={metric!r} 不支持，允许: {sorted(SUPPORTED_METRICS)}")

    op = str(raw.get("op", "")).strip()
    if op not in SUPPORTED_OPS:
        errors.append(f"{prefix}.op={op!r} 不支持，允许: {sorted(SUPPORTED_OPS)}")

    threshold_raw = raw.get("threshold")
    threshold: Optional[float] = None
    if isinstance(threshold_raw, bool) or not isinstance(threshold_raw, (int, float)):
        errors.append(f"{prefix}.threshold 必须为有限数字")
    else:
        threshold = float(threshold_raw)
        if not math.isfinite(threshold):
            errors.append(f"{prefix}.threshold 不能为 NaN/Inf")

    symbol = raw.get("symbol")
    if symbol is not None:
        symbol = str(symbol).strip()
    benchmark = raw.get("benchmark")
    if benchmark is not None:
        benchmark = str(benchmark).strip()
    series = raw.get("series")
    if series is not None:
        series = str(series).strip()

    adjust = str(raw.get("adjust", "hfq")).strip()
    if adjust not in SUPPORTED_ADJUSTMENTS:
        errors.append(f"{prefix}.adjust={adjust!r} 不支持，允许: {sorted(SUPPORTED_ADJUSTMENTS)}")

    mode = str(raw.get("mode", "from_entry")).strip()
    if metric == "drawdown" and mode not in SUPPORTED_DRAWDOWN_MODES:
        errors.append(f"{prefix}.mode={mode!r} 不支持，允许: {sorted(SUPPORTED_DRAWDOWN_MODES)}")

    base_date = raw.get("base_date")
    if base_date is not None:
        base_date = str(base_date).strip()
        if len(base_date) != 10 or base_date[4] != "-" or base_date[7] != "-":
            errors.append(f"{prefix}.base_date={base_date!r} 必须为 YYYY-MM-DD")

    max_staleness_days = raw.get("max_staleness_days")
    if max_staleness_days is not None:
        if isinstance(max_staleness_days, bool) or not isinstance(max_staleness_days, int) or max_staleness_days < 0:
            errors.append(f"{prefix}.max_staleness_days 必须为非负整数")

    # 按算子强校验必填标识
    if metric in {"return_pct", "drawdown", "price_level"} and not symbol:
        errors.append(f"{prefix} ({metric}) 必须提供 symbol（如 etf:510880 / gold:sge）")
    if metric == "excess_return_pct":
        if not symbol or not benchmark:
            errors.append(f"{prefix} (excess_return_pct) 必须同时提供 symbol 和 benchmark")
    if metric in {"valuation_pct", "dividend_yield", "macro_rate"} and not (series or symbol):
        errors.append(f"{prefix} ({metric}) 必须提供 series（如 macro:US10Y / dy:csindex:000922）")

    if errors or threshold is None:
        return None, errors

    return (
        RuleSpec(
            metric=metric,
            op=op,
            threshold=threshold,
            symbol=symbol,
            benchmark=benchmark,
            series=series,
            adjust=adjust,
            mode=mode,
            base_date=base_date,
            max_staleness_days=max_staleness_days,
        ),
        [],
    )


def parse_spec(raw: Any) -> Tuple[Optional[SpecV1], List[str]]:
    """解析并校验 Spec v1（支持 JSON 字符串或已反序列化的 dict）。"""
    if raw is None:
        return None, ["EMPTY"]
    if isinstance(raw, str):
        cleaned = _strip_json_code_fence(raw)
        if not cleaned:
            return None, ["EMPTY"]
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            return None, [f"JSON 语法错误: {exc.msg} (pos {exc.pos})"]
    elif isinstance(raw, dict):
        data = raw
    else:
        return None, [f"Spec 必须为 JSON 字符串或对象，实际为 {type(raw).__name__}"]

    if not isinstance(data, dict):
        return None, ["Spec 根节点必须为 JSON 对象"]

    errors: List[str] = []
    version = str(data.get("version", "")).strip()
    if version != SUPPORTED_VERSION:
        errors.append(f"version={version!r} 不支持，当前仅支持 {SUPPORTED_VERSION!r}")

    logic = str(data.get("logic", "ALL")).strip().upper()
    if logic not in SUPPORTED_LOGICS:
        errors.append(f"logic={logic!r} 不支持，允许 ALL 或 ANY")

    rules_raw = data.get("rules")
    if not isinstance(rules_raw, list) or not rules_raw:
        errors.append("rules 必须为非空数组")
        return None, errors

    parsed_rules: List[RuleSpec] = []
    for i, item in enumerate(rules_raw):
        rule, rule_errors = _validate_rule(item, i)
        if rule_errors:
            errors.extend(rule_errors)
        elif rule is not None:
            parsed_rules.append(rule)

    if errors:
        return None, errors

    return SpecV1(version=version, logic=logic, rules=tuple(parsed_rules)), []


def validate_spec_json(raw: Any) -> ValidationResult:
    """统一返回 VALID / SPEC_ERROR / EMPTY 三态校验结果。"""
    spec, errors = parse_spec(raw)
    if errors == ["EMPTY"]:
        return ValidationResult(valid=False, status="EMPTY", spec=None, errors=())
    if errors or spec is None:
        return ValidationResult(valid=False, status="SPEC_ERROR", spec=None, errors=tuple(errors))
    return ValidationResult(valid=True, status="VALID", spec=spec, errors=())


def compare_value(actual: float, op: str, threshold: float) -> bool:
    if op == ">":
        return actual > threshold
    if op == ">=":
        return actual >= threshold
    if op == "<":
        return actual < threshold
    if op == "<=":
        return actual <= threshold
    if op == "==":
        return math.isclose(actual, threshold, rel_tol=1e-9, abs_tol=1e-9)
    if op == "!=":
        return not math.isclose(actual, threshold, rel_tol=1e-9, abs_tol=1e-9)
    raise ValueError(f"Unsupported op: {op}")
