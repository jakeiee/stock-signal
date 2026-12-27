"""stock-signal 投研闭环核心引擎（纯确定性 V1/V2，零外部 LLM Key 依赖）。

模块分层：
- `gating`：动态标的词典预标 + Gate 0 规则过滤 + 确定性质量打分（0.0~5.0）与飞书主题映射；
- `stage1_triage`：规则/正则 ThesisCard 抽取 + 7 日滑窗聚类/4 类冲突检测 + 飞书表 1 幂等写入；
- `stage2_verify`：纯确定性定量事实核验（SettlementSeriesProvider + QDII R-002）+ R-001~R-009 护栏 + Spec 校验与探活；
- `stage3_action`：受控行动提案 + 三重硬约束（观察期/纪律红线/24h冷静期）+ Spec v1.1 自动挂载 + 飞书表 2 幂等草案 + 20:45 单卡摘要；
- `stage4_drift`：Narrative Drift 逻辑漂移监测 + 旁路 `signal_state` 只读检查 + 72h 告警冷却；
- `stage5_feedback`：V2 三轴自动归因 + 联结 `trade_journal.db` + 飞书表 3 `"草案待审"` 幂等补丁 + 只读护栏热区同步；
- `srs_engine`：V2 动态置信加权 5 维信源信誉进化（SRS）+ 每月 5% Canary 误杀抽检 + 月度治理报告与飞书卡片；
- `pipeline`：多源采集（含 L0 官方公告）→ 门控 → 分诊 → 核验 → 行动提案 → 漂移监测 → 月度闭环反馈/SRS 端到端编排器。

架构红线：
- 本包属于业务层，严禁直接 import `akshare`/`tushare`/`baostock`/`xalpha`/`WindPy`；
- 所有金融与内容数据必须经 `data_access` 获取；飞书写入必须经 `decision_ops.sync_service` 写权限防火墙。
"""

from research_loop.gating import (
    FEISHU_AI_GATE_STATUS_OPTIONS,
    FEISHU_TOPICS,
    EntityDictionary,
    EntityPreTag,
    GateResult,
    evaluate_article_gate,
    load_entity_dictionary,
    map_feishu_topic,
    pretag_article,
)
from research_loop.pipeline import ResearchLoopPipeline
from research_loop.srs_engine import (
    DIM_PARAMS,
    HALF_LIFE_DAYS,
    MIN_GLOBAL_SETTLED_FOR_TUNING,
    MIN_SETTLED_FOR_OUTCOME_CERT,
    PROCESS_ONLY_WEIGHTS,
    bayesian_shrink,
    build_srs_monthly_card,
    compute_all_source_srs,
    compute_promo_penalty,
    compute_source_srs,
    map_brier_to_calibration,
    map_excess_to_alpha,
    render_srs_monthly_report,
    sample_canary_mis_kills,
    time_decay_weight,
)
from research_loop.stage1_triage import (
    ThesisCard,
    detect_thesis_conflicts,
    extract_thesis_card,
    sync_article_to_feishu,
    triage_articles,
)
from research_loop.stage2_verify import (
    EvidenceItem,
    GuardrailCheck,
    ResearchBrief,
    SpecProbeResult,
    compile_candidate_specs,
    verify_theses,
    verify_thesis,
)
from research_loop.stage3_action import (
    ACTION_TYPES,
    ActionProposal,
    build_action_proposal,
    build_research_digest_card,
    build_spec_v11_specs,
    generate_action_proposals,
    is_in_observation_window,
    query_trade_journal_activity,
    send_research_digest_card,
    sync_proposal_to_feishu_table2,
)
from research_loop.stage4_drift import (
    DriftAlert,
    build_drift_p0_card,
    detect_narrative_drift,
    extract_active_watch_items,
    probe_signal_state,
)
from research_loop.stage5_feedback import (
    APPROVED_RULE_LIFECYCLE_STATUSES,
    DEFAULT_ACTIVE_GUARDRAILS_PATH,
    FEISHU_FEEDBACK_TARGET_OPTIONS,
    FEISHU_ROOT_CAUSE_OPTIONS,
    FORBIDDEN_WRITE_LIFECYCLE_STATUSES,
    MIN_STATISTICAL_SAMPLE_SIZE,
    PRIMARY_CAUSE_MAPPING,
    ROOT_CAUSE_TO_META,
    RULE_LIFECYCLE_DRAFT,
    TABLE3_DRAFT_ALLOWED_KEYS,
    attribute_decision,
    draft_rule_patches,
    load_active_guardrails,
    load_settled_decisions,
    load_trade_journal_index,
    run_stage5_feedback,
    submit_rule_patch_to_feishu,
    sync_approved_guardrails,
)

__all__ = [
    "ACTION_TYPES",
    "APPROVED_RULE_LIFECYCLE_STATUSES",
    "ActionProposal",
    "DEFAULT_ACTIVE_GUARDRAILS_PATH",
    "DIM_PARAMS",
    "DriftAlert",
    "EntityDictionary",
    "EntityPreTag",
    "EvidenceItem",
    "FEISHU_AI_GATE_STATUS_OPTIONS",
    "FEISHU_FEEDBACK_TARGET_OPTIONS",
    "FEISHU_ROOT_CAUSE_OPTIONS",
    "FEISHU_TOPICS",
    "FORBIDDEN_WRITE_LIFECYCLE_STATUSES",
    "GateResult",
    "GuardrailCheck",
    "HALF_LIFE_DAYS",
    "MIN_GLOBAL_SETTLED_FOR_TUNING",
    "MIN_SETTLED_FOR_OUTCOME_CERT",
    "MIN_STATISTICAL_SAMPLE_SIZE",
    "PRIMARY_CAUSE_MAPPING",
    "PROCESS_ONLY_WEIGHTS",
    "ROOT_CAUSE_TO_META",
    "RULE_LIFECYCLE_DRAFT",
    "ResearchBrief",
    "ResearchLoopPipeline",
    "SpecProbeResult",
    "TABLE3_DRAFT_ALLOWED_KEYS",
    "ThesisCard",
    "attribute_decision",
    "bayesian_shrink",
    "build_action_proposal",
    "build_drift_p0_card",
    "build_research_digest_card",
    "build_spec_v11_specs",
    "build_srs_monthly_card",
    "compile_candidate_specs",
    "compute_all_source_srs",
    "compute_promo_penalty",
    "compute_source_srs",
    "detect_narrative_drift",
    "detect_thesis_conflicts",
    "draft_rule_patches",
    "evaluate_article_gate",
    "extract_active_watch_items",
    "extract_thesis_card",
    "generate_action_proposals",
    "is_in_observation_window",
    "load_active_guardrails",
    "load_entity_dictionary",
    "load_settled_decisions",
    "load_trade_journal_index",
    "map_brier_to_calibration",
    "map_excess_to_alpha",
    "map_feishu_topic",
    "pretag_article",
    "probe_signal_state",
    "query_trade_journal_activity",
    "render_srs_monthly_report",
    "run_stage5_feedback",
    "sample_canary_mis_kills",
    "send_research_digest_card",
    "submit_rule_patch_to_feishu",
    "sync_approved_guardrails",
    "sync_article_to_feishu",
    "sync_proposal_to_feishu_table2",
    "time_decay_weight",
    "triage_articles",
    "verify_theses",
    "verify_thesis",
]
