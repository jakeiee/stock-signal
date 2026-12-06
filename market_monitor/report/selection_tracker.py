"""
选股效果追踪模块。

追踪选股推荐的实际表现，统计命中率和胜率。

使用示例：
    from market_monitor.report.selection_tracker import SelectionTracker
    
    tracker = SelectionTracker()
    tracker.track_recommendations("2026-06-28", recommendations)
    perf = tracker.check_performance("2026-07-05")  # 7天后检查
    stats = tracker.get_tracking_stats()
"""

from typing import Dict, List, Optional
from market_monitor.data.portfolio_db import get_db, PortfolioDB


class SelectionTracker:
    """选股效果追踪器"""
    
    def __init__(self, db: PortfolioDB = None):
        self.db = db or get_db()
    
    def track_recommendations(self, date: str, recommendations: List[Dict]) -> int:
        """记录选股推荐到数据库。
        
        Args:
            date: 推荐日期
            recommendations: [{code, name, signal, total_score, kdj_j, etf_type, price}, ...]
        
        Returns:
            写入记录数
        """
        return self.db.track_recommendation(date, recommendations)
    
    def _price_pair(self, code: str, rec_date: str, check_date: str):
        """用同一序列取推荐日与检查日价格，保证两端口径一致。

        有指数映射时用指数收盘价，否则用 ETF 累计净值；取不到返回 None。
        """
        from pathlib import Path

        import pandas as pd

        from data_access.market.etf_history import PublicFundTotalValue
        from data_access.market.ohlcv import fetch_index_ohlcv
        from market_monitor.data.etf_index_mapping import lookup_by_etf_code

        mapping = lookup_by_etf_code(code)
        if mapping and mapping.get("xa_code"):
            res = fetch_index_ohlcv(
                mapping["xa_code"],
                start_date=rec_date.replace("-", ""),
                end_date=check_date.replace("-", ""),
            )
            frame = res.get("df")
        else:
            cache_dir = Path(__file__).resolve().parents[2] / "data" / "history" / "fund_total_value"
            try:
                frame = PublicFundTotalValue(cache_dir).fetch(code).frame
            except Exception:
                frame = None

        if frame is None or frame.empty:
            return None

        frame = frame.copy()
        frame["date"] = pd.to_datetime(frame["date"])
        rec = frame[frame["date"] <= pd.to_datetime(rec_date)]
        chk = frame[frame["date"] <= pd.to_datetime(check_date)]
        if rec.empty or chk.empty:
            return None
        return float(rec["close"].iloc[-1]), float(chk["close"].iloc[-1])

    def check_performance(self, date: str) -> Dict:
        """检查7天前推荐标的的实际表现，并更新数据库。

        实际价格通过 data_access 获取，且推荐日与检查日使用同一序列，
        避免两端口径不一致导致 7 日收益失真。

        Args:
            date: 检查日期（当天）

        Returns:
            {total, hits, misses, hit_rate, avg_return, details}
        """
        from datetime import datetime as dt, timedelta
        target_date = (dt.strptime(date, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")

        result = self.db.check_performance(date)

        if result["total"] > 0 and any(d.get('actual_return_7d') is None for d in result.get('details', [])):
            failures = []
            for detail in result['details']:
                if detail.get('actual_return_7d') is not None:
                    continue
                code = detail['etf_code']
                prices = self._price_pair(code, target_date, date)
                if prices is None:
                    failures.append(code)
                    continue
                rec_price, check_price = prices
                self.db.update_tracking(
                    code, target_date, check_price, date, price_at_rec=rec_price,
                )

            if failures:
                print(f"[选股追踪] 无法回填实际表现: {', '.join(failures)}")

            # 重新查询
            result = self.db.check_performance(date)

        return result
    
    def get_tracking_stats(self) -> Dict:
        """获取累计追踪统计（胜率/命中率/平均收益）。"""
        return self.db.get_tracking_stats()
    
    def get_tracking_summary_text(self) -> str:
        """生成追踪摘要文本（用于飞书报告）。"""
        stats = self.get_tracking_stats()
        if stats["total_checked"] == 0:
            return "暂无追踪数据"
        
        lines = [
            f"📊 选股追踪统计",
            f"累计检查 {stats['total_checked']} 条",
            f"命中率 {stats['hit_rate']:.0f}%（{stats['hits']}/{stats['total_checked']}）",
            f"平均7日收益 {stats['avg_return_7d']:+.2f}%",
        ]
        return "\n".join(lines)
