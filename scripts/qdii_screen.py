#!/usr/bin/env python3
"""标普500 / 纳斯达克100 基金「可买清单」筛选。

目标：每天回答两个问题——
  1. 场外：哪些基金开放申购，且日累计额度 > 阈值（默认 1000 元）？
  2. 场内：哪些 ETF 的溢价率 < 阈值（默认 5%，IOPV 校正后）？
不满足条件的也按「最接近可用」排序输出，因为额度紧张时达标清单经常为空。

用法：
    python scripts/qdii_screen.py            # 终端输出 + 飞书推送
    python scripts/qdii_screen.py --check    # 仅终端输出，不推送
    python scripts/qdii_screen.py --no-shadow  # 不写影子验证日志
"""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from datetime import date
from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from data_access.market import qdii_screen as ds  # noqa: E402

CONFIG_PATH = ROOT / "config" / "qdii_watchlist.toml"
# 影子验证日志是时点观测、无法重新生成，因此放在受版本管理的 data/ 下
# （data/history/ 已被 gitignore，无法回写仓库）。
SHADOW_PATH = ROOT / "data" / "qdii_iopv_shadow.csv"


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def build_onshore_frame(
    config: dict,
    quotes: Dict[str, dict],
    nav_map: Dict[str, dict],
    futures: Dict[str, dict],
    fx: dict,
) -> pd.DataFrame:
    """场内 ETF 溢价率表（静态口径 + IOPV 校正口径）。"""
    beta = float(config["iopv"].get("beta", 1.0))
    fut_ret_by_index: Dict[str, float] = {}
    for index_code, item in futures.items():
        if item.get("prev_settle"):
            fut_ret_by_index[index_code] = item["price"] / item["prev_settle"] - 1.0
    fx_ret = fx["price"] / fx["prev_close"] - 1.0 if fx and fx.get("prev_close") else 0.0

    rows: List[dict] = []
    for item in config["onshore"]:
        code = item["code"]
        quote = quotes.get(code)
        nav_info = nav_map.get(code)
        if not quote or not nav_info:
            continue
        price = float(quote["price"])
        nav = float(nav_info["nav"])
        fut_ret = fut_ret_by_index.get(item["index"], 0.0)
        iopv = ds.estimate_iopv(nav, fut_ret, fx_ret, beta=beta)
        rows.append(
            {
                "code": code,
                "name": item["name"],
                "index": item["index"],
                "price": price,
                "nav": nav,
                "nav_date": nav_info["nav_date"],
                "fut_ret_pct": round(fut_ret * 100, 3),
                "fx_ret_pct": round(fx_ret * 100, 3),
                "static_premium_pct": round((price / nav - 1.0) * 100, 2),
                "iopv": round(iopv, 4),
                "iopv_premium_pct": round((price / iopv - 1.0) * 100, 2),
            }
        )
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    return frame.sort_values("iopv_premium_pct").reset_index(drop=True)


def build_offshore_frame(config: dict, status: pd.DataFrame) -> pd.DataFrame:
    """场外基金申购状态与日额度表。

    暂停申购、封闭期等状态下东财仍会残留一个日额度数字，直接拿它排序会把
    已停售的基金排到前面，因此只有「开放申购 / 限大额」才认额度，其余一律
    记为 0。
    """
    pool = pd.DataFrame(config["offshore"])[["code", "name", "index"]]
    merged = pool.merge(status, on="code", how="left", suffixes=("", "_src"))
    merged["daily_limit"] = pd.to_numeric(merged["daily_limit"], errors="coerce")
    merged["is_open"] = merged["apply_status"].eq("开放申购")
    sells = merged["apply_status"].isin(["开放申购", "限大额"])
    merged["effective_limit"] = merged["daily_limit"].where(sells, 0.0).fillna(0.0)
    return merged.sort_values(
        ["effective_limit", "is_open"], ascending=[False, False]
    ).reset_index(drop=True)


def evaluate(config: dict, onshore: pd.DataFrame, offshore: pd.DataFrame) -> dict:
    """按阈值判定达标清单。"""
    max_premium = float(config["thresholds"]["max_premium_pct"])
    min_limit = float(config["thresholds"]["min_daily_limit_cny"])

    hit_onshore = onshore[onshore["iopv_premium_pct"] < max_premium] if not onshore.empty else onshore
    hit_offshore = offshore[
        offshore["is_open"] & (offshore["effective_limit"] > min_limit)
    ]
    return {
        "max_premium_pct": max_premium,
        "min_daily_limit_cny": min_limit,
        "onshore_hit": hit_onshore,
        "offshore_hit": hit_offshore,
    }


