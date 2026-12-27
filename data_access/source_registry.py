"""数据源注册表 —— 数据源元数据的单一权威来源。

背景：项目规则要求「同一数据最多 2 个数据源（主+备）」，但历史上数据源
散落在各模块的 docstring 与注释中，无法统一核查状态、范围和优先级。
2026-12-06 核查发现多个接口已失效（Wind 结构变更、统计局 403、北向资金
停止披露），却没有任何地方登记这些状态，导致陈旧缓存被当作有效数据。

本模块提供：
  - `SourceStatus`：数据源生命周期状态；
  - `DataSource`：单个数据源的元数据（状态、生效时间、范围、优先级等）；
  - `SOURCES` / `get_sources_for(metric)` / `chain_for(metric)`：
    按指标查询主备链路，供取数代码与文档生成使用。

约束：
  - 注册表只描述元数据，不发起任何网络请求；
  - 每个 metric 的数据源不超过 3 个，且必须标注 priority（1 为主源）；
  - 状态变更必须同步更新 `verified_at` 与 `status`，不得留空。
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple


class SourceStatus:
    """数据源生命周期状态。"""

    ACTIVE = "active"            # 可用，且在正常服务
    DEGRADED = "degraded"        # 部分可用（如限流、仅部分市场/字段）
    DEPRECATED = "deprecated"    # 接口已废弃，不再返回数据
    BLOCKED = "blocked"          # 被网络策略/证书/鉴权阻断
    MANUAL = "manual"            # 人工录入，无自动抓取
    ARCHIVED = "archived"        # 已归档停用，仅保留历史数据

    ALL = (ACTIVE, DEGRADED, DEPRECATED, BLOCKED, MANUAL, ARCHIVED)


@dataclass(frozen=True)
class DataSource:
    """单个数据源的元数据。

    Attributes:
        key: 唯一标识，用于代码引用。
        name: 人类可读名称。
        provider: 提供方（东方财富/新浪/中证/Wind 等）。
        category: 分类（market/valuation/macro/alternative）。
        status: 见 `SourceStatus`。
        metrics: 该源覆盖的指标标识列表。
        priority: 在所属指标链路中的优先级，1 为主源，2/3 为备用。
        scope: 覆盖范围说明（市场、字段、频率限制）。
        module: 接入代码位置。
        verified_at: 最近一次实测可用性的日期。
        effective_from: 该源开始生效/接入的日期。
        note: 状态说明、失效原因或使用限制。
        data_as_of: 该源当前数据的实际日期（人工录入源必填）。
        max_age_days: 数据允许的最大陈旧天数，超过即视为过期。
            人工录入源用于提示补录；自动源一般留空。
        stale_note: 数据过期时的处理说明或补录指引。
    """

    key: str
    name: str
    provider: str
    category: str
    status: str
    metrics: Tuple[str, ...]
    priority: int = 1
    scope: str = ""
    module: str = ""
    verified_at: str = ""
    effective_from: str = ""
    note: str = ""
    data_as_of: str = ""
    max_age_days: Optional[int] = None
    stale_note: str = ""

    def __post_init__(self) -> None:
        if self.status not in SourceStatus.ALL:
            raise ValueError(f"未知状态: {self.status}")
        if not 1 <= self.priority <= 3:
            raise ValueError(f"priority 必须在 1-3 之间: {self.key}")

    @property
    def usable(self) -> bool:
        """是否可作为取数来源（active/degraded/manual 视为可用）。"""
        return self.status in (
            SourceStatus.ACTIVE,
            SourceStatus.DEGRADED,
            SourceStatus.MANUAL,
        )

    def age_days(self, today: Optional[date] = None) -> Optional[int]:
        """数据距今天数；未登记 data_as_of 时返回 None。"""
        if not self.data_as_of:
            return None
        try:
            as_of = datetime.strptime(self.data_as_of, "%Y-%m-%d").date()
        except ValueError:
            return None
        return ((today or date.today()) - as_of).days

    def is_stale(self, today: Optional[date] = None) -> bool:
        """数据是否已超过 max_age_days。"""
        if self.max_age_days is None:
            return False
        age = self.age_days(today)
        return age is not None and age > self.max_age_days

    def staleness_label(self, today: Optional[date] = None) -> str:
        """生成数据新鲜度标签，用于报告与检查输出。"""
        age = self.age_days(today)
        if age is None:
            return "未登记数据日期"
        if self.is_stale(today):
            return f"已过期 {age} 天（数据日期 {self.data_as_of}）"
        return f"新鲜（{age} 天前，数据日期 {self.data_as_of}）"


# ── 数据源清单 ────────────────────────────────────────────────────────────────
# verified_at 记录实测日期；状态变更时必须同步更新。

SOURCES: Tuple[DataSource, ...] = (
    # ══ 行情：A股指数 ═══════════════════════════════════════════════════════
    DataSource(
        key="sina_index",
        name="新浪指数日线",
        provider="新浪财经",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("index_daily",),
        priority=1,
        scope="沪深300/国证A指/创业板指/科创50/红利/中证有色等日线；"
              "无 amount 列；周末可用",
        module="data_access/market/market_index.py",
        verified_at="2026-12-06",
        effective_from="2026-07-11",
        note="主源。实测数据至 2026-12-04。",
    ),
    DataSource(
        key="em_index_daily",
        name="东财指数日线",
        provider="东方财富",
        category="market",
        status=SourceStatus.BLOCKED,
        metrics=("index_daily",),
        priority=2,
        scope="stock_zh_index_daily_em，限流时兜底",
        module="data_access/market/market_index.py",
        verified_at="2026-12-06",
        note="备用源。当前环境经代理访问 push2his 被阻断。",
    ),
    # ══ 行情：全球市场 ═════════════════════════════════════════════════════
    DataSource(
        key="em_global_kline",
        name="东财全球 K 线",
        provider="东方财富",
        category="market",
        status=SourceStatus.BLOCKED,
        metrics=("global_index", "commodity", "forex", "asia_index"),
        priority=1,
        scope="美股三大指数、COMEX 黄金、WTI/布伦特、美元指数、"
              "美元人民币、恒生、恒生科技、日经、KOSPI、KOSDAQ",
        module="data_access/market/global_mkt.py",
        verified_at="2026-12-06",
        note="push2his 在当前环境被代理拦截，全球市场维度暂不可用。"
             "需在无代理环境复测确认是否为环境限制。",
    ),
    DataSource(
        key="xalpha_global_proxy",
        name="xalpha 全球市场代理",
        provider="xalpha（雪球）",
        category="market",
        status=SourceStatus.BLOCKED,
        metrics=("global_index", "commodity", "asia_index"),
        priority=2,
        scope="港股指数 HKHSI/HKHSTECH（原生指数）；美股 SPY/DIA/QQQ、"
              "商品 GLD/USO（ETF 代理）。不覆盖 BRENT/DXY/USDCNY/N225/KOSPI",
        module="data_access/market/global_mkt.py",
        verified_at="2026-12-27",
        note="2026-12-27 实测失效：雪球收紧反爬不再下发匿名 xq_a_token cookie，"
             "xalpha.universal.get_token() 抛 KeyError('xq_a_token')，导致美股/港股/商品代理全部不可用。",
    ),
    DataSource(
        key="westock_kline",
        name="westock-data-skillhub",
        provider="westock",
        category="market",
        status=SourceStatus.BLOCKED,
        metrics=("global_index", "asia_index"),
        priority=3,
        scope="港股/日本/美国指数 K 线兜底",
        module="data_access/market/global_mkt.py",
        verified_at="2026-12-06",
        note="SSL 校验失败，且依赖 npx CLI。保留为第三备用，"
             "实际由 xalpha_global_proxy 接管。",
    ),
    # ══ 行情：ETF 与个股 ═══════════════════════════════════════════════════
    DataSource(
        key="xalpha",
        name="xalpha 指数/ETF",
        provider="xalpha",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("index_ohlcv", "etf_daily", "index_total_return"),
        priority=1,
        scope="指数全字段 OHLCV（ZZ/HK/GZ 前缀）、ETF 日线、指数总回报",
        module="data_access/market/ohlcv.py, index_total_return.py",
        verified_at="2026-12-06",
        note="指数可用（ZZ930601 至 2026-12-04）。",
    ),
    DataSource(
        key="crisis_yahoo", name="SPY、GLD 美元复权行情及上海 ETF 人民币复权收盘", provider="Yahoo Finance",
        category="market", status=SourceStatus.ACTIVE, metrics=("etf_crisis_adjusted",),
        priority=1, scope="SPY、GLD 美元复权行情及上海 ETF 人民币复权收盘", module="data_access/market/etf_crisis.py",
        verified_at="2026-12-14", note="仅供独立历史研究，缺失时报错。",
    ),
    DataSource(
        key="crisis_fred", name="DEXCHUS，人民币元/美元", provider="美联储 FRED",
        category="market", status=SourceStatus.ACTIVE, metrics=("etf_crisis_fx",),
        priority=1, scope="DEXCHUS，人民币元/美元", module="data_access/market/etf_crisis.py",
        verified_at="2026-12-14", note="仅供独立历史研究，缺失时报错。",
    ),
    DataSource(
        key="crisis_chinabond", name="中债国债总指数 5–7 年财富指数 CFZS_04", provider="中债指数",
        category="market", status=SourceStatus.ACTIVE, metrics=("etf_crisis_bond",),
        priority=1, scope="中债国债总指数 5–7 年财富指数 CFZS_04", module="data_access/market/etf_crisis.py",
        verified_at="2026-12-14", note="仅供独立历史研究，缺失时报错。",
    ),
    DataSource(
        key="csindex_h20269", name="中证红利低波动全收益", provider="中证指数",
        category="market", status=SourceStatus.ACTIVE, metrics=("dividend_low_vol_tr",),
        priority=1, scope="H20269 全收益历史，2005-12 至 2026-11",
        module="data_access/market/dividend_total_return.py", verified_at="2026-12-15",
        note="2013-12-19 发布，此前为回溯数据。不得替换为价格指数 H30269。",
    ),
    DataSource(
        key="em_us_funds", name="天天基金人民币 QDII 申购与 ETF 单位净值", provider="东方财富",
        category="market", status=SourceStatus.ACTIVE, metrics=("qdii_purchase", "us_etf_nav"),
        priority=1, scope="基金申购状态表、单只基金详情和 513100、513500 披露净值",
        module="data_access/market/us_funds.py", verified_at="2026-12-15",
        note="表日期异常不更新，暂停申购时忽略限额。平台数据以公告和下单页复核为准。",
    ),
    DataSource(
        key="yahoo_us_etf_close", name="上海跨境 ETF 人民币收盘", provider="Yahoo Finance",
        category="market", status=SourceStatus.ACTIVE, metrics=("us_etf_close",),
        priority=1, scope="513100.SS 和 513500.SS 的未复权日收盘",
        module="data_access/market/us_funds.py", verified_at="2026-12-15",
        note="排除当日与零成交，不跨日期计算价差。",
    ),
    DataSource(
        key="em_fund_wealth",
        name="东财基金净值涨幅与万份收益",
        provider="东方财富",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("fund_wealth_v3",),
        priority=1,
        scope="V3 八只基金的人民币净值日涨幅和货币基金每万份收益",
        module="data_access/market/etf_v3.py",
        verified_at="2026-12-14",
        note="仅用于研究，非场内成交价。缺失时报错，不以其他资产替代。",
    ),
    DataSource(
        key="em_etf_stock_hist",
        name="东财 ETF/个股历史",
        provider="东方财富",
        category="market",
        status=SourceStatus.BLOCKED,
        metrics=("etf_ohlcv", "stock_ohlcv"),
        priority=1,
        scope="fund_etf_hist_em / stock_zh_a_hist，前复权",
        module="data_access/market/ohlcv.py, etf_history.py",
        verified_at="2026-12-06",
        note="设计主源，但依赖 push2his，当前被代理阻断。"
             "恢复后无需改代码；若长期不可用需接入替代源。",
    ),
    DataSource(
        key="sina_etf_hist",
        name="新浪 ETF 历史行情",
        provider="新浪财经",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("etf_ohlcv",),
        priority=2,
        scope="fund_etf_hist_sina，未复权日线",
        module="data_access/market/ohlcv.py",
        verified_at="2026-12-12",
        note="东财 push2his 不可达时的未复权历史备用源。",
    ),
    DataSource(
        key="em_fund_events",
        name="东财基金分红拆分",
        provider="东方财富",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("etf_corporate_events",),
        priority=1,
        scope="基金除息、派付和份额折算事件",
        module="data_access/market/paper_portfolio.py",
        verified_at="2026-12-12",
        note="纸面账本使用；分红仅在派付日转为可用现金。",
    ),
    DataSource(
        key="em_etf_realtime",
        name="东财 ETF 实时报价",
        provider="东方财富",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("etf_realtime",),
        priority=1,
        scope="push2 ulist.np 批量 secid",
        module="data_access/market/realtime.py",
        verified_at="2026-12-06",
        note="主源，实测正常。",
    ),
    DataSource(
        key="sina_realtime",
        name="新浪实时报价",
        provider="新浪财经",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("etf_realtime",),
        priority=2,
        scope="hq.sinajs.cn 逐只查询",
        module="data_access/market/realtime.py",
        verified_at="2026-12-06",
        note="备用源。必须带 Referer https://finance.sina.com.cn/ "
             "否则返回 403。",
    ),
    # ══ 行情：板块 ═════════════════════════════════════════════════════════
    DataSource(
        key="em_sector_spot",
        name="东财板块快照",
        provider="东方财富",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("sector_snapshot", "industry_snapshot"),
        priority=1,
        scope="概念板块涨跌与主力净流入、申万一级行业快照",
        module="data_access/market/sector_spot.py",
        verified_at="2026-12-06",
        note="主源，实测正常。",
    ),
    DataSource(
        key="ak_sw_industry",
        name="AkShare 申万行业历史",
        provider="AkShare",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("industry_history",),
        priority=1,
        scope="申万一级行业日线（index_hist_sw）",
        module="data_access/market/sector_spot.py, signal_history.py",
        verified_at="2026-12-06",
        note="主源，实测正常。",
    ),
    # 同花顺概念板块（data_access/market/sector.py）已于 2026-12-06 删除：
    # q.10jqka.com.cn 响应极慢且结果不稳定（同日多次探测分别返回
    # concept_boards=50 与 0，连续探测超 5 分钟），且该模块无任何生产调用方
    # ——weakest_alert 等信号已改用 em_sector_spot（sector_snapshot）。
    # 行业板块数据由 industry_snapshot / industry_history 覆盖，无需此源。
    # ══ 行情：成交额 ═══════════════════════════════════════════════════════
    DataSource(
        key="csindex_turnover",
        name="中证官网成交额",
        provider="中证指数",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("market_turnover",),
        priority=1,
        scope="中证全指 000985 成交额（沪/深/京分项），周末可用",
        module="data_access/market/market_index.py",
        verified_at="2026-12-06",
        note="主源，实测至 2026-12-04。历史上 capital.py 与 "
             "dividend/csindex.py 各有一份实现，应统一收敛到此入口。",
    ),
    # ══ 行情：ETF 筛选与份额 ═══════════════════════════════════════════════
    DataSource(
        key="em_etf_selector",
        name="东财 ETF 筛选",
        provider="东方财富",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("etf_screening",),
        priority=1,
        scope="smart-tag ETF 筛选：类型、规模、KDJ 等多条件",
        module="data_access/market/etf_selector.py",
        verified_at="2026-12-06",
        note="主源，实测返回 258 只。",
    ),
    DataSource(
        key="sse_etf_shares",
        name="上交所 ETF 份额",
        provider="上海证券交易所",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("etf_shares",),
        priority=1,
        scope="上交所 ETF 月度份额",
        module="data_access/market/etf_shares.py",
        verified_at="2026-12-06",
        note="实测可用。",
    ),
    DataSource(
        key="szse_etf_shares",
        name="深交所 ETF 份额",
        provider="深圳证券交易所",
        category="market",
        status=SourceStatus.DEPRECATED,
        metrics=("etf_shares",),
        priority=2,
        scope="深交所 ETF 月度份额",
        module="data_access/market/etf_shares.py",
        verified_at="2026-12-06",
        note="fetch_szse_monthly 抛 ValueError（no SZSE ETF share "
             "history），疑为 AkShare fund_scale_daily_szse 参数变更。",
    ),
    # ══ QDII 可买清单筛选 ═══════════════════════════════════════════════════
    DataSource(
        key="em_fund_purchase_status",
        name="东财基金申购状态",
        provider="东方财富",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("fund_purchase_status",),
        priority=1,
        scope="全市场开放式基金申购/赎回状态与日累计限定金额，"
              "含场内 ETF（赎回状态为「场内交易」）",
        module="data_access/market/qdii_screen.py",
        verified_at="2026-12-27",
        note="主源。实测一次返回全市场；暂停申购/封闭期状态下日额度字段"
             "仍残留旧值，业务层必须按状态过滤后再使用额度。",
    ),
    DataSource(
        key="tencent_fund_quote",
        name="腾讯基金实时行情",
        provider="腾讯财经",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("fund_realtime_quote",),
        priority=1,
        scope="qt.gtimg.cn 批量行情，场内 ETF 现价与昨收",
        module="data_access/market/qdii_screen.py",
        verified_at="2026-12-27",
        note="主源。实测与新浪 fund_etf_hist_sina 收盘价一致；"
             "东财 push2delay/push2his 在本机被代理阻断，故不用东财行情。",
    ),
    DataSource(
        key="em_fund_nav_lsjz",
        name="东财基金历史净值",
        provider="东方财富",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("fund_nav",),
        priority=1,
        scope="f10/lsjz 最新及近 30 日公布单位净值，场内场外通用",
        module="data_access/market/qdii_screen.py",
        verified_at="2026-12-27",
        note="主源。实测与 akshare fund_open_fund_info_em 一致；"
             "akshare fund_etf_fund_info_em 在 1.18.64 报字段数不匹配，不可用。",
    ),
    DataSource(
        key="sina_index_futures",
        name="新浪外盘指数期货",
        provider="新浪财经",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("index_futures",),
        priority=1,
        scope="hf_ES 标普500期货、hf_NQ 纳斯达克100期货实时快照，"
              "含昨结算价（对应美股 T-1 收盘时点）",
        module="data_access/market/qdii_screen.py",
        verified_at="2026-12-27",
        note="主源，用于 IOPV 校正。休市时快照日期非当日，业务层必须"
             "标记 is_stale 并放弃校正，不得冒充当日估值。",
    ),
    DataSource(
        key="sina_usdcny",
        name="新浪在岸人民币",
        provider="新浪财经",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("usdcny_spot",),
        priority=1,
        scope="fx_susdcny 在岸人民币实时价、昨收、最高最低",
        module="data_access/market/qdii_screen.py",
        verified_at="2026-12-27",
        note="主源，用于 IOPV 汇率校正。仅覆盖 USDCNY，美元指数仍无源（见 forex）。",
    ),
    # ══ 跨资产 ═════════════════════════════════════════════════════════════
    DataSource(
        key="ak_bond_zh_us_rate",
        name="AkShare 中美国债收益率",
        provider="AkShare",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("cn_us_10y",),
        priority=1,
        scope="中美 10 年期国债收益率与利差",
        module="data_access/market/cross_asset.py, dividend/bond.py",
        verified_at="2026-12-06",
        note="cn_us_10y 的主源（实测美 5.01% / 中 1.558%）。"
             "同时是 cn_10y 的实际取数来源：2026-12-06 东财国债接口失效，"
             "bond.fetch() 借此恢复真实值 1.558%，替代原硬编码保底 1.70%。",
    ),
    DataSource(
        key="ak_gold_futures",
        name="AkShare 黄金期货",
        provider="AkShare",
        category="market",
        status=SourceStatus.DEPRECATED,
        metrics=("gold_daily",),
        priority=2,
        scope="COMEX 黄金期货 → 上海金基准价",
        module="data_access/market/cross_asset.py",
        verified_at="2026-12-06",
        note="返回「无数据或无法识别价格列」，已失效。",
    ),
    DataSource(
        key="gold_etf_proxy",
        name="黄金 ETF 代理",
        provider="xalpha",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("gold_daily",),
        priority=1,
        scope="华安黄金 ETF 518880，跟踪 AU9999 国内金价",
        module="data_access/signal_history.py",
        verified_at="2026-12-06",
        note="主源。替代已失效的期货路径；data/history/gold_etf.csv "
             "有 1828 行，但缓存停更于 2026-07-17。",
    ),
    # ══ 资金面 ═════════════════════════════════════════════════════════════
    DataSource(
        key="em_margin",
        name="东财融资融券",
        provider="东方财富",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("margin_balance",),
        priority=1,
        scope="RPTA_WEB_MARGIN_DAILYTRADE：两融余额、交易额、占比",
        module="data_access/market/capital.py",
        verified_at="2026-12-06",
        note="主源，实测至 2026-12-03。CSV 中 rz_net/bal_chg 等字段"
             "为 NaN，需核查解析。",
    ),
    DataSource(
        key="em_northbound",
        name="东财北向资金",
        provider="东方财富",
        category="market",
        status=SourceStatus.DEPRECATED,
        metrics=("northbound_flow",),
        priority=1,
        scope="沪深港通资金净流入（已停止披露）",
        module="data_access/market/capital.py",
        verified_at="2026-12-06",
        note="接口返回 {\"rc\":102,\"data\":null}，与交易所自 2024-08 起"
             "不再实时披露一致。已改为明确返回不可用，不再降级读取"
             "2026-04-17 的陈旧缓存。",
    ),
    DataSource(
        key="sse_new_accounts",
        name="上交所新开户",
        provider="上海证券交易所",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("new_accounts",),
        priority=1,
        scope="月度 A 股新开户数",
        module="data_access/market/capital.py",
        verified_at="2026-12-06",
        note="主源，实测 2026-11 为 201.28 万户。",
    ),
    DataSource(
        key="znz_active_cap",
        name="指南针活跃市值",
        provider="指南针",
        category="market",
        status=SourceStatus.MANUAL,
        metrics=("active_market_cap",),
        priority=1,
        scope="活跃市值与入场/离场信号（人工录入）",
        module="data_access/market/capital.py",
        verified_at="2026-12-06",
        data_as_of="2026-05-22",
        max_age_days=30,
        note="无自动抓取，依赖 data/znz_active_cap.csv 手工录入。",
        stale_note="⚠️ 数据已过期（末行 2026-05-22），当前标记为「暂不处理」。"
                   "补录方式：向 data/znz_active_cap.csv 追加最新交易日记录，"
                   "并同步更新本字段 data_as_of。过期期间该指标不应作为"
                   "资金面信号依据。",
    ),
    # ══ 估值 ═══════════════════════════════════════════════════════════════
    DataSource(
        key="wind_app_recorded",
        name="Wind APP 手动录制",
        provider="Wind",
        category="valuation",
        status=SourceStatus.MANUAL,
        metrics=("dividend_index_valuation",),
        priority=1,
        scope="红利低波 H30269、红利质量 931468、东证红利低波 931446 "
              "的 PE_TTM、股息率、风险溢价及百分位",
        module="data_access/dividend/wind_app.py, market/valuation.py",
        verified_at="2026-12-06",
        data_as_of="2026-03-31",
        max_age_days=100,
        note="主源，人工录入。",
        stale_note="⚠️ 数据已过期（三个指数 JSON 均为 2026-03-31 季度末），"
                   "当前标记为「暂不处理」。补录方式：在 Wind APP 查阅"
                   "红利低波 H30269 / 红利质量 931468 / 东证红利低波 931446 "
                   "的 PE_TTM、股息率、风险溢价及百分位，按 "
                   "wind_app_recorded_data/<代码>_<YYYYMMDD>.json 格式"
                   "新增文件，并更新本字段 data_as_of。"
                   "过期期间红利估值百分位仅反映 2026Q1 状态。",
    ),
    DataSource(
        key="danjuan_valuation_history",
        name="雪球基金（蛋卷）实时与10年指数估值",
        provider="danjuanfunds.com",
        category="valuation",
        status=SourceStatus.ACTIVE,
        metrics=("live_index_valuation_history", "live_index_valuation_snapshot"),
        priority=1,
        scope="SH000300 沪深300 / CSIH30269 红利低波 / HKHSTECH 恒生科技 / "
              "HKHSI 恒生指数 / NDX 纳指100 / SP500 标普500 的实时估值快照、"
              "股息率及 10 年周度 PE/PB 历史序列",
        module="data_access/market/live_valuation.py",
        verified_at="2026-12-27",
        effective_from="2026-12-27",
        note="主源（免费免登录、日更，CachedSeries 缓存于 cache_data/danjuan_valuation/）。"
             "2026-12-27 与 Choice 10 年周度历史交叉校验（n=513 周）："
             "SH000300 PE corr=0.9998 (中位误差 0.21%)、PB corr=0.9942 (0.58%)；"
             "CSIH30269 PE corr=1.0000 (中位误差 0.05%)、PB corr=0.9992 (0.64%)。"
             "内置百分位为蛋卷近 10 年口径，仅透传，滚动分位由业务层基于原始 PE/PB 重算。",
    ),
    DataSource(
        key="csindex_official_valuation",
        name="中证指数官网官方估值与全收益行情",
        provider="中证指数有限公司 (csindex.com.cn)",
        category="valuation",
        status=SourceStatus.ACTIVE,
        metrics=("csindex_official_valuation", "csindex_total_return_daily"),
        priority=1,
        scope="中证指数官方近 20 日市盈率1/市盈率2（真实权重调和平均，R-004首选）/"
              "股息率1/股息率2，及 H00300/H20269 等官方全收益日频收盘点位",
        module="data_access/market/live_valuation.py",
        verified_at="2026-12-27",
        effective_from="2026-12-27",
        note="主源（免费官方源，CachedSeries 缓存于 cache_data/csindex_valuation/ 与 "
             "cache_data/csindex_total_return/）。2026-12-27 实测至 2026-12-25："
             "H00300=5888.24 / H20269=25194.94 与 Choice 0.00 点一致；"
             "H30269 市盈率2=7.59、股息率2=4.96%。",
    ),
    DataSource(
        key="choice_terminal_export",
        name="Choice 金融终端手动导出",
        provider="Choice",
        category="valuation",
        status=SourceStatus.MANUAL,
        metrics=("choice_index_valuation_history", "live_index_valuation_history"),
        priority=1,
        scope="H00300.CSI 沪深300全收益（2005-04 起）、H20269.CSI 红利低波全收益"
              "（2013-12 起）、HSI.HI 恒生指数（1991-01 起，PE/PB 自 2000-10 起）、"
              "HSTECH.HI 恒生科技（2020-07 起）、NDX.GI 纳斯达克100（2011-04 起）的"
              "日频 close/PE/PB/PS/PCF/风险溢价及 Choice 官方百分位",
        module="data_access/market/choice_valuation.py",
        verified_at="2026-12-27",
        effective_from="2026-12-06",
        data_as_of="2026-12-25",
        max_age_days=30,
        note="主源，人工从 Choice 导出 xlsx 到 data/choice_import/，无自动抓取。"
             "收益口径：H00300.CSI 与 H20269.CSI 的 close 为全收益（含股息再投资）；"
             "HSI/HSTECH/NDX 为价格口径，不可与全收益指数直接比较收益。"
             "2026-12-27 更新：H00300.CSI 与新增 H20269.CSI 已更新至 2026-12-25，"
             "其余 3 个指数仍为 2026-12-04 快照。"
             "官方百分位口径已实测确认为「基日以来（扩张窗口）」："
             "扩张自算与官方差异 NDX 0.03pp、HSTECH 0.06pp、H20269 0.06pp、H00300 0.03pp；"
             "但 HSI 官方基日早于导出起点（导出首日 PE=174.58 为导出内最高值、"
             "导出内排名 99.0%，官方仅给 71.60%），实测差异 +8.12pp。"
             "官方百分位与本项目滚动窗口分位是两套不同定义，仅原样透传，不得进入信号计算。",
        stale_note="补录方式：从 Choice 导出「历史PE PB」xlsx 覆盖 "
                   "data/choice_import/ 下同名文件，并更新本字段 data_as_of。"
                   "过期期间该源的估值分位仅反映 data_as_of 时点状态。",
    ),
    DataSource(
        key="wind_index_api",
        name="Wind 指数官网估值 API",
        provider="Wind",
        category="valuation",
        status=SourceStatus.ACTIVE,
        metrics=("mags_valuation", "techk_valuation"),
        priority=1,
        scope="万得美国科技七巨头 MAGS、港股中国科技龙头 TECHK 的 PE/PB",
        module="data_access/market/global_mkt.py",
        verified_at="2026-12-06",
        note="2026-12-06 修复：接口 Result 由 list 变更为 "
             "{\"List\":[...]}，已兼容两种结构；CSV 写入由覆写改为"
             "按日期合并，保留 522 行历史；百分位改为基于合并后完整历史。",
    ),
    DataSource(
        key="legulegu",
        name="乐咕乐股",
        provider="legulegu.com",
        category="valuation",
        status=SourceStatus.ACTIVE,
        metrics=("index_pe_pb_history",),
        priority=1,
        scope="沪深300/上证50/中证100/180/380/500/800/1000、"
              "深证成指、上证红利、深证红利、创业板50 的 PE/PB/股债性价比",
        module="data_access/market/legulegu_history.py",
        verified_at="2026-12-06",
        note="主源，月频，实测至 2026-11-27。",
    ),
    DataSource(
        key="eniu",
        name="亿牛网",
        provider="eniu.com",
        category="valuation",
        status=SourceStatus.ACTIVE,
        metrics=("hsi_valuation",),
        priority=1,
        scope="恒生指数 PE、股息率、3/5/10 年及全历史百分位",
        module="data_access/market/hk_valuation.py",
        verified_at="2026-12-06",
        note="主源，实测 PE 13.05、10 年分位 63.5%。",
    ),
    DataSource(
        key="danjuan",
        name="雪球基金",
        provider="danjuanfunds.com",
        category="valuation",
        status=SourceStatus.ACTIVE,
        metrics=("hstech_valuation",),
        priority=1,
        scope="恒生科技指数 PE、PB、ROE、股息率与估值档位",
        module="data_access/market/hk_tech_valuation.py",
        verified_at="2026-12-06",
        note="主源，实测 PE 16.41（2026-12-04）。",
    ),
    DataSource(
        key="worldperatio",
        name="WorldPERatio",
        provider="worldperatio.com",
        category="valuation",
        status=SourceStatus.ACTIVE,
        metrics=("global_index_pe",),
        priority=1,
        scope="全球 19 个主要指数 PE 与 5/10/20 年估值评估、偏离度",
        module="data_access/market/worldperatio.py",
        verified_at="2026-12-06",
        note="主源，实测标普500 PE 22.23。",
    ),
    DataSource(
        key="shiller",
        name="Shiller 官方数据",
        provider="shillerdata.com",
        category="valuation",
        status=SourceStatus.ACTIVE,
        metrics=("us_cape",),
        priority=1,
        scope="美股 1871 年起 CAPE、标普500、股息、盈利、CPI、GS10",
        module="data_access/market/shiller_api.py",
        verified_at="2026-12-06",
        note="主源，实测 CAPE 38.33、10 年分位 88.3%（2026-12-01）。"
             "2026-12-06 已从停更的第三方封装切换到官方 xls。",
    ),
    DataSource(
        key="wa_pe_csv",
        name="万得全A PE 百分位 CSV",
        provider="Wind",
        category="valuation",
        status=SourceStatus.MANUAL,
        metrics=("wa_valuation",),
        priority=1,
        scope="万得全A（除金融石油石化）PE 与百分位",
        module="data_access/market/valuation.py",
        verified_at="2026-12-06",
        data_as_of="2026-05-22",
        max_age_days=30,
        note="人工维护 data/wind_a_ex_fin_oil_pe.csv，仅 3 行。"
             "不含 PB 与股息率（返回 None）。",
        stale_note="⚠️ 数据已过期（末行 2026-05-22），当前标记为「暂不处理」。"
                   "补录方式：向 data/wind_a_ex_fin_oil_pe.csv 追加"
                   "date,index_code,pe,max分位,source 行，"
                   "并更新本字段 data_as_of。"
                   "过期期间全市场 PE 百分位仅反映 2026-05 状态。",
    ),
    DataSource(
        key="fred_official_macro",
        name="FRED 美联储官方宏观序列",
        provider="Federal Reserve Bank of St. Louis (fred.stlouisfed.org)",
        category="macro",
        status=SourceStatus.ACTIVE,
        metrics=("us_real_yield_10y", "us_macro_fred"),
        priority=1,
        scope="美国10Y名义国债(DGS10)、10Y实际利率(DFII10/黄金核心锚)、"
              "10Y通胀预期(T10YIE)、联邦基金利率(FEDFUNDS)、CPI(CPIAUCSL)、失业率(UNRATE)",
        module="data_access/market/fred_macro.py",
        verified_at="2026-12-27",
        effective_from="2026-12-27",
        note="主源（免费免 Key 官方 CSV，CachedSeries 缓存于 cache_data/fred_macro/）。"
             "2026-12-27 实测 6 条核心序列全通：DGS10=5.02%、DFII10=2.86%、T10YIE=2.17%、"
             "FEDFUNDS=3.88%、UNRATE=4.0%（历史覆盖 1947/1962/2003 至今）。",
    ),
    DataSource(
        key="sina_dxy_realtime",
        name="新浪公开美元指数实时行情",
        provider="新浪财经 (hq.sinajs.cn)",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("dxy_spot",),
        priority=1,
        scope="美元指数 DINIW 实时报价、涨跌幅与交易日期",
        module="data_access/market/global_public.py",
        verified_at="2026-12-27",
        effective_from="2026-12-27",
        note="主源（免费免登录），补齐东财 push2his 阻断后的美元指数实时缺口；"
             "2026-12-27 实测 DINIW=106.1201 @ 2026-12-26。",
    ),
    DataSource(
        key="sina_global_futures",
        name="新浪公开外盘指数与商品期货实时行情",
        provider="新浪财经 (hq.sinajs.cn)",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("global_futures_realtime",),
        priority=1,
        scope="标普500(hf_ES)、纳指100(hf_NQ)、道指(hf_YM)、COMEX黄金(hf_GC)、WTI原油(hf_CL)实时报价",
        module="data_access/market/global_public.py",
        verified_at="2026-12-27",
        effective_from="2026-12-27",
        note="主源（免费免登录），在雪球匿名接口失效与东财被阻断时提供外盘实时报价；"
             "2026-12-27 实测 5 个品种全通至 2026-12-25。",
    ),
    # ══ 宏观 ═══════════════════════════════════════════════════════════════
    DataSource(
        key="em_macro",
        name="东财宏观数据中心",
        provider="东方财富",
        category="macro",
        status=SourceStatus.ACTIVE,
        metrics=("gdp", "cpi_ppi", "pmi", "m1_m2", "disposable_income"),
        priority=1,
        scope="GDP 及三次产业、CPI/PPI、PMI、M1/M2、居民可支配收入",
        module="data_access/market/fundamental_gdp.py, "
               "fundamental_supply_demand.py, fundamental_liquidity.py, "
               "fundamental_income.py",
        verified_at="2026-12-06",
        note="主源。实测 GDP 2026Q3、CPI 2026-11、M2 2026-10、"
             "收入 2026Q3。disposable_income 于 2026-12-06 新增"
             "RPT_ECONOMY_INCOME 累计同比作为统计局 403 时的备用源。",
    ),
    DataSource(
        key="stats_gov_api",
        name="国家统计局 API",
        provider="国家统计局",
        category="macro",
        status=SourceStatus.BLOCKED,
        metrics=("disposable_income", "social_finance"),
        priority=2,
        scope="dbcode=hgjd/hgnd 季度与年度指标",
        module="data_access/market/fundamental_common.py",
        verified_at="2026-12-06",
        note="设计主源，但 easyquery.htm 持续返回 403 Forbidden"
             "（已带 Session、Cookie 与完整浏览器请求头）。"
             "disposable_income 已由 em_macro 备用源接管；"
             "social_finance 无公开替代源，见 UNAVAILABLE_METRICS。",
    ),
    # 官方解读（CPI/PPI、PMI、GDP、居民收入）已于 2026-12-06 从数据层移除：
    # 统计局网页抓取全部返回 404，且 CSV 中 title 混入页面导航文本、
    # key_points 为正则截断残片，置信度低。改为
    # .codebuddy/skills/macro-interpretation 技能按需获取，不落库、
    # 不参与信号计算。此处不再登记为数据源。
    DataSource(
        key="csindex_ohlcv",
        name="中证官网指数 OHLCV",
        provider="中证指数",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("dividend_kdj",),
        priority=1,
        scope="红利指数日线 OHLCV，用于自算周线 KDJ(9,3,3)",
        module="data_access/dividend/csindex.py",
        verified_at="2026-12-06",
        note="主源。实测 fetch_daily_chg('000985') 正常返回。"
             "KDJ 自算逻辑位于业务层，不在本层。",
    ),
    DataSource(
        key="mx_api",
        name="妙想 API",
        provider="东方财富妙想",
        category="macro",
        status=SourceStatus.ACTIVE,
        metrics=("dividend_kdj", "dividend_index_valuation"),
        priority=2,
        scope="红利指数 KDJ、估值与授权持仓读取的降级源",
        module="data_access/market/miaoxiang.py",
        verified_at="2026-12-12",
        note="备用源。API Key 仅读取 MX_APIKEY 环境变量，使用默认 TLS 校验。",
    ),
    DataSource(
        key="mx_positions",
        name="妙想持仓 API",
        provider="东方财富妙想",
        category="market",
        status=SourceStatus.ACTIVE,
        metrics=("portfolio_positions",),
        priority=1,
        scope="授权账户的持仓列表",
        module="data_access/market/miaoxiang.py",
        verified_at="2026-12-12",
        note="API Key 仅读取 MX_APIKEY 环境变量，使用默认 TLS 校验。",
    ),
    DataSource(
        key="em_bond_realtime",
        name="东财 10 年国债实时",
        provider="东方财富",
        category="macro",
        status=SourceStatus.DEGRADED,
        metrics=("cn_10y",),
        priority=1,
        scope="中国 10 年期国债收益率（push2 实时 / push2his 历史）",
        module="data_access/dividend/bond.py",
        verified_at="2026-12-06",
        note="设计主源，但 2026-12-06 实测 push2 与 push2his 均失败，"
             "实际由 ak_bond_zh_us_rate 接管。bond.fetch() 全部失败时"
             "抛出明确错误，不再返回硬编码保底 1.70%。",
    ),
    DataSource(
        key="chinamoney_bond",
        name="ChinaMoney 国债收益率",
        provider="中国货币网",
        category="macro",
        status=SourceStatus.ACTIVE,
        metrics=("cn_10y",),
        priority=2,
        scope="10 年国债到期收益率 YTM（月频）",
        module="data_access/market/fundamental_liquidity.py",
        verified_at="2026-12-06",
        note="备用源，用于宏观流动性月度序列。",
    ),
    # ══ 辅助 ═══════════════════════════════════════════════════════════════
    # 博主时间线（data/blogger_*.json + blogger_logic.py）已于 2026-12-06 删除：
    # 属主观观点标注，置信度不足以驱动 golden_pit 的 core_logic_intact 门控。
    # 删除后该门控仅接受人工 config，信号退化为「待确认(PENDING)」。
    DataSource(
        key="dashscope_llm",
        name="通义千问",
        provider="阿里云百炼",
        category="alternative",
        status=SourceStatus.ACTIVE,
        metrics=("interpretation_parsing",),
        priority=1,
        scope="官方解读文本的 LLM 结构化解析",
        module="（业务层报告模块，非数据层）",
        verified_at="2026-12-06",
        note="非市场数据源，属文本解析能力。需 DASHSCOPE_API_KEY。"
             "输出不确定性较高，仅用于报告文案，不参与信号计算。",
    ),
    # 微信读书文章（data/weread_*.json）已于 2026-12-06 评估后不再登记为
    # 数据源：依赖 Cookie/Session 抓取，内容为非结构化观点文本，
    # 参考价值低于结构化数据，且无法校验时效。保留抓取脚本供人工查阅，
    # 但不进入数据层与信号链路。
)


# ── 查询接口 ──────────────────────────────────────────────────────────────────

# 已确认「当前无任何可用数据源」的指标。
# 登记在此表示已知失效且已排查，避免校验器把它当成遗漏反复告警。
# 修复或找到替代源后，必须从此处移除并更新对应 DataSource 状态。
UNAVAILABLE_METRICS: Dict[str, str] = {
    "social_finance": "国家统计局 API 403，东财无对应报表，央行官网被网络策略"
                      "拦截；已排查无公开替代源。取数入口按规则返回 error，"
                      "不使用陈旧缓存冒充。",
    "northbound_flow": "交易所自 2024-08 起停止实时披露沪深港通资金流向，"
                       "东财 kamt.rtmin 返回 data=null；属永久废弃，"
                       "不应再寻找替代源。",
    "forex": "美元指数与美元人民币无 xalpha 替代（USDCNY/HKCNY 均无数据），"
             "东财 push2his 亦不可达。【2026-12-06 决策：暂不继续排查】"
             "外汇评分维度保持不可用，全球市场评分按缺失处理；"
             "后续如需恢复，优先调研央行中间价或专业外汇数据源。",
    "stock_ohlcv": "依赖东财 stock_zh_a_hist（push2his），当前被代理阻断。",
    "global_index": "东财 push2his 被阻断、westock SSL 异常，备选源 xalpha_global_proxy "
                    "因雪球不再下发匿名 xq_a_token cookie 失效（2026-12-27 实测确认）。"
                    "当前市场日报已停用定时推送，暂不继续排查。",
    "asia_index": "东财 push2his 被阻断、westock SSL 异常，备选源 xalpha_global_proxy "
                  "因雪球不再下发匿名 xq_a_token cookie 失效（2026-12-27 实测确认）。",
    "commodity": "东财 push2his 被阻断，备选源 xalpha_global_proxy 因雪球不再下发匿名 "
                 "xq_a_token cookie 失效（2026-12-27 实测确认）。",
}

_BY_KEY: Dict[str, DataSource] = {src.key: src for src in SOURCES}

_BY_METRIC: Dict[str, List[DataSource]] = {}
for _src in SOURCES:
    for _metric in _src.metrics:
        _BY_METRIC.setdefault(_metric, []).append(_src)
for _metric in _BY_METRIC:
    _BY_METRIC[_metric].sort(key=lambda s: s.priority)


def get_source(key: str) -> Optional[DataSource]:
    """按 key 获取数据源元数据。"""
    return _BY_KEY.get(key)


def get_sources_for(metric: str) -> List[DataSource]:
    """获取某指标的全部数据源，按 priority 升序（主源在前）。"""
    return list(_BY_METRIC.get(metric, []))


def chain_for(metric: str) -> List[DataSource]:
    """获取某指标当前可用的取数链路（仅 usable 状态），按优先级排序。"""
    return [src for src in _BY_METRIC.get(metric, []) if src.usable]


def all_metrics() -> List[str]:
    """列出注册表中出现过的全部指标标识。"""
    return sorted(_BY_METRIC)


def sources_by_category() -> Dict[str, List[DataSource]]:
    """按分类分组，便于生成文档与核查报告。"""
    grouped: Dict[str, List[DataSource]] = {}
    for src in SOURCES:
        grouped.setdefault(src.category, []).append(src)
    return grouped


def stale_sources(today: Optional[date] = None) -> List[DataSource]:
    """返回数据已过期的源（登记了 data_as_of 且超过 max_age_days）。

    用于在报告与健康检查中显式标记「数据过期」，避免过期的人工录入数据
    被当作当前状态使用。
    """
    return [src for src in SOURCES if src.is_stale(today)]


def freshness_report(today: Optional[date] = None) -> str:
    """生成数据新鲜度报告，列出已登记 data_as_of 的源及其状态。"""
    tracked = [src for src in SOURCES if src.data_as_of]
    if not tracked:
        return "无登记数据日期的数据源"

    lines = [f"数据新鲜度（{len(tracked)} 个源登记了数据日期）"]
    stale = [s for s in tracked if s.is_stale(today)]
    fresh = [s for s in tracked if not s.is_stale(today)]

    if stale:
        lines.append(f"\n⚠️ 已过期（{len(stale)}）")
        for src in stale:
            lines.append(f"  {src.key:24s} {src.staleness_label(today)}")
            if src.stale_note:
                lines.append(f"      {src.stale_note}")
    if fresh:
        lines.append(f"\n✓ 新鲜（{len(fresh)}）")
        for src in fresh:
            lines.append(f"  {src.key:24s} {src.staleness_label(today)}")
    return "\n".join(lines)


def validate() -> List[str]:
    """校验注册表一致性，返回问题列表（空表示通过）。

    校验项：
      - key 唯一；
      - 每个 metric 的数据源不超过 3 个；
      - 每个 metric 至少有一个 priority=1 的主源；
      - 每个 metric 至少有一个可用源，或已在 UNAVAILABLE_METRICS 中
        显式登记为「确认无源」。
    """
    problems: List[str] = []

    seen = set()
    for src in SOURCES:
        if src.key in seen:
            problems.append(f"重复的 key: {src.key}")
        seen.add(src.key)
        if not src.verified_at:
            problems.append(f"{src.key} 缺少 verified_at")

    for metric, srcs in _BY_METRIC.items():
        if len(srcs) > 3:
            problems.append(
                f"指标 {metric} 有 {len(srcs)} 个数据源，超过上限 3"
            )
        known_unavailable = metric in UNAVAILABLE_METRICS
        if not any(s.priority == 1 for s in srcs) and not known_unavailable:
            problems.append(f"指标 {metric} 没有 priority=1 的主源")
        if not any(s.usable for s in srcs) and not known_unavailable:
            problems.append(
                f"指标 {metric} 没有可用数据源（需修复或在 "
                f"UNAVAILABLE_METRICS 中登记为确认无源）"
            )

    for metric in UNAVAILABLE_METRICS:
        if metric not in _BY_METRIC:
            problems.append(f"UNAVAILABLE_METRICS 中的 {metric} 未在 SOURCES 中登记")

    return problems


def summary() -> str:
    """生成可读的数据源状态摘要。"""
    lines = [
        f"数据源总数: {len(SOURCES)}",
        f"指标总数: {len(_BY_METRIC)}",
    ]
    by_status: Dict[str, int] = {}
    for src in SOURCES:
        by_status[src.status] = by_status.get(src.status, 0) + 1
    for status in SourceStatus.ALL:
        if status in by_status:
            lines.append(f"  {status:12s} {by_status[status]}")
    return "\n".join(lines)
