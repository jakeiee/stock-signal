"""Stage 4：Narrative Drift（逻辑漂移监测）+ 旁路 `signal_state` 只读检查 + 72h 告警冷却预算。

核心原则（纯确定性、零外部 LLM Key、零污染 `decision_ops` 依赖边界）：
1. 读取飞书表 2 活跃监测记录（自动排除 `闭环锁定` 与已结算 `SETTLED`/`EXPIRED`；支持注入 mock 记录供离线单测）；
2. 将活跃监测记录与近期 `PASS_DEEP` 及 `official_filing` L0 官方公告产出的 `ThesisCard` 按标准化标的比对，检测 3 类漂移：
   - `STANCE_REVERSAL`：高信誉源（Tier S/A）对在监标的出现方向反转；
   - `L0_FILING_EVENT`：中证指数修订 / ETF 分红或暂停申购限购 / 央行货币政策例会 / LPR 等 L0 官方事件命中在监标的；
   - `GUARDRAIL_BREACH`：在监标的新触发 R-002（QDII 溢价）或 R-003（指数编制修订）护栏告警；
3. 旁路 `signal_state` 只读检查：安全读取本地 `data/dashboard_latest.json`（不触发联网、不污染 `decision_ops`），
   缺失或过旧时优雅标记 `SIGNAL_UNAVAILABLE`，绝不报错；
4. 72h 告警冷却预算：同一 `(watch_record_id, fingerprint)` 72 小时内已发过非升级告警则静默抑制；
   仅 `P0_IMMEDIATE`（重仓立场反转 / L0 暂停申购或规则变更 / 高危 R-002 否决）标即时红卡，其余 `P1_DIGEST` 并入 20:45 日终卡。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from data_access.content.models import utc_now_iso
from data_access.content.store import ResearchLoopStore
from data_access.paths import PROJECT_ROOT
from decision_ops.alert_card import send_webhook_card
from decision_ops.spec_schema import validate_spec_json
from decision_ops.sync_service import DecisionSyncService, _extract_cell_text
from research_loop.gating import (
    DEFAULT_HOLDINGS_PATH,
    EntityDictionary,
    KEYWORD_SERIES_MAP,
    load_entity_dictionary,
)

DEFAULT_SIGNAL_SNAPSHOT_PATH: Path = PROJECT_ROOT / "data" / "dashboard_latest.json"

_CODE_6_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_CODE_5_HK_RE = re.compile(r"(?<!\d)(0\d{4})(?!\d)")

# 跨命名空间标的等价/传导映射（标准化资产匹配）
ASSET_ALIAS_GROUPS: Tuple[frozenset[str], ...] = (
    frozenset({"etf:512890", "dy:csindex:H30269", "val:csindex:H30269:pe2", "idx:H30269"}),
    frozenset({"etf:510880", "dy:csindex:000922", "idx:000922"}),
    frozenset({"etf:510300", "etf:159919", "val:csindex:000300:pe2", "idx:000300"}),
    frozenset({"etf:513500", "qdii:513500", "etf:161125", "val:shiller:cape"}),
    frozenset({"etf:513100", "qdii:513100", "etf:159941"}),
    frozenset({"etf:513180", "hk:03033", "etf:03033", "val:hk_tech:pe_pct"}),
    frozenset({"etf:159920", "hk:02800", "etf:02800"}),
    frozenset({"etf:513630", "hk:03110", "etf:03110"}),
    frozenset({"etf:518880", "etf:159934", "gold:etf", "gold:sge"}),
    frozenset({"etf:511010", "etf:511020", "etf:511090", "etf:511360", "macro:CN10Y"}),
)

_L0_SOURCE_KEYS: frozenset[str] = frozenset(
    {
        "core_etf_filings",
        "cninfo_fund_filings",
        "hkex_etf_filings",
        "pbc_omo_announcements",
        "pbc_monetary_news",
        "chinamoney_notices",
        "csindex_announce",
    }
)

# 护栏规则适用标的域（防止多标的文章经跨别名展开后对无关在监标的误报 GUARDRAIL_BREACH）
_GUARDRAIL_RULE_DOMAINS: Dict[str, frozenset[str]] = {
    "R-002": frozenset(
        {
            "etf:513500",
            "qdii:513500",
            "etf:161125",
            "etf:513100",
            "qdii:513100",
            "etf:159941",
            "etf:513650",
            "etf:513300",
            "etf:513050",
            "etf:159509",
        }
    ),
    "R-003": frozenset(
        {
            "etf:512890",
            "dy:csindex:H30269",
            "val:csindex:H30269:pe2",
            "idx:H30269",
            "etf:513180",
            "hk:03033",
            "etf:03033",
            "val:hk_tech:pe_pct",
        }
    ),
}

_L0_P0_URGENT_KEYWORDS: Tuple[str, ...] = (
    "暂停申购",
    "暂停大额申购",
    "限购",
    "暂停赎回",
    "编制修订",
    "编制方案修订",
    "修订方案",
    "规则变更",
    "改规",
    "清盘",
    "终止上市",
    "基金转型",
    "暂停交易",
    "降息",
    "降准",
    "下调存款准备金率",
)

_L0_EVENT_KEYWORDS: Tuple[str, ...] = _L0_P0_URGENT_KEYWORDS + (
    "分红",
    "收益分配",
    "份额折算",
    "费率调整",
    "托管费",
    "管理费",
    "货币政策委员会",
    "例会",
    "lpr",
    "贷款市场报价利率",
    "公开市场业务交易公告",
    "逆回购",
    "mlf",
    "指数调整",
    "样本调整",
    "定期调整",
    "发布",
    "修订",
)

_BULLISH_HINT_RE = re.compile(r"看多|增配|建仓|买入|站上|走强|突破|低估|配置价值|反弹", re.IGNORECASE)
_BEARISH_HINT_RE = re.compile(r"看空|减仓|清仓|回避|跌破|走弱|高估|回调风险|泡沫", re.IGNORECASE)
_HEDGE_HINT_RE = re.compile(r"对冲|防守|避险|压舱石|安全垫", re.IGNORECASE)


@dataclass
class DriftAlert:
    """Stage 4 Narrative Drift 单条预警记录。"""

    alert_id: str
    watch_record_id: str
    watch_title: str
    watch_risk_tier: str
    fingerprint: str
    drift_type: str  # STANCE_REVERSAL | L0_FILING_EVENT | GUARDRAIL_BREACH
    severity: str  # P0_IMMEDIATE | P1_DIGEST
    asset_id: str
    article_id: str
    thesis_id: str
    source_key: str
    source_tier: str
    summary: str
    signal_state: str = "SIGNAL_UNAVAILABLE"
    suppressed: bool = False
    suppression_reason: str = ""
    sent: bool = False
    meta: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_store_record(self) -> Dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "watch_record_id": self.watch_record_id,
            "fingerprint": self.fingerprint,
            "drift_type": self.drift_type,
            "severity": self.severity,
            "asset_id": self.asset_id,
            "article_id": self.article_id,
            "thesis_id": self.thesis_id,
            "summary": self.summary,
            "signal_state": self.signal_state,
            "suppressed": self.suppressed,
            "sent": self.sent,
            "meta": {
                "watch_title": self.watch_title,
                "watch_risk_tier": self.watch_risk_tier,
                "source_key": self.source_key,
                "source_tier": self.source_tier,
                "suppression_reason": self.suppression_reason,
                **self.meta,
            },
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


def _parse_iso_date(raw: str) -> Optional[date]:
    text = (raw or "").strip()[:10]
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def normalize_asset_id(raw: str) -> str:
    """将各种资产表达归一化为 `etf:<code>` / `macro:...` / `dy:...` / `val:...` / `hk:...`。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("qdii:"):
        code = s.split(":", 1)[1].strip()
        return f"etf:{code}" if code else s
    if s.startswith(("etf:", "macro:", "dy:", "val:", "idx:", "gold:", "hk:")):
        return s
    if re.fullmatch(r"\d{6}", s):
        return f"etf:{s}"
    if re.fullmatch(r"0\d{4}", s):
        return f"hk:{s}"
    return s


