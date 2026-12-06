"""独苗识别参数、噪声过滤规则与催化剂字典。

从 market_monitor/analysis/lone_survivor.py 拆出。
"""
from typing import Dict
from typing import List
import os
import re


_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")

_TRACKING_FILE = os.path.join(_DATA_DIR, "lone_survivor_tracking.json")

SLAUGHTER_UP_RATIO = 0.20        # 上涨行业占比 < 20%

SLAUGHTER_MARKET_DROP = -1.5     # 大盘跌幅 > 1.5%

SURVIVOR_MIN_CHANGE = 0.5        # 逆势最小涨幅 0.5%

SCORE_MOMENTUM_MAX = 30          # 逆势力满分

SCORE_POSITION_MAX = 25          # 位置力满分

SCORE_PERSISTENCE_MAX = 25       # 持续力满分

SCORE_CATALYST_MAX = 20          # 催化力满分

TRACKING_CONFIRM_DAYS = 5        # 追踪确认天数

_CONCEPT_NOISE_PATTERNS = [
    # 交易机制/通道
    '融资融券', '深股通', '沪股通', '转融券', '转债标的',
    # 指数成分
    '富时罗素', 'MSCI', '标准普尔', '中证500', '沪深300', '上证50',
    '上证180', '深证100', '创业板指', '科创50', '中证1000', '国证2000',
    '深成500', '上证380', 'HS300', '央视50', '创业成份',
    # 机构/持仓标签
    'QFII', '机构重仓', '基金重仓', '社保', '信托重仓',
    '券商重仓', '保险重仓', '养老金', '国家队', '陆股通',
    '茅指数', '宁组合',
    # 风格/规模
    '百元股', '小盘', '大盘', '中盘', '微盘', '低价', '高价',
    '趋势股', '活跃股', '题材股', '专精特新',
    # 时间
    '昨日', '最近', '上周', '本周', '近日', '次新', '近端', '远端',
    # 地域（板块$ = 广东板块/江苏板块等）
    '板块$', '特区', '自贸', '西部大开发', '京津冀', '粤港澳',
    '长江三角', '海南自贸', '雄安新区', '东北振兴',
    # 综合/风格指数
    '创业板综', '中小综指', '全A等权', 'AH股', 'B股',
    'ST股', '破净', '破发', '破增',
    # 太宽泛
    '央国企改革', '国企改革', '一带一路',
    # 财务标签
    '预增', '预减', '预亏', '扭亏', '绩优', '高股息', '高送转', '送转',
    # 其他噪声
    '东方财富', '股权转让', '壳资源', '举牌', '数字孪生',
    # 申万二三级重复（Ⅱ$|Ⅲ$）
    'Ⅱ$', 'Ⅲ$',
]

def _is_concept_noise(name: str) -> bool:
    """判断概念板块名称是否为噪声。"""
    if len(name) > 10:
        return True
    for pattern in _CONCEPT_NOISE_PATTERNS:
        if re.search(pattern, name):
            return True
    return False

KNOWN_CATALYSTS: Dict[str, List[Dict]] = {}

def register_catalyst(sector_keyword: str, event: str, date: str, score: int = 20):
    """注册板块催化剂（供外部调用，如从飞书机器人推送时自动填入）。"""
    if sector_keyword not in KNOWN_CATALYSTS:
        KNOWN_CATALYSTS[sector_keyword] = []
    KNOWN_CATALYSTS[sector_keyword].append({
        "event": event,
        "date": date,
        "score": min(score, SCORE_CATALYST_MAX),
    })
