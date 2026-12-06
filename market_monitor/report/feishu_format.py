"""飞书卡片的格式化与风险/观察清单收集工具。

从 market_monitor/report/feishu.py 拆出。
"""


def _score_icon(score, neutral_threshold=0.3):
    """根据得分返回图标"""
    if score >= neutral_threshold:
        return "🟢"
    elif score <= -neutral_threshold:
        return "🔴"
    else:
        return "🟡"

def _score_to_position(comp_score, znz_signal, cap_score, fun_score, pol_score, glb_score):
    """根据信号计算仓位建议"""
    znz_pos = znz_signal.get("position_suggest", "0-10%") if znz_signal and isinstance(znz_signal, dict) else "0-10%"
    return znz_pos, "指南针活跃市值信号"

def _collect_risks(report_data):
    """收集风险点"""
    risks = []
    # 简化的风险收集逻辑
    return risks

def _collect_watchlist(report_data):
    """收集关注事项"""
    watchlist = []
    # 简化的关注事项收集逻辑
    return watchlist

def _fmt(num, format_str=".1f"):
    """格式化数字"""
    try:
        return format(num, format_str)
    except:
        return str(num)

def _chg_str(val):
    """格式化涨跌幅"""
    if val is None:
        return "--"
    sign = "+" if val >= 0 else "-"
    return f"{sign}{abs(val):.2f}%"