def expand_asset_aliases(assets: Sequence[str]) -> Set[str]:
    """展开同义/跨市场等价资产标识集合，支持指数/ETF/QDII/港股 ETF 联动比对。"""
    base = {normalize_asset_id(a) for a in assets if normalize_asset_id(a)}
    expanded = set(base)
    for grp in ASSET_ALIAS_GROUPS:
        if expanded & grp:
            expanded |= grp
    return expanded


def _extract_assets_from_text(text: str, entity_dict: Optional[EntityDictionary] = None) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()
    body = text or ""
    low = body.lower()

    def _add(aid: str) -> None:
        norm = normalize_asset_id(aid)
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)

    for m in _CODE_6_RE.findall(body):
        if entity_dict is None or m in entity_dict.all_known_codes or m.startswith(("51", "56", "58", "15", "16")):
            _add(f"etf:{m}")
    for m in _CODE_5_HK_RE.findall(body):
        _add(f"hk:{m}")
    for kw, sid in KEYWORD_SERIES_MAP:
        if kw.lower() in low:
            _add(sid)
    if entity_dict is not None:
        for name_low, code in entity_dict.name_to_code.items():
            if len(name_low) >= 2 and name_low in low:
                _add(f"etf:{code}")
    return found


def probe_signal_state(
    as_of: Optional[str] = None,
    *,
    snapshot_path: Optional[Path] = DEFAULT_SIGNAL_SNAPSHOT_PATH,
    max_staleness_days: int = 14,
) -> Dict[str, Any]:
    """安全只读探测本地 `signals/` 产出快照（默认 `data/dashboard_latest.json`）。

    - 绝不触发联网或副作用；
    - 绝不引入 `decision_ops` 反向依赖；
    - 无本地实时信号快照或数据过旧时优雅标记 `SIGNAL_UNAVAILABLE`，不抛异常。
    """
    as_of_date = (as_of or date.today().isoformat())[:10]
    path = Path(snapshot_path) if snapshot_path is not None else DEFAULT_SIGNAL_SNAPSHOT_PATH

    if not path.is_file():
        return {
            "status": "SIGNAL_UNAVAILABLE",
            "available": False,
            "bias": "",
            "position": "",
            "data_date": None,
            "reason": f"signal snapshot not found: {path.name}",
        }

    data = _safe_load_json(path)
    if not data:
        return {
            "status": "SIGNAL_UNAVAILABLE",
            "available": False,
            "bias": "",
            "position": "",
            "data_date": None,
            "reason": f"signal snapshot empty or invalid JSON: {path.name}",
        }

    pos_meta = data.get("position_meta") if isinstance(data.get("position_meta"), Mapping) else {}
    data_date = str(pos_meta.get("data_date") or str(data.get("timestamp") or "")[:10] or "").strip()[:10]
    d_snap = _parse_iso_date(data_date)
    d_asof = _parse_iso_date(as_of_date)

    if d_snap is not None and d_asof is not None:
        age_days = (d_asof - d_snap).days
        if age_days > max(1, int(max_staleness_days)):
            return {
                "status": "SIGNAL_UNAVAILABLE",
                "available": False,
                "bias": str((data.get("overall") or {}).get("bias") or ""),
                "position": str(data.get("position") or ""),
                "data_date": data_date,
                "reason": f"signal snapshot stale ({age_days}d > {max_staleness_days}d, data_date={data_date})",
            }

    overall = data.get("overall") if isinstance(data.get("overall"), Mapping) else {}
    bias = str(overall.get("bias") or "")
    vol_state = str(overall.get("volume_state") or "")
    position = str(data.get("position") or "")
    summary_label = f"{bias or '未知'}/{position or '-'}"
    if vol_state:
        summary_label += f"({vol_state})"

    return {
        "status": "OK",
        "available": True,
        "label": summary_label,
        "bias": bias,
        "volume_state": vol_state,
        "position": position,
        "data_date": data_date or None,
        "signals": dict(data.get("signals") or {}) if isinstance(data.get("signals"), Mapping) else {},
        "reason": "",
    }


