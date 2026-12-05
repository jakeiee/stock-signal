"""
分析子包。

各模块职责：
  signal         综合信号汇总：将五个维度的数据聚合为结构化报告字典
  scorer         评分系统：各维度数据 → -2~+2 得分
  zhixing        知行趋势线指标计算
  position_monitor 持仓监控：通过妙想API获取持仓并分析
  stock_selector 选股器：ETF初筛 + 趋势线二次筛选
  lone_survivor  独苗识别：通杀日逆势品种检测 → 四维打分 → 多日追踪
                 参考股痴养心博主框架，识别有主线培养潜力的逆势板块
"""

# 不在此处导入子模块，由使用者直接导入
# from . import signal
# from . import scorer
# from . import zhixing
# from . import position_monitor
# from . import stock_selector