INDEX_LABELS = {"SPX": "标普", "NDX": "纳指"}


def _format_cny(amount: float) -> str:
    if amount >= 1e8:
        return "不限额"
    if amount >= 10000 and amount % 10000 == 0:
        return f"{int(amount // 10000)}万元"
    if amount >= 10000:
        return f"{amount / 10000:.1f}万元"
    return f"{amount:.0f}元"


def _summarize_offshore_index(offshore: pd.DataFrame, index_code: str) -> str:
    label = INDEX_LABELS.get(index_code, index_code)
    sub = offshore[offshore["index"] == index_code] if not offshore.empty else offshore
    if sub.empty:
        return f"{label} 无数据"
    max_limit = float(sub["effective_limit"].max())
    if max_limit <= 0:
        return f"{label} 全暂停"
    top_count = int((sub["effective_limit"] == max_limit).sum())
    return f"{label} 最高{_format_cny(max_limit)}({top_count}只)"


def _summarize_onshore_index(
    onshore: pd.DataFrame, index_code: str, corrected: bool
) -> str:
    label = INDEX_LABELS.get(index_code, index_code)
    col = "iopv_premium_pct" if corrected else "static_premium_pct"
    sub = onshore[onshore["index"] == index_code] if not onshore.empty else onshore
    if sub.empty or sub[col].dropna().empty:
        return f"· {label}：无数据"
    ordered = sub.sort_values(col)
    best = ordered.iloc[0]
    low = float(best[col])
    high = float(ordered.iloc[-1][col])
    return (
        f"· {label}最低：{best['code']} {best['name']} {low:+.2f}%"
        f"（区间 {low:+.2f}%~{high:+.2f}%）"
    )


def render_feishu_text(
    config: dict,
    onshore: pd.DataFrame,
    offshore: pd.DataFrame,
    result: dict,
    corrected: bool,
    stale_note: str,
) -> str:
    """生成飞书精简推送消息（平时 5 行内，达标时展开全部达标标的）。"""
    off_hit = result["offshore_hit"]
    on_hit = result["onshore_hit"] if corrected else onshore.iloc[0:0]
    hit_count = len(off_hit) + len(on_hit)

    prefix = "🚨 " if hit_count else ""
    status_tag = "（休市降级）" if not corrected else ""
    lines: List[str] = [
        f"{prefix}QDII 可买清单 {date.today().isoformat()}｜达标 {hit_count} 只{status_tag}"
    ]

    min_limit = _format_cny(result["min_daily_limit_cny"])
    if off_hit.empty:
        off_parts = [
            _summarize_offshore_index(offshore, idx) for idx in ("SPX", "NDX")
        ]
        lines.append(f"场外：无达标（阈值 >{min_limit}｜{'；'.join(off_parts)}）")
    else:
        lines.append(f"场外达标（{len(off_hit)} 只，阈值 >{min_limit}）：")
        for _, row in off_hit.iterrows():
            lines.append(
                f"· {row['code']} {row['name']}  {_format_cny(float(row['effective_limit']))}"
            )

    max_prem = result["max_premium_pct"]
    if not corrected:
        lines.append("场内：未判定（休市，仅静态溢价）")
        for idx in ("SPX", "NDX"):
            lines.append(_summarize_onshore_index(onshore, idx, corrected=False))
    else:
        fut_parts: List[str] = []
        for idx in ("SPX", "NDX"):
            sub = onshore[onshore["index"] == idx] if not onshore.empty else onshore
            if not sub.empty:
                fut_parts.append(
                    f"{INDEX_LABELS[idx]} {float(sub.iloc[0]['fut_ret_pct']):+.2f}%"
                )
        fut_note = f"｜期货 {'，'.join(fut_parts)}" if fut_parts else ""
        if on_hit.empty:
            lines.append(f"场内：无达标（阈值 <{max_prem}%{fut_note}）")
            for idx in ("SPX", "NDX"):
                lines.append(_summarize_onshore_index(onshore, idx, corrected=True))
        else:
            lines.append(f"场内达标（{len(on_hit)} 只，阈值 <{max_prem}%{fut_note}）：")
            for _, row in on_hit.iterrows():
                lines.append(
                    f"· {row['code']} {row['name']} {row['iopv_premium_pct']:+.2f}%"
                    f"（静态 {row['static_premium_pct']:+.2f}%）"
                )
            hit_indices = set(on_hit["index"])
            for idx in ("SPX", "NDX"):
                if idx not in hit_indices:
                    lines.append(_summarize_onshore_index(onshore, idx, corrected=True))

    return "\n".join(lines)


