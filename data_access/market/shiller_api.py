"""
Shiller 官方数据源（shillerdata.com）。

数据来源：
  - 官方入口页：https://shillerdata.com/
  - 数据文件：ie_data.xls（U.S. Stock Markets 1871-Present and CAPE Ratio）
  - 由 Robert J. Shiller 维护，月度更新

历史说明（2026-12-06 切换）：
  - 旧实现使用第三方转封装 https://posix4e.github.io/shiller_wrapper_data/
    该仓库已停更（数据止于 2025-12），且其 earnings 字段量纲错误
    （sp500/earnings 在 1881 年算出 0.37 倍），已弃用。
  - 耶鲁旧址 http://www.econ.yale.edu/~shiller/data/ie_data.xls 内容止于 2023.09，
    Shiller 数据页已把该数据集指向 shillerdata.com。

数据字段（按 xls 列号取值，列名有重名，不可靠列名）：
  - date: str                 # YYYY-MM-DD
  - sp500: float              # P，标普500 月均收盘
  - dividend: float           # D，12 个月股息
  - earnings: float           # E，12 个月盈利（口径正确，可算 PE(TTM)）
  - cpi: float                # CPI-U
  - gs10: float               # Rate GS10，10 年期美债收益率（%）
  - real_price: float         # 通胀调整后价格
  - real_dividend: float      # 通胀调整后股息
  - real_earnings: float      # 通胀调整后盈利
  - real_tr_price: float      # 总回报口径实际价格
  - real_tr_earnings: float   # 总回报缩放盈利
  - cape: float               # CAPE / P/E10
  - tr_cape: float            # 总回报口径 CAPE
  - excess_cape_yield: float  # Excess CAPE Yield
  - pe_ttm: float             # 由 P/E 计算的 PE(TTM)
"""

import os
import ssl
import urllib.request
from datetime import datetime
from typing import Dict, Any, Optional, List

# SSL 上下文：用默认验证。
# 实测 img1.wsimg.com 在关闭校验的上下文下会抛
# SSL: UNEXPECTED_EOF_WHILE_READING，默认上下文可正常下载。
_SSL_CTX = ssl.create_default_context()

# 官方入口页与数据文件直链
SHILLER_DATA_PAGE = "https://shillerdata.com/"
SHILLER_IE_DATA_URL = (
    "https://img1.wsimg.com/blobby/go/e5e77e0b-59d1-44d9-ab25-4763ac982e53"
    "/downloads/0d0587e6-7cac-4f90-aca1-314aab25f4ae/ie_data.xls?ver=1796408277969"
)

# xls 列号（Data sheet，第 7 行为表头，第 8 行起为数据）
_COL_DATE = 0
_COL_P = 1
_COL_D = 2
_COL_E = 3
_COL_CPI = 4
_COL_GS10 = 6
_COL_REAL_PRICE = 7
_COL_REAL_DIVIDEND = 8
_COL_REAL_TR_PRICE = 9
_COL_REAL_EARNINGS = 10
_COL_REAL_TR_EARNINGS = 11
_COL_CAPE = 12
_COL_TR_CAPE = 14
_COL_EXCESS_CAPE_YIELD = 16
_HEADER_ROW = 7
_DATA_START_ROW = 8

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
}


