"""估值回归验证（阶段 1-4）。

阶段 1：序列平稳性检验 —— 本目录 run_stationarity.py
阶段 2：均值稳定性与结构突变（待实施）
阶段 3：分位与未来收益的样本外检验（待实施）
阶段 4：是否落地到 position_manager（待定）

方法论依据：标普500 PE 在多重结构突变下平稳，回复到多个长期均值而非
单一固定均值（Journal of Economics and Finance, DOI 10.1007/s12197-010-9145-8）。
因此均值 ±1σ 这类固定阈值只能作参考，主指标应使用分位与滚动均值。
"""

from .stationarity import adf_test, ar1_half_life, variance_ratio

__all__ = ["adf_test", "ar1_half_life", "variance_ratio"]
