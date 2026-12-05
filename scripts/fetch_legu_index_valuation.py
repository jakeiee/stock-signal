#!/usr/bin/env python3
"""批量拉取乐咕乐股 12 个指数的 PE/PB 绝对值历史并落盘。

数据源：乐咕乐股 (legulegu.com)，经 AkShare `stock_index_pe_lg` / `stock_index_pb_lg`。
免费、免 token。接口有频率限制（429），故带重试与间隔。

输出：
    data/history/legu_{code}_pe.csv   # 市盈率历史（月度）
    data/history/legu_{code}_pb.csv   # 市净率历史（月度）

用法：
    python3 scripts/fetch_legu_index_valuation.py
"""

import sys
import time
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data" / "history"

# 指数名称 -> 文件代码
INDICES = {
    "沪深300": "hs300",
    "上证50": "sz50",
    "中证500": "zz500",
    "中证800": "zz800",
    "中证100": "zz100",
    "中证1000": "zz1000",
    "上证180": "sz180",
    "上证380": "sz380",
    "创业板50": "cyb50",
    "上证红利": "shhl",
    "深证红利": "szhl",
    "深证100": "sz100",
}


def fetch_with_retry(fn, name: str, kind: str, retries: int = 4, base_sleep: float = 3.0):
    """带重试的拉取，处理乐咕乐股 429/504。"""
    last_err = None
    for attempt in range(retries):
        try:
            return fn(symbol=name)
        except Exception as error:
            last_err = error
            wait = base_sleep * (attempt + 1)
            print("  [{}] {} 第{}次失败({})，{}秒后重试...".format(
                kind, name, attempt + 1, str(error)[:40], wait), file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError("{} {} 拉取失败: {}".format(kind, name, str(last_err)[:80]))


def fetch_pe(name: str) -> pd.DataFrame:
    import akshare as ak
    return fetch_with_retry(ak.stock_index_pe_lg, name, "PE")


def fetch_pb(name: str) -> pd.DataFrame:
    import akshare as ak
    return fetch_with_retry(ak.stock_index_pb_lg, name, "PB")


def check(frame: pd.DataFrame, kind: str) -> str:
    """返回异常描述，空字符串表示通过。"""
    issues = []
    if frame is None or frame.empty:
        return "空数据"
    if frame.isna().sum().sum() > 0:
        issues.append("缺省 {} 个".format(int(frame.isna().sum().sum())))
    if kind == "pe" and "滚动市盈率" in frame.columns:
        bad = ((frame["滚动市盈率"] <= 0) | (frame["滚动市盈率"] > 200)).sum()
        if bad:
            issues.append("PE-TTM 越界 {} 个".format(int(bad)))
    elif kind == "pb" and "市净率" in frame.columns:
        bad = ((frame["市净率"] <= 0) | (frame["市净率"] > 50)).sum()
        if bad:
            issues.append("PB 越界 {} 个".format(int(bad)))
    return "; ".join(issues)


def main() -> int:
    rows = []
    for name, code in INDICES.items():
        pe_out = DATA_DIR / "legu_{}_pe.csv".format(code)
        pb_out = DATA_DIR / "legu_{}_pb.csv".format(code)
        if pe_out.exists() and pb_out.exists() and pe_out.stat().st_size > 0 and pb_out.stat().st_size > 0:
            pe = pd.read_csv(pe_out)
            pb = pd.read_csv(pb_out)
            pe_date = pd.to_datetime(pe["日期"])
            rows.append((code, name, "已存在(跳过)", "{}点".format(len(pe)),
                         "{}点".format(len(pb)),
                         "{}~{}".format(pe_date.min().date(), pe_date.max().date())))
            continue

        try:
            pe = fetch_pe(name)
            time.sleep(1.5)
            pb = fetch_pb(name)
        except Exception as error:
            rows.append((code, name, "拉取失败: {}".format(str(error)[:40]), "", "", ""))
            time.sleep(2.0)
            continue

        pe_issue = check(pe, "pe")
        pb_issue = check(pb, "pb")
        status = "OK" if not pe_issue and not pb_issue else "异常: {} | {}".format(pe_issue, pb_issue)

        pe.to_csv(pe_out, index=False)
        pb.to_csv(pb_out, index=False)

        pe_date = pd.to_datetime(pe["日期"])
        rows.append((
            code, name, status,
            "{}点".format(len(pe)),
            "{}点".format(len(pb)),
            "{}~{}".format(pe_date.min().date(), pe_date.max().date()),
        ))
        time.sleep(1.5)

    print("{:<8s}{:<8s}{:<30s}{:<10s}{:<10s}{}".format(
        "code", "名称", "状态", "PE", "PB", "日期范围"))
    print("-" * 92)
    for code, name, status, pe_n, pb_n, dr in rows:
        print("{:<8s}{:<8s}{:<30s}{:<10s}{:<10s}{}".format(code, name, status, pe_n, pb_n, dr))

    ok = sum(1 for r in rows if r[2] == "OK")
    print("\n合计 {} 个指数，OK {} 个".format(len(rows), ok))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