def _to_float(value: Any) -> Optional[float]:
    """把 xls 单元格值转为 float，空串与 'NA' 返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text or text.upper() == "NA":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _date_to_iso(raw: Any, fraction: Optional[float] = None) -> str:
    """把日期转为 YYYY-MM-DD，优先用 Fraction 列推导年月。

    Date 列不可靠：xls 里 2026.10 会被显示成 "2026.1"，直接解析会误判为 1 月。
    Fraction 列的编码是 year + (month - 0.5) / 12，可无歧义还原。
    """
    if fraction is not None:
        year = int(fraction)
        month = int(round((fraction - year) * 12 + 0.5))
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}-01"

    text = str(raw).strip()
    if not text:
        return ""
    try:
        year_str, month_str = text.split(".")
        year = int(year_str)
        month = int(month_str)
    except ValueError:
        return ""
    if month < 1 or month > 12:
        return ""
    return f"{year:04d}-{month:02d}-01"


def _download_ie_data(timeout: int = 60) -> bytes:
    """下载官方 ie_data.xls 原始字节。"""
    req = urllib.request.Request(SHILLER_IE_DATA_URL, headers=_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        return resp.read()


def _parse_ie_data(raw_bytes: bytes) -> List[Dict[str, Any]]:
    """解析官方 ie_data.xls 的 Data sheet，返回按月排序的数据列表。"""
    import io
    import xlrd

    book = xlrd.open_workbook(file_contents=raw_bytes)
    sheet = book.sheet_by_name("Data") if "Data" in book.sheet_names() else book.sheet_by_index(0)

    records: List[Dict[str, Any]] = []
    for row_idx in range(_DATA_START_ROW, sheet.nrows):
        fraction = _to_float(sheet.cell_value(row_idx, 5))
        date_iso = _date_to_iso(sheet.cell_value(row_idx, _COL_DATE), fraction)
        if not date_iso:
            continue  # 跳过末尾注释行与空行

        price = _to_float(sheet.cell_value(row_idx, _COL_P))
        earnings = _to_float(sheet.cell_value(row_idx, _COL_E))
        pe_ttm = None
        if price is not None and earnings not in (None, 0):
            pe_ttm = price / earnings

        records.append({
            "date": date_iso,
            "sp500": price,
            "dividend": _to_float(sheet.cell_value(row_idx, _COL_D)),
            "earnings": earnings,
            "cpi": _to_float(sheet.cell_value(row_idx, _COL_CPI)),
            "gs10": _to_float(sheet.cell_value(row_idx, _COL_GS10)),
            "real_price": _to_float(sheet.cell_value(row_idx, _COL_REAL_PRICE)),
            "real_dividend": _to_float(sheet.cell_value(row_idx, _COL_REAL_DIVIDEND)),
            "real_earnings": _to_float(sheet.cell_value(row_idx, _COL_REAL_EARNINGS)),
            "real_tr_price": _to_float(sheet.cell_value(row_idx, _COL_REAL_TR_PRICE)),
            "real_tr_earnings": _to_float(sheet.cell_value(row_idx, _COL_REAL_TR_EARNINGS)),
            "cape": _to_float(sheet.cell_value(row_idx, _COL_CAPE)),
            "tr_cape": _to_float(sheet.cell_value(row_idx, _COL_TR_CAPE)),
            "excess_cape_yield": _to_float(sheet.cell_value(row_idx, _COL_EXCESS_CAPE_YIELD)),
            "pe_ttm": pe_ttm,
        })

    records.sort(key=lambda item: item["date"])
    return records


def fetch_shiller_stock_data() -> Dict[str, Any]:
    """
    获取 Shiller 股票市场完整历史数据（官方 shillerdata.com）。

    Returns:
        {
            "data": [ {...见模块文档字段...}, ... ],
            "latest": dict,       # 最新数据点
            "source": str,        # 数据来源标识
            "error": str|None,
        }
    """
    try:
        raw_bytes = _download_ie_data()
        processed_data = _parse_ie_data(raw_bytes)
    except Exception as e:
        return {
            "data": [],
            "latest": None,
            "source": "shillerdata.com",
            "error": f"{type(e).__name__}: {e}",
        }

    if not processed_data:
        return {
            "data": [],
            "latest": None,
            "source": "shillerdata.com",
            "error": "解析后无有效数据",
        }

    return {
        "data": processed_data,
        "latest": processed_data[-1],
        "source": "shillerdata.com",
        "error": None,
    }


def calculate_cape_percentile(data: List[Dict], years: int = 10) -> Optional[float]:
    """
    计算当前 CAPE 在给定时间周期内的百分位。
    
    Args:
        data: Shiller 历史数据列表
        years: 计算百分位的时间周期（年）
    
    Returns:
        百分位 (0-100)，失败返回 None
    """
    if not data or len(data) < 12:
        return None
    
    try:
        # 获取最新 CAPE
        current_cape = data[-1].get("cape")
        if current_cape is None:
            return None
        
        # 计算需要回溯的数据点数（月数据）
        months_back = years * 12
        
        # 获取过去 N 年的 CAPE 数据
        if len(data) <= months_back:
            historical_capes = [d.get("cape") for d in data[:-1] if d.get("cape") is not None]
        else:
            historical_capes = [d.get("cape") for d in data[-months_back-1:-1] if d.get("cape") is not None]
        
        if not historical_capes:
            return None
        
        # 计算百分位：小于当前值的占比
        count_below = sum(1 for cape in historical_capes if cape < current_cape)
        percentile = (count_below / len(historical_capes)) * 100
        
        return round(percentile, 1)
        
    except Exception:
        return None


def calculate_cape_stats(data: List[Dict], years: int = 10) -> Dict[str, Any]:
    """
    计算 CAPE 在给定时间周期内的统计信息。
    
    Args:
        data: Shiller 历史数据列表
        years: 时间周期（年）
    
    Returns:
        {
            "current": float,      # 当前 CAPE
            "mean": float,         # 平均值
            "median": float,       # 中位数
            "min": float,          # 最小值
            "max": float,          # 最大值
            "percentile": float,   # 当前百分位
            "period": str,         # 统计周期描述
        }
    """
    if not data:
        return {"error": "无数据"}
    
    try:
        # 获取最新 CAPE
        current_cape = data[-1].get("cape")
        if current_cape is None:
            return {"error": "无法获取当前 CAPE"}
        
        # 计算需要回溯的数据点数
        months_back = years * 12
        
        # 获取过去 N 年的 CAPE 数据
        if len(data) <= months_back:
            historical_capes = [d.get("cape") for d in data[:-1] if d.get("cape") is not None]
        else:
            historical_capes = [d.get("cape") for d in data[-months_back-1:-1] if d.get("cape") is not None]
        
        if not historical_capes:
            return {"error": "历史数据不足"}
        
        # 计算统计值
        mean_cape = sum(historical_capes) / len(historical_capes)
        sorted_capes = sorted(historical_capes)
        median_cape = sorted_capes[len(sorted_capes) // 2]
        min_cape = min(historical_capes)
        max_cape = max(historical_capes)
        
        # 计算百分位
        count_below = sum(1 for cape in historical_capes if cape < current_cape)
        percentile = (count_below / len(historical_capes)) * 100
        
        return {
            "current": round(current_cape, 2),
            "mean": round(mean_cape, 2),
            "median": round(median_cape, 2),
            "min": round(min_cape, 2),
            "max": round(max_cape, 2),
            "percentile": round(percentile, 1),
            "period": f"近{years}年",
            "data_points": len(historical_capes),
        }
        
    except Exception as e:
        return {"error": str(e)}


def fetch_us_cape_valuation() -> Dict[str, Any]:
    """
    获取美股 CAPE 估值数据（适配全球估值接口）。
    
    Returns:
        {
            "cape": float,           # 当前 CAPE
            "cape_10y_pct": float,   # 近10年百分位
            "cape_max_pct": float,   # 历史百分位（全部数据）
            "mean_10y": float,       # 近10年均值
            "median_10y": float,     # 近10年中位数
            "date": str,             # 数据日期
            "source": str,           # 数据来源
            "error": str|None,
        }
    """
    print("  [美股CAPE] 从 Shiller 官方 shillerdata.com 获取数据...", end=" ", flush=True)
    
    result = fetch_shiller_stock_data()
    
    if result.get("error"):
        print(f"✗ {result['error']}")
        return {
            "cape": None,
            "cape_10y_pct": None,
            "cape_max_pct": None,
            "date": "",
            "source": "shiller",
            "error": result["error"],
        }
    
    data = result.get("data", [])
    latest = result.get("latest", {})
    
    if not latest:
        print("✗ 无最新数据")
        return {
            "cape": None,
            "cape_10y_pct": None,
            "cape_max_pct": None,
            "date": "",
            "source": "shiller",
            "error": "无最新数据",
        }
    
    # 计算10年统计
    stats_10y = calculate_cape_stats(data, years=10)
    
    # 计算历史统计（全部数据）
    stats_all = calculate_cape_stats(data, years=len(data)//12 + 1)
    
    cape = latest.get("cape")
    date_str = latest.get("date", "")

    print(f"✓ CAPE={cape:.2f}, 10年分位={stats_10y.get('percentile')}%")

    # 股权风险溢价：1/CAPE − GS10（两者同源，无需额外数据源）。
    # 注意：官方另有 excess_cape_yield 列，其口径未能复现（实测不等于
    # 1/TR_CAPE − GS10/100，2026-12 官方 0.96pp vs 推算 −2.62pp），
    # 因此该列仅原样透传，不用于推导 ERP。
    gs10 = latest.get("gs10")
    erp = None
    if cape and gs10 is not None:
        erp = (1.0 / cape) * 100 - gs10

    return {
        "cape": cape,
        "cape_10y_pct": stats_10y.get("percentile"),
        "cape_max_pct": stats_all.get("percentile"),
        "mean_10y": stats_10y.get("mean"),
        "median_10y": stats_10y.get("median"),
        "min_10y": stats_10y.get("min"),
        "max_10y": stats_10y.get("max"),
        "date": date_str,
        "source": "shiller",
        # ── 以下为切换到官方源后新增，原有键保持不变 ──
        "tr_cape": latest.get("tr_cape"),
        "pe_ttm": latest.get("pe_ttm"),
        "gs10": gs10,
        "erp": erp,
        "excess_cape_yield": latest.get("excess_cape_yield"),
        "data_source": result.get("source", "shillerdata.com"),
        "error": None,
    }


if __name__ == "__main__":
    # 测试
    print("=" * 70)
    print("Shiller 官方数据源测试（shillerdata.com）")
    print("=" * 70)

    print("\n1. 获取美股 CAPE 估值数据:")
    print("-" * 70)

    result = fetch_us_cape_valuation()

    if result.get("error"):
        print(f"错误: {result['error']}")
    else:
        print(f"当前 CAPE: {result.get('cape')}")
        print(f"TR CAPE: {result.get('tr_cape')}")
        print(f"PE(TTM): {result.get('pe_ttm')}")
        print(f"近10年分位: {result.get('cape_10y_pct')}%")
        print(f"历史分位: {result.get('cape_max_pct')}%")
        print(f"近10年均值: {result.get('mean_10y')}")
        print(f"近10年中位数: {result.get('median_10y')}")
        print(f"10年期美债: {result.get('gs10')}%")
        print(f"股权风险溢价: {result.get('erp')}")
        print(f"数据日期: {result.get('date')}")
        print(f"数据来源: {result.get('data_source')}")

    print("\n" + "=" * 70)
    print("2. 获取完整历史数据:")
    print("-" * 70)

    full_data = fetch_shiller_stock_data()

    if full_data.get("error"):
        print(f"错误: {full_data['error']}")
    else:
        data_list = full_data.get("data", [])
        print(f"数据点数: {len(data_list)}")

        if data_list:
            first = data_list[0]
            last = data_list[-1]
            print(f"最早数据: {first.get('date')} CAPE={first.get('cape')}")
            print(f"最新数据: {last.get('date')} CAPE={last.get('cape')}")
            cape_n = sum(1 for d in data_list if d.get("cape") is not None)
            pe_n = sum(1 for d in data_list if d.get("pe_ttm") is not None)
            print(f"CAPE 非空: {cape_n}  PE(TTM) 可算: {pe_n}")
