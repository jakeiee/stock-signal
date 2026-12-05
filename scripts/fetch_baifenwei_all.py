#!/usr/bin/env python3
"""批量爬取百分位网站 (baifenwei.com) 全部指数估值百分位数据并检验。

数据内嵌在每个指数详情页 HTML 的 <script> 中（var d=[{...}, ...]）。

标准指数字段：date / pe_pct / pb_pct / ps_pct / point
  date    周度采样日期
  pe_pct  PE 近10年滚动百分位（当时视角）
  pb_pct  PB 近10年滚动百分位
  ps_pct  PS 近10年滚动百分位
  point   指数收盘点位
AH 溢价指数 (ahpj) 额外含 ah_pct（AH 价差近10年百分位）。

用法：
    python3 scripts/fetch_baifenwei_all.py
输出目录：
    data/history/baifenwei_{code}_valuation.csv
"""

import json
import re
import sys
import time
import urllib.request
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data" / "history"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# 指数代码 -> 中文名称
INDICES = {
    "hs300": "沪深300", "zz500": "中证500", "sz50": "上证50",
    "szcz": "深证成指", "cyb": "创业板指", "zzhl": "中证红利",
    "kc50": "科创50", "hsi": "恒生指数", "hstech": "恒生科技",
    "zz800": "中证800", "zz1000": "中证1000", "zzjr": "中证金融",
    "zzxx": "中证信息", "zx100": "中小100", "zzxf": "中证消费",
    "zzyy": "中证医药", "zzjg": "中证军工", "zzyh": "中证银行",
    "zzbj": "中证白酒", "zzcm": "中证传媒", "zqgs": "证券公司",
    "zzyl": "中证医疗", "zzmt": "中证煤炭", "zzsp": "中证食品",
    "zzhb": "中证环保", "ylcy": "养老产业", "xny": "新能源",
    "csxnc": "中证全指房地产", "zzyxf": "中证旅游", "hsyl": "恒生医疗",
    "ahpj": "AH股溢价指数",
}

# 本地可用的指数收盘 CSV（用于点位交叉校验）：code -> csv 相对路径
VERIFY_MAP = {
    "hs300": "data/history/csi300.csv",
    "cyb": "data/history/chinext.csv",
    "kc50": "data/history/star50.csv",
}

PCT_FIELDS = ("pe_pct", "pb_pct", "ps_pct", "ah_pct")


def fetch_html(code: str) -> str:
    url = "https://baifenwei.com/index/{}/".format(code)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8")


def parse_series(html: str, code: str) -> pd.DataFrame:
    match = re.search(r"var d=(\[.*?\]);", html, re.S)
    if not match:
        raise ValueError("{}: 未找到内嵌数据 var d=[...]".format(code))
    data = json.loads(match.group(1))
    frame = pd.DataFrame(data)
    frame["date"] = pd.to_datetime(frame["date"])
    frame = frame.sort_values("date").reset_index(drop=True)
    return frame


def verify_frame(frame: pd.DataFrame, code: str, name: str) -> list[str]:
    """返回该指数的检验问题列表（空列表表示通过）。"""
    issues = []
    if frame.empty:
        return ["空数据"]
    if frame.isna().sum().sum() > 0:
        issues.append("存在 {} 个缺省值".format(int(frame.isna().sum().sum())))
    if not frame.date.is_monotonic_increasing:
        issues.append("日期非单调递增")
    for col in PCT_FIELDS:
        if col not in frame.columns:
            continue
        col_series = frame[col]
        out = ((col_series < 0) | (col_series > 100)).sum()
        if out:
            issues.append("{} 越界 {} 个".format(col, int(out)))
    if (frame["point"] <= 0).any():
        issues.append("point 存在非正值")
    return issues


def verify_point(frame: pd.DataFrame, code: str, csv_rel: str) -> str:
    ref_path = PROJECT_ROOT / csv_rel
    if not ref_path.exists():
        return "本地参照 {} 不存在".format(csv_rel)
    ref = pd.read_csv(ref_path, parse_dates=["date"])
    close_col = "close" if "close" in ref.columns else ref.columns[1]
    ref = ref[["date", close_col]].rename(columns={close_col: "ref_close"})
    merged = frame.merge(ref, on="date", how="inner")
    if merged.empty:
        return "无重合日期"
    merged["err"] = (merged["point"] - merged["ref_close"]).abs()
    merged["pct_err"] = merged["err"] / merged["ref_close"] * 100
    return "n={} 最大偏差 {:.2f}点 ({:.4f}%)".format(
        len(merged), merged["err"].max(), merged["pct_err"].max())


def main() -> int:
    rows = []
    for code, name in INDICES.items():
        try:
            html = fetch_html(code)
            frame = parse_series(html, code)
        except Exception as error:
            rows.append((code, name, "爬取失败", str(error)[:50], "", "", ""))
            continue

        issues = verify_frame(frame, code, name)
        status = "OK" if not issues else "异常: " + "; ".join(issues)

        point_check = ""
        if code in VERIFY_MAP:
            point_check = verify_point(frame, code, VERIFY_MAP[code])

        out = DATA_DIR / "baifenwei_{}_valuation.csv".format(code)
        frame.to_csv(out, index=False)

        rows.append((code, name, status,
                     "{}点".format(len(frame)),
                     "{}~{}".format(frame.date.min().date(), frame.date.max().date()),
                     ",".join(frame.columns), point_check))
        time.sleep(0.3)

    # 打印汇总表
    print("{:<8s}{:<12s}{:<8s}{:<26s}{:<24s}{:<30s}{}".format(
        "code", "名称", "点数", "日期范围", "状态", "字段", "点位校验"))
    print("-" * 130)
    for code, name, status, n, dr, fields, pc in rows:
        print("{:<8s}{:<12s}{:<8s}{:<26s}{:<24s}{:<30s}{}".format(
            code, name, n, dr, status, fields, pc))

    ok = sum(1 for r in rows if r[2] == "OK")
    fail = sum(1 for r in rows if r[2] != "OK")
    print("\n合计: {} 个指数，OK {} 个，异常/失败 {} 个".format(len(rows), ok, fail))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
