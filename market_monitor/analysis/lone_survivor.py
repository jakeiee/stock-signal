"""独苗识别信号门面。

按职责拆分到 lone_survivor_config / _data / _detect / _score / _tracking，
此处统一导出并保留 LoneSurvivorTracker 与自测入口，调用方导入方式不变。
"""
import os
import json
import re
import time
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple
import pandas as pd
import numpy as np

from market_monitor.analysis.lone_survivor_config import (
    KNOWN_CATALYSTS,
    SCORE_CATALYST_MAX,
    SCORE_MOMENTUM_MAX,
    SCORE_PERSISTENCE_MAX,
    SCORE_POSITION_MAX,
    SLAUGHTER_MARKET_DROP,
    SLAUGHTER_UP_RATIO,
    SURVIVOR_MIN_CHANGE,
    TRACKING_CONFIRM_DAYS,
    _CONCEPT_NOISE_PATTERNS,
    _DATA_DIR,
    _TRACKING_FILE,
    _is_concept_noise,
    register_catalyst,
)
from market_monitor.analysis.lone_survivor_data import (
    _count_consecutive,
    _default_breadth,
    _ma,
    _rsi,
    _safe_float,
    fetch_concept_data,
    fetch_industry_data,
    fetch_market_breadth,
    fetch_sector_data,
    fetch_sector_history,
)
from market_monitor.analysis.lone_survivor_detect import (
    detect_slaughter_day,
    find_survivors,
)
from market_monitor.analysis.lone_survivor_score import (
    score_catalyst,
    score_momentum,
    score_persistence,
    score_position,
    score_survivor,
)
from market_monitor.analysis.lone_survivor_tracking import (
    _load_tracking,
    _save_tracking,
    clear_tracking,
    save_survivor_record,
    track_survivor,
)


"""
独苗识别信号模块 — Lone Survivor Detection.

核心逻辑（源自股痴养心博主框架）：
  "通杀日"唯一逆势品种 → 有资金在刻意培养 → 持续观察确认 → 可能成为小主线

数据源（混合方案）：
  - 通杀日判定：东方财富行业板块（~86个），代表真实行业资金流向
  - 独苗识别：东方财富概念板块（~993个，过滤噪声后~200个），精确定位主题

信号流程：
  1. 用行业板块判断是否为通杀日（大面积杀跌）
  2. 如果是通杀日，在概念板块中筛选逆势上涨的"独苗"
  3. 对独苗进行四维打分（逆势力-位置力-持续力-催化力）
  4. 多日追踪确认真假信号

使用示例：
    from market_monitor.analysis.lone_survivor import LoneSurvivorTracker

    tracker = LoneSurvivorTracker()
    result = tracker.detect()
    if result["is_slaughter_day"]:
        for s in result["survivors"]:
            print(f"独苗: {s['name']}, 主线潜力分: {s['total_score']}")
"""

