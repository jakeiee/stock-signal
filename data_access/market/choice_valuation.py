"""Choice 金融终端手动录制的指数估值历史。

数据来源：
  - Choice 金融终端「历史PE PB」导出，由用户手动下载到 data/choice_import/
  - 无自动抓取能力，状态为 manual（见 data_access/source_registry.py）

覆盖指数（2026-12-06 首次导入，2026-12-27 更新全收益）：
  - H00300.CSI  沪深300全收益   2005-04-08 起
  - H20269.CSI  红利低波全收益  2013-12-19 起
  - HSI.HI      恒生指数        1991-01-02 起（PE/PB 自 2000-10 起）
  - HSTECH.HI   恒生科技        2020-07-27 起
  - NDX.GI      纳斯达克100     2011-04-01 起

原始列（Choice 中文表头）→ 标准字段：
  交易日期      → date
  收盘价        → close
  市盈率(TTM)   → pe
  市净率(MRQ)   → pb
  市销率(TTM)   → ps
  市现率(TTM)   → pcf
  风险溢价(%)   → erp
  百分位(%)     → pe_percentile（Choice 官方口径，仅透传，不重算）
  百分位(%).1   → pb_percentile
  百分位(%).2   → ps_percentile
  百分位(%).3   → pcf_percentile
  百分位(%).4   → erp_percentile

收益口径（重要）：
  - H00300.CSI / H20269.CSI 的 close 是**全收益**指数点位（含股息再投资）：
    - H00300.CSI 与 000300 价格指数起点相同（932.40），隐含股息贡献约 1.66pp/年；
    - H20269.CSI（中证红利低波全收益）较价格指数 H30269.CSI 隐含股息贡献约 4.7pp/年，
      2026-12-14 起中证红利低波修订编制规则，PS/PB 口径出现结构性切换，历史分位需折价参考。
  - HSI / HSTECH / NDX 的 close 是**价格**指数，不含股息再投资，
    与全收益指数不可直接比较收益口径。

官方百分位口径（2026-12-06 实测确认）：
  - Choice 的「百分位」是**基日以来（扩张窗口）**口径，不是滚动窗口。
    实测扩张窗口自算与官方分位差异：NDX 0.03pp、HSTECH 0.06pp、
    H00300 PE 0.17pp，可确认口径。
  - HSI 官方基日**早于导出文件起点**：导出首个有效日 2000-10-25 的
    PE=174.58 是导出内最高值（导出内排名 99.0%），官方分位却给 71.60%，
    说明官方历史包含导出文件之外的数据。实测差异 +8.12pp。
  - 扩张窗口在样本量小时极不稳定：H00300 前 100 个样本偏差均值 29.41pp，
    最近 500 个仅 1.44pp。
  - 结论：官方百分位与本项目滚动窗口分位是**两套不同定义**，不得混用。
    按 02-DATA-SOURCES 规则，窗口未标注的分位不得进入信号计算，
    因此本模块仅原样透传，不重算、不覆盖。

约束：
  - 本模块只读取与标准化，不做分位计算、信号判断或投资建议；
  - 缺失估值必须保留 NaN，不得插值或用零值冒充真实观测；
  - 手动录制源可能过期，通过 data_as_of 与 max_age_days 提示补录。
"""

from pathlib import Path
from typing import Dict, Optional, Tuple

import pandas as pd

from data_access.contracts import DataResult
from data_access.paths import DATA_DIR

SOURCE = "choice_terminal_export"
PROVIDER = "Choice 金融终端"

# 原始中文列 → 标准字段名
COLUMN_MAP: Dict[str, str] = {
    "交易日期": "date",
    "收盘价": "close",
    "市盈率(TTM)": "pe",
    "市净率(MRQ)": "pb",
    "市销率(TTM)": "ps",
    "市现率(TTM)": "pcf",
    "风险溢价(%)": "erp",
    "百分位(%)": "pe_percentile",
    "百分位(%).1": "pb_percentile",
    "百分位(%).2": "ps_percentile",
    "百分位(%).3": "pcf_percentile",
    "百分位(%).4": "erp_percentile",
}

# 数值字段：强制转数值，非正值置 NaN（价格与估值比率不可为 0 或负）
NUMERIC_FIELDS: Tuple[str, ...] = ("close", "pe", "pb", "ps", "pcf")
# 风险溢价可以为负，不做非正过滤
SIGNED_FIELDS: Tuple[str, ...] = ("erp",)
# 官方百分位：仅透传，不做非正过滤（0% 分位是合法值）
PERCENTILE_FIELDS: Tuple[str, ...] = (
    "pe_percentile",
    "pb_percentile",
    "ps_percentile",
    "pcf_percentile",
    "erp_percentile",
)

# 指数代码 → 口径元数据
INDEX_FILES: Dict[str, Dict[str, object]] = {
    "H00300.CSI": {
        "filename": "历史PE PB(H00300.CSI).xlsx",
        "total_return": True,
        "official_percentile_caliber": "基日以来（扩张窗口），基日=导出起点 2005-04-08",
        "note": "沪深300全收益指数，close 含股息再投资",
    },
    "H20269.CSI": {
        "filename": "历史PE PB(H20269.CSI).xlsx",
        "total_return": True,
        "official_percentile_caliber": "基日以来（扩张窗口），基日=导出起点 2013-12-19（末期扩张差异 0.06pp）",
        "note": "中证红利低波全收益指数，close 含股息再投资；2026-12-14 编制修订后结构有切换",
    },
    "HSI.HI": {
        "filename": "历史PE PB(HSI.HI).xlsx",
        "total_return": False,
        "official_percentile_caliber": "基日以来，但基日早于导出起点（实测差异 +8.12pp）",
        "note": "恒生指数价格口径；PE/PB 自 2000-10 起才有，前段为 NaN",
    },
    "HSTECH.HI": {
        "filename": "历史PE PB(HSTECH.HI).xlsx",
        "total_return": False,
        "official_percentile_caliber": "基日以来（扩张窗口），基日=导出起点 2020-07-27",
        "note": "恒生科技价格口径；样本仅 6.4 年，不足以做长期分位验证",
    },
    "NDX.GI": {
        "filename": "历史PE PB(NDX.GI).xlsx",
        "total_return": False,
        "official_percentile_caliber": "基日以来（扩张窗口），基日=导出起点 2011-04-01",
        "note": "纳斯达克100价格口径",
    },
}

