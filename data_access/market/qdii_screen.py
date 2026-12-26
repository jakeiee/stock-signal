"""QDII 可买清单筛选的数据层。

用途：为「标普500 / 纳斯达克100 基金可买清单」提供全部取数与标准化。
  - 场外：申购状态 + 日累计限定金额（东财 fund_purchase_em）
  - 场内：现价（腾讯 qt.gtimg.cn）+ 最新公布净值（东财 f10/lsjz）
  - IOPV 校正：指数期货（新浪 hf_ES / hf_NQ）+ 在岸人民币（新浪 fx_susdcny）

约束：
  - 只做取数与标准化，不做筛选判断和排序（那是业务层的事）；
  - 每个入口返回 DataResult，取数失败必须写 error，不得静默返回空数据；
  - 期货与汇率是实时快照，休市时必须标记 is_stale，不得冒充正常数据。

口径说明（2026-12-13 实测确认）：
  - 净值日期 D 对应美股 D 日收盘（北京时间 D+1 凌晨），与标普500 日涨跌
    同日相关 0.735、回归系数 0.972；
  - 因此 A 股 T 日收盘价应与净值 T-1 配对，静态溢价率 = P_T / NAV_{T-1} - 1；
  - 静态口径不含美股 T 日（北京时间 T 日 21:30 后）尚未发生的波动，需用
    期货隐含变动与汇率变动做 IOPV 校正。
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd
import requests

from data_access.contracts import DataResult

TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q={codes}"
EM_NAV_URL = "https://api.fund.eastmoney.com/f10/lsjz"
SINA_HQ_URL = "https://hq.sinajs.cn/list={symbols}"
SINA_HEADERS = {"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"}
EM_HEADERS = {"Referer": "https://fundf10.eastmoney.com/", "User-Agent": "Mozilla/5.0"}

PURCHASE_SOURCE = "AkShare fund_purchase_em / Eastmoney"
QUOTE_SOURCE = "Tencent qt.gtimg.cn"
NAV_SOURCE = "Eastmoney f10/lsjz"
SINA_SOURCE = "Sina hq.sinajs.cn"


def _exchange_prefix(code: str) -> str:
    return "sh" if code.startswith(("5", "6")) else "sz"


def fetch_purchase_status() -> DataResult:
    """全市场开放式基金申购/赎回状态与日累计限定金额。

    Returns:
        DataResult，payload["df"] 含 code / name / fund_type / apply_status /
        redeem_status / daily_limit / min_amount / nav_report_date。
    """
    import akshare as ak

    try:
        frame = ak.fund_purchase_em()
    except Exception as exc:  # noqa: BLE001 - 取数失败必须显式返回
        return DataResult.failed(f"fund_purchase_em 失败: {exc}", source=PURCHASE_SOURCE)

    if frame is None or frame.empty:
        return DataResult.failed("fund_purchase_em 返回空表", source=PURCHASE_SOURCE)

    clean = pd.DataFrame(
        {
            "code": frame["基金代码"].astype(str).str.zfill(6),
            "name": frame["基金简称"].astype(str),
            "fund_type": frame["基金类型"].astype(str),
            "apply_status": frame["申购状态"].astype(str),
            "redeem_status": frame["赎回状态"].astype(str),
            "daily_limit": pd.to_numeric(frame["日累计限定金额"], errors="coerce"),
            "min_amount": pd.to_numeric(frame["购买起点"], errors="coerce"),
            "nav_report_date": frame["最新净值/万份收益-报告时间"].astype(str),
        }
    )
    report_date = clean["nav_report_date"].replace("nan", pd.NA).dropna()
    return DataResult.ok(
        {"df": clean},
        source=PURCHASE_SOURCE,
        data_date=str(report_date.max()) if len(report_date) else None,
    )


def fetch_onshore_quotes(codes: Iterable[str]) -> DataResult:
    """场内 ETF 最新价（腾讯批量行情）。

    Returns:
        DataResult，payload["quotes"] 为 {code: {name, price, prev_close, time}}。
    """
    normalized = sorted({str(code).zfill(6) for code in codes})
    if not normalized:
        return DataResult.failed("未提供代码", source=QUOTE_SOURCE)

    query = ",".join(_exchange_prefix(code) + code for code in normalized)
    try:
        response = requests.get(
            TENCENT_QUOTE_URL.format(codes=query), timeout=15
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"腾讯行情失败: {exc}", source=QUOTE_SOURCE)

    quotes: Dict[str, Dict[str, object]] = {}
    for chunk in response.text.split(";"):
        if "~" not in chunk:
            continue
        fields = chunk.split("~")
        match = re.search(r"(?:sh|sz)(\d{6})", chunk)
        if not match or len(fields) < 31:
            continue
        code = match.group(1)
        try:
            quotes[code] = {
                "name": fields[1],
                "price": float(fields[3]),
                "prev_close": float(fields[4]),
                "time": fields[30],
            }
        except (TypeError, ValueError):
            continue

    missing = [code for code in normalized if code not in quotes]
    if missing:
        return DataResult.failed(
            "腾讯行情缺失代码: " + ", ".join(missing), source=QUOTE_SOURCE
        )
    return DataResult.ok({"quotes": quotes}, source=QUOTE_SOURCE)


def fetch_nav(codes: Iterable[str], page_size: int = 30) -> DataResult:
    """最新及近期公布单位净值（东财 f10/lsjz）。

    Args:
        codes: 基金代码列表。
        page_size: 拉取最近多少个交易日的净值历史（默认 30，用于影子日志按目标日精确回填）。

    Returns:
        DataResult，payload["nav"] 为 {code: {nav_date, nav}}（最新一笔），
        payload["nav_history"] 为 {code: [{nav_date, nav}, ...]}（按东财原始倒序）。
    """
    normalized = sorted({str(code).zfill(6) for code in codes})
    if not normalized:
        return DataResult.failed("未提供代码", source=NAV_SOURCE)

    nav: Dict[str, Dict[str, object]] = {}
    nav_history: Dict[str, List[Dict[str, object]]] = {}
    errors: List[str] = []
    for code in normalized:
        try:
            response = requests.get(
                EM_NAV_URL,
                params={"fundCode": code, "pageIndex": 1, "pageSize": page_size},
                headers=EM_HEADERS,
                timeout=12,
            )
            response.raise_for_status()
            rows = response.json()["Data"]["LSJZList"]
            parsed: List[Dict[str, object]] = []
            for item in rows or []:
                fsrq = str(item.get("FSRQ", "")).strip()
                dwjz = item.get("DWJZ")
                if not fsrq or dwjz in (None, ""):
                    continue
                try:
                    parsed.append({"nav_date": fsrq, "nav": float(dwjz)})
                except (TypeError, ValueError):
                    continue
            if not parsed:
                errors.append(f"{code}: 无净值")
                continue
            nav[code] = parsed[0]
            nav_history[code] = parsed
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{code}: {exc}")

    if not nav:
        return DataResult.failed("净值全部取数失败: " + "; ".join(errors[:5]), source=NAV_SOURCE)
    result = DataResult.ok({"nav": nav, "nav_history": nav_history}, source=NAV_SOURCE)
    if errors:
        result = result.with_payload(partial_errors=errors)
    return result


def _sina_snapshot(symbols: Iterable[str]) -> Dict[str, List[str]]:
    """拉取新浪 hq 快照，返回 {symbol: 字段列表}。"""
    query = ",".join(symbols)
    response = requests.get(
        SINA_HQ_URL.format(symbols=query), headers=SINA_HEADERS, timeout=15
    )
    response.raise_for_status()
    snapshots: Dict[str, List[str]] = {}
    for chunk in response.text.split(";"):
        match = re.search(r"hq_str_([A-Za-z0-9_]+)=\"([^\"]*)\"", chunk)
        if not match:
            continue
        fields = match.group(2).split(",")
        if len(fields) > 5:
            snapshots[match.group(1)] = fields
    return snapshots


def fetch_index_futures(symbols: Dict[str, str], today: Optional[str] = None) -> DataResult:
    """指数期货实时快照。

    Args:
        symbols: {指数代码: 新浪行情代码}，例如 {"SPX": "hf_ES", "NDX": "hf_NQ"}。
        today: 用于判断是否休市的日期字符串（YYYY-MM-DD），默认取当天。

    Returns:
        DataResult，payload["futures"] 为 {指数: {price, prev_settle, quote_time,
        quote_date, name}}。期货昨结算价对应美股 T-1 收盘时点，是 IOPV
        校正的基准；字段位置已用 ES 日线开盘价交叉验证。
    """
    import datetime as _dt

    today = today or _dt.date.today().isoformat()
    try:
        snapshots = _sina_snapshot(list(symbols.values()))
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"新浪期货行情失败: {exc}", source=SINA_SOURCE)

    futures: Dict[str, Dict[str, object]] = {}
    for index_code, symbol in symbols.items():
        fields = snapshots.get(symbol)
        if not fields or len(fields) < 14:
            continue
        try:
            futures[index_code] = {
                "price": float(fields[0]),
                "prev_settle": float(fields[7]),
                "open": float(fields[8]),
                "quote_time": fields[6],
                "quote_date": fields[12],
                "name": fields[13],
            }
        except (TypeError, ValueError, IndexError):
            continue

    if not futures:
        return DataResult.failed("新浪期货行情无有效数据", source=SINA_SOURCE)
    stale = any(str(item["quote_date"]) != today for item in futures.values())
    return DataResult.ok(
        {"futures": futures},
        source=SINA_SOURCE,
        data_date=max(str(item["quote_date"]) for item in futures.values()),
        is_stale=stale,
    )


def fetch_usdcny(symbol: str = "fx_susdcny", today: Optional[str] = None) -> DataResult:
    """在岸人民币实时快照。

    Returns:
        DataResult，payload["fx"] 为 {price, prev_close, quote_time, quote_date}。
        字段位置已用「现价落在买卖价与最高最低价区间内」交叉验证。
    """
    import datetime as _dt

    today = today or _dt.date.today().isoformat()
    try:
        snapshots = _sina_snapshot([symbol])
    except Exception as exc:  # noqa: BLE001
        return DataResult.failed(f"新浪汇率失败: {exc}", source=SINA_SOURCE)

    fields = snapshots.get(symbol)
    if not fields or len(fields) < 18:
        return DataResult.failed("新浪汇率无有效数据", source=SINA_SOURCE)
    try:
        fx = {
            "price": float(fields[3]),
            "prev_close": float(fields[5]),
            "high": float(fields[6]),
            "low": float(fields[7]),
            "quote_time": fields[0],
            "quote_date": fields[17],
        }
    except (TypeError, ValueError, IndexError):
        return DataResult.failed("新浪汇率字段解析失败", source=SINA_SOURCE)

    return DataResult.ok(
        {"fx": fx},
        source=SINA_SOURCE,
        data_date=fx["quote_date"],
        is_stale=str(fx["quote_date"]) != today,
    )


def estimate_iopv(
    nav: float,
    futures_return: float,
    fx_return: float,
    beta: float = 1.0,
) -> float:
    """IOPV 近似估值。

    IOPV_T ≈ NAV_{T-1} × (1 + beta × 期货隐含涨跌) × (1 + 汇率变动)

    期货昨结算价对应美股 T-1 收盘时点，因此期货现价相对昨结算的涨跌幅
    就是「美股 T-1 收盘 → 当前」市场预期的指数变动；QDII 人民币份额持有
    美元资产，人民币贬值（USDCNY 上升）会推高净值。
    """
    return float(nav) * (1.0 + beta * futures_return) * (1.0 + fx_return)


SHADOW_COLUMNS = [
    "run_date", "code", "index", "price", "nav_ref_date", "nav_ref",
    "fut_ret", "fx_ret", "iopv_est", "static_premium", "iopv_premium",
    "actual_nav_date", "actual_nav", "iopv_error_pct", "static_error_pct",
]


def _read_shadow(path) -> pd.DataFrame:
    """读取影子日志，固定 code / 日期为字符串，避免去重与回填时类型冲突。"""
    from pathlib import Path

    target = Path(path)
    if not target.exists():
        return pd.DataFrame(columns=SHADOW_COLUMNS)
    frame = pd.read_csv(
        target, dtype={"run_date": str, "code": str, "actual_nav_date": str}
    )
    frame["code"] = frame["code"].astype(str).str.zfill(6)
    for column in (
        "price", "nav_ref", "fut_ret", "fx_ret", "iopv_est",
        "static_premium", "iopv_premium", "actual_nav",
        "iopv_error_pct", "static_error_pct",
    ):
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.reindex(columns=SHADOW_COLUMNS)


def append_shadow_log(path, rows: List[Dict[str, object]]) -> int:
    """把当日 IOPV 估计写入影子验证日志（按 run_date + code 去重）。"""
    from pathlib import Path

    target = Path(path)
    frame = pd.DataFrame(rows).reindex(columns=SHADOW_COLUMNS)
    frame["run_date"] = frame["run_date"].astype(str)
    frame["code"] = frame["code"].astype(str).str.zfill(6)
    existing = _read_shadow(target)
    if not existing.empty:
        frame = pd.concat([existing, frame], ignore_index=True)
    frame = frame.drop_duplicates(["run_date", "code"], keep="last")
    frame = frame.reindex(columns=SHADOW_COLUMNS)
    target.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(target, index=False)
    return len(frame)


def _pick_actual_nav(
    run_date: str,
    nav_ref_date: str,
    nav_entry: object,
) -> Optional[Dict[str, object]]:
    """为单条影子记录精确选择对应的实际公布净值，杜绝断跑导致的跨日错配。

    规则：
      1. 传入多日历史序列（推荐）：
         - 按日期升序去重；
         - 若参考净值日 `nav_ref_date` 在历史中，取其紧邻的下一个公布净值日
           （保证正好推进 1 个净值交易日，兼容普通交易日、跨周末及延迟披露场景）；
         - 否则若 `run_date` 精确出现在历史中且晚于 `nav_ref_date`，取 `run_date` 当日净值；
         - 其余情况拒绝猜测，返回 None。
      2. 兼容单笔最新净值 dict：仅当 `nav_date == run_date` 且晚于 `nav_ref_date` 时回填。
    """
    if not nav_entry:
        return None
    if isinstance(nav_entry, dict):
        nav_date = str(nav_entry.get("nav_date", "")).strip()
        if nav_date and nav_date == run_date and nav_date > nav_ref_date:
            return {"nav_date": nav_date, "nav": float(nav_entry["nav"])}
        return None

    deduped: Dict[str, float] = {}
    for item in nav_entry:  # type: ignore[union-attr]
        if not isinstance(item, dict):
            continue
        nav_date = str(item.get("nav_date", "")).strip()
        if not nav_date or item.get("nav") is None:
            continue
        deduped[nav_date] = float(item["nav"])

    if not deduped:
        return None

    sorted_dates = sorted(deduped)
    if nav_ref_date in deduped:
        idx = sorted_dates.index(nav_ref_date)
        if idx + 1 < len(sorted_dates):
            target_date = sorted_dates[idx + 1]
            return {"nav_date": target_date, "nav": deduped[target_date]}
        return None

    if run_date in deduped and run_date > nav_ref_date:
        return {"nav_date": run_date, "nav": deduped[run_date]}
    return None


def reconcile_shadow(
    path,
    nav_map: Dict[str, object],
    *,
    force_reconcile: bool = False,
) -> pd.DataFrame:
    """用新公布的净值回填影子日志，计算 IOPV 估计误差。

    支持传入多日净值历史 `{code: [{nav_date, nav}, ...]}`（推荐）或兼容单笔
    `{code: {nav_date, nav}}`。只回填紧邻 `nav_ref_date` 的下一个公布净值日
    （或精确命中 `run_date`），避免中间断跑时把更晚日期的净值错填进旧批次。
    """
    from pathlib import Path

    target = Path(path)
    frame = _read_shadow(target)
    if frame.empty:
        return frame

    updated = False
    for position, row in frame.iterrows():
        if not force_reconcile and pd.notna(row.get("actual_nav")):
            continue
        code = str(row["code"]).zfill(6)
        picked = _pick_actual_nav(
            str(row["run_date"]),
            str(row["nav_ref_date"]),
            nav_map.get(code),
        )
        if not picked:
            continue
        actual_date = str(picked["nav_date"])
        actual = float(picked["nav"])
        iopv_err = (
            round((float(row["iopv_est"]) / actual - 1.0) * 100, 4)
            if pd.notna(row.get("iopv_est")) and actual
            else pd.NA
        )
        # 静态口径把参考净值直接当公允值，用它做对照组才能证明校正是否有效
        static_err = (
            round((float(row["nav_ref"]) / actual - 1.0) * 100, 4)
            if pd.notna(row.get("nav_ref")) and actual
            else pd.NA
        )
        if (
            pd.notna(row.get("actual_nav"))
            and str(row.get("actual_nav_date", "")) == actual_date
            and float(row["actual_nav"]) == actual
            and (pd.isna(iopv_err) or row.get("iopv_error_pct") == iopv_err)
            and (pd.isna(static_err) or row.get("static_error_pct") == static_err)
        ):
            continue
        frame.at[position, "actual_nav_date"] = actual_date
        frame.at[position, "actual_nav"] = actual
        if pd.notna(iopv_err):
            frame.at[position, "iopv_error_pct"] = iopv_err
        if pd.notna(static_err):
            frame.at[position, "static_error_pct"] = static_err
        updated = True
    if updated:
        frame.to_csv(target, index=False)
    return frame