def _get_field(fields: Mapping[str, Any], logical_key: str, chinese_fallback: str, field_map: Mapping[str, Any]) -> Any:
    col_name = str((field_map.get(logical_key) or {}).get("name") or chinese_fallback)
    if col_name in fields:
        return fields.get(col_name)
    return fields.get(logical_key)


def _infer_watch_stance(
    title: str,
    thesis_text: str,
    eval_spec_raw: str,
) -> str:
    ev = validate_spec_json(eval_spec_raw)
    if ev.valid and ev.spec is not None and ev.spec.rules:
        r0 = ev.spec.rules[0]
        if r0.metric in ("return_pct", "excess_return_pct", "price_level", "ma_ratio"):
            if r0.op in (">", ">=") and r0.threshold >= 0:
                return "BULLISH"
            if r0.op in ("<", "<=") and (r0.metric != "ma_ratio" or r0.threshold <= 1.0):
                return "BEARISH"
        if r0.metric == "drawdown" and r0.op in (">", ">="):
            return "HEDGE"
        if r0.metric == "macro_rate":
            if r0.op in ("<", "<="):
                return "BULLISH"
            if r0.op in (">", ">="):
                return "BEARISH"

    combined = f"{title}\n{thesis_text}"
    if _BULLISH_HINT_RE.search(combined) and not _BEARISH_HINT_RE.search(combined):
        return "BULLISH"
    if _BEARISH_HINT_RE.search(combined) and not _BULLISH_HINT_RE.search(combined):
        return "BEARISH"
    if _HEDGE_HINT_RE.search(combined):
        return "HEDGE"
    return "NEUTRAL"


