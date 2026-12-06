"""L2: Atomic Signals — independently verifiable, one judgment each.

Import to trigger auto-registration. 12 signals (9 原 + 3 板块选择):
  signal_1: volume_pivot       (成交量分水岭)
  signal_2: style_divide       (风格割裂)
  signal_3: acceleration_risk   (加速风险预警)
  signal_4: golden_pit          (黄金坑检测)
  signal_5: weakest_alert       (最弱反弹预警)
  signal_6: korea_conduit       (韩股传导)
  signal_7: crash_diagnosis     (巨震三判据)
  signal_8: emotional_logic     (情绪/逻辑利空)
  signal_9: lone_survivor       (独苗识别)
"""
from signals.l2 import volume_pivot_signal      # noqa: F401
from signals.l2 import golden_pit_signal        # noqa: F401
from signals.l2 import style_divide_signal      # noqa: F401
from signals.l2 import emotional_logic_signal   # noqa: F401
from signals.l2 import lone_survivor_signal     # noqa: F401
from signals.l2 import acceleration_risk_signal # noqa: F401
from signals.l2 import weakest_alert_signal     # noqa: F401
from signals.l2 import korea_conduit_signal     # noqa: F401
from signals.l2 import crash_diagnosis_signal   # noqa: F401
# 板块选择信号（博主方法论量化，2026-07-14 新增，回测权重=0，仅作监控/轮动验证）
from signals.l2 import mainline_integrity_signal  # noqa: F401
from signals.l2 import oil_regime_signal         # noqa: F401
from signals.l2 import subrotation_signal        # noqa: F401