def render_text(config: dict, onshore: pd.DataFrame, offshore: pd.DataFrame,
                result: dict, corrected: bool, stale_note: str) -> str:
    """生成终端与飞书共用的文本报告。"""
    lines: List[str] = []
    lines.append(f"标普500 / 纳斯达克100 可买清单 {date.today().isoformat()}")
    lines.append(
        f"阈值：场内溢价率 < {result['max_premium_pct']}%（IOPV 校正后）"
        f"；场外开放申购且日额度 > {result['min_daily_limit_cny']:.0f} 元"
    )
    if stale_note:
        lines.append(f"⚠ {stale_note}")

    lines.append("")
    lines.append("【场外达标】")
    if result["offshore_hit"].empty:
        lines.append("  无")
    else:
        for _, row in result["offshore_hit"].iterrows():
            lines.append(f"  {row['code']} {row['name']}  日额度 {row['effective_limit']:.0f} 元")

    lines.append("【场外最接近可用 Top5】（按日额度降序）")
    for _, row in offshore.head(5).iterrows():
        limit = row["effective_limit"]
        limit_text = f"{limit:.0f} 元" if limit > 0 else "不可申购"
        lines.append(f"  {row['code']} {row['name']}  {row['apply_status']}  日额度 {limit_text}")

    lines.append("")
    lines.append("【场内溢价率排序】")
    if onshore.empty:
        lines.append("  无数据")
    else:
        for _, row in onshore.iterrows():
            premium = row["iopv_premium_pct"]
            premium_text = f"{premium:+.2f}%" if pd.notna(premium) else "未校正"
            futures_text = (
                f"  期货 {row['fut_ret_pct']:+.2f}%" if corrected else ""
            )
            lines.append(
                f"  {row['code']} {row['name']}  溢价 {premium_text}"
                f"  静态 {row['static_premium_pct']:+.2f}%{futures_text}"
            )

    lines.append("")
    lines.append("【场内达标】")
    if not corrected:
        lines.append("  未做判定（IOPV 校正数据不可用）")
    elif result["onshore_hit"].empty:
        lines.append("  无")
    else:
        for _, row in result["onshore_hit"].iterrows():
            lines.append(f"  {row['code']} {row['name']}  溢价 {row['iopv_premium_pct']:+.2f}%")

    hit_count = len(result["offshore_hit"]) + (
        len(result["onshore_hit"]) if corrected else 0
    )
    lines.append("")
    lines.append(f"达标合计：{hit_count} 只" + ("（稀缺事件）" if hit_count else ""))
    return "\n".join(lines)


def should_push_feishu(
    result: dict,
    corrected: bool,
    today: date,
    *,
    smart: bool = False,
) -> Tuple[bool, str]:
    """智能推送判定：smart 模式下有达标立即推送，无达标仅周五汇总。"""
    if not smart:
        return True, "常规推送"
    hit_count = len(result["offshore_hit"]) + (
        len(result["onshore_hit"]) if corrected else 0
    )
    if hit_count > 0:
        return True, f"命中 {hit_count} 只可买标的"
    if today.weekday() == 4:
        return True, "周五例行汇总"
    return False, "无达标标的且非周五，跳过飞书推送（影子日志照常记录）"