def extract_active_watch_items(
    records: Sequence[Mapping[str, Any]],
    *,
    field_map: Optional[Mapping[str, Any]] = None,
    entity_dict: Optional[EntityDictionary] = None,
    holdings_weights: Optional[Mapping[str, float]] = None,
    lock_value: str = "闭环锁定",
) -> List[Dict[str, Any]]:
    """筛出飞书表 2 活跃监测记录（排除 `闭环锁定` 与已结算 `SETTLED`/`EXPIRED`），提取标准资产与方向。"""
    fmap = field_map or {}
    dic = entity_dict or load_entity_dictionary()
    hweights = holdings_weights or {}
    active: List[Dict[str, Any]] = []

    for rec in records:
        rid = str(rec.get("record_id") or "").strip()
        if not rid:
            continue
        fields = rec.get("fields") if isinstance(rec.get("fields"), Mapping) else {}

        disc_status = _extract_cell_text(_get_field(fields, "discipline_status", "纪律执行状态", fmap))
        if disc_status == lock_value:
            continue

        settle_status = _extract_cell_text(_get_field(fields, "auto_settlement_status", "自动结算状态", fmap)).upper()
        if settle_status == "SETTLED":
            continue

        kill_status = _extract_cell_text(_get_field(fields, "auto_kill_status", "失效监控状态", fmap)).upper()
        if kill_status == "EXPIRED":
            continue

        title = _extract_cell_text(_get_field(fields, "title", "预测命题", fmap)) or rid
        risk_tier = _extract_cell_text(_get_field(fields, "risk_tier", "风险档位", fmap))
        thesis_text = _extract_cell_text(_get_field(fields, "human_3line_thesis", "人类三行原件", fmap))
        kill_text = _extract_cell_text(_get_field(fields, "kill_condition_text", "失效条件", fmap))
        eval_spec_raw = _extract_cell_text(_get_field(fields, "eval_spec_json", "判定规则Spec", fmap))
        kill_spec_raw = _extract_cell_text(_get_field(fields, "kill_spec_json", "失效监控Spec", fmap))

        assets: List[str] = []
        for raw_spec in (eval_spec_raw, kill_spec_raw):
            val = validate_spec_json(raw_spec)
            if val.valid and val.spec is not None:
                for rule in val.spec.rules:
                    for cand in (rule.symbol, rule.series):
                        if cand:
                            norm = normalize_asset_id(cand)
                            if norm and norm not in assets:
                                assets.append(norm)

        for aid in _extract_assets_from_text(f"{title}\n{thesis_text}\n{kill_text}", dic):
            if aid not in assets:
                assets.append(aid)

        stance = _infer_watch_stance(title, thesis_text, eval_spec_raw)
        max_weight = 0.0
        for aid in assets:
            if aid.startswith("etf:"):
                c = aid.split(":", 1)[1]
                max_weight = max(max_weight, float(hweights.get(c, 0.0)))

        active.append(
            {
                "record_id": rid,
                "title": title,
                "risk_tier": risk_tier,
                "stance": stance,
                "assets": assets,
                "expanded_assets": expand_asset_aliases(assets),
                "is_r2": risk_tier.startswith("R2"),
                "max_holding_weight": max_weight,
                "is_heavy_position": risk_tier.startswith("R2") or max_weight >= 0.10,
            }
        )

    return active


def _build_drift_fingerprint(watch_record_id: str, drift_type: str, asset_id: str, event_key: str) -> str:
    seed = f"{watch_record_id}|{drift_type}|{asset_id}|{event_key}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _build_alert_id(watch_record_id: str, fingerprint: str, article_id: str, *, suppressed: bool = False) -> str:
    seed = f"{watch_record_id}|{fingerprint}|{article_id}"
    base = f"dr_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"
    return f"{base}_sup" if suppressed else base


