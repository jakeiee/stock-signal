"""宏观交易分析报告生成（HTML）。

用法：
    from market_monitor.report import macro_report
    path = macro_report.generate_and_save(
        capital_data=..., fundamental_data=..., valuation_data=...,
        policy_data=..., global_data=...,
    )

设计原则：
  - 只渲染传入的数据，缺失或取数失败显式标注，不伪造任何指标；
  - 各维度数据结构不统一（可能是 {"data": {...}} 也可能是扁平 dict），
    因此统一做扁平化后以键值表展示；
  - 输出为自包含 HTML，无需外部资源。
"""

from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Dict, Optional

SECTIONS = (
    ("capital", "资金面"),
    ("fundamental", "基本面"),
    ("valuation", "估值"),
    ("policy", "政策面"),
    ("global", "全球市场"),
)

_SKIP_KEYS = {"updated_at", "generated_at", "source"}
_MAX_VALUE_LEN = 120


def _format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return f"{value:,.4f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"
    text = str(value)
    if len(text) > _MAX_VALUE_LEN:
        text = text[:_MAX_VALUE_LEN] + "…"
    return text


def _flatten(value: Any, prefix: str = "") -> Dict[str, Any]:
    """把嵌套 dict 扁平化为 {点分键: 值}，跳过 None 与无意义键。"""
    flat: Dict[str, Any] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _SKIP_KEYS or item is None:
                continue
            name = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(item, dict):
                flat.update(_flatten(item, name))
            else:
                flat[name] = item
    elif value is not None:
        flat[prefix or "value"] = value
    return flat


def _render_section(title: str, payload: Any) -> str:
    if not payload:
        return (
            f'<section><h2>{escape(title)}</h2>'
            "<p class=\"empty\">暂无数据</p></section>"
        )

    flat = _flatten(payload)
    if not flat:
        return (
            f'<section><h2>{escape(title)}</h2>'
            "<p class=\"empty\">暂无有效字段</p></section>"
        )

    rows = []
    for key, value in flat.items():
        if key.endswith("error"):
            if value:
                rows.append(
                    f'<tr class="err"><td>{escape(key)}</td>'
                    f"<td>✗ {escape(_format_value(value))}</td></tr>"
                )
            continue
        rows.append(
            f"<tr><td>{escape(key)}</td><td>{escape(_format_value(value))}</td></tr>"
        )

    body = "\n".join(rows) or '<tr><td colspan="2">暂无有效字段</td></tr>'
    return (
        f'<section><h2>{escape(title)}</h2>'
        f"<table><thead><tr><th>指标</th><th>数值</th></tr></thead>"
        f"<tbody>\n{body}\n</tbody></table></section>"
    )


def build_html_report(report_data: Dict[str, Any]) -> str:
    """构建完整 HTML 报告。"""
    generated_at = report_data.get("generated_at") or datetime.now().strftime("%Y-%m-%d %H:%M")
    sections = "\n".join(
        _render_section(title, report_data.get(key)) for key, title in SECTIONS
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>宏观交易分析报告 {escape(str(generated_at))}</title>
<style>
body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
        margin: 24px auto; max-width: 960px; color: #1f2328; line-height: 1.6; }}
h1 {{ font-size: 22px; margin-bottom: 4px; }}
h2 {{ font-size: 17px; margin: 24px 0 8px; border-left: 4px solid #3370ff; padding-left: 8px; }}
.meta {{ color: #646a73; font-size: 13px; margin-bottom: 16px; }}
table {{ border-collapse: collapse; width: 100%; font-size: 14px; }}
th, td {{ border: 1px solid #dee0e3; padding: 6px 10px; text-align: left; }}
th {{ background: #f5f6f7; width: 40%; }}
tr.err td {{ color: #c62828; }}
.empty {{ color: #8f959e; font-size: 14px; }}
footer {{ margin-top: 32px; color: #8f959e; font-size: 12px; }}
</style>
</head>
<body>
<h1>宏观交易分析报告</h1>
<div class="meta">生成时间：{escape(str(generated_at))}</div>
{sections}
<footer>本报告由 market_monitor 自动生成，仅供参考，不构成投资建议。</footer>
</body>
</html>
"""


def save_html_report(html: str, output_dir: Optional[str] = None) -> Path:
    """保存 HTML 到 output_dir（默认仓库 outputs/），返回文件路径。"""
    folder = Path(output_dir) if output_dir else Path(__file__).resolve().parents[2] / "outputs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"macro_report_{datetime.now().strftime('%Y-%m-%d')}.html"
    path.write_text(html, encoding="utf-8")
    return path


def generate_and_save(
    capital_data: Optional[Dict[str, Any]] = None,
    fundamental_data: Optional[Dict[str, Any]] = None,
    valuation_data: Optional[Dict[str, Any]] = None,
    policy_data: Optional[Dict[str, Any]] = None,
    global_data: Optional[Dict[str, Any]] = None,
    output_dir: Optional[str] = None,
) -> str:
    """生成并保存宏观报告，返回 HTML 文件路径。"""
    report_data = {
        "capital": capital_data or {},
        "fundamental": fundamental_data or {},
        "valuation": valuation_data or {},
        "policy": policy_data or {},
        "global": global_data or {},
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    return str(save_html_report(build_html_report(report_data), output_dir))


def generate_macro_report(report_data: Dict[str, Any]) -> str:
    """兼容旧接口：返回 HTML 字符串。"""
    return build_html_report(report_data)