class LoneSurvivorTracker:
    """
    独苗识别追踪器。

    封装完整的独苗识别流程：
      1. detect() — 单日检测
      2. track() — 多日追踪
      3. report() — 生成报告

    使用示例：
        tracker = LoneSurvivorTracker()
        result = tracker.detect()

        if result["is_slaughter_day"] and result["survivors"]:
            for s in result["survivors"]:
                print(f"⚡ 独苗: {s['name']} (主线潜力分: {s['total_score']})")

        # 第二天追踪
        track = tracker.track("机器人", days=3)
        print(f"追踪状态: {track['status']}")
    """

    def __init__(self, save_tracking: bool = True):
        """
        Args:
            save_tracking: 是否自动保存追踪记录到文件
        """
        self.save_tracking = save_tracking
        self.last_result: Optional[Dict] = None

    def detect(
        self,
        date: Optional[str] = None,
        market_change: float = 0.0,
    ) -> Dict[str, Any]:
        """
        单日独苗检测（混合数据源）。

        流程：
          1. 获取行业板块数据（~86个）→ 判断通杀日
          2. 获取概念板块数据（~200个有效）→ 找独苗并打分

        Args:
            date: 日期 YYYYMMDD
            market_change: 大盘涨跌幅

        Returns:
            完整检测结果
        """
        if date is None:
            date = datetime.now().strftime("%Y%m%d")

        print(f"[独苗识别] 开始检测 {date}...", flush=True)

        # 1. 获取行业板块 → 判断通杀日
        industries = fetch_industry_data()
        data_source = "industry"  # 行业板块

        if not industries:
            # 回落：用概念板块兜底（非交易日时行业API可能断连）
            print("[独苗识别] 行业板块不可用，回落使用概念板块")
            concepts = fetch_concept_data()
            industries = concepts
            data_source = "concept_fallback"  # 概念板块兜底，精度降低

        slaughter = detect_slaughter_day(industries, market_change)

        result = {
            "date": date,
            "is_slaughter_day": slaughter["is_slaughter_day"],
            "slaughter_detail": slaughter,
            "survivors": [],
            "total_industries": len(industries),
            "data_source": data_source,
        }

        # 2. 如果通杀日 → 在概念板块中找独苗
        if slaughter["is_slaughter_day"]:
            concepts = fetch_concept_data()

            if not concepts:
                print("[独苗识别] 概念板块不可用")
                self.last_result = result
                return result

            survivors = find_survivors(concepts)

            scored_survivors = []
            for s in survivors:
                scored = score_survivor(s, sector_history=None)
                scored_survivors.append(scored)

                if self.save_tracking and scored["total_score"] >= 40:
                    save_survivor_record(
                        name=scored["name"],
                        date=date,
                        change_pct=scored["change_pct"],
                        close=0,
                        low=0,
                        score=scored["total_score"],
                        level=scored["level"],
                    )

            scored_survivors.sort(key=lambda x: x["total_score"], reverse=True)
            result["survivors"] = scored_survivors

            if scored_survivors:
                names = [s["name"] for s in scored_survivors]
                scores = [s["total_score"] for s in scored_survivors]
                print(f"[独苗识别] 通杀日！发现 {len(scored_survivors)} 个独苗: {list(zip(names, scores))}")
            else:
                print(f"[独苗识别] 通杀日，但无独苗（普杀或普反）")
        else:
            print(f"[独苗识别] 非通杀日（上涨行业 {slaughter['up_ratio']:.1%}）")

        self.last_result = result
        return result

    def track(self, name: str, days: int = TRACKING_CONFIRM_DAYS) -> Dict[str, Any]:
        """
        追踪已识别的独苗。

        Args:
            name: 板块名称
            days: 追踪天数

        Returns:
            追踪结果
        """
        return track_survivor(name, days)

    def list_tracking(self) -> List[Dict]:
        """列出所有正在追踪的独苗。"""
        tracking = _load_tracking()
        return [
            {"name": name, **info}
            for name, info in tracking.items()
        ]

    def report(self) -> Dict[str, Any]:
        """生成信号报告。"""
        tracking = self.list_tracking()

        report = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "active_tracking": len(tracking),
            "survivors_by_level": {
                "potential_mainline": [],
                "watch": [],
                "weak": [],
            },
        }

        for t in tracking:
            level = t.get("level", "WEAK_SIGNAL")
            if level == "POTENTIAL_MAINLINE":
                report["survivors_by_level"]["potential_mainline"].append(t)
            elif level == "WATCH":
                report["survivors_by_level"]["watch"].append(t)
            else:
                report["survivors_by_level"]["weak"].append(t)

        return report

    def _empty_result(self, date: str) -> Dict:
        return {
            "date": date,
            "is_slaughter_day": False,
            "slaughter_detail": {"reasons": ["无板块数据"]},
            "survivors": [],
            "total_sectors": 0,
        }

if __name__ == "__main__":
    # 注册测试催化剂
    register_catalyst("机器人", "宇树科技IPO", "2026-06-01", 15)
    register_catalyst("机器人", "特斯拉Optimus量产", "2026-Q3", 10)

    # 运行检测
    tracker = LoneSurvivorTracker()
    result = tracker.detect()

    print(f"\n{'='*60}")
    print(f"独苗识别报告 - {result['date']}")
    print(f"{'='*60}")
    ds = result.get('data_source', 'unknown')
    ds_label = "行业板块（精）" if ds == "industry" else "概念板块兜底（粗）"
    print(f"数据源: {ds_label}")
    print(f"通杀日: {'是 ✅' if result['is_slaughter_day'] else '否'}")
    print(f"检测板块: {result.get('total_industries', 0)} 个")
    sd = result.get('slaughter_detail', {})
    print(f"上涨占比: {sd.get('up_ratio', 0):.1%}")
    if sd.get('reasons'):
        print(f"判据详情:")
        for r in sd['reasons']:
            print(f"  • {r}")

    if result["survivors"]:
        print(f"\n📌 独苗品种:")
        for s in result["survivors"]:
            print(f"\n  [{s['level']}] {s['name']} ({s['change_pct']:+.2f}%)")
            print(f"  总分: {s['total_score']}/100")
            print(f"  建议: {s['suggestion']}")
            for dim, data in s["breakdown"].items():
                if data["reasons"]:
                    print(f"  {dim}: {data['score']}/{data['max']} → {'; '.join(data['reasons'])}")
    else:
        if result["is_slaughter_day"]:
            print(f"\n无独苗品种（可能是普杀或普反）")

    # 追踪
    if result["survivors"]:
        print(f"\n{'='*60}")
        print(f"追踪确认...")
        for s in result["survivors"][:2]:  # 只追踪前2个
            track = tracker.track(s["name"], days=5)
            print(f"\n  {s['name']}: {track['status']}")
            if track["confirm_signals"]:
                for sig in track["confirm_signals"]:
                    print(f"    {sig}")