def _has_cooldown_with_escalation(
    store: Optional[ResearchLoopStore],
    watch_record_id: str,
    fingerprint: str,
    severity: str,
    now_iso: str,
    cooldown_hours: int,
) -> bool:
    """72h 冷却抑制：若 72h 内已有活跃告警且本次非升级（如 P1->P0 升级允许穿透），返回 True。"""
    if store is None:
        return False
    if not store.has_active_drift_cooldown(
        watch_record_id, fingerprint, now_iso, cooldown_hours=cooldown_hours
    ):
        return False
    # 若本次为 P0_IMMEDIATE，仅在最近 cooldown_hours 时间窗内检查同指纹活跃告警是否全是 P1_DIGEST
    # （窗口外的过期历史 P0 不得阻断窗口内合法的 P1->P0 升级穿透）
    if severity == "P0_IMMEDIATE":
        now_dt = ResearchLoopStore._parse_iso_utc(now_iso) or datetime.now(timezone.utc)
        cutoff_dt = now_dt - timedelta(hours=max(1, int(cooldown_hours)))
        prev = store.list_drift_alerts(
            watch_record_id=watch_record_id,
            include_suppressed=False,
            limit=100,
        )
        in_window_same_fp: List[Dict[str, Any]] = []
        for p in prev:
            if p.get("fingerprint") != fingerprint:
                continue
            row_dt = ResearchLoopStore._parse_iso_utc(str(p.get("created_at") or ""))
            if row_dt is not None and cutoff_dt <= row_dt <= now_dt:
                in_window_same_fp.append(p)
        if in_window_same_fp and all(str(p.get("severity") or "") != "P0_IMMEDIATE" for p in in_window_same_fp):
            return False
    return True


def build_drift_p0_card(as_of: str, p0_alerts: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """构造 P0 即时逻辑漂移红卡（仅重仓立场反转 / L0 暂停申购或规则变更触发）。"""
    if not p0_alerts:
        return None
    lines = [
        f"监测日期：**{as_of}** | 触发 **{len(p0_alerts)}** 条 `P0_IMMEDIATE` 逻辑漂移即时预警（72h 冷却防刷屏）",
        "",
    ]
    for item in p0_alerts[:8]:
        lines.append(
            f"- **`{item.get('drift_type')}`** on **{item.get('asset_id') or '-'}** "
            f"(在监命题：{item.get('watch_title', item.get('watch_record_id'))})\n"
            f"  - 来源：`{item.get('source_key', '-')}` (Tier {item.get('source_tier', '-')}) | "
            f"旁路信号：`{item.get('signal_state', 'SIGNAL_UNAVAILABLE')}`\n"
            f"  - 摘要：{item.get('summary', '-')}"
        )
    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"🚨 Narrative Drift 即时预警 ({len(p0_alerts)} 条 P0) | {as_of}",
                },
                "template": "red",
            },
            "elements": [{"tag": "markdown", "content": "\n".join(lines).strip()}],
        },
    }


