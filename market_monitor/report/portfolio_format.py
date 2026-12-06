"""持仓报告的文本格式化与指标状态判定。

从 ProfessionalETFReportGenerator 拆出的 mixin，方法仍通过 self 协作。
"""


class PortfolioFormatMixin:
    def _escape(self, text: str) -> str:
        """转义XML特殊字符"""
        if not text:
            return ""
        return (text.replace('&', '&amp;')
                    .replace('<', '&lt;')
                    .replace('>', '&gt;'))

    def _fmt_profit(self, p: float) -> str:
        """格式化盈亏"""
        return ("🟢 " if p >= 0 else "🔴 ") + f"{p:+.2f}%"

    def _rsi_status(self, rsi: float):
        """RSI状态"""
        if rsi < 30: return f"🔴{rsi:.1f}", "超卖"
        elif rsi < 40: return f"🟠{rsi:.1f}", "偏弱"
        elif rsi < 60: return f"⚪{rsi:.1f}", "中性"
        elif rsi < 70: return f"🟡{rsi:.1f}", "偏强"
        else: return f"🟢{rsi:.1f}", "超买"

    def _pos_status(self, pos: float):
        """位置状态"""
        if pos < 20: return "🔴低位", f"{pos:.0f}%"
        elif pos < 40: return "🟠偏下", f"{pos:.0f}%"
        elif pos < 60: return "⚪中性", f"{pos:.0f}%"
        elif pos < 80: return "🟡偏上", f"{pos:.0f}%"
        else: return "🟢高位", f"{pos:.0f}%"

    def _zx_signal(self, r: dict):
        """知行信号状态"""
        zx_short = r.get('zx_short', 0)
        zx_long = r.get('zx_long', 0)
        close = r.get('close', 0)
        
        if zx_short > zx_long and close > zx_short:
            return "🟢金叉多头", "白>黄，收在白线上"
        elif zx_short > zx_long and close <= zx_short:
            return "🟡偏弱多头", "白>黄，收在白线下"
        else:
            return "🔴空头排列", "白<黄"

    def _kdj_status(self, r: dict):
        """KDJ状态"""
        k, d, j = r.get('kdj_k', 0), r.get('kdj_d', 0), r.get('kdj_j', 0)
        if k < 20: return f"🔴{k:.0f}", "超卖"
        elif k > 80: return f"🟢{k:.0f}", "超买"
        elif k > d and d > 50: return f"🟡{k:.0f}", "金叉"
        else: return f"⚪{k:.0f}", "中性"

    def _macd_status(self, r: dict):
        """MACD状态"""
        hist = r.get('macd_hist', 0)
        return ("🟢红柱", "多方") if hist > 0 else ("🔴绿柱", "空方")

    def _get_action(self, r: dict):
        """获取操作建议"""
        sig = r.get('signal', '')
        rsi = r.get('rsi14', 50)
        
        if sig == 'BUY':
            if rsi > 70: return "持有/减仓"
            elif rsi < 30: return "加仓机会"
            return "持有"
        elif sig == 'HOLD_BULL':
            if rsi < 30: return "关注"
            return "观望"
        else:
            if rsi < 30: return "等待"
            return "减仓"

