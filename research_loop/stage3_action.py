"""Stage 3：受控行动提案 + 三重硬约束体检 + Spec v1.1 自动挂载 + 飞书表 2 幂等草案 + 20:45 单卡日终摘要。

核心原则（纯确定性、零外部 LLM Key、Fail-Closed）：
1. 路由非 VETO 的 Stage 2 `ResearchBrief` 为 5 类受控动作之一：
   - `WATCHLIST_UPDATE` (R0)
   - `BACKTEST_TRIGGER` (R1)
   - `MONITOR_ONLY_R1` (R1)
   - `POSITION_CHANGE_R2` (R2)
   - `OVERRIDE_ALERT_R2_PLUS` (R2+)
2. 三重硬约束体检：
   - 观察期锁（`config/target_portfolio.json#observation_window`）：处于观察期内时，任何实盘仓位提案
     （`POSITION_CHANGE_R2` / `OVERRIDE_ALERT_R2_PLUS`）强制标记 `OBSERVATION_WINDOW_BLOCKED`
     并降级为 `MONITOR_ONLY_R1`（`risk_tier="R1纯预测"`），绝不生成可执行 R2 实盘建仓提案；
   - 交易纪律红线（`config/trade_discipline.json` + 只读 `var/trade_journal.db`）：周频>2、月频>6
     或同标冷静期<5天时阻断 R2，降级为 `MONITOR_ONLY_R1` 并记录 `violations`；
   - 风险簇/单标超限/逆势左侧加仓冷静期（`config/position_config.json` + `config/holdings.json`）：
     观察期外触发时置 `status="COOLING_24H"` 并写入 `cooling_until`（+24h）。
3. Spec v1.1 自动挂载：
   - 命中 QDII（513500 / 513100 / 159941 等）优先挂载 `qdii_premium >= 5.0` 失效监控规则；
   - 命中 10M 均线卫星池（562500 / 560860 / 513180 / 513120 / 159217 等）挂载 `ma_ratio < 1.0 (window_months=10)`；
   - 全部经 `decision_ops.spec_schema.validate_spec_json()` 强校验。
4. 飞书表 2 幂等草案创建：
   - 按 `source_article` 关联 `record_id` 或 `title` 去重防重复建行；
   - 仅经 `DecisionSyncService.safe_upsert_table_record("decisions", draft_fields, record_id=None)` 写入
     `create_only_draft_fields`，物理不碰 6 个人类核心列。
5. 防刷屏 20:45 单张日终摘要卡：
   - 本次无新 `PASS_DEEP`、无新行动提案、无新活跃 Drift 预警时返回 `None`（严格 0 推送）。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from data_access.content.models import utc_now_iso
from data_access.content.store import ResearchLoopStore
from data_access.paths import PROJECT_ROOT
from decision_ops.alert_card import send_webhook_card
from decision_ops.feishu_bitable import extract_link_record_ids
from decision_ops.spec_schema import validate_spec_json
from decision_ops.sync_service import DecisionSyncService, _extract_cell_text
from research_loop.gating import (
    DEFAULT_HOLDINGS_PATH,
    DEFAULT_TARGET_PORTFOLIO_PATH,
)
from research_loop.stage1_triage import DEFAULT_POSITION_CONFIG_PATH

DEFAULT_TRADE_DISCIPLINE_PATH: Path = PROJECT_ROOT / "config" / "trade_discipline.json"
DEFAULT_TRADE_JOURNAL_DB_PATH: Path = PROJECT_ROOT / "var" / "trade_journal.db"

ACTION_TYPES: Tuple[str, ...] = (
    "WATCHLIST_UPDATE",
    "BACKTEST_TRIGGER",
    "MONITOR_ONLY_R1",
    "POSITION_CHANGE_R2",
    "OVERRIDE_ALERT_R2_PLUS",
)

ACTION_TO_RISK_TIER: Dict[str, str] = {
    "WATCHLIST_UPDATE": "R0观察",
    "BACKTEST_TRIGGER": "R1纯预测",
    "MONITOR_ONLY_R1": "R1纯预测",
    "POSITION_CHANGE_R2": "R2实盘决策",
    "OVERRIDE_ALERT_R2_PLUS": "R2+重仓或逆势",
}

QDII_CODES: frozenset[str] = frozenset(
    {"513500", "513100", "159941", "513650", "513300", "513050", "159509"}
)

DEFAULT_SATELLITE_10M_MA_CODES: frozenset[str] = frozenset(
    {"562500", "560860", "513180", "513120", "159217", "513090"}
)

_BACKTEST_KEYWORDS = (
    "回测",
    "因子",
    "策略",
    "10月均线",
    "10m均线",
    "编制方案",
    "方法论",
    "实证",
    "backtest",
    "factor",
    "methodology",
    "working paper",
    "trend following",
)

_LEFT_SIDE_ADD_KEYWORDS = (
    "左侧",
    "抄底",
    "补仓",
    "摊平",
    "越跌越买",
    "逢低加仓",
    "逆势加仓",
    "接飞刀",
    "averaging down",
    "buy the dip",
)

# 仅允许写入飞书表 2 `create_only_draft_fields` 白名单字段（与 config/decision_sync.json 对齐）
TABLE2_DRAFT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "title",
        "source_article",
        "risk_tier",
        "paper_benchmark_key",
        "kill_condition_text",
        "eval_spec_json",
        "kill_spec_json",
        "ai_redteam_summary",
    }
)


@dataclass
class ActionProposal:
    """Stage 3 受控行动提案。"""

    proposal_id: str
    brief_id: str
    article_id: str
    thesis_id: str
    title: str
    source_key: str
    primary_asset: str
    direction: str
    horizon: str
    verdict: str
    action_type: str
    original_action_type: str = ""
    risk_tier: str = "R1纯预测"
    status: str = "PROPOSED"
    cooling_until: str = ""
    violations: List[Dict[str, Any]] = field(default_factory=list)
    eval_spec: Dict[str, Any] = field(default_factory=dict)
    kill_spec: Dict[str, Any] = field(default_factory=dict)
    spec_version: str = ""
    paper_benchmark_key: str = "research_20"
    kill_condition_text: str = ""
    ai_redteam_summary: str = ""
    feishu_record_id: str = ""
    feishu_draft_status: str = ""
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_store_record(self) -> Dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "brief_id": self.brief_id,
            "article_id": self.article_id,
            "thesis_id": self.thesis_id,
            "action_type": self.action_type,
            "original_action_type": self.original_action_type,
            "risk_tier": self.risk_tier,
            "primary_asset": self.primary_asset,
            "direction": self.direction,
            "status": self.status,
            "cooling_until": self.cooling_until,
            "violations": self.violations,
            "eval_spec": self.eval_spec,
            "kill_spec": self.kill_spec,
            "payload": {
                "title": self.title,
                "source_key": self.source_key,
                "horizon": self.horizon,
                "verdict": self.verdict,
                "spec_version": self.spec_version,
                "paper_benchmark_key": self.paper_benchmark_key,
                "kill_condition_text": self.kill_condition_text,
                "ai_redteam_summary": self.ai_redteam_summary,
                "feishu_draft_status": self.feishu_draft_status,
            },
            "feishu_record_id": self.feishu_record_id,
            "created_at": self.created_at,
        }


def _safe_load_json(path: Optional[Path]) -> Dict[str, Any]:
    if path is None or not Path(path).is_file():
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _extract_etf_code(asset_id: str) -> str:
    s = (asset_id or "").strip()
    if s.startswith("etf:"):
        return s.split(":", 1)[1].strip()
    if s.startswith("qdii:"):
        return s.split(":", 1)[1].strip()
    if re.fullmatch(r"\d{6}", s):
        return s
    return ""


def _parse_iso_date(raw: str) -> Optional[date]:
    text = (raw or "").strip()[:10]
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_iso_utc(raw: Optional[str], fallback_date: str) -> datetime:
    text = (raw or "").strip()
    if text:
        try:
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    d = _parse_iso_date(fallback_date) or date.today()
    return datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=timezone.utc)


def _generate_proposal_id(brief_id: str, article_id: str, as_of: str) -> str:
    seed = f"{brief_id}|{article_id}|{as_of}"
    return f"prop_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"


def is_in_observation_window(
    as_of_date: str,
    target_portfolio: Mapping[str, Any],
) -> Tuple[bool, str, str]:
    """判定 `as_of_date` 是否处于 `target_portfolio.observation_window` 观察期内。"""
    obs = target_portfolio.get("observation_window")
    if not isinstance(obs, Mapping):
        return False, "", ""
    start_s = str(obs.get("start") or "").strip()[:10]
    end_s = str(obs.get("end") or "").strip()[:10]
    d_now = _parse_iso_date(as_of_date)
    d_start = _parse_iso_date(start_s)
    d_end = _parse_iso_date(end_s)
    if d_now is None or d_start is None or d_end is None:
        return False, start_s, end_s
    return d_start <= d_now <= d_end, start_s, end_s


def query_trade_journal_activity(
    as_of_date: str,
    *,
    symbol_code: str = "",
    db_path: Optional[Path] = DEFAULT_TRADE_JOURNAL_DB_PATH,
) -> Dict[str, Any]:
    """只读查询 `var/trade_journal.db` 近期成交频次与同标间隔；无库或异常时安全返回 0。"""
    default_out: Dict[str, Any] = {
        "available": False,
        "weekly_trades": 0,
        "monthly_trades": 0,
        "last_symbol_trade_date": None,
        "days_since_last_symbol_trade": None,
    }
    if db_path is None or not Path(db_path).is_file():
        return default_out

    d_asof = _parse_iso_date(as_of_date) or date.today()
    d_week = (d_asof - timedelta(days=6)).isoformat()
    d_month = (d_asof - timedelta(days=29)).isoformat()
    d_end = d_asof.isoformat()

    try:
        uri = f"file:{Path(db_path).resolve()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error:
            conn = sqlite3.connect(str(db_path), timeout=5.0)

        with closing(conn):
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='trades'"
            ).fetchone()
            if tbl is None:
                return default_out

            weekly_row = conn.execute(
                """
                SELECT COUNT(*) FROM trades
                WHERE action IN ('BUY', 'SELL')
                  AND trade_date >= ? AND trade_date <= ?
                """,
                (d_week, d_end),
            ).fetchone()
            monthly_row = conn.execute(
                """
                SELECT COUNT(*) FROM trades
                WHERE action IN ('BUY', 'SELL')
                  AND trade_date >= ? AND trade_date <= ?
                """,
                (d_month, d_end),
            ).fetchone()

            last_sym_date: Optional[str] = None
            days_since: Optional[int] = None
            code = (symbol_code or "").strip()
            if code:
                sym_row = conn.execute(
                    """
                    SELECT MAX(trade_date) FROM trades
                    WHERE action IN ('BUY', 'SELL')
                      AND etf_code = ?
                      AND trade_date <= ?
                    """,
                    (code, d_end),
                ).fetchone()
                if sym_row and sym_row[0]:
                    last_sym_date = str(sym_row[0])[:10]
                    d_last = _parse_iso_date(last_sym_date)
                    if d_last is not None:
                        days_since = (d_asof - d_last).days

            return {
                "available": True,
                "weekly_trades": int(weekly_row[0] or 0) if weekly_row else 0,
                "monthly_trades": int(monthly_row[0] or 0) if monthly_row else 0,
                "last_symbol_trade_date": last_sym_date,
                "days_since_last_symbol_trade": days_since,
            }
    except Exception:
        return default_out


def _extract_portfolio_sets(
    target_portfolio: Mapping[str, Any],
    position_config: Mapping[str, Any],
    holdings_cfg: Mapping[str, Any],
) -> Dict[str, Any]:
    tracks = (target_portfolio.get("target_architecture") or {}).get("tracks") or {}
    t_fix = tracks.get("track_1_core_fixed_income") or {}
    t_eq = tracks.get("track_1_core_perpetual_equity") or {}
    t_sat = tracks.get("track_2_satellite_trend") or {}

    fixed_codes: Set[str] = {
        str(a["code"]).strip() for a in (t_fix.get("assets") or []) if isinstance(a, Mapping) and a.get("code")
    }
    risk_caps = position_config.get("risk_cluster_caps") or {}
    fixed_codes |= {str(c).strip() for c in (risk_caps.get("true_defensive_assets") or []) if str(c).strip()}

    core_eq_codes: Set[str] = {
        str(a["code"]).strip() for a in (t_eq.get("assets") or []) if isinstance(a, Mapping) and a.get("code")
    }
    core_eq_codes |= {str(c).strip() for c in (risk_caps.get("core_perpetual_equity_assets") or []) if str(c).strip()}

    sat_caps: Dict[str, float] = {}
    sat_codes: Set[str] = set(DEFAULT_SATELLITE_10M_MA_CODES)
    for item in t_sat.get("candidate_pool") or []:
        if isinstance(item, Mapping) and item.get("code"):
            c = str(item["code"]).strip()
            sat_codes.add(c)
            if item.get("cap") is not None:
                sat_caps[c] = float(item["cap"])
    exit_codes: Set[str] = set()
    for item in t_sat.get("exit_watchlist") or []:
        if isinstance(item, Mapping) and item.get("code"):
            c = str(item["code"]).strip()
            exit_codes.add(c)
            sat_codes.add(c)

    hk_cluster_assets: Set[str] = {
        str(c).strip() for c in (risk_caps.get("hk_cluster_assets") or ["513180", "159217", "513090"]) if str(c).strip()
    }
    a_high_beta_assets: Set[str] = {
        str(c).strip() for c in (risk_caps.get("a_high_beta_cluster_assets") or ["562500", "560860", "159915"]) if str(c).strip()
    }

    holdings_weights: Dict[str, float] = {}
    holdings_meta: Dict[str, Dict[str, Any]] = {}
    for h in holdings_cfg.get("holdings") or []:
        if isinstance(h, Mapping) and h.get("code"):
            c = str(h["code"]).strip()
            w = float(h.get("weight_pct") or 0.0)
            holdings_weights[c] = w
            holdings_meta[c] = dict(h)

    true_fixed_weight = sum(w for c, w in holdings_weights.items() if c in fixed_codes)
    hk_cluster_weight = sum(w for c, w in holdings_weights.items() if c in hk_cluster_assets)
    satellite_weight = sum(w for c, w in holdings_weights.items() if c in sat_codes or c in exit_codes)

    return {
        "fixed_codes": fixed_codes,
        "core_eq_codes": core_eq_codes,
        "satellite_codes": sat_codes,
        "satellite_caps": sat_caps,
        "exit_codes": exit_codes,
        "hk_cluster_assets": hk_cluster_assets,
        "a_high_beta_assets": a_high_beta_assets,
        "holdings_weights": holdings_weights,
        "holdings_meta": holdings_meta,
        "true_fixed_weight": true_fixed_weight,
        "hk_cluster_weight": hk_cluster_weight,
        "satellite_weight": satellite_weight,
        "single_etf_max": float(
            t_sat.get("single_etf_max")
            or risk_caps.get("single_sector_etf_max")
            or 0.10
        ),
        "hk_cluster_max": float(
            t_sat.get("hk_cluster_max")
            or risk_caps.get("hk_cluster_max")
            or 0.15
        ),
        "true_fixed_income_floor": float(
            risk_caps.get("true_fixed_income_floor")
            or risk_caps.get("true_defensive_floor")
            or 0.45
        ),
        "r2_plus_cooling_hours": int(
            (position_config.get("low_frequency_discipline") or {}).get("r2_plus_cooling_hours") or 24
        ),
        "forbid_left_side_below_floor": bool(
            (position_config.get("low_frequency_discipline") or {}).get(
                "forbid_left_side_add_when_defense_below_floor", True
            )
        ),
    }


def build_spec_v11_specs(
    primary_asset: str,
    existing_eval_spec: Optional[Mapping[str, Any]] = None,
    existing_kill_spec: Optional[Mapping[str, Any]] = None,
    *,
    satellite_codes: Optional[Set[str]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], str, str]:
    """为 QDII / 10M 均线卫星池自动挂载 Spec v1.1 失效监控规则，并经 `validate_spec_json` 强校验。

    返回 `(eval_spec, kill_spec, spec_version, kill_condition_text)`。
    """
    code = _extract_etf_code(primary_asset)
    sat_pool = satellite_codes if satellite_codes is not None else set(DEFAULT_SATELLITE_10M_MA_CODES)

    # 校验已有 eval_spec
    eval_spec: Dict[str, Any] = {}
    if existing_eval_spec:
        ev = validate_spec_json(dict(existing_eval_spec))
        if ev.valid:
            eval_spec = dict(existing_eval_spec)

    # 校验已有 kill_spec 并保留其规则
    existing_kill_rules: List[Dict[str, Any]] = []
    if existing_kill_spec:
        kv_old = validate_spec_json(dict(existing_kill_spec))
        if kv_old.valid and isinstance(existing_kill_spec.get("rules"), list):
            existing_kill_rules = [dict(r) for r in existing_kill_spec["rules"] if isinstance(r, Mapping)]

    kill_spec: Dict[str, Any] = {}
    kill_text = ""
    spec_version = str(eval_spec.get("version") or "")

    if code and code in QDII_CODES:
        qdii_rule = {
            "metric": "qdii_premium",
            "series": f"qdii:{code}",
            "op": ">=",
            "threshold": 5.0,
            "premium_type": "auto",
            "max_staleness_days": 5,
        }
        non_dup_old = [r for r in existing_kill_rules if r.get("metric") != "qdii_premium"]
        cand = {"version": "1.1", "logic": "ANY", "rules": [qdii_rule, *non_dup_old]}
        v = validate_spec_json(cand)
        if not v.valid:
            cand = {"version": "1.1", "logic": "ALL", "rules": [qdii_rule]}
            v = validate_spec_json(cand)
        if v.valid:
            kill_spec = cand
            spec_version = "1.1"
            kill_text = f"R-002 QDII 溢价失效线：qdii:{code} 场内溢价率 >= 5.0% 立即暂停/否决建仓"
    elif code and code in sat_pool:
        ma_rule = {
            "metric": "ma_ratio",
            "symbol": f"etf:{code}",
            "op": "<",
            "threshold": 1.0,
            "window_months": 10,
            "adjust": "hfq",
        }
        non_dup_old = [r for r in existing_kill_rules if r.get("metric") != "ma_ratio"]
        cand = {"version": "1.1", "logic": "ANY", "rules": [ma_rule, *non_dup_old]}
        v = validate_spec_json(cand)
        if not v.valid:
            cand = {"version": "1.1", "logic": "ALL", "rules": [ma_rule]}
            v = validate_spec_json(cand)
        if v.valid:
            kill_spec = cand
            spec_version = "1.1"
            kill_text = f"10M 均线机械安全带：etf:{code} 月末收盘价/10月均线 < 1.0 切回 511360 短融"
    elif existing_kill_spec:
        kv = validate_spec_json(dict(existing_kill_spec))
        if kv.valid:
            kill_spec = dict(existing_kill_spec)
            spec_version = spec_version or str(kill_spec.get("version") or "1.0")
            r0 = (kill_spec.get("rules") or [{}])[0]
            kill_text = (
                f"客观失效触发：{r0.get('symbol') or r0.get('series') or primary_asset} "
                f"{r0.get('metric')} {r0.get('op')} {r0.get('threshold')}"
            )

    if not kill_text and primary_asset:
        kill_text = f"待人工补充/核对 {primary_asset} 客观失效条件"

    return eval_spec, kill_spec, spec_version, kill_text


def _choose_paper_benchmark(code: str, portfolio: Mapping[str, Any]) -> str:
    if code in portfolio["fixed_codes"]:
        return "research_15"
    if code in portfolio["satellite_codes"]:
        return "research_25"
    return "research_20"


def _initial_route_action(
    brief: Mapping[str, Any],
    *,
    portfolio: Mapping[str, Any],
    article_text: str = "",
) -> str:
    """将非 VETO 的 Stage 2 简报初步路由到 5 类受控动作之一。"""
    verdict = str(brief.get("verdict") or "").upper()
    direction = str(brief.get("direction") or "NEUTRAL").upper()
    horizon = str(brief.get("horizon") or "MEDIUM").upper()
    primary_asset = str(brief.get("primary_asset") or "").strip()
    title = str(brief.get("title") or "")
    text_low = f"{title}\n{article_text}".lower()
    code = _extract_etf_code(primary_asset)

    has_backtest_signal = any(kw in text_low for kw in _BACKTEST_KEYWORDS)

    # 1. 科普/方法论/因子研究 -> BACKTEST_TRIGGER 或 WATCHLIST_UPDATE
    if direction == "FRAMEWORK":
        return "BACKTEST_TRIGGER" if (primary_asset or has_backtest_signal) else "WATCHLIST_UPDATE"

    if direction == "NEUTRAL" or not primary_asset:
        return "WATCHLIST_UPDATE"

    # 2. 数据缺失但含实证/因子主题 -> BACKTEST_TRIGGER；否则降级观察
    if verdict == "DATA_UNAVAILABLE":
        return "BACKTEST_TRIGGER" if has_backtest_signal else "MONITOR_ONLY_R1"

    # 3. 非 ETF 或不在持仓/目标池内 -> MONITOR_ONLY_R1
    in_holdings = bool(code and code in portfolio["holdings_weights"])
    in_target_universe = bool(
        code
        and (
            code in portfolio["fixed_codes"]
            or code in portfolio["core_eq_codes"]
            or code in portfolio["satellite_codes"]
            or code in portfolio["exit_codes"]
        )
    )
    if not code or (not in_holdings and not in_target_universe):
        return "MONITOR_ONLY_R1"

    # 4. 命中持仓或目标组合 ETF
    cur_weight = portfolio["holdings_weights"].get(code, 0.0)
    single_cap = portfolio["satellite_caps"].get(code, portfolio["single_etf_max"])
    is_hk = code in portfolio["hk_cluster_assets"]
    is_defensive = code in portfolio["fixed_codes"]
    is_left_side_text = any(kw in text_low for kw in _LEFT_SIDE_ADD_KEYWORDS)

    # 检测是否触碰 R2+ 越权/逆势/超限条件
    if direction == "BULLISH" and not is_defensive:
        overweight = cur_weight >= single_cap and single_cap > 0
        hk_breach = is_hk and portfolio["hk_cluster_weight"] >= portfolio["hk_cluster_max"]
        left_side_breach = (
            portfolio["forbid_left_side_below_floor"]
            and portfolio["true_fixed_weight"] < portfolio["true_fixed_income_floor"]
            and (code in portfolio["satellite_codes"] or is_left_side_text)
        )
        if overweight or hk_breach or left_side_breach:
            return "OVERRIDE_ALERT_R2_PLUS"

    if direction == "BEARISH" and in_holdings and cur_weight >= 0.15 and verdict in ("VERIFIED_PASS", "WARN"):
        return "OVERRIDE_ALERT_R2_PLUS"

    # 常规实盘仓位提案（需 VERIFIED_PASS 且非短线噪音，或是对已持仓的明确看空/减仓警示）
    if verdict == "VERIFIED_PASS" and horizon != "SHORT":
        return "POSITION_CHANGE_R2"
    if direction == "BEARISH" and in_holdings and verdict in ("VERIFIED_PASS", "WARN"):
        return "POSITION_CHANGE_R2"

    return "MONITOR_ONLY_R1"


def build_action_proposal(
    brief: Mapping[str, Any],
    *,
    as_of: Optional[str] = None,
    now_iso: Optional[str] = None,
    article_text: str = "",
    target_portfolio: Optional[Mapping[str, Any]] = None,
    position_config: Optional[Mapping[str, Any]] = None,
    holdings_config: Optional[Mapping[str, Any]] = None,
    trade_discipline: Optional[Mapping[str, Any]] = None,
    trade_journal_db_path: Optional[Path] = DEFAULT_TRADE_JOURNAL_DB_PATH,
) -> Optional[ActionProposal]:
    """对单条 Stage 2 `ResearchBrief` 生成受控行动提案并执行三重硬约束体检。

    - 若 `verdict == "VETO"`，直接返回 `None`（一票否决不生成提案）。
    """
    verdict = str(brief.get("verdict") or "").upper()
    if verdict == "VETO":
        return None

    as_of_date = (as_of or str(brief.get("as_of") or "") or date.today().isoformat())[:10]
    tp_cfg = target_portfolio if target_portfolio is not None else _safe_load_json(DEFAULT_TARGET_PORTFOLIO_PATH)
    pos_cfg = position_config if position_config is not None else _safe_load_json(DEFAULT_POSITION_CONFIG_PATH)
    hold_cfg = holdings_config if holdings_config is not None else _safe_load_json(DEFAULT_HOLDINGS_PATH)
    disc_cfg = trade_discipline if trade_discipline is not None else _safe_load_json(DEFAULT_TRADE_DISCIPLINE_PATH)

    portfolio = _extract_portfolio_sets(tp_cfg, pos_cfg, hold_cfg)

    brief_id = str(brief.get("brief_id") or "")
    article_id = str(brief.get("article_id") or "")
    thesis_id = str(brief.get("thesis_id") or "")
    title = str(brief.get("title") or article_id or brief_id)
    source_key = str(brief.get("source_key") or "")
    primary_asset = str(brief.get("primary_asset") or "").strip()
    direction = str(brief.get("direction") or "NEUTRAL").upper()
    horizon = str(brief.get("horizon") or "MEDIUM").upper()
    code = _extract_etf_code(primary_asset)

    # 提取 Stage 2 候选 Spec 并按标的自动挂载 Spec v1.1（QDII / 10M 均线）
    sp = brief.get("spec_probe") if isinstance(brief.get("spec_probe"), Mapping) else {}
    raw_eval = brief.get("eval_spec") if isinstance(brief.get("eval_spec"), Mapping) else sp.get("eval_spec")
    raw_kill = brief.get("kill_spec") if isinstance(brief.get("kill_spec"), Mapping) else sp.get("kill_spec")
    eval_spec, kill_spec, spec_version, kill_text = build_spec_v11_specs(
        primary_asset,
        raw_eval if isinstance(raw_eval, Mapping) else None,
        raw_kill if isinstance(raw_kill, Mapping) else None,
        satellite_codes=portfolio["satellite_codes"],
    )

    initial_action = _initial_route_action(brief, portfolio=portfolio, article_text=article_text)
    action_type = initial_action
    original_action_type = initial_action
    risk_tier = ACTION_TO_RISK_TIER.get(action_type, "R1纯预测")
    status = "PROPOSED"
    cooling_until = ""
    violations: List[Dict[str, Any]] = []

    is_r2_proposal = action_type in ("POSITION_CHANGE_R2", "OVERRIDE_ALERT_R2_PLUS")

    if is_r2_proposal:
        # ── 约束 1：观察期硬锁（target_portfolio.observation_window）──────────
        in_obs, obs_start, obs_end = is_in_observation_window(as_of_date, tp_cfg)
        if in_obs:
            violations.append(
                {
                    "code": "OBSERVATION_WINDOW_BLOCKED",
                    "severity": "BLOCK",
                    "detail": (
                        f"当前日期 {as_of_date} 处于观察期 ({obs_start} ~ {obs_end})，"
                        f"实盘仓位提案 {initial_action} 自动降级为 MONITOR_ONLY_R1（绝不生成可执行 R2 建仓提案）"
                    ),
                }
            )
            action_type = "MONITOR_ONLY_R1"
            risk_tier = "R1纯预测"
            status = "OBSERVATION_WINDOW_BLOCKED"
        else:
            # ── 约束 2：交易纪律红线（trade_discipline.json + 只读 trade_journal.db）──
            freq_cfg = disc_cfg.get("frequency") or {}
            max_week = int(freq_cfg.get("max_trades_per_week") or 2)
            max_month = int(freq_cfg.get("max_trades_per_month") or 6)
            min_sym_days = int(freq_cfg.get("min_same_symbol_interval_days") or 5)

            activity = query_trade_journal_activity(
                as_of_date,
                symbol_code=code,
                db_path=trade_journal_db_path,
            )
            discipline_blocked = False
            if activity["weekly_trades"] >= max_week:
                discipline_blocked = True
                violations.append(
                    {
                        "code": "WEEKLY_TRADE_LIMIT",
                        "severity": "BLOCK",
                        "detail": f"近7日已成交 {activity['weekly_trades']} 笔，触及周频上限 {max_week} 笔",
                    }
                )
            if activity["monthly_trades"] >= max_month:
                discipline_blocked = True
                violations.append(
                    {
                        "code": "MONTHLY_TRADE_LIMIT",
                        "severity": "BLOCK",
                        "detail": f"近30日已成交 {activity['monthly_trades']} 笔，触及月频上限 {max_month} 笔",
                    }
                )
            days_since = activity.get("days_since_last_symbol_trade")
            if days_since is not None and days_since < min_sym_days:
                discipline_blocked = True
                violations.append(
                    {
                        "code": "SAME_SYMBOL_COOLDOWN",
                        "severity": "BLOCK",
                        "detail": (
                            f"标的 {code} 距上次成交({activity.get('last_symbol_trade_date')}) 仅 {days_since} 天，"
                            f"低于同标冷静期 {min_sym_days} 天红线"
                        ),
                    }
                )

            # ── 约束 3：单标超限 / 港股风险簇超限 / 逆势左侧加仓 -> 24h 冷静期 ──
            cooling_triggers: List[Dict[str, Any]] = []
            text_low = f"{title}\n{article_text}".lower()
            cur_weight = portfolio["holdings_weights"].get(code, 0.0)
            single_cap = portfolio["satellite_caps"].get(code, portfolio["single_etf_max"])
            is_defensive = code in portfolio["fixed_codes"]

            if direction == "BULLISH" and not is_defensive:
                if cur_weight >= single_cap and single_cap > 0:
                    cooling_triggers.append(
                        {
                            "code": "SINGLE_ETF_CAP_EXCEEDED",
                            "severity": "COOLING",
                            "detail": f"标的 {code} 当前仓位 {cur_weight*100:.2f}% >= 单标上限 {single_cap*100:.1f}%",
                        }
                    )
                if code in portfolio["hk_cluster_assets"] and portfolio["hk_cluster_weight"] >= portfolio["hk_cluster_max"]:
                    cooling_triggers.append(
                        {
                            "code": "HK_CLUSTER_CAP_EXCEEDED",
                            "severity": "COOLING",
                            "detail": (
                                f"港股风险簇合计 {portfolio['hk_cluster_weight']*100:.2f}% "
                                f">= 上限 {portfolio['hk_cluster_max']*100:.1f}%"
                            ),
                        }
                    )
                is_left_side = (
                    portfolio["forbid_left_side_below_floor"]
                    and portfolio["true_fixed_weight"] < portfolio["true_fixed_income_floor"]
                    and (
                        code in portfolio["satellite_codes"]
                        or any(kw in text_low for kw in _LEFT_SIDE_ADD_KEYWORDS)
                    )
                )
                if is_left_side:
                    cooling_triggers.append(
                        {
                            "code": "LEFT_SIDE_ADD_DEFENSE_BELOW_FLOOR",
                            "severity": "COOLING",
                            "detail": (
                                f"真固收底仓 {portfolio['true_fixed_weight']*100:.2f}% "
                                f"< 下限 {portfolio['true_fixed_income_floor']*100:.0f}%，禁逆势左侧加仓高波标的 {code}"
                            ),
                        }
                    )

            violations.extend(cooling_triggers)

            if discipline_blocked:
                action_type = "MONITOR_ONLY_R1"
                risk_tier = "R1纯预测"
                status = "DISCIPLINE_BLOCKED"
            elif cooling_triggers or action_type == "OVERRIDE_ALERT_R2_PLUS":
                action_type = "OVERRIDE_ALERT_R2_PLUS"
                risk_tier = "R2+重仓或逆势"
                status = "COOLING_24H"
                now_dt = _parse_iso_utc(now_iso, as_of_date)
                cool_hours = max(1, int(portfolio["r2_plus_cooling_hours"]))
                cooling_until = (now_dt + timedelta(hours=cool_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 生成表 2 `ai_redteam_summary`（紧凑结构化红队与约束摘要）
    guardrails = brief.get("guardrails") or []
    warn_rules = [
        f"{g.get('rule_id')}({g.get('verdict')})"
        for g in guardrails
        if isinstance(g, Mapping) and str(g.get("verdict") or "").upper() in ("WARN", "VETO")
    ]
    viol_tags = [str(v.get("code") or "") for v in violations if v.get("code")]

    metrics_obj = brief.get("metrics") if isinstance(brief.get("metrics"), Mapping) else {}
    raw_redteam = brief.get("redteam_review")
    if not isinstance(raw_redteam, Mapping):
        cand_rt = metrics_obj.get("redteam_review")
        raw_redteam = cand_rt if isinstance(cand_rt, Mapping) else None

    redteam_status = str(
        brief.get("llm_redteam_status")
        or metrics_obj.get("llm_redteam_status")
        or (raw_redteam.get("model_source") if isinstance(raw_redteam, Mapping) else "")
        or "LLM_DISABLED_BY_CONFIG"
    ).strip() or "LLM_DISABLED_BY_CONFIG"

    rt_summary = ""
    rt_bear = ""
    rt_grade = ""
    rt_targets: List[str] = []
    if isinstance(raw_redteam, Mapping):
        rt_summary = str(raw_redteam.get("summary") or "").strip()
        rt_bear = str(raw_redteam.get("steelman_bear_case") or "").strip()
        rt_grade = str(raw_redteam.get("confidence_grade") or "").strip()
        raw_t = raw_redteam.get("spot_check_targets")
        if isinstance(raw_t, str) and raw_t.strip():
            rt_targets = [x.strip() for x in re.split(r"[\n;；]+", raw_t) if x.strip()]
        elif isinstance(raw_t, Sequence):
            rt_targets = [str(x).strip() for x in raw_t if str(x).strip()]

    if rt_summary or rt_bear or rt_targets:
        rt_lead = f"红队:{redteam_status}" + (f"({rt_grade})" if rt_grade else "")
        redteam_parts: List[str] = [rt_lead]
        if rt_summary:
            redteam_parts.append(f"摘要:{rt_summary[:140]}")
        if rt_bear and (not rt_summary or rt_bear[:36] not in rt_summary):
            redteam_parts.append(f"反方:{rt_bear[:140]}")
        if rt_targets:
            redteam_parts.append(f"抽检:{'; '.join(rt_targets[:2])[:120]}")
        redteam_parts.append(f"动作:{action_type}({status})")
        redteam_parts.append(f"核验:{verdict}")
        if warn_rules:
            redteam_parts.append(f"护栏:{','.join(warn_rules[:4])}")
        if viol_tags:
            redteam_parts.append(f"硬约束:{','.join(viol_tags[:4])}")
        if cooling_until:
            redteam_parts.append(f"冷静期至:{cooling_until}")
    else:
        redteam_parts = [
            f"动作:{action_type}({status})",
            f"核验:{verdict}",
            f"标的:{primary_asset or '-'}({direction}/{horizon})",
        ]
        if spec_version:
            redteam_parts.append(f"Spec:v{spec_version}")
        if warn_rules:
            redteam_parts.append(f"护栏提醒:{','.join(warn_rules[:4])}")
        if viol_tags:
            redteam_parts.append(f"硬约束:{','.join(viol_tags[:4])}")
        if cooling_until:
            redteam_parts.append(f"冷静期至:{cooling_until}")
        redteam_parts.append(f"红队LLM:{redteam_status}")
    ai_redteam_summary = " | ".join(redteam_parts)[:480]

    return ActionProposal(
        proposal_id=_generate_proposal_id(brief_id, article_id, as_of_date),
        brief_id=brief_id,
        article_id=article_id,
        thesis_id=thesis_id,
        title=title[:120],
        source_key=source_key,
        primary_asset=primary_asset,
        direction=direction,
        horizon=horizon,
        verdict=verdict,
        action_type=action_type,
        original_action_type=original_action_type,
        risk_tier=risk_tier,
        status=status,
        cooling_until=cooling_until,
        violations=violations,
        eval_spec=eval_spec,
        kill_spec=kill_spec,
        spec_version=spec_version,
        paper_benchmark_key=_choose_paper_benchmark(code, portfolio),
        kill_condition_text=kill_text,
        ai_redteam_summary=ai_redteam_summary,
    )


def _match_existing_table2_record(
    records: Sequence[Mapping[str, Any]],
    *,
    article_feishu_record_id: str,
    draft_title: str,
    field_map: Mapping[str, Mapping[str, Any]],
) -> Optional[str]:
    """按 `source_article` 关联 record_id 或 `title` 精确去重，防重复建表 2 行。"""
    col_src = str((field_map.get("source_article") or {}).get("name") or "来源文章")
    col_title = str((field_map.get("title") or {}).get("name") or "预测命题")
    norm_title = (draft_title or "").strip().lower()

    if article_feishu_record_id:
        for rec in records:
            fields = rec.get("fields") or {}
            linked_ids = extract_link_record_ids(fields.get(col_src))
            if article_feishu_record_id in linked_ids:
                return str(rec.get("record_id") or "")

    if norm_title:
        for rec in records:
            fields = rec.get("fields") or {}
            if _extract_cell_text(fields.get(col_title)).strip().lower() == norm_title:
                return str(rec.get("record_id") or "")

    return None


def sync_proposal_to_feishu_table2(
    proposal: ActionProposal,
    sync_service: DecisionSyncService,
    *,
    article_feishu_record_id: str = "",
    existing_records: Optional[Sequence[Mapping[str, Any]]] = None,
    dry_run: bool = False,
    no_table2: bool = False,
) -> Dict[str, Any]:
    """将符合条件的提案幂等创建为飞书表 2 草案（仅写 `create_only_draft_fields`，物理不碰人类列）。"""
    if no_table2:
        return {
            "ok": True,
            "written": False,
            "matched_existing": False,
            "record_id": None,
            "status": "SKIPPED_NO_TABLE2",
        }

    # WATCHLIST_UPDATE (R0) 仅留本地观察，不写入表 2
    if proposal.action_type == "WATCHLIST_UPDATE":
        return {
            "ok": True,
            "written": False,
            "matched_existing": False,
            "record_id": None,
            "status": "SKIPPED_NOT_ELIGIBLE",
        }

    records = (
        list(existing_records)
        if existing_records is not None
        else sync_service.bitable.list_records(sync_service.base_token, sync_service.decisions_table_id)
    )
    field_map = (sync_service.config.get("field_map") or {}).get("decisions") or {}

    draft_title = proposal.title.strip()
    existing_rid = _match_existing_table2_record(
        records,
        article_feishu_record_id=article_feishu_record_id,
        draft_title=draft_title,
        field_map=field_map,
    )
    if existing_rid:
        return {
            "ok": True,
            "written": False,
            "matched_existing": True,
            "record_id": existing_rid,
            "status": "DRAFT_EXISTS",
        }

    draft_fields: Dict[str, Any] = {
        "title": draft_title,
        "risk_tier": proposal.risk_tier,
        "paper_benchmark_key": proposal.paper_benchmark_key,
        "kill_condition_text": proposal.kill_condition_text,
        "ai_redteam_summary": proposal.ai_redteam_summary,
    }
    if article_feishu_record_id:
        draft_fields["source_article"] = [article_feishu_record_id]

    if proposal.eval_spec and validate_spec_json(proposal.eval_spec).valid:
        draft_fields["eval_spec_json"] = json.dumps(proposal.eval_spec, ensure_ascii=False)
    if proposal.kill_spec and validate_spec_json(proposal.kill_spec).valid:
        draft_fields["kill_spec_json"] = json.dumps(proposal.kill_spec, ensure_ascii=False)

    # 双重自检：严格确保仅含 create_only_draft_fields 子集，绝不触碰人类列
    draft_fields = {k: v for k, v in draft_fields.items() if k in TABLE2_DRAFT_ALLOWED_KEYS and v not in (None, "")}

    res = sync_service.safe_upsert_table_record(
        "decisions",
        draft_fields,
        record_id=None,
        dry_run=dry_run,
        strict=True,
    )
    res["matched_existing"] = False
    res["status"] = "SKIPPED_DRY_RUN" if dry_run else ("DRAFT_CREATED" if res.get("written") else "NO_DIFF")
    return res


def generate_action_proposals(
    store: ResearchLoopStore,
    briefs: Sequence[Mapping[str, Any]],
    *,
    as_of: Optional[str] = None,
    now_iso: Optional[str] = None,
    article_map: Optional[Mapping[str, Any]] = None,
    sync_service: Optional[DecisionSyncService] = None,
    dry_run: bool = False,
    no_table2: bool = False,
    target_portfolio: Optional[Mapping[str, Any]] = None,
    position_config: Optional[Mapping[str, Any]] = None,
    holdings_config: Optional[Mapping[str, Any]] = None,
    trade_discipline: Optional[Mapping[str, Any]] = None,
    trade_journal_db_path: Optional[Path] = DEFAULT_TRADE_JOURNAL_DB_PATH,
) -> Dict[str, Any]:
    """批量执行 Stage 3：路由行动提案 -> 三重硬约束 -> Spec v1.1 -> 本地落库 -> 表 2 幂等草案。"""
    as_of_date = (as_of or date.today().isoformat())[:10]
    tp_cfg = target_portfolio if target_portfolio is not None else _safe_load_json(DEFAULT_TARGET_PORTFOLIO_PATH)
    pos_cfg = position_config if position_config is not None else _safe_load_json(DEFAULT_POSITION_CONFIG_PATH)
    hold_cfg = holdings_config if holdings_config is not None else _safe_load_json(DEFAULT_HOLDINGS_PATH)
    disc_cfg = trade_discipline if trade_discipline is not None else _safe_load_json(DEFAULT_TRADE_DISCIPLINE_PATH)

    existing_t2: Optional[List[Dict[str, Any]]] = None
    if sync_service is not None and not no_table2:
        try:
            existing_t2 = list(
                sync_service.bitable.list_records(sync_service.base_token, sync_service.decisions_table_id)
            )
        except Exception:
            existing_t2 = None

    art_feishu_map: Dict[str, str] = {}
    for row in store.list_articles(limit=500, include_body=False):
        r_aid = str(row.get("article_id") or "")
        if r_aid:
            art_feishu_map[r_aid] = str(row.get("feishu_record_id") or "")

    proposals: List[ActionProposal] = []
    skipped_veto = 0
    table2_results: List[Dict[str, Any]] = []
    action_counts: Dict[str, int] = {}
    status_counts: Dict[str, int] = {}

    for brief in briefs:
        aid = str(brief.get("article_id") or "")
        art_text = ""
        art_feishu_rid = art_feishu_map.get(aid, "")
        if article_map and aid in article_map:
            art_obj = article_map[aid]
            art_text = str(getattr(art_obj, "plain_text", "") or getattr(art_obj, "clean_markdown", "") or "")
        if not art_text and aid:
            loaded = store.load_article(aid, include_body=True)
            if loaded is not None:
                art_text = loaded.plain_text or loaded.clean_markdown or ""

        prop = build_action_proposal(
            brief,
            as_of=as_of_date,
            now_iso=now_iso,
            article_text=art_text,
            target_portfolio=tp_cfg,
            position_config=pos_cfg,
            holdings_config=hold_cfg,
            trade_discipline=disc_cfg,
            trade_journal_db_path=trade_journal_db_path,
        )
        if prop is None:
            skipped_veto += 1
            continue

        if sync_service is not None and not no_table2:
            t2_res = sync_proposal_to_feishu_table2(
                prop,
                sync_service,
                article_feishu_record_id=art_feishu_rid,
                existing_records=existing_t2,
                dry_run=dry_run,
                no_table2=no_table2,
            )
            table2_results.append(t2_res)
            prop.feishu_draft_status = str(t2_res.get("status") or "")
            if t2_res.get("record_id"):
                prop.feishu_record_id = str(t2_res["record_id"])
            # 批内建新行后同步更新本地缓存防重复
            if existing_t2 is not None and not t2_res.get("matched_existing") and t2_res.get("patch"):
                existing_t2.append(
                    {
                        "record_id": str(t2_res.get("record_id") or f"planned_{prop.proposal_id}"),
                        "fields": dict(t2_res["patch"]),
                    }
                )
        else:
            prop.feishu_draft_status = "SKIPPED_NO_TABLE2" if no_table2 else "SKIPPED_NO_FEISHU"

        store.upsert_action_proposal(prop.to_store_record())
        proposals.append(prop)
        action_counts[prop.action_type] = action_counts.get(prop.action_type, 0) + 1
        status_counts[prop.status] = status_counts.get(prop.status, 0) + 1

    return {
        "proposal_count": len(proposals),
        "skipped_veto_count": skipped_veto,
        "action_counts": action_counts,
        "status_counts": status_counts,
        "table2_created_count": sum(1 for r in table2_results if r.get("written")),
        "table2_existing_count": sum(1 for r in table2_results if r.get("matched_existing")),
        "table2_planned_count": len(table2_results),
        "proposals": [p.to_dict() for p in proposals],
        "table2_results": table2_results,
    }


# ── 防刷屏 20:45 单张日终摘要卡 ───────────────────────────────────────────────


def build_research_digest_card(summary: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """构造 20:45 单张日终投研闭环摘要卡；无新 PASS_DEEP、无新提案、无新活跃 Drift 时返回 None（严格 0 推送）。"""
    as_of = str(summary.get("as_of") or date.today().isoformat())

    gate = summary.get("gate") if isinstance(summary.get("gate"), Mapping) else {}
    gate_items = gate.get("items") if isinstance(gate.get("items"), Sequence) else []
    pass_deep_items = [
        it for it in gate_items if isinstance(it, Mapping) and str(it.get("verdict") or "") == "PASS_DEEP"
    ]
    pass_deep_count = int((gate.get("verdict_counts") or {}).get("PASS_DEEP") or len(pass_deep_items))

    action = summary.get("action") if isinstance(summary.get("action"), Mapping) else {}
    proposals = [
        p for p in (action.get("proposals") or []) if isinstance(p, Mapping)
    ]

    drift = summary.get("drift") if isinstance(summary.get("drift"), Mapping) else {}
    active_drifts = [
        d
        for d in (drift.get("active_alerts") if drift.get("active_alerts") is not None else (drift.get("alerts") or []))
        if isinstance(d, Mapping) and not d.get("suppressed")
    ]

    # 严格防刷屏：三类均为空 -> 0 推送
    if pass_deep_count <= 0 and not proposals and not active_drifts:
        return None

    has_urgent = any(
        str(d.get("severity") or "") == "P0_IMMEDIATE" for d in active_drifts
    ) or any(
        str(p.get("status") or "") in ("COOLING_24H", "DISCIPLINE_BLOCKED") for p in proposals
    )
    template = "orange" if has_urgent else "blue"

    lines: List[str] = [
        f"汇总日期：**{as_of}**（单张日终卡防刷屏，纯确定性 V1 / `LLM_DISABLED_BY_CONFIG`）",
        f"- 精读入池 (`PASS_DEEP`)：**{pass_deep_count}** | 行动提案：**{len(proposals)}** | 逻辑漂移预警：**{len(active_drifts)}**",
        "",
    ]

    if pass_deep_items:
        lines.append("**1. 新入池精读文章 (`PASS_DEEP`)**")
        for it in pass_deep_items[:6]:
            lines.append(
                f"- `{it.get('source_key', '-')}` | **{str(it.get('title', ''))[:48]}** "
                f"(`{it.get('topic', '-')}` / score={it.get('score', '-')})"
            )
        lines.append("")

    if proposals:
        lines.append("**2. Stage 3 受控行动提案**")
        for p in proposals[:8]:
            extra = []
            if p.get("status") and p.get("status") != "PROPOSED":
                extra.append(str(p["status"]))
            if p.get("cooling_until"):
                extra.append(f"冷静期至 {p['cooling_until']}")
            if p.get("spec_version"):
                extra.append(f"Spec v{p['spec_version']}")
            extra_s = f"（{' / '.join(extra)}）" if extra else ""
            lines.append(
                f"- `{p.get('action_type')}` / `{p.get('risk_tier')}` | "
                f"**{p.get('primary_asset') or '-'}** ({p.get('direction')}) — {str(p.get('title', ''))[:40]}{extra_s}"
            )
        lines.append("")

    if active_drifts:
        lines.append("**3. Stage 4 Narrative Drift 逻辑漂移预警**")
        for d in active_drifts[:8]:
            sig_note = f" | signal={d.get('signal_state')}" if d.get("signal_state") else ""
            lines.append(
                f"- [{d.get('severity')}] `{d.get('drift_type')}` on **{d.get('asset_id') or '-'}** "
                f"(表2:{d.get('watch_record_id')}){sig_note}\n  - {str(d.get('summary', ''))[:120]}"
            )
        lines.append("")

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": (
                        f"🧭 投研闭环日终摘要 | PASS_DEEP:{pass_deep_count} "
                        f"提案:{len(proposals)} Drift:{len(active_drifts)} | {as_of}"
                    ),
                },
                "template": template,
            },
            "elements": [
                {"tag": "markdown", "content": "\n".join(lines).strip()},
            ],
        },
    }


def send_research_digest_card(
    summary: Mapping[str, Any],
    *,
    webhook_url: Optional[str] = None,
    dry_run: bool = True,
    timeout: int = 10,
) -> Dict[str, Any]:
    """推送 20:45 单张日终摘要卡；空摘要严格 0 推送，dry_run=True 严格零网络请求。"""
    card = build_research_digest_card(summary)
    if card is None:
        return {
            "sent": False,
            "skipped": True,
            "dry_run": dry_run,
            "reason": "NO_NEW_ITEMS_ZERO_PUSH",
            "card": None,
        }
    out = send_webhook_card(card, webhook_url=webhook_url, dry_run=dry_run, timeout=timeout)
    out["skipped"] = False
    out["card"] = card
    return out