def detect_narrative_drift(
    store: Optional[ResearchLoopStore] = None,
    *,
    watch_records: Optional[Sequence[Mapping[str, Any]]] = None,
    recent_theses: Optional[Sequence[Mapping[str, Any]]] = None,
    articles_by_id: Optional[Mapping[str, Mapping[str, Any]]] = None,
    briefs_by_article: Optional[Mapping[str, Mapping[str, Any]]] = None,
    sync_service: Optional[DecisionSyncService] = None,
    entity_dict: Optional[EntityDictionary] = None,
    holdings_path: Path = DEFAULT_HOLDINGS_PATH,
    signal_snapshot_path: Optional[Path] = DEFAULT_SIGNAL_SNAPSHOT_PATH,
    as_of: Optional[str] = None,
    now_iso: Optional[str] = None,
    cooldown_hours: int = 72,
    dry_run: bool = True,
    send_p0_webhook: bool = False,
    webhook_url: Optional[str] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """执行 Stage 4 Narrative Drift 监测 + 旁路 `signal_state` 检查 + 72h 冷却抑制。"""
    as_of_date = (as_of or date.today().isoformat())[:10]
    now_ts = now_iso or utc_now_iso()
    dic = entity_dict or load_entity_dictionary(holdings_path=holdings_path)

    hold_cfg = _safe_load_json(holdings_path)
    holdings_weights: Dict[str, float] = {
        str(h["code"]).strip(): float(h.get("weight_pct") or 0.0)
        for h in (hold_cfg.get("holdings") or [])
        if isinstance(h, Mapping) and h.get("code")
    }

    # 1. 旁路 signal_state 只读探测
    sig_info = probe_signal_state(as_of_date, snapshot_path=signal_snapshot_path)
    sig_state_label = str(sig_info.get("label") or sig_info.get("status") or "SIGNAL_UNAVAILABLE")

    # 2. 获取表 2 活跃监测记录
    raw_watch: Sequence[Mapping[str, Any]] = []
    field_map: Mapping[str, Any] = {}
    lock_value = "闭环锁定"
    if watch_records is not None:
        raw_watch = watch_records
    elif sync_service is not None:
        field_map = (sync_service.config.get("field_map") or {}).get("decisions") or {}
        lock_value = str(sync_service.config.get("lock_discipline_value") or "闭环锁定")
        try:
            raw_watch = sync_service.bitable.list_records(sync_service.base_token, sync_service.decisions_table_id)
        except Exception:
            raw_watch = []

    active_watches = extract_active_watch_items(
        raw_watch,
        field_map=field_map,
        entity_dict=dic,
        holdings_weights=holdings_weights,
        lock_value=lock_value,
    )

    # 3. 收集近期 PASS_DEEP 与 official_filing L0 论点/文章
    art_index: Dict[str, Mapping[str, Any]] = dict(articles_by_id or {})
    if store is not None and not art_index:
        for row in store.list_articles(limit=max(limit, 200), include_body=False):
            art_index[str(row.get("article_id") or "")] = row

    brief_index: Dict[str, Mapping[str, Any]] = dict(briefs_by_article or {})
    if store is not None and not brief_index:
        for br in store.list_research_briefs(limit=max(limit, 200)):
            aid = str(br.get("article_id") or "")
            if aid and aid not in brief_index:
                brief_index[aid] = br

    theses_list: List[Dict[str, Any]] = []
    if recent_theses is not None:
        theses_list = [dict(t) for t in recent_theses]
    elif store is not None:
        theses_list = store.list_theses(limit=limit)

    # 标准化待比对条目
    incoming_items: List[Dict[str, Any]] = []
    seen_aid: Set[str] = set()
    for t in theses_list:
        aid = str(t.get("article_id") or "")
        ev = t.get("evidence") if isinstance(t.get("evidence"), Mapping) else {}
        art = art_index.get(aid) or {}

        gate_verdict = str(t.get("gate_verdict") or ev.get("gate_verdict") or art.get("gate_verdict") or "")
        channel_type = str(t.get("channel_type") or art.get("channel_type") or "")
        source_key = str(t.get("source_key") or ev.get("source_key") or art.get("source_key") or "")
        source_tier = str(t.get("source_tier") or ev.get("source_tier") or art.get("source_tier") or "B")

        is_l0 = channel_type == "official_filing" or source_key in _L0_SOURCE_KEYS
        if gate_verdict != "PASS_DEEP" and not is_l0:
            continue

        raw_assets = list(t.get("assets") or ev.get("assets") or [])
        if not raw_assets and t.get("asset_scope"):
            raw_assets = [a.strip() for a in str(t["asset_scope"]).split(",") if a.strip()]
        raw_meta = art.get("raw_meta") if isinstance(art.get("raw_meta"), Mapping) else {}
        for rc in raw_meta.get("related_codes") or []:
            raw_assets.append(normalize_asset_id(str(rc)))

        title = str(t.get("title") or ev.get("title") or art.get("title") or "")
        claim = str(t.get("core_summary") or t.get("claim_text") or "")
        if not raw_assets:
            raw_assets = _extract_assets_from_text(f"{title}\n{claim}", dic)

        conflicts = list(t.get("conflicts") or t.get("conflict_with") or [])
        incoming_items.append(
            {
                "article_id": aid,
                "thesis_id": str(t.get("thesis_id") or ""),
                "title": title,
                "claim": claim,
                "direction": str(t.get("direction") or "NEUTRAL").upper(),
                "source_key": source_key,
                "source_tier": source_tier,
                "channel_type": channel_type,
                "is_l0": is_l0,
                "assets": [normalize_asset_id(a) for a in raw_assets if normalize_asset_id(a)],
                "expanded_assets": expand_asset_aliases(raw_assets),
                "conflicts": conflicts,
            }
        )
        if aid:
            seen_aid.add(aid)

    # 补充尚未生成 thesis 但已入库的 official_filing L0 官方公告
    for aid, art in art_index.items():
        if aid in seen_aid:
            continue
        channel_type = str(art.get("channel_type") or "")
        source_key = str(art.get("source_key") or "")
        if channel_type != "official_filing" and source_key not in _L0_SOURCE_KEYS:
            continue
        title = str(art.get("title") or "")
        raw_meta = art.get("raw_meta") if isinstance(art.get("raw_meta"), Mapping) else {}
        raw_assets = [normalize_asset_id(str(c)) for c in (raw_meta.get("related_codes") or [])]
        raw_assets.extend(_extract_assets_from_text(title, dic))
        if not raw_assets and source_key in ("pbc_omo_announcements", "pbc_monetary_news", "chinamoney_notices"):
            raw_assets = ["macro:CN10Y"]
        incoming_items.append(
            {
                "article_id": aid,
                "thesis_id": "",
                "title": title,
                "claim": title,
                "direction": "NEUTRAL",
                "source_key": source_key,
                "source_tier": str(art.get("source_tier") or "S"),
                "channel_type": "official_filing",
                "is_l0": True,
                "assets": list(dict.fromkeys(a for a in raw_assets if a)),
                "expanded_assets": expand_asset_aliases(raw_assets),
                "conflicts": [],
            }
        )

    # 4. 逐条比对活跃监测记录与近期输入，检测 3 类 Drift
    all_alerts: List[DriftAlert] = []
    batch_seen_fps: Set[Tuple[str, str]] = set()

    for watch in active_watches:
        watch_rid = watch["record_id"]
        watch_assets = watch["expanded_assets"]
        if not watch_assets:
            continue

        for item in incoming_items:
            overlap = sorted(watch_assets & item["expanded_assets"])
            if not overlap:
                continue
            # 优先选取原始 watch.assets 中命中的标的作为展示 asset_id
            primary_overlap = next((a for a in watch["assets"] if a in overlap), overlap[0])
            text_all = f"{item['title']}\n{item['claim']}"
            text_low = text_all.lower()

            # (drift_type, severity, event_key, summary, asset_id)
            candidates: List[Tuple[str, str, str, str, str]] = []

            # (A) STANCE_REVERSAL: 高信誉源方向反转
            opposite = {"BULLISH": "BEARISH", "BEARISH": "BULLISH"}.get(watch["stance"])
            if (
                opposite
                and item["direction"] == opposite
                and item["source_tier"] in ("S", "A")
            ):
                sev = "P0_IMMEDIATE" if watch["is_heavy_position"] else "P1_DIGEST"
                candidates.append(
                    (
                        "STANCE_REVERSAL",
                        sev,
                        f"rev:{watch['stance']}->{item['direction']}",
                        (
                            f"高信誉源 `{item['source_key']}`(Tier {item['source_tier']}) 对 {primary_overlap} "
                            f"立场反转({watch['stance']}→{item['direction']})：《{item['title'][:50]}》"
                        ),
                        primary_overlap,
                    )
                )

            # (B) L0_FILING_EVENT: L0 官方公告命中在监标的
            if item["is_l0"]:
                urgent_hits = [kw for kw in _L0_P0_URGENT_KEYWORDS if kw.lower() in text_low]
                routine_hits = [kw for kw in _L0_EVENT_KEYWORDS if kw.lower() in text_low]
                if urgent_hits:
                    candidates.append(
                        (
                            "L0_FILING_EVENT",
                            "P0_IMMEDIATE",
                            f"l0_urgent:{urgent_hits[0]}",
                            (
                                f"L0官方重磅公告({','.join(urgent_hits[:2])})命中在监标的 {primary_overlap}："
                                f"《{item['title'][:56]}》"
                            ),
                            primary_overlap,
                        )
                    )
                elif routine_hits:
                    candidates.append(
                        (
                            "L0_FILING_EVENT",
                            "P1_DIGEST",
                            f"l0_event:{routine_hits[0]}",
                            (
                                f"L0官方公告({','.join(routine_hits[:2])})命中在监标的 {primary_overlap}："
                                f"《{item['title'][:56]}》"
                            ),
                            primary_overlap,
                        )
                    )

            # (C) GUARDRAIL_BREACH: 新触发 R-002 / R-003 护栏告警（严格按规则适用标的域过滤，防止跨标的误报）
            raw_breached_rules: List[Tuple[str, str, str]] = []
            for c in item.get("conflicts") or []:
                if isinstance(c, Mapping) and c.get("type") == "GUARDRAIL_CONFLICT":
                    rid_rule = str(c.get("rule_id") or "")
                    if rid_rule in ("R-002", "R-003"):
                        raw_breached_rules.append((rid_rule, str(c.get("severity") or "WARN"), str(c.get("detail") or "")))

            br = brief_index.get(item["article_id"])
            if isinstance(br, Mapping):
                metrics = br.get("metrics") if isinstance(br.get("metrics"), Mapping) else {}
                g_list = br.get("guardrails") or metrics.get("guardrails") or []
                for g in g_list:
                    if isinstance(g, Mapping) and str(g.get("rule_id") or "") in ("R-002", "R-003"):
                        gv = str(g.get("verdict") or "").upper()
                        if gv in ("WARN", "VETO"):
                            raw_breached_rules.append((str(g["rule_id"]), gv, str(g.get("detail") or "")))

            overlap_set = set(overlap)
            scoped_rules: List[Tuple[str, str, str, Set[str]]] = []
            for rid_rule, sev_raw, detail in raw_breached_rules:
                domain = _GUARDRAIL_RULE_DOMAINS.get(rid_rule)
                matched_domain_assets = (overlap_set & domain) if domain is not None else overlap_set
                if matched_domain_assets:
                    scoped_rules.append((rid_rule, sev_raw, detail, matched_domain_assets))

            if scoped_rules:
                rule_ids = sorted({r[0] for r in scoped_rules})
                is_veto = any(r[1] in ("VETO", "HIGH") for r in scoped_rules)
                sev = "P0_IMMEDIATE" if (is_veto and watch["is_heavy_position"]) else "P1_DIGEST"
                detail_snip = scoped_rules[0][2][:80]
                matched_union: Set[str] = set()
                for _, _, _, mset in scoped_rules:
                    matched_union |= mset
                guard_asset = next((a for a in watch["assets"] if a in matched_union), sorted(matched_union)[0])
                candidates.append(
                    (
                        "GUARDRAIL_BREACH",
                        sev,
                        f"guard:{'+'.join(rule_ids)}",
                        f"在监标的 {guard_asset} 新触发护栏 {'/'.join(rule_ids)} 告警：{detail_snip}",
                        guard_asset,
                    )
                )

            # 5. 72h 告警冷却预算去重 + 落库
            for drift_type, severity, event_key, summary, cand_asset in candidates:
                fp = _build_drift_fingerprint(watch_rid, drift_type, cand_asset, event_key)
                if (watch_rid, fp) in batch_seen_fps:
                    continue
                batch_seen_fps.add((watch_rid, fp))

                suppressed = _has_cooldown_with_escalation(
                    store,
                    watch_rid,
                    fp,
                    severity,
                    now_ts,
                    cooldown_hours,
                )
                supp_reason = f"COOLDOWN_{cooldown_hours}H" if suppressed else ""

                alert = DriftAlert(
                    alert_id=_build_alert_id(watch_rid, fp, item["article_id"], suppressed=suppressed),
                    watch_record_id=watch_rid,
                    watch_title=watch["title"],
                    watch_risk_tier=watch["risk_tier"],
                    fingerprint=fp,
                    drift_type=drift_type,
                    severity=severity,
                    asset_id=cand_asset,
                    article_id=item["article_id"],
                    thesis_id=item["thesis_id"],
                    source_key=item["source_key"],
                    source_tier=item["source_tier"],
                    summary=summary,
                    signal_state=sig_state_label,
                    suppressed=suppressed,
                    suppression_reason=supp_reason,
                    sent=False,
                    meta={"overlap_assets": overlap, "event_key": event_key},
                    created_at=now_ts,
                )
                if store is not None:
                    store.record_drift_alert(alert.to_store_record())
                all_alerts.append(alert)

    active_alerts = [a for a in all_alerts if not a.suppressed]
    suppressed_alerts = [a for a in all_alerts if a.suppressed]
    p0_alerts = [a for a in active_alerts if a.severity == "P0_IMMEDIATE"]
    p1_alerts = [a for a in active_alerts if a.severity != "P0_IMMEDIATE"]

    p0_push_result: Dict[str, Any] = {"sent": False, "skipped": True, "reason": "no_p0_or_disabled"}
    if p0_alerts and send_p0_webhook:
        card = build_drift_p0_card(as_of_date, [a.to_dict() for a in p0_alerts])
        if card is not None:
            p0_push_result = send_webhook_card(card, webhook_url=webhook_url, dry_run=dry_run)
            if p0_push_result.get("sent") and store is not None:
                for a in p0_alerts:
                    a.sent = True
                    store.record_drift_alert(a.to_store_record())

    return {
        "as_of": as_of_date,
        "watch_count": len(active_watches),
        "scanned_items": len(incoming_items),
        "active_count": len(active_alerts),
        "suppressed_count": len(suppressed_alerts),
        "p0_count": len(p0_alerts),
        "p1_count": len(p1_alerts),
        "signal_state": sig_info,
        "p0_push": p0_push_result,
        "active_alerts": [a.to_dict() for a in active_alerts],
        "p0_alerts": [a.to_dict() for a in p0_alerts],
        "p1_alerts": [a.to_dict() for a in p1_alerts],
        "suppressed_alerts": [a.to_dict() for a in suppressed_alerts],
        "alerts": [a.to_dict() for a in all_alerts],
    }
