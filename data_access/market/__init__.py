"""
数据源子包。

各模块职责：
  capital   资金面：全市场成交额、北向资金净流入、融资融券余额
  valuation 基本面：全市场 PE/PB/股息率 及其历史百分位
  policy    政策面：央行政策事件（占位，待接入数据源）
  global_mkt 全球市场：美股三大指数、VIX、美元指数、原油价格
  sector    板块分析（旧版，保留）：概念/行业板块涨跌排行
  sector_spot 板块当日快照：涨跌幅与主力净流入
  cross_asset 跨资产：中美10Y国债收益率、黄金当日涨跌
  ohlcv     个股/ETF/xalpha指数全字段 OHLCV
  realtime  场内 ETF 实时报价
  etf_selector   ETF筛选：东方财富选股API

每个模块对外暴露唯一函数 fetch() -> dict，
返回 {"data": ..., "error": str|None, "updated_at": str}。
落盘路径统一由 data_access.paths 解析，禁止模块内自行拼接相对路径。
"""

# 不在此处导入子模块，由使用者直接导入
# from . import capital
# from . import valuation
# from . import sector
# from . import etf_selector