DEFAULT_IMPORT_DIR = DATA_DIR / "choice_import"


def _validate(frame: pd.DataFrame, index_code: str) -> pd.DataFrame:
    """字段校验与标准化。

    Raises:
        ValueError: 缺少必需列、日期全部无效或无有效价格观测。
    """
    missing = [col for col in ("交易日期", "收盘价") if col not in frame.columns]
    if missing:
        raise ValueError(f"{index_code} 缺少必需列: {', '.join(missing)}")

    clean = frame.rename(columns=COLUMN_MAP).copy()
    # 只保留已映射的标准字段，丢弃「调仓标志」等未定义列
    keep = ["date"] + [
        f for f in NUMERIC_FIELDS + SIGNED_FIELDS + PERCENTILE_FIELDS if f in clean.columns
    ]
    clean = clean[keep]

    clean["date"] = pd.to_datetime(clean["date"], format="mixed", errors="coerce")
    clean = clean.dropna(subset=["date"])
    if clean.empty:
        raise ValueError(f"{index_code} 无有效日期")

    for column in NUMERIC_FIELDS + SIGNED_FIELDS + PERCENTILE_FIELDS:
        if column not in clean.columns:
            continue
        values = pd.to_numeric(clean[column], errors="coerce")
        if column in NUMERIC_FIELDS:
            values = values.where(values > 0)
        clean[column] = values

    clean = clean.sort_values("date").drop_duplicates("date", keep="last")
    clean = clean.dropna(subset=["close"])
    if clean.empty:
        raise ValueError(f"{index_code} 无有效价格观测")

    return clean.reset_index(drop=True)


def fetch_choice_valuation_history(
    index_code: str,
    import_dir: Optional[Path] = None,
) -> DataResult:
    """读取 Choice 手动录制的指数估值历史。

    Args:
        index_code: 指数代码，见 INDEX_FILES（如 "H00300.CSI"）。
        import_dir: 导入目录，默认 data/choice_import。

    Returns:
        DataResult，payload 包含：
          - df: 标准化后的日频 DataFrame
          - index_code / total_return / note: 口径元数据
          - official_percentile_caliber: 官方百分位口径说明
          - rows / start / end: 样本信息
        取数失败时 error 非空，available 为 False。
    """
    if index_code not in INDEX_FILES:
        return DataResult.failed(
            f"未登记的指数代码: {index_code}，可选 {sorted(INDEX_FILES)}",
            source=SOURCE,
        )

    spec = INDEX_FILES[index_code]
    directory = Path(import_dir) if import_dir else DEFAULT_IMPORT_DIR
    path = directory / str(spec["filename"])

    if not path.exists():
        return DataResult.failed(
            f"文件不存在: {path}。需从 Choice 手动导出后放入该路径。",
            source=SOURCE,
        )

    try:
        raw = pd.read_excel(path)
        frame = _validate(raw, index_code)
    except Exception as exc:  # noqa: BLE001 - 数据层需明确错误，不静默降级
        return DataResult.failed(
            f"{type(exc).__name__}: {exc}",
            source=SOURCE,
        )

    return DataResult.ok(
        {
            "df": frame,
            "index_code": index_code,
            "total_return": bool(spec["total_return"]),
            "note": str(spec["note"]),
            "official_percentile_caliber": str(spec["official_percentile_caliber"]),
            "rows": len(frame),
            "start": str(frame["date"].iloc[0].date()),
            "end": str(frame["date"].iloc[-1].date()),
        },
        source=SOURCE,
        data_date=str(frame["date"].iloc[-1].date()),
    )


def to_monthly(frame: pd.DataFrame) -> pd.DataFrame:
    """把日频估值历史重采样为月末观测。

    月度重采样是估值分位验证的标准频率（与 Shiller 月度口径对齐）。
    保留 NaN，不做前向填充——缺失月份必须体现为缺失，不能用上月值冒充。
    """
    if "date" not in frame.columns:
        raise ValueError("缺少 date 列")
    monthly = frame.set_index("date").resample(pd.offsets.MonthEnd()).last()
    # resample().last() 会把整月无观测的月份填为 NaN 行，需剔除
    return monthly.dropna(subset=["close"]).reset_index()


def expanding_percentile(values) -> "pd.Series":
    """基日以来（扩张窗口）分位，用于复核 Choice 官方百分位口径。

    本函数仅供口径核对，不得用于信号计算：扩张窗口在样本量小时极不稳定
    （实测 H00300 前 100 个样本与官方偏差均值 29.41pp）。

    Args:
        values: 估值序列，NaN 自动跳过。

    Returns:
        与输入等长的分位序列（0-100），样本不足 2 个的位置为 NaN。
    """
    series = pd.Series(values, dtype="float64")
    out = pd.Series(float("nan"), index=series.index, dtype="float64")
    for position in range(len(series)):
        current = series.iloc[position]
        if pd.isna(current):
            continue
        window = series.iloc[: position + 1].dropna()
        if len(window) < 2:
            continue
        out.iloc[position] = float((window <= current).mean() * 100)
    return out