def push_feishu(text: str) -> bool:
    """推送到飞书自定义机器人。

    优先读环境变量，其次读项目根目录 `.env`（本地运行没有 GitHub Secrets）。
    """
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    try:
        from market_monitor.config import FEISHU_WEBHOOK
    except ImportError:
        FEISHU_WEBHOOK = os.getenv("FEISHU_WEBHOOK", "")
    if not FEISHU_WEBHOOK:
        print("未配置 FEISHU_WEBHOOK，跳过推送（可在 .env 或环境变量中配置）")
        return False
    try:
        response = requests.post(
            FEISHU_WEBHOOK,
            json={"msg_type": "text", "content": {"text": text}},
            timeout=15,
        )
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError:
            body = {}
        code = body.get("code", body.get("StatusCode", 0)) if isinstance(body, dict) else 0
        if code != 0:
            print(f"飞书推送返回错误: {body}")
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"飞书推送失败: {exc}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="标普500/纳指基金可买清单筛选")
    parser.add_argument("--check", action="store_true", help="仅终端输出，不推送飞书")
    parser.add_argument("--no-shadow", action="store_true", help="不写影子验证日志")
    parser.add_argument(
        "--repair-shadow",
        action="store_true",
        help="用多日净值历史重新核对并修复影子日志回填，不新增当日记录、不推送飞书",
    )
    parser.add_argument(
        "--require-feishu",
        action="store_true",
        help="飞书推送失败或未配置 webhook 时返回非零退出码（供 CI 使用）",
    )
    parser.add_argument(
        "--notify-smart",
        action="store_true",
        help="智能降噪推送：有达标立即推，无达标仅周五汇总（影子日志仍照常记录）",
    )
    args = parser.parse_args()

    config = load_config()
    onshore_codes = [item["code"] for item in config["onshore"]]

    if args.repair_shadow:
        nav_result = ds.fetch_nav(onshore_codes, page_size=30)
        if not nav_result.available:
            print(f"净值取数失败: {nav_result.error}")
            return 1
        frame = ds.reconcile_shadow(
            SHADOW_PATH, nav_result["nav_history"], force_reconcile=True
        )
        done = int(frame["actual_nav"].notna().sum()) if not frame.empty else 0
        print(f"影子日志回填核对完成：共 {len(frame)} 条，已回填 {done} 条")
        return 0

    status_result = ds.fetch_purchase_status()
    if not status_result.available:
        print(f"申购状态取数失败: {status_result.error}")
        return 1

    quote_result = ds.fetch_onshore_quotes(onshore_codes)
    if not quote_result.available:
        print(f"场内行情取数失败: {quote_result.error}")
        return 1

    nav_result = ds.fetch_nav(onshore_codes, page_size=30)
    if not nav_result.available:
        print(f"净值取数失败: {nav_result.error}")
        return 1

    futures_result = ds.fetch_index_futures(config["futures"])
    fx_result = ds.fetch_usdcny(config["iopv"].get("fx_symbol", "fx_susdcny"))

    corrected = futures_result.available and fx_result.available
    stale_note = ""
    if not corrected:
        stale_note = "期货或汇率取数失败，仅输出静态溢价率，不做达标判定"
    elif futures_result.is_stale or fx_result.is_stale:
        corrected = False
        stale_note = "期货或汇率非当日快照（休市），仅输出静态溢价率，不做达标判定"

    futures = futures_result["futures"] if corrected else {}
    fx = fx_result["fx"] if corrected else {}

    onshore = build_onshore_frame(
        config, quote_result["quotes"], nav_result["nav"], futures, fx
    )
    if not corrected and not onshore.empty:
        onshore["iopv"] = pd.NA
        onshore["iopv_premium_pct"] = pd.NA
    offshore = build_offshore_frame(config, status_result["df"])
    result = evaluate(config, onshore, offshore)

    if not args.no_shadow:
        if corrected and not onshore.empty:
            rows = [
                {
                    "run_date": date.today().isoformat(),
                    "code": row["code"],
                    "index": row["index"],
                    "price": row["price"],
                    "nav_ref_date": row["nav_date"],
                    "nav_ref": row["nav"],
                    "fut_ret": row["fut_ret_pct"] / 100,
                    "fx_ret": row["fx_ret_pct"] / 100,
                    "iopv_est": row["iopv"],
                    "static_premium": row["static_premium_pct"],
                    "iopv_premium": row["iopv_premium_pct"],
                }
                for _, row in onshore.iterrows()
            ]
            ds.append_shadow_log(SHADOW_PATH, rows)
        if SHADOW_PATH.exists():
            ds.reconcile_shadow(SHADOW_PATH, nav_result["nav_history"])

    text = render_text(config, onshore, offshore, result, corrected, stale_note)
    feishu_text = render_feishu_text(
        config, onshore, offshore, result, corrected, stale_note
    )
    print(text)

    if not args.check:
        do_push, reason = should_push_feishu(
            result, corrected, date.today(), smart=args.notify_smart
        )
        if not do_push:
            print(f"跳过飞书推送：{reason}")
        else:
            pushed = push_feishu(feishu_text)
            if args.require_feishu and not pushed:
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
