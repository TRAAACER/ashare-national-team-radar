"""
GJDJK v4.6.1 只读独立交叉验证副核（Sidecar Evidence，严格零回灌）：
  1. B1 — 沪深300四管理人双条件协同（159919 / 510300 / 510310 / 510330）：
       - 主副核严格保留 2021–2022 冻结阈值 B=0.04805960187702434、M=0.43287107501885630，2023 年后永不重拟合；
       - 并行输出月度极值对数 MAD 稳健对照影子 rob（B=0.04406237000205922、M=0.46623420269020877）与
         成交量60日中位数地板+稳健对照 floorrob（B=0.046507528749619616、M=0.42514128817608554），只读并行永不替代主副核；
       - 强制要求 000300 volume_unit == 'sina_shares'、四腿及半年候选均须 share_source in ('sse', 'szse')（拒收空来源）；
       - 基于独立 A 股交易日历与显式 asof 时钟判定定格，附带 watch_reason（B_ONLY/M_ONLY）与 top1_leg_share 集中度归因；
       - 同步保存 prior/settled 半年大额增持候选快照，确保实盘预览回滚与次日收盘定格零前视泄漏。
  2. B2 — 跨期减持可验证下界（共同实名锚 + 10% 主规格 / 20% 压力）：
       - 与披露后季末复核共用同一套核心辅助函数：基于 watchlist.yaml listed_date 核对预期应上市 ETF 全池（防缺只缩池伪 READY）；
       - 先按 PIT 披露可用日（仅知公告日期时保守自下一交易日起可用）过滤 holdings_raw 再按 (code, report_date) 聚合，
         且仅在存在有效 A_HUIJIN/B_POLICY 目标持仓行时才允许切换共同实名锚（防单条非目标行劫持锚点）；
       - 共用独立 A 股交易日历执行拆合日与锚点日路径缺口检测；
       - 将实名锚、路径行与修订时间（last_revised_at）纳入 data_ready_at 与 timestamps_proven；
       - 披露后季末复核保留宽机构上界 struct_inst_lb_yi，并新增经 feeder_verified 白名单与 reconciled_ok==1 门控的
         直接机构上界 struct_direct_lb_yi（GPT database_guard 公式）。
  3. A8 — 严格因果不可变影子台账条目生成器：
       - code_hash 扩展为覆盖副核、主引擎、采集器、配置名单与 A 股休市日历的多文件清单哈希；
       - 严格区分 historical_replay / prospective_frozen / late_arrival / revision_audit / prospective_audit；
       - 前瞻日（>= provenance_cutover_date）强制 timestamps_proven == True 方可写入 prospective_frozen，
         并对所有应评模块记录 INCOMPLETE / NO_ANCHOR / UNPROVEN_TIMESTAMP / ERROR，不受 recent_days=30 静默丢弃；
       - 并行冻结主核终判 main_verdict（含 31 只 ETF 横截面与活跃标尺快照）、B1 V、B1 rob/floorrob 与 B2。

设计红线：本模块严禁修改 Layer 1 库存估算、Layer 2 主方向裁决或推送告警；绝不把未来交易日写入观察日循环。
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import statistics
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from src.config import (
    A_SHARE_HOLIDAYS_PATH, BUNDLE_DIR, CONFIG_PATH, IS_FROZEN, POLICY_EVENTS_SEED_PATH,
    PROVENANCE_CUTOVER_DATE, get_etf_map,
)
from src.trading_calendar import (
    is_trading_day,
    load_holiday_calendar,
    next_trading_day,
    on_or_before_trading_day,
    prev_trading_day,
    trading_days_between,
)

try:
    from zoneinfo import ZoneInfo

    BEIJING_TZ: Any = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    BEIJING_TZ = timezone(timedelta(hours=8))

# B1 主副核固定四只沪深300管理人（2020年报已公开汇金实名）与 2021-10-22..2022-12-31 冻结阈值（绝不修改）
HS300_SIDECAR_CODES: tuple[str, ...] = ("159919", "510300", "510310", "510330")
HS300_BREADTH_THRESHOLD: float = 0.04805960187702434
HS300_TOTAL_THRESHOLD: float = 0.43287107501885630
HS300_LIVE_START_DATE: str = "2023-01-01"
SEMIANNUAL_CANDIDATE_THRESHOLD_YI: float = 20.0

# P1-2: 月度极值对数 MAD 稳健前瞻对照影子阈值（纯只读并行对照，绝不替代主副核 V）
HS300_ROB_BREADTH_THRESHOLD: float = 0.04406237000205922
HS300_ROB_TOTAL_THRESHOLD: float = 0.46623420269020877
HS300_FLOORROB_BREADTH_THRESHOLD: float = 0.046507528749619616
HS300_FLOORROB_TOTAL_THRESHOLD: float = 0.42514128817608554
HS300_FLOOR_WINDOW_DAYS: int = 60

# B2 跨期减持下界固定容差档位（主规格 10%，压力档 20%，最小地板 0.08 亿份）
REDUCTION_BOUND_CUTS: tuple[int, ...] = (10, 20)
REDUCTION_BOUND_FLOOR_YI: float = 0.08

SIDECAR_VERSION: str = "v4.6.1"

HS300_SETTLED_STATES: frozenset[str] = frozenset({"CORROBORATED", "WATCH", "ABSTAIN", "CONFLICT", "SPLIT"})
REDUCTION_SETTLED_STATES: frozenset[str] = frozenset({"READY"})
MAIN_VERDICT_SETTLED_STATES: frozenset[str] = frozenset(
    {
        "STRONG_BUY",
        "MODERATE_BUY",
        "STRONG_SELL",
        "MODERATE_SELL",
        "ROTATION",
        "CONFLICT",
        "UNCERTAIN",
        "WAVE_PULLBACK",
        "ISOLATED_FLOW",
        "ANOMALY_NEW_CHANNEL",
        "STEALTH_BUY_CLUE",
        "STEALTH_SELL_CLUE",
        "QUIET",
        "NEUTRAL",
    }
)
PROSPECTIVE_AUDIT_STATES: frozenset[str] = frozenset(
    {
        "INCOMPLETE",
        "NO_ANCHOR",
        "UNIT_NOT_VERIFIED",
        "MISSING_VOLUME",
        "INSUFFICIENT_HISTORY",
        "ERROR",
        "SHARES_PARTIAL",
        "MARKET_PRELIM",
    }
)

def _is_finite(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False
    return math.isfinite(f)


def _pos_float(val: Any) -> float | None:
    if not _is_finite(val):
        return None
    f = float(val)
    return f if f > 0.0 else None


def _parse_bj_dt(ts: str | None) -> datetime | None:
    """将 ISO 8601 或 'YYYY-MM-DD HH:MM:SS' 解析为带北京时间时区的 datetime."""
    if not ts:
        return None
    s = str(ts).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=BEIJING_TZ)
        return dt.astimezone(BEIJING_TZ)
    except (ValueError, OverflowError):
        return None


def _normalize_bj_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BEIJING_TZ)
    return dt.astimezone(BEIJING_TZ)


def _session_close_dt(date_str: str) -> datetime:
    d_obj = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
    return datetime.combine(d_obj, time(15, 0), tzinfo=BEIJING_TZ)


def _market_stamp_valid(dt: datetime | None, d: str) -> bool:
    """逐字段防止某一收盘前时间被另一字段的较晚首见时间掩盖。"""
    return dt is not None and (dt.date().isoformat(), dt.time()) >= (d, time(15))


@dataclass
class _InputClock:
    """汇总一个定格载荷的所有实际依赖；基线只豁免历史空戳。"""

    ready: datetime | None = None
    revised: datetime | None = None
    proven: bool = True
    latest_seen_day: str = ""

    def include(self, other: _InputClock) -> None:
        if other.ready and (not self.ready or self.ready < other.ready):
            self.ready = other.ready
        if other.revised and (not self.revised or self.revised < other.revised):
            self.revised = other.revised
        self.proven &= other.proven

    def add(self, row: dict[str, Any], *fields: str, baseline: bool = False) -> None:
        d = str(row["trade_date"])[:10]
        # ETF close 是进入日线样本的必要条件。兼容无行情戳的旧行，
        # 但行情戳存在时不得只取较早的份额/净值戳。
        if row.get("first_seen_at") and "first_seen_at" not in fields:
            fields = (*fields, "first_seen_at")
        for field in (*fields, "last_revised_at"):
            val = row.get(field)
            if not val and (field == "last_revised_at" or baseline):
                continue
            ts = _parse_bj_dt(val)
            if not _market_stamp_valid(ts, d) or len(str(val).strip()) <= 10:
                self.proven = False
            if ts and field != "last_revised_at":
                self.latest_seen_day = max(self.latest_seen_day, d)
            if ts and (not self.ready or ts > self.ready):
                self.ready = ts
            if field == "last_revised_at" and ts and (not self.revised or ts > self.revised):
                self.revised = ts

    def snapshot(self, observation: str) -> dict[str, Any]:
        # 仅前日有戳时，不能把前日到达时间误作当日的 ready_at。
        ready = self.ready if self.revised or self.latest_seen_day == observation else None
        return {
            "timestamps_proven": self.proven and ready is not None,
            "data_ready_at": ready.isoformat() if ready else None,
            "has_input_revision": self.revised is not None,
            "last_revised_at": self.revised.isoformat() if self.revised else None,
        }


def _pad_shares_yi(s_yi: float, pct: int) -> float:
    if pct <= 0:
        return 0.0
    return max(REDUCTION_BOUND_FLOOR_YI, s_yi * pct / 100.0)


class _CalendarAdapter:
    """
    统一交易日历适配器：
      - trading_calendar is None：使用独立离线 A 股交易日历（config/a_share_holidays.yaml），彻底脱离库内行情行数；
      - trading_calendar is list[str]：仅当测试显式传入自定义稀疏日历时按该列表定位前后交易日与区间计数。
    """

    def __init__(self, explicit_calendar: list[str] | None = None) -> None:
        if explicit_calendar is not None:
            self.explicit: list[str] | None = sorted({str(d)[:10] for d in explicit_calendar if len(str(d)) >= 10})
            self._idx_map = {d: i for i, d in enumerate(self.explicit)}
        else:
            self.explicit = None
            self._idx_map = {}
            # 一次计算只用一个版本的日历，缺文件时不可将法定假日当作普通工作日。
            self._holidays, meta = load_holiday_calendar()
            if meta.get("missing") or not self._holidays:
                raise ValueError("A 股休市日历缺失或为空，无法定格")

    def is_session(self, d: str) -> bool:
        s = str(d)[:10]
        if self.explicit is not None:
            return s in self._idx_map
        return is_trading_day(s, holidays=self._holidays)

    def prev_day(self, d: str) -> str | None:
        s = str(d)[:10]
        if self.explicit is not None:
            ix = bisect.bisect_left(self.explicit, s) - 1
            return self.explicit[ix] if ix >= 0 else None
        return prev_trading_day(s, holidays=self._holidays)

    def next_day(self, d: str) -> str | None:
        s = str(d)[:10]
        if self.explicit is not None:
            ix = bisect.bisect_right(self.explicit, s)
            return self.explicit[ix] if ix < len(self.explicit) else None
        return next_trading_day(s, holidays=self._holidays)

    def on_or_before(self, d: str) -> str | None:
        s = str(d)[:10]
        if self.explicit is not None:
            ix = bisect.bisect_right(self.explicit, s) - 1
            return self.explicit[ix] if ix >= 0 else None
        return on_or_before_trading_day(s, holidays=self._holidays)

    def after(self, d: str) -> str | None:
        return self.next_day(d)

    def session_index_map(self, start_date: str, end_date: str) -> dict[str, int]:
        if self.explicit is not None:
            sub = [d for d in self.explicit if start_date <= d <= end_date]
            return {d: i for i, d in enumerate(sub)}
        days = trading_days_between(start_date, end_date, holidays=self._holidays)
        return {d: i for i, d in enumerate(days)}


def _pit_available_date(pub_raw: str | None, cal: _CalendarAdapter) -> str | None:
    """
    计算公告/定期报告的严格 PIT 可用交易日：
      - 若 published_at 仅有日期（YYYY-MM-DD），保守自下一交易日起可用（避免晚间披露同日 15:00 前视）；
      - 若 published_at 含精确时间戳：若当日为交易日且时间 <= 15:00+08:00 则当日可用，否则自下一交易日起可用。
    """
    s = str(pub_raw or "").strip()
    if len(s) < 10:
        return None
    d_part = s[:10]
    if _parse_bj_dt(d_part) is None:
        return None
    if len(s) > 10:
        dt = _parse_bj_dt(s)
        if dt is not None:
            dt_d = dt.strftime("%Y-%m-%d")
            if dt.time() <= time(15, 0) and cal.is_session(dt_d):
                return dt_d
            return cal.after(dt_d)
        return None
    return cal.after(d_part)


def get_sidecar_code_manifest() -> dict[str, Any]:
    """
    计算覆盖副核、主引擎、方向引擎、采集器、交易日历及配置文件的多文件代码清单指纹
    （用于 shadow_evidence_ledger 不可变冻结审计，任一上游逻辑或配置变更都会更新 code_hash）。
    """
    # PyInstaller 的源文件通常封在 PYZ 中。使用生成于同一构建的清单，
    # 否则不同二进制在配置不变时会全部哈希成相同的 missing 标记。
    src_dir = Path(__file__).resolve().parent
    if IS_FROZEN:
        manifest = BUNDLE_DIR / "src" / "source_hashes.json"
        source_hashes = json.loads(manifest.read_text(encoding="utf-8"))
    else:
        source_hashes = {
            p.relative_to(src_dir.parent).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in src_dir.rglob("*.py")
        }
    required = {
        "src/sidecar_evidence.py", "src/analyzer.py", "src/direction_engine.py", "src/config.py",
        "src/db.py", "src/sync_service.py", "src/trading_calendar.py", "src/fetchers/market.py",
        "src/fetchers/holdings_ann.py", "src/fetchers/shares.py",
    }
    if not isinstance(source_hashes, dict) or not required.issubset(source_hashes):
        raise ValueError("前瞻代码指纹缺少必需模块")
    files_hash = {}
    for label, digest in source_hashes.items():
        if not isinstance(digest, str) or len(digest) != 64 or len(bytes.fromhex(digest)) != 32:
            raise ValueError(f"无效的代码指纹 {label}")
        files_hash[label] = digest[:16]
    for label, path in (
        ("config/watchlist.yaml", CONFIG_PATH),
        ("config/a_share_holidays.yaml", A_SHARE_HOLIDAYS_PATH),
        ("config/policy_events_seed.yaml", POLICY_EVENTS_SEED_PATH),
    ):
        files_hash[label] = hashlib.sha256(path.read_bytes()).hexdigest()[:16]

    canonical = json.dumps(
        {"version": SIDECAR_VERSION, "files": files_hash},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    combined = hashlib.sha256(canonical).hexdigest()[:16]
    return {
        "version": SIDECAR_VERSION,
        "code_hash": combined,
        "files": files_hash,
    }


def get_sidecar_code_hash() -> str:
    """返回多文件清单聚合后的 16 位 code_hash（供 shadow_evidence_ledger 主键使用）."""
    return str(get_sidecar_code_manifest()["code_hash"])


def get_sidecar_param_hash(module_name: str) -> str:
    """计算指定副核/主核模块的冻结参数哈希."""
    if module_name == "hs300_corroboration":
        params: dict[str, Any] = {
            "variant": "V",
            "funds": list(HS300_SIDECAR_CODES),
            "breadth_threshold": HS300_BREADTH_THRESHOLD,
            "total_threshold": HS300_TOTAL_THRESHOLD,
            "live_start_date": HS300_LIVE_START_DATE,
            "required_volume_unit": "sina_shares",
            "required_share_sources": ["sse", "szse"],
            "min_non_split_legs": 3,
        }
    elif module_name == "hs300_corroboration_rob":
        params = {
            "variant": "rob",
            "funds": list(HS300_SIDECAR_CODES),
            "breadth_threshold": HS300_ROB_BREADTH_THRESHOLD,
            "total_threshold": HS300_ROB_TOTAL_THRESHOLD,
            "calibration": "monthly_log_mad_3sigma_2021-11_2022-12",
            "live_start_date": HS300_LIVE_START_DATE,
            "required_volume_unit": "sina_shares",
            "required_share_sources": ["sse", "szse"],
            "min_non_split_legs": 3,
        }
    elif module_name == "hs300_corroboration_floorrob":
        params = {
            "variant": "floorrob",
            "funds": list(HS300_SIDECAR_CODES),
            "breadth_threshold": HS300_FLOORROB_BREADTH_THRESHOLD,
            "total_threshold": HS300_FLOORROB_TOTAL_THRESHOLD,
            "floor_window_days": HS300_FLOOR_WINDOW_DAYS,
            "calibration": "floor60_monthly_log_mad_3sigma_2021-11_2022-12",
            "live_start_date": HS300_LIVE_START_DATE,
            "required_volume_unit": "sina_shares",
            "required_share_sources": ["sse", "szse"],
            "min_non_split_legs": 3,
        }
    elif module_name == "reduction_lower_bound":
        params = {
            "cuts_pct": list(REDUCTION_BOUND_CUTS),
            "floor_yi": REDUCTION_BOUND_FLOOR_YI,
            "entity_tiers": ["A_HUIJIN", "B_POLICY"],
            "pub_date_source": "jjgg_exact",
            "pit_rule": "next_trading_day_when_date_only",
            "pool_rule": "watchlist_listed_date",
            "share_sources": ["sse", "szse"],
            "common_switch_dates": {"06-30": "after-08-31", "12-31": "after-next-03-31"},
        }
    elif module_name == "main_verdict":
        params = {
            "module": "main_verdict",
            "version": SIDECAR_VERSION,
            "formal_buy_codes": ["STRONG_BUY", "MODERATE_BUY"],
            "formal_sell_codes": ["STRONG_SELL", "MODERATE_SELL"],
            "strong_codes": ["STRONG_BUY", "STRONG_SELL"],
        }
    else:
        params = {"module": module_name, "version": SIDECAR_VERSION}
    raw = json.dumps(params, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _classify_hs300_ratios(rb: float, rs: float) -> tuple[str, int | None, str | None]:
    a = 1 if rb > 1.0 else (-1 if rb < -1.0 else 0)
    b = 1 if rs > 1.0 else (-1 if rs < -1.0 else 0)
    if a * b < 0:
        return "CONFLICT", None, None
    if a * b > 0:
        return "CORROBORATED", a, None
    if a and not b:
        return "WATCH", a, "B_ONLY"
    if b and not a:
        return "WATCH", b, "M_ONLY"
    return "ABSTAIN", None, None


def _half_year_key(trade_date: str) -> str:
    yr = trade_date[:4]
    mm = int(trade_date[5:7])
    return f"{yr}H1" if mm <= 6 else f"{yr}H2"


def _build_semiannual_candidate_summary(
    *,
    period: str,
    corroborated_buy_days: int,
    cum_buy_shares_yi: dict[str, float],
    nav_today_map: dict[str, float],
    meta_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    cand_items: list[dict[str, Any]] = []
    for pc, sh_yi in cum_buy_shares_yi.items():
        px = nav_today_map.get(pc)
        if px is None or sh_yi <= 0.0:
            continue
        val_yi = sh_yi * px
        if val_yi < 1.0:
            continue
        em = meta_map.get(pc, {})
        cand_items.append(
            {
                "code": pc,
                "name": em.get("name", pc),
                "group_id": em.get("group", ""),
                "cum_buy_shares_yi": round(sh_yi, 3),
                "cum_buy_yi": round(val_yi, 2),
                "above_20yi": bool(val_yi >= SEMIANNUAL_CANDIDATE_THRESHOLD_YI),
            }
        )
    cand_items.sort(key=lambda x: (-x["cum_buy_yi"], x["code"]))
    return {
        "period": period,
        "corroborated_buy_days": corroborated_buy_days,
        "threshold_yi": SEMIANNUAL_CANDIDATE_THRESHOLD_YI,
        "above_20yi_count": sum(1 for x in cand_items if x["above_20yi"]),
        "top_candidates": cand_items[:5],
    }


def compute_hs300_sidecar_series(
    *,
    etf_daily_rows: list[dict[str, Any]],
    benchmark_000300_rows: list[dict[str, Any]],
    etf_meta: dict[str, dict[str, Any]] | None = None,
    trading_calendar: list[str] | None = None,
    asof: datetime | None = None,
    provenance_cutover_date: str | None = None,
    pre_cutover_baseline_registered: bool = False,
    variant: str = "V",
) -> dict[str, dict[str, Any]]:
    """
    B1: 沪深300四管理人（159919 / 510300 / 510310 / 510330）双条件协同副核（严格只读、零回灌）。
      - variant='V'        : 主副核原冻结阈值（B=0.04805960187702434, M=0.43287107501885630）
      - variant='rob'      : 月度极值对数 MAD 稳健对照（B=0.04406237000205922, M=0.46623420269020877）
      - variant='floorrob' : 60日中位数成交量地板 + 月度稳健对照（B=0.046507528749619616, M=0.42514128817608554）
    返回按实际观察 trade_date 映射的逐日字典（绝不注入未来交易日），显式区分 4 态 freeze_status 与预览/定格状态。
    """
    if variant == "rob":
        module_name = "hs300_corroboration_rob"
        b_thresh = HS300_ROB_BREADTH_THRESHOLD
        m_thresh = HS300_ROB_TOTAL_THRESHOLD
        use_vol_floor = False
    elif variant == "floorrob":
        module_name = "hs300_corroboration_floorrob"
        b_thresh = HS300_FLOORROB_BREADTH_THRESHOLD
        m_thresh = HS300_FLOORROB_TOTAL_THRESHOLD
        use_vol_floor = True
    else:
        variant = "V"
        module_name = "hs300_corroboration"
        b_thresh = HS300_BREADTH_THRESHOLD
        m_thresh = HS300_TOTAL_THRESHOLD
        use_vol_floor = False

    meta_map = etf_meta if etf_meta is not None else {}
    cutover = str(provenance_cutover_date or PROVENANCE_CUTOVER_DATE)[:10]
    cal = _CalendarAdapter(trading_calendar)

    bm_by_date: dict[str, dict[str, Any]] = {}
    for r in benchmark_000300_rows:
        td = str(r.get("trade_date") or "")[:10]
        if len(td) == 10:
            bm_by_date[td] = r

    etf_by_cd: dict[tuple[str, str], dict[str, Any]] = {}
    etf_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    etf_dates: set[str] = set()
    for r in etf_daily_rows:
        td = str(r.get("trade_date") or "")[:10]
        code = str(r.get("code") or "")
        if len(td) != 10 or not code:
            continue
        # 忽略无有效行情收盘价的幽灵行
        if _pos_float(r.get("close")) is None:
            continue
        etf_by_cd[(code, td)] = r
        etf_by_date[td].append(r)
        etf_dates.add(td)

    # 严格仅遍历已观测到的历史/当期日期，绝不把未来交易日写入观察日评估循环
    eval_dates = sorted(d for d in (set(bm_by_date.keys()) | etf_dates) if len(d) == 10 and cal.is_session(d))
    if not eval_dates:
        return {}

    # 未显式传 asof 时，保守以最新已观测 ETF 日（或基准日）15:00 为隐式截止时刻，绝不偷看当前挂钟或仅靠基准推进提前定格
    if asof is not None:
        effective_asof = _normalize_bj_dt(asof)
    else:
        anchor_obs_date = max(etf_dates) if etf_dates else eval_dates[-1]
        effective_asof = _session_close_dt(anchor_obs_date)

    results: dict[str, dict[str, Any]] = {}
    cur_half: str = ""
    cum_buy_shares_yi: dict[str, float] = {}
    corroborated_buy_days_in_half = 0
    prior_sina_vols: deque[tuple[float, dict[str, Any]]] = deque(maxlen=HS300_FLOOR_WINDOW_DAYS)
    candidate_clock = _InputClock()

    past_baseline = False
    for d in eval_dates:
        prev_d = cal.prev_day(d)
        next_d = cal.next_day(d)
        earliest_next_close = f"{next_d}T15:00:00+08:00" if next_d else None
        floor_dt = _parse_bj_dt(earliest_next_close) if earliest_next_close else None

        # 半年维度累计器：进入新半年清零，并在每个交易日按当日拆合份比例重标已有累计份数
        hy = _half_year_key(d)
        if hy != cur_half:
            cur_half = hy
            cum_buy_shares_yi = {}
            corroborated_buy_days_in_half = 0
            candidate_clock = _InputClock()

        if not past_baseline and d >= cutover and pre_cutover_baseline_registered:
            candidate_clock.proven = True
            past_baseline = True

        day_pool_rows = [
            row for row in etf_by_date.get(d, [])
            if str(row.get("share_source") or "").strip() in ("sse", "szse")
        ]
        for pr in day_pool_rows:
            pc = pr["code"]
            sf_p = _pos_float(pr.get("split_factor"))
            if sf_p is not None and abs(sf_p - 1.0) > 1e-9 and pc in cum_buy_shares_yi:
                cum_buy_shares_yi[pc] *= sf_p
                candidate_clock.add(pr, "shares_first_seen_at", "nav_first_seen_at")

        bm = bm_by_date.get(d)
        vol_unit = str(bm.get("volume_unit") or "") if bm else ""
        vol_val = _pos_float(bm.get("volume")) if bm else None
        if vol_val is None and bm is not None and vol_unit == "sina_shares":
            vol_val = _pos_float(bm.get("amount"))
        bm_close = _pos_float(bm.get("close")) if bm else None

        # 严格因果 60 日中位数成交量地板（仅用严格早于 d 的前 60 个有效 sina_shares 交易日）
        prior_vol_floor: float | None = None
        if len(prior_sina_vols) >= HS300_FLOOR_WINDOW_DAYS:
            prior_vol_floor = float(statistics.median(v for v, _ in prior_sina_vols))

        # 在处理完当日地板后，再将当日有效 sina_shares 成交量推入历史队列供后续日期使用
        def _push_vol() -> None:
            if use_vol_floor and vol_unit == "sina_shares" and vol_val is not None and bm:
                prior_sina_vols.append((vol_val, bm))

        base_rec: dict[str, Any] = {
            "module_name": module_name,
            "variant": variant,
            "trade_date": d,
            "available_date": next_d,
            "earliest_next_close": earliest_next_close,
            "funds": list(HS300_SIDECAR_CODES),
            "thresholds": {
                "breadth_B": b_thresh,
                "total_M": m_thresh,
            },
            "benchmark_volume": vol_val,
            "benchmark_volume_unit": vol_unit,
            "benchmark_data_source": str(bm.get("data_source") or "") if bm else "",
            "strict_replay_state": "INCOMPLETE",
            "freeze_status": "INCOMPLETE",
            "side": None,
            "watch_reason": None,
            "top1_leg_code": None,
            "top1_leg_share": None,
            "provisional_ready": False,
            "is_provisional": False,
            "provisional_state": None,
            "provisional_side": None,
            "provisional_watch_reason": None,
            "third_ratio": None,
            "total_ratio": None,
            "third_flow_yi": None,
            "total_flow_yi": None,
            "valid_legs": 0,
            "split_excluded_codes": [],
            "missing_codes": [],
            "leg_flows_yi": {},
            "diagnostic_vol_x_close": None,
            "data_ready_at": None,
            "timestamps_proven": False,
            "has_input_revision": False,
            "last_revised_at": None,
            "semiannual_large_buy_candidates": None,
            "prior_semiannual_large_buy_candidates": None,
            "settled_semiannual_large_buy_candidates": None,
        }
        if use_vol_floor:
            base_rec["volume_floor_60d"] = round(prior_vol_floor, 2) if prior_vol_floor is not None else None

        # 早退状态也携带成交量、单位与地板。先计时，防止回拨时把晚到字段
        # 暴露在 UNIT_NOT_VERIFIED / MISSING_VOLUME 等提示及审计载荷里。
        clock = _InputClock(proven=bm is not None)
        if bm is not None:
            clock.add(bm, "first_seen_at")
        for _, previous_bm in prior_sina_vols:
            covered = pre_cutover_baseline_registered and d >= cutover and previous_bm["trade_date"] < cutover
            clock.add(previous_bm, "first_seen_at", baseline=covered)
        base_rec.update(clock.snapshot(d))
        base_rec["timestamps_proven"] = False  # 四腿尚未核验

        if d < HS300_LIVE_START_DATE:
            base_rec["strict_replay_state"] = "CALIBRATION_WINDOW"
            base_rec["freeze_status"] = "CALIBRATION"
            results[d] = base_rec
            _push_vol()
            continue

        if vol_unit != "sina_shares":
            base_rec["strict_replay_state"] = "UNIT_NOT_VERIFIED"
            results[d] = base_rec
            _push_vol()
            continue

        if vol_val is None:
            base_rec["strict_replay_state"] = "MISSING_VOLUME"
            results[d] = base_rec
            _push_vol()
            continue

        if use_vol_floor and prior_vol_floor is None:
            base_rec["strict_replay_state"] = "INSUFFICIENT_HISTORY"
            results[d] = base_rec
            _push_vol()
            continue

        if prev_d is None:
            base_rec["strict_replay_state"] = "INCOMPLETE"
            base_rec["missing_codes"] = list(HS300_SIDECAR_CODES)
            results[d] = base_rec
            _push_vol()
            continue

        flows_yuan: list[float] = []
        leg_flows_yuan_map: dict[str, float] = {}
        leg_flows_yi: dict[str, float | None] = {}
        missing_codes: list[str] = []
        split_excluded: list[str] = []
        prev_covered_by_baseline = bool(
            pre_cutover_baseline_registered and d >= cutover and prev_d < cutover
        )

        for code in HS300_SIDECAR_CODES:
            cur = etf_by_cd.get((code, d))
            prv = etf_by_cd.get((code, prev_d))
            if cur is None or prv is None:
                missing_codes.append(code)
                continue
            cur_src = str(cur.get("share_source") or "").strip()
            prv_src = str(prv.get("share_source") or "").strip()
            # v4.6.1 P0-2: 严格拒收空 share_source 与非交易所来源
            if cur_src not in ("sse", "szse") or prv_src not in ("sse", "szse"):
                missing_codes.append(code)
                continue
            cur_sh = _pos_float(cur.get("total_shares"))
            prv_sh = _pos_float(prv.get("total_shares"))
            cur_nav = _pos_float(cur.get("nav"))
            sf_raw = cur.get("split_factor")
            if cur_sh is None or prv_sh is None or cur_nav is None or _pos_float(sf_raw) is None:
                missing_codes.append(code)
                continue

            sf_val = float(sf_raw)
            is_split = abs(sf_val - 1.0) > 1e-9 or str(cur.get("flow_status") or "") in ("split", "split_adjusted")
            if is_split:
                split_excluded.append(code)
                leg_flows_yi[code] = None
            else:
                fy = (cur_sh - prv_sh) * cur_nav
                flows_yuan.append(fy)
                leg_flows_yuan_map[code] = fy
                leg_flows_yi[code] = round(fy / 1e8, 3)

            clock.add(cur, "shares_first_seen_at", "nav_first_seen_at")
            clock.add(prv, "shares_first_seen_at", baseline=prev_covered_by_baseline)

        base_rec["missing_codes"] = missing_codes
        base_rec["split_excluded_codes"] = split_excluded
        base_rec["leg_flows_yi"] = leg_flows_yi
        base_rec["valid_legs"] = len(flows_yuan)

        base_rec.update(clock.snapshot(d))

        if missing_codes:
            base_rec["strict_replay_state"] = "INCOMPLETE"
            base_rec["freeze_status"] = "INCOMPLETE"
            results[d] = base_rec
            _push_vol()
            continue

        denom_vol = max(vol_val, prior_vol_floor) if (use_vol_floor and prior_vol_floor is not None) else vol_val
        watch_reason: str | None = None
        if len(flows_yuan) < 3:
            raw_state = "SPLIT"
            raw_side: int | None = None
        else:
            def _third(sign: int) -> float:
                vals = sorted((max(sign * f, 0.0) for f in flows_yuan), reverse=True)
                return vals[2]

            third_yuan = _third(1) - _third(-1)
            total_yuan = sum(flows_yuan)
            rb = third_yuan / denom_vol / b_thresh
            rs = total_yuan / denom_vol / m_thresh
            raw_state, raw_side, watch_reason = _classify_hs300_ratios(rb, rs)
            base_rec["third_ratio"] = round(rb, 6)
            base_rec["total_ratio"] = round(rs, 6)
            base_rec["third_flow_yi"] = round(third_yuan / 1e8, 3)
            base_rec["total_flow_yi"] = round(total_yuan / 1e8, 3)

            if abs(total_yuan) > 1e-6 and leg_flows_yuan_map:
                sign_tot = 1.0 if total_yuan >= 0.0 else -1.0
                top_code, top_val = max(
                    leg_flows_yuan_map.items(),
                    key=lambda kv: (kv[1] * sign_tot, kv[0]),
                )
                base_rec["top1_leg_code"] = top_code
                base_rec["top1_leg_share"] = round(top_val / total_yuan, 4)

            if bm_close is not None and bm_close > 0.0:
                vxc = vol_val * bm_close
                base_rec["diagnostic_vol_x_close"] = {
                    "vol_x_close": round(vxc, 2),
                    "total_over_vol_x_close": round(total_yuan / vxc, 10),
                    "third_over_vol_x_close": round(third_yuan / vxc, 10),
                }

        base_rec["provisional_ready"] = True
        base_rec["provisional_state"] = raw_state
        base_rec["provisional_side"] = raw_side
        base_rec["provisional_watch_reason"] = watch_reason

        # 累计量与估值快照属于同一份台账载荷。历史基线只覆盖分界前未盖戳的数据，
        # 后续补录/修订仍须推迟当前快照的可用时间。
        clock.include(candidate_clock)
        nav_today_map: dict[str, float] = {}
        for pr in day_pool_rows:
            px = _pos_float(pr.get("nav")) or _pos_float(pr.get("close"))
            if px is not None:
                nav_today_map[pr["code"]] = px
                if pr["code"] in cum_buy_shares_yi and pr["code"] not in HS300_SIDECAR_CODES:
                    clock.add(pr, "nav_first_seen_at")

        # 先构建当日定格前的候选快照（供 PREVIEW/WAIT 及 API 时钟回滚使用，严防 T+1 15:00 前泄漏当日增持）
        prior_cand_obj = _build_semiannual_candidate_summary(
            period=cur_half,
            corroborated_buy_days=corroborated_buy_days_in_half,
            cum_buy_shares_yi=cum_buy_shares_yi,
            nav_today_map=nav_today_map,
            meta_map=meta_map,
        )

        # 再计算若当日定格且为 CORROBORATED 买入日时的候选增量（强制校验 share_source in ('sse', 'szse')）
        if raw_state == "CORROBORATED" and raw_side == 1:
            next_cum = dict(cum_buy_shares_yi)
            for pr in day_pool_rows:
                if str(pr.get("flow_status") or "") not in ("ok", "split_adjusted"):
                    continue
                if pr["code"] not in HS300_SIDECAR_CODES:
                    prior = etf_by_cd.get((pr["code"], prev_d))
                    if not prior or str(prior.get("share_source") or "").strip() not in ("sse", "szse"):
                        continue
                    clock.add(pr, "shares_first_seen_at", "nav_first_seen_at")
                    clock.add(prior, "shares_first_seen_at", baseline=prev_covered_by_baseline)
                sd_val = pr.get("share_delta")
                if _is_finite(sd_val) and float(sd_val) > 0.0:
                    pc = pr["code"]
                    next_cum[pc] = next_cum.get(pc, 0.0) + float(sd_val) / 1e8
            settled_cand_obj = _build_semiannual_candidate_summary(
                period=cur_half,
                corroborated_buy_days=corroborated_buy_days_in_half + 1,
                cum_buy_shares_yi=next_cum,
                nav_today_map=nav_today_map,
                meta_map=meta_map,
            )
        else:
            next_cum = cum_buy_shares_yi
            settled_cand_obj = prior_cand_obj

        base_rec.update(clock.snapshot(d))
        ready = _parse_bj_dt(base_rec["data_ready_at"])
        gate_dt = max(floor_dt, ready) if floor_dt and ready else floor_dt
        is_settled = gate_dt is not None and effective_asof >= gate_dt
        base_rec["prior_semiannual_large_buy_candidates"] = prior_cand_obj
        base_rec["settled_semiannual_large_buy_candidates"] = settled_cand_obj

        if not is_settled:
            base_rec["strict_replay_state"] = "WAIT"
            base_rec["freeze_status"] = "PREVIEW"
            base_rec["side"] = None
            base_rec["watch_reason"] = None
            base_rec["is_provisional"] = True
            base_rec["semiannual_large_buy_candidates"] = prior_cand_obj
        else:
            base_rec["strict_replay_state"] = raw_state
            base_rec["freeze_status"] = "ELIGIBLE"
            base_rec["side"] = raw_side
            base_rec["watch_reason"] = watch_reason
            base_rec["is_provisional"] = False
            if raw_state == "CORROBORATED" and raw_side == 1:
                corroborated_buy_days_in_half += 1
                cum_buy_shares_yi = next_cum
                candidate_clock.include(clock)
            base_rec["semiannual_large_buy_candidates"] = settled_cand_obj

        results[d] = base_rec
        _push_vol()

    return results


def compute_hs300_rob_sidecar_series(
    *,
    etf_daily_rows: list[dict[str, Any]],
    benchmark_000300_rows: list[dict[str, Any]],
    etf_meta: dict[str, dict[str, Any]] | None = None,
    trading_calendar: list[str] | None = None,
    asof: datetime | None = None,
    provenance_cutover_date: str | None = None,
    pre_cutover_baseline_registered: bool = False,
) -> dict[str, dict[str, Any]]:
    """P1-2: 月度极值对数 MAD 稳健对照影子 rob（纯只读并行对照，不替代主副核 V）."""
    return compute_hs300_sidecar_series(
        etf_daily_rows=etf_daily_rows,
        benchmark_000300_rows=benchmark_000300_rows,
        etf_meta=etf_meta,
        trading_calendar=trading_calendar,
        asof=asof,
        provenance_cutover_date=provenance_cutover_date,
        pre_cutover_baseline_registered=pre_cutover_baseline_registered,
        variant="rob",
    )


def compute_hs300_floorrob_sidecar_series(
    *,
    etf_daily_rows: list[dict[str, Any]],
    benchmark_000300_rows: list[dict[str, Any]],
    etf_meta: dict[str, dict[str, Any]] | None = None,
    trading_calendar: list[str] | None = None,
    asof: datetime | None = None,
    provenance_cutover_date: str | None = None,
    pre_cutover_baseline_registered: bool = False,
) -> dict[str, dict[str, Any]]:
    """P1-2: 60日中位数成交量地板 + 月度稳健对照影子 floorrob（纯只读并行对照）."""
    return compute_hs300_sidecar_series(
        etf_daily_rows=etf_daily_rows,
        benchmark_000300_rows=benchmark_000300_rows,
        etf_meta=etf_meta,
        trading_calendar=trading_calendar,
        asof=asof,
        provenance_cutover_date=provenance_cutover_date,
        pre_cutover_baseline_registered=pre_cutover_baseline_registered,
        variant="floorrob",
    )


# ---------------------------------------------------------------------------
# B2 与披露后复核共用核心辅助函数（彻底消除两处逻辑漂移与 4 大结构缺陷）
# ---------------------------------------------------------------------------


def _resolve_b2_etf_meta(etf_meta: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    if etf_meta is not None:
        return etf_meta
    try:
        return get_etf_map()
    except Exception:
        return {}


def _expected_listed_codes_on_date(meta_map: dict[str, dict[str, Any]], d: str) -> set[str]:
    out: set[str] = set()
    for code, info in meta_map.items():
        ld = str(info.get("listed_date") or "").strip()[:10]
        if not ld or ld <= d:
            out.add(code)
    return out


def _index_pit_holdings_rows(
    holdings_raw_rows: list[dict[str, Any]],
    cal: _CalendarAdapter,
    meta_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    预处理实名 Top-10 原始行：
      - 严格仅保留 pub_date_source == 'jjgg_exact'、标准半年报/年报（06-30 / 12-31）、rd < pub[:10]；
      - 仅纳入有效 A_HUIJIN / B_POLICY 目标持仓行（hold_shares > 0），杜绝单条非目标行触发换锚；
      - 为每条记录计算严格 PIT 可用交易日 avail_d（仅知公告日时自下一交易日起可用）。
    """
    indexed: list[dict[str, Any]] = []
    for hr in holdings_raw_rows:
        if str(hr.get("pub_date_source") or "") != "jjgg_exact":
            continue
        rd = str(hr.get("report_date") or "")[:10]
        pub_raw = str(hr.get("published_at") or "").strip()
        code = str(hr.get("code") or "")
        if len(rd) != 10 or len(pub_raw) < 10 or not code:
            continue
        if code not in meta_map or str(meta_map[code].get("listed_date") or "")[:10] > rd:
            # 池外或上市前的目标行不能触发整个监控池的换锚。
            continue
        if _parse_bj_dt(rd) is None or rd[5:] not in ("06-30", "12-31") or not (rd < pub_raw[:10]):
            continue
        tier = str(hr.get("entity_tier") or "")
        if tier not in ("A_HUIJIN", "B_POLICY"):
            continue
        sh_raw = _pos_float(hr.get("hold_shares"))
        if sh_raw is None:
            continue
        avail_d = _pit_available_date(pub_raw, cal)
        if not avail_d:
            continue
        stat_end = f"{rd[:4]}-08-31" if rd.endswith("06-30") else f"{int(rd[:4]) + 1}-03-31"
        stat_switch = cal.after(stat_end) or stat_end
        first_seen = _parse_bj_dt(hr.get("first_seen_at"))
        revised = _parse_bj_dt(hr.get("last_revised_at"))
        invalid_stamp = any(
            hr.get(k) and (not dt or len(str(hr[k]).strip()) <= 10 or dt.date().isoformat() < pub_raw[:10])
            for k, dt in (("first_seen_at", first_seen), ("last_revised_at", revised))
        )
        indexed.append(
            {
                "rd": rd,
                "code": code,
                "pub": pub_raw[:10],
                "avail_d": avail_d,
                "stat_switch": stat_switch,
                "h_yi": sh_raw / 1e8,
                "holder_name": str(hr.get("holder_name") or "").strip(),
                "entity_tier": tier,
                "entity_label": str(hr.get("entity_label") or "").strip(),
                "first_seen_dt": first_seen,
                "last_revised_dt": revised,
                "invalid_stamp": invalid_stamp,
            }
        )
    return indexed


def _resolve_pit_anchor_for_date(
    indexed_hr: list[dict[str, Any]],
    obs_d: str,
) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """
    对给定观察日 obs_d 执行严格 PIT 过滤后再聚合：
      1. 先过滤出 avail_d <= obs_d 的有效目标持仓行（杜绝同组晚披露行抹掉既有早披露行）；
      2. 在满足 stat_switch <= obs_d 且存在至少一条有效 A_HUIJIN/B_POLICY 目标行的报告期中选取最新共同锚 common_r；
      3. 仅聚合 common_r 下截至 obs_d 已可用的目标行并追踪其首见与修订时间戳。
    """
    visible_by_r: dict[str, list[dict[str, Any]]] = defaultdict(list)
    eligible_rs: set[str] = set()
    for row in indexed_hr:
        if row["avail_d"] <= obs_d:
            rd = row["rd"]
            visible_by_r[rd].append(row)
            if row["stat_switch"] <= obs_d:
                eligible_rs.add(rd)

    if not eligible_rs:
        return None, {}

    common_r = max(eligible_rs)
    named_by_c: dict[str, dict[str, Any]] = {}
    for row in visible_by_r[common_r]:
        c = row["code"]
        slot = named_by_c.get(c)
        if slot is None:
            slot = {
                "pub": row["pub"],
                "avail_d": row["avail_d"],
                "h_yi": 0.0,
                "by_tier": defaultdict(float),
                "by_holder": {},
                "ts_list": [],
                "rev_list": [],
                "last_missing_pub": "",
                "invalid_stamp": False,
            }
            named_by_c[c] = slot
        if row["pub"] > slot["pub"]:
            slot["pub"] = row["pub"]
        if row["avail_d"] > slot["avail_d"]:
            slot["avail_d"] = row["avail_d"]
        slot["h_yi"] += row["h_yi"]
        tier_k = str(row.get("entity_tier") or "")
        if tier_k:
            slot["by_tier"][tier_k] += row["h_yi"]
        h_name = str(row.get("holder_name") or "").strip() or str(row.get("entity_label") or tier_k or "UNKNOWN")
        h_slot = slot["by_holder"].get(h_name)
        if h_slot is None:
            slot["by_holder"][h_name] = {
                "h_yi": row["h_yi"],
                "entity_tier": tier_k,
                "entity_label": str(row.get("entity_label") or ""),
            }
        else:
            h_slot["h_yi"] += row["h_yi"]
        if row["first_seen_dt"] is not None:
            slot["ts_list"].append(row["first_seen_dt"])
        else:
            slot["last_missing_pub"] = max(slot["last_missing_pub"], row["pub"])
        slot["invalid_stamp"] |= row["invalid_stamp"]
        if row["last_revised_dt"] is not None:
            slot["rev_list"].append(row["last_revised_dt"])

    return common_r, named_by_c


def _prepare_b2_path_state(
    etf_daily_rows: list[dict[str, Any]],
    cal: _CalendarAdapter,
    meta_map: dict[str, dict[str, Any]],
    cutover: str,
) -> dict[str, Any]:
    """
    构建 B2 与披露后复核共用的独立交易日历路径状态：
      - 仅统计监控池内且收盘价有效的日线行，不向 eval_dates 注入未来日期；
      - 使用独立交易日历 session_idx 索引全部区间交易日，彻底修复缺失拆合日（2025-09-12）与缺失锚点日（2025-12-31）漏检；
      - 逐 ETF 维护坏点累计、缺失时间戳累计（全历史与 cutover 后）以及带时间戳路径节点索引，支持 O(log N) 路径时点核验。
    """
    allowed_codes = set(meta_map.keys()) if meta_map else None
    rows_sorted = sorted(
        (
            r
            for r in etf_daily_rows
            if len(str(r.get("trade_date") or "")) >= 10
            and r.get("code")
            and (allowed_codes is None or str(r["code"]) in allowed_codes)
            and _pos_float(r.get("close")) is not None
        ),
        key=lambda x: (str(x["trade_date"])[:10], str(x["code"])),
    )
    if not rows_sorted:
        return {"eval_dates": []}

    eval_dates = sorted({str(r["trade_date"])[:10] for r in rows_sorted})
    session_idx = cal.session_index_map(eval_dates[0], eval_dates[-1])
    eval_dates = [d for d in eval_dates if d in session_idx]

    bad_cum_by_code: dict[str, int] = defaultdict(int)
    j_idx_by_code: dict[str, int] = defaultdict(int)
    miss_all_ts_cum: dict[str, int] = defaultdict(int)
    miss_post_cut_ts_cum: dict[str, int] = defaultdict(int)
    # 仅记录存在时间戳或修订时间的节点 (j_idx, d, row_ts_max, row_rev_dt)
    ts_nodes_by_code: dict[str, list[tuple[int, str, datetime | None, datetime | None]]] = defaultdict(list)
    ts_node_js_by_code: dict[str, list[int]] = defaultdict(list)

    valid_by_date: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    valid_by_cd: dict[tuple[str, str], dict[str, Any]] = {}

    for r in rows_sorted:
        d = str(r["trade_date"])[:10]
        if d not in session_idx:
            # 忽略落在独立交易日历之外的异常非交易日行
            continue
        code = str(r["code"])
        s_raw = _pos_float(r.get("total_shares"))
        s_yi = (s_raw / 1e8) if s_raw is not None else None
        px = _pos_float(r.get("nav"))
        src = str(r.get("share_source") or "").strip()
        sf = r.get("split_factor")
        fs = str(r.get("flow_status") or "")
        fhsp = str(r.get("fhsp") or "")

        is_valid = bool(s_yi is not None and px is not None and src in ("sse", "szse"))
        is_bad = (
            (not is_valid)
            or (not _is_finite(sf))
            or (abs(float(sf) - 1.0) > 1e-9)
            or (fs != "ok")
            or ("拆分" in fhsp)
            or ("折算" in fhsp)
        )
        bad_cum_by_code[code] += 1 if is_bad else 0
        j_now = j_idx_by_code[code]
        j_idx_by_code[code] = j_now + 1

        close_ts = _parse_bj_dt(r.get("first_seen_at"))
        sh_ts = _parse_bj_dt(r.get("shares_first_seen_at"))
        nav_ts = _parse_bj_dt(r.get("nav_first_seen_at"))
        rev_ts = _parse_bj_dt(r.get("last_revised_at"))
        has_both_ts = (
            _market_stamp_valid(sh_ts, d) and _market_stamp_valid(nav_ts, d)
            and all(len(str(r.get(k)).strip()) > 10 for k in ("shares_first_seen_at", "nav_first_seen_at"))
            and (not r.get("first_seen_at") or (
                len(str(r["first_seen_at"]).strip()) > 10 and _market_stamp_valid(close_ts, d)
            ))
            and (not r.get("last_revised_at") or (
                len(str(r["last_revised_at"]).strip()) > 10 and _market_stamp_valid(rev_ts, d)
            ))
        )
        if not has_both_ts:
            miss_all_ts_cum[code] += 1
            if d >= cutover:
                miss_post_cut_ts_cum[code] += 1

        ts_cands = [t for t in (close_ts, sh_ts, nav_ts, rev_ts) if t is not None]
        if ts_cands:
            ts_nodes_by_code[code].append((j_now, d, max(ts_cands), rev_ts))
            ts_node_js_by_code[code].append(j_now)

        if is_valid:
            assert s_yi is not None and px is not None
            rec = {
                "code": code,
                "d": d,
                "s_yi": s_yi,
                "px": px,
                "i": session_idx[d],
                "bad_n": bad_cum_by_code[code],
                "j": j_now,
                "has_both_ts": has_both_ts,
                "miss_all_ts": miss_all_ts_cum[code],
                "miss_post_cut_ts": miss_post_cut_ts_cum[code],
                "close_first_seen_dt": close_ts,
                "shares_first_seen_dt": sh_ts,
                "nav_first_seen_dt": nav_ts,
                "last_revised_dt": rev_ts,
            }
            valid_by_date[d][code] = rec
            valid_by_cd[(code, d)] = rec

    return {
        "eval_dates": eval_dates,
        "session_idx": session_idx,
        "valid_by_date": valid_by_date,
        "valid_by_cd": valid_by_cd,
        "ts_nodes_by_code": ts_nodes_by_code,
        "ts_node_js_by_code": ts_node_js_by_code,
    }


def _anchor_usable(
    named: dict[str, Any] | None, anc: dict[str, Any] | None, rec: dict[str, Any], obs_d: str,
) -> bool:
    """从锚至观察日无坏点、未缺少独立交易日历上的任一交易日。"""
    return (
        named is not None and anc is not None and named["avail_d"] <= obs_d
        and rec["bad_n"] == anc["bad_n"]
        and rec["i"] - anc["i"] == rec["j"] - anc["j"]
    )


def _collect_path_timestamps(
    *,
    code: str,
    anc: dict[str, Any],
    rec: dict[str, Any],
    obs_d: str,
    cutover: str,
    pre_cutover_baseline_registered: bool,
    ts_nodes_by_code: dict[str, list[tuple[int, str, datetime | None, datetime | None]]],
    ts_node_js_by_code: dict[str, list[int]],
) -> tuple[list[datetime], list[datetime], bool]:
    """
    提取单只 ETF 在 [anc.j, rec.j] 路径上的所有首见/修订时间戳，并判定路径时间戳是否完整获证。
    返回 (path_ts_list, path_rev_list, path_ts_proven)。
    """
    path_ts: list[datetime] = []
    path_revs: list[datetime] = []
    js = ts_node_js_by_code.get(code)
    if js:
        nodes = ts_nodes_by_code[code]
        lo = bisect.bisect_left(js, anc["j"])
        hi = bisect.bisect_right(js, rec["j"])
        for idx in range(lo, hi):
            _, _, r_ts, r_rev = nodes[idx]
            if r_ts is not None:
                path_ts.append(r_ts)
            if r_rev is not None:
                path_revs.append(r_rev)

    if obs_d >= cutover and pre_cutover_baseline_registered:
        # 前瞻期内：若存在已登记的切分前基线快照，则严格要求所有 >= cutover 的路径行均具备首见时间戳
        anc_miss_self = 1 if (anc["d"] >= cutover and not anc["has_both_ts"]) else 0
        post_cut_missing = (rec["miss_post_cut_ts"] - anc["miss_post_cut_ts"]) + anc_miss_self
        path_proven = post_cut_missing == 0
    else:
        anc_miss_self = 0 if anc["has_both_ts"] else 1
        all_missing = (rec["miss_all_ts"] - anc["miss_all_ts"]) + anc_miss_self
        path_proven = all_missing == 0

    return path_ts, path_revs, path_proven


def compute_reduction_lower_bound_series(
    *,
    etf_daily_rows: list[dict[str, Any]],
    holdings_raw_rows: list[dict[str, Any]],
    etf_meta: dict[str, dict[str, Any]] | None = None,
    trading_calendar: list[str] | None = None,
    asof: datetime | None = None,
    provenance_cutover_date: str | None = None,
    pre_cutover_baseline_registered: bool = False,
) -> dict[str, dict[str, Any]]:
    """
    B2: 国家队 ETF 跨期减持可验证下界（共同实名锚 + 10% 主规格 / 20% 压力档，严格只读零回灌）。
      - 按 watchlist.yaml listed_date 核对当日预期应上市全池，缺任意一只即 INCOMPLETE（防缩池伪 READY）；
      - 按独立 A 股交易日历核对拆合日/锚点日路径连续性与下一交易日 15:00 定格门槛；
      - 先按 PIT 披露可用日过滤再聚合共同实名锚，仅认有效 A_HUIJIN/B_POLICY 目标行；
      - 完整纳入当日日频、实名锚、路径行与修订时间（last_revised_at）至 data_ready_at 与 timestamps_proven。
    """
    meta_map = _resolve_b2_etf_meta(etf_meta)
    cutover = str(provenance_cutover_date or PROVENANCE_CUTOVER_DATE)[:10]
    cal = _CalendarAdapter(trading_calendar)

    state = _prepare_b2_path_state(etf_daily_rows, cal, meta_map, cutover)
    eval_dates: list[str] = state["eval_dates"]
    if not eval_dates:
        return {}

    indexed_hr = _index_pit_holdings_rows(holdings_raw_rows, cal, meta_map)
    valid_by_date = state["valid_by_date"]
    valid_by_cd = state["valid_by_cd"]
    ts_nodes_by_code = state["ts_nodes_by_code"]
    ts_node_js_by_code = state["ts_node_js_by_code"]

    effective_asof = _normalize_bj_dt(asof) if asof is not None else _session_close_dt(eval_dates[-1])

    results: dict[str, dict[str, Any]] = {}
    for d in eval_dates:
        next_d = cal.next_day(d)
        earliest_next_close = f"{next_d}T15:00:00+08:00" if next_d else None
        floor_dt = _parse_bj_dt(earliest_next_close) if earliest_next_close else None

        expected_codes = _expected_listed_codes_on_date(meta_map, d)
        day_valid_map: dict[str, dict[str, Any]] = valid_by_date.get(d, {})
        missing_codes = sorted(expected_codes - set(day_valid_map.keys()))
        is_pool_complete = bool(expected_codes) and not missing_codes

        common_r, named_by_c = _resolve_pit_anchor_for_date(indexed_hr, d)

        base_rec: dict[str, Any] = {
            "module_name": "reduction_lower_bound",
            "trade_date": d,
            "available_date": next_d,
            "earliest_next_close": earliest_next_close,
            "anchor_report_date": common_r,
            "strict_replay_state": "INCOMPLETE",
            "freeze_status": "INCOMPLETE",
            "side": None,
            "provisional_ready": False,
            "is_provisional": False,
            "provisional_state": None,
            "provisional_side": None,
            "n_etf": len(day_valid_map),
            "n_expected_seen": len(expected_codes),
            "missing_codes": missing_codes,
            "known_named_yi": None,
            "listed_value_yi": None,
            "net_lb_10_yi": None,
            "net_lb_20_yi": None,
            "breach_count_10": 0,
            "breach_count_20": 0,
            "pool_reduction_confirmed_10": False,
            "pool_reduction_confirmed_20": False,
            "breach_etfs_10": [],
            "data_ready_at": None,
            "timestamps_proven": False,
            "has_input_revision": False,
            "last_revised_at": None,
        }

        if not is_pool_complete:
            base_rec["strict_replay_state"] = "INCOMPLETE"
            base_rec["freeze_status"] = "INCOMPLETE"
            results[d] = base_rec
            continue

        if common_r is None:
            base_rec["strict_replay_state"] = "NO_ANCHOR"
            base_rec["freeze_status"] = "INCOMPLETE"
            results[d] = base_rec
            continue

        r0 = cal.on_or_before(common_r) or ""
        known_h_sum = 0.0
        known_val_yi = 0.0
        listed_val_yi = 0.0
        net_lb_by_p: dict[int, float] = {p: 0.0 for p in REDUCTION_BOUND_CUTS}
        cnt_by_p: dict[int, int] = {p: 0 for p in REDUCTION_BOUND_CUTS}
        breach_etfs_10: list[dict[str, Any]] = []

        day_ts_list: list[datetime] = []
        extra_ts_list: list[datetime] = []
        rev_ts_list: list[datetime] = []
        all_ts_present = True

        for c in sorted(expected_codes):
            rec = day_valid_map[c]
            s_yi = rec["s_yi"]
            px = rec["px"]
            listed_val_yi += s_yi * px

            all_ts_present &= rec["has_both_ts"]
            if rec["close_first_seen_dt"] is not None:
                day_ts_list.append(rec["close_first_seen_dt"])
            for dt_ts in (rec.get("shares_first_seen_dt"), rec.get("nav_first_seen_dt")):
                if dt_ts is not None:
                    day_ts_list.append(dt_ts)
                else:
                    all_ts_present = False
            if rec.get("last_revised_dt") is not None:
                rev_ts_list.append(rec["last_revised_dt"])

            nr = named_by_c.get(c)
            anc = valid_by_cd.get((c, r0)) if r0 else None
            is_clean = _anchor_usable(nr, anc, rec, d)
            h_eff = float(nr["h_yi"]) if (is_clean and nr is not None) else 0.0
            # 路径中途被修订为坏点也会使 h 归零，仍是实际依赖。
            if nr is not None:
                # 1. 纳入实名锚时间戳与修订时间
                if nr["ts_list"]:
                    extra_ts_list.extend(nr["ts_list"])
                if nr["rev_list"]:
                    rev_ts_list.extend(nr["rev_list"])
                # 公告首见的分界按 published_at 判断，不按次日才可用的 avail_d 判断。
                covered = pre_cutover_baseline_registered and d >= cutover and nr["last_missing_pub"] < cutover
                if nr["invalid_stamp"] or (nr["last_missing_pub"] and not covered):
                    all_ts_present = False

            # 2. 纳入 [r0, d] 完整路径上的所有时间戳与修订时间
            if nr is not None and anc is not None:
                path_ts, path_revs, path_proven = _collect_path_timestamps(
                    code=c,
                    anc=anc,
                    rec=rec,
                    obs_d=d,
                    cutover=cutover,
                    pre_cutover_baseline_registered=pre_cutover_baseline_registered,
                    ts_nodes_by_code=ts_nodes_by_code,
                    ts_node_js_by_code=ts_node_js_by_code,
                )
                extra_ts_list.extend(path_ts)
                rev_ts_list.extend(path_revs)
                if not path_proven:
                    all_ts_present = False

            known_h_sum += h_eff
            known_val_yi += h_eff * px

            diffs: dict[int, float] = {}
            vals: dict[int, float] = {}
            for p in REDUCTION_BOUND_CUTS:
                u_p = s_yi + _pad_shares_yi(s_yi, p)
                diff_p = h_eff - u_p
                v_p = diff_p * px
                diffs[p] = diff_p
                vals[p] = v_p
                net_lb_by_p[p] += v_p
                if diff_p > 0.0:
                    cnt_by_p[p] += 1

            if diffs[10] > 0.0:
                em = meta_map.get(c, {})
                u_10 = s_yi + _pad_shares_yi(s_yi, 10)
                breach_etfs_10.append(
                    {
                        "code": c,
                        "name": em.get("name", c),
                        "group_id": em.get("group", ""),
                        "h_yi": round(h_eff, 3),
                        "s_yi": round(s_yi, 3),
                        "u_10_yi": round(u_10, 3),
                        "diff_10_yi": round(diffs[10], 3),
                        "min_reduction_10_yi": round(vals[10], 2),
                        "diff_20_yi": round(diffs[20], 3),
                        "min_reduction_20_yi": round(vals[20], 2),
                    }
                )

        if known_h_sum <= 0.0:
            base_rec["strict_replay_state"] = "NO_ANCHOR"
            base_rec["freeze_status"] = "INCOMPLETE"
            results[d] = base_rec
            continue

        breach_etfs_10.sort(key=lambda x: (-x["min_reduction_10_yi"], x["code"]))
        if rev_ts_list:
            base_rec["has_input_revision"] = True
            base_rec["last_revised_at"] = max(rev_ts_list).isoformat()

        # 仅当当日日频份额/净值存在首次到达时间戳（或发生显式输入修订）时才写入 data_ready_at
        if day_ts_list or rev_ts_list:
            all_ts = day_ts_list + extra_ts_list + rev_ts_list
            base_rec["data_ready_at"] = max(all_ts).isoformat()
            base_rec["timestamps_proven"] = bool(day_ts_list and all_ts_present)

        net_10 = round(net_lb_by_p[10], 2)
        net_20 = round(net_lb_by_p[20], 2)
        raw_side = -1 if net_10 > 0.0 else 0

        base_rec["known_named_yi"] = round(known_val_yi, 2)
        base_rec["listed_value_yi"] = round(listed_val_yi, 2)
        base_rec["net_lb_10_yi"] = net_10
        base_rec["net_lb_20_yi"] = net_20
        base_rec["breach_count_10"] = cnt_by_p[10]
        base_rec["breach_count_20"] = cnt_by_p[20]
        base_rec["pool_reduction_confirmed_10"] = bool(net_10 > 0.0)
        base_rec["pool_reduction_confirmed_20"] = bool(net_20 > 0.0)
        base_rec["breach_etfs_10"] = breach_etfs_10
        base_rec["provisional_ready"] = True
        base_rec["provisional_state"] = "READY"
        base_rec["provisional_side"] = raw_side

        ready_dt = _parse_bj_dt(base_rec.get("data_ready_at"))
        gate_dt = max(floor_dt, ready_dt) if (floor_dt is not None and ready_dt is not None) else floor_dt
        is_settled = bool(gate_dt is not None and effective_asof >= gate_dt)

        if not is_settled:
            base_rec["strict_replay_state"] = "WAIT"
            base_rec["freeze_status"] = "PREVIEW"
            base_rec["side"] = None
            base_rec["is_provisional"] = True
        else:
            base_rec["strict_replay_state"] = "READY"
            base_rec["freeze_status"] = "ELIGIBLE"
            base_rec["side"] = raw_side
            base_rec["is_provisional"] = False

        results[d] = base_rec

    return results


def _extract_aux_payload(row: dict[str, Any]) -> dict[str, Any]:
    p = row.get("payload")
    if isinstance(p, dict):
        return p
    raw = row.get("payload_json")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def compute_reduction_bound_post_review(
    *,
    etf_daily_rows: list[dict[str, Any]],
    holdings_raw_rows: list[dict[str, Any]],
    gross_flows_rows: list[dict[str, Any]],
    holder_structure_rows: list[dict[str, Any]],
    report_pub_events: list[dict[str, Any]],
    feeder_quarterly_rows: list[dict[str, Any]] | None = None,
    northbound_rows: list[dict[str, Any]] | None = None,
    etf_meta: dict[str, dict[str, Any]] | None = None,
    trading_calendar: list[str] | None = None,
    asof: datetime | None = None,
    provenance_cutover_date: str | None = None,
) -> list[dict[str, Any]]:
    """
    披露后季末总量（gmbd）、直接联接+北向收紧（target_etf_quarterly + NORTHBOUND_QUARTERLY）、
    中报非个人宽上界（cyrjg）与经核验联接剔除后的直接机构上界（database_guard）事后复核
    （仅供 /api/holdings 展示，绝不回灌日频）：
      - 与 B2 共享同一套预期上市池、PIT 锚点过滤聚合与独立 A 股交易日历路径核验；
      - 严格保留原有 report_net_lb_yi、struct_inst_lb_yi 与 struct_direct_lb_yi 口径不变；
      - direct_feeder_hk_lb_yi 仅采纳 source == 'target_etf_quarterly' 的守恒精确联接份额（严禁消费 feeder_cnotice_dedup 金额行）
        与经去重核验的北向季度名义持有（U_direct_hk = S_report + 0.01 - F_direct - HK；若出现 F_direct + HK > S_report + 0.01
        的物理不可能事件则 fail-closed 回退 U_rep 并记录 direct_feeder_hk_anomalies，绝不截断为 0 伪造满额减持）；
      - 当同季存在 cyrjg 中报/年报结构上界时，保守合并上界取 U_final = min(U_struct_direct, U_direct_hk)
        （严禁对联接重复扣减，亦不在 U_struct_direct 上叠加扣减 HK）；
      - 仅在 API 载荷附带分主体/分层最坏情形拆解 entity_breakdown（标注 non_additive=True）。
    """
    from src.disclosure_checks import direct_shares, nominee_shares, valid_quarter
    from src.fetchers.northbound import northbound_published_date

    meta_map = _resolve_b2_etf_meta(etf_meta)
    cutover = str(provenance_cutover_date or PROVENANCE_CUTOVER_DATE)[:10]
    cal = _CalendarAdapter(trading_calendar)

    state = _prepare_b2_path_state(etf_daily_rows, cal, meta_map, cutover)
    eval_dates: list[str] = state["eval_dates"]
    if len(eval_dates) < 2:
        return []

    cal_min, cal_max = eval_dates[0], eval_dates[-1]
    asof_bj = _normalize_bj_dt(asof) if asof is not None else None
    asof_date_limit = (
        asof_bj.strftime("%Y-%m-%d")
        if asof_bj is not None
        else cal_max
    )

    indexed_hr = _index_pit_holdings_rows(holdings_raw_rows, cal, meta_map)
    valid_by_date = state["valid_by_date"]
    valid_by_cd = state["valid_by_cd"]

    def report_ready(row: dict[str, Any], period: str, pub: str) -> str | None:
        """精确公告日、实际到达、最后修订三重门控，显式 asof 精确到时刻。"""
        raw_pub = str(row.get("published_at") or "").strip()
        pub_dt = _parse_bj_dt(raw_pub)
        if (not valid_quarter(period, pub) or not pub_dt or pub_dt.date().isoformat() != pub
                or (len(raw_pub) > 10 and raw_pub[10] not in " T")):
            return None
        # 季报公告仅精确到日，维持原次交易日门控。旧库北向披露日可能误按 A 股日历提前。
        if row.get("source") == "sse_hkex_northbound":
            if period not in northbound_dates:
                northbound_dates[period] = northbound_published_date(period)
            pub = max(pub, northbound_dates[period])
        earliest = _pit_available_date(pub, cal)
        if not earliest or (pub >= cutover and not row.get("first_seen_at")):
            return None
        previous = pub_dt
        for field in ("first_seen_at", "last_revised_at"):
            value = row.get(field)
            if value is not None:
                dt = _parse_bj_dt(value)
                available = _pit_available_date(value, cal)
                stamp = str(value).strip()
                if (not dt or len(stamp) < 16 or stamp[10] not in " T" or not available or dt < previous
                        or dt.date().isoformat() < pub or (asof_bj and dt > asof_bj)):
                    return None
                earliest = max(earliest, available)
                previous = dt
        return earliest if earliest <= asof_date_limit else None

    northbound_dates: dict[str, str] = {}
    # 季报事件自身也是必要输入，不能只看 gmbd 的首见时刻。
    q_event_keys: dict[tuple[str, str, str], str] = {}
    for ev in report_pub_events:
        payload = _extract_aux_payload(ev)
        if payload.get("report_kind") != "quarter" or ev.get("event_type", "REPORT_PUB") != "REPORT_PUB":
            continue
        c = str(ev.get("code") or "")
        q_d = str(ev.get("event_date") or "")
        pub = str(ev.get("published_at") or "")[:10]
        available = report_ready(ev, q_d, pub)
        if (c and available and payload.get("report_date", q_d) == q_d
                and payload.get("pub_date", pub) == pub):
            key = (c, q_d, pub)
            q_event_keys[key] = max(available, q_event_keys.get(key, ""))

    gr_by_q: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for g in gross_flows_rows:
        c = str(g.get("code") or "")
        q_d = str(g.get("report_date") or "")
        qpub = str(g.get("published_at") or "")[:10]
        s_rep = _pos_float(g.get("end_shares_yi"))
        if not c or len(q_d) != 10 or len(qpub) != 10 or s_rep is None:
            continue
        if q_d < cal_min:
            continue
        if (c, q_d, qpub) not in q_event_keys:
            continue
        ready = report_ready(g, q_d, qpub)
        if not ready:
            continue
        eff_chk_d = max(ready, q_event_keys[(c, q_d, qpub)])
        gr_by_q[q_d].append(
            {
                "code": c,
                "q": q_d,
                "qpub": qpub,
                "check_d": eff_chk_d,
                "s_report": s_rep,
            }
        )

    def verified_positions(
        rows: list[dict[str, Any]], *, feeder: bool
    ) -> dict[tuple[str, str], dict[str, Any]]:
        # 同份披露可能变更行号、公告编号或包含重复行。除非能证明是不同持有人，
        # 同一 ETF 同季同口径最多扣一次；数值冲突、撤销或校验不全时隔离该口径。
        kind = "FEEDER_QUARTERLY" if feeder else "NORTHBOUND_QUARTERLY"
        source = "target_etf_quarterly" if feeder else "sse_hkex_northbound"
        positions: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            if row.get("source") != source or row.get("event_type", kind) != kind:
                continue
            c = str(row.get("code") or "")
            q = str(row.get("event_date") or "")
            if q not in gr_by_q or c not in meta_map:
                continue
            ready = report_ready(row, q, str(row.get("published_at") or "")[:10])
            if not ready:
                continue
            p = _extract_aux_payload(row)
            if feeder and p.get("invalidated") is True:
                # 已撤销的旧序号留作审计，不能阻塞更正后的新序号。
                continue
            amount = direct_shares(p, c, q) if feeder else nominee_shares(p, c, q)
            if p.get("report_date", q) != q or p.get("code", c) != c:
                amount = None
            total = p.get("report_end_shares") if feeder else None
            pos = positions.setdefault((q, c), {"shares": amount, "total": total, "avail_d": ready})
            if amount is None or pos["shares"] != amount or (total and pos["total"] not in (None, total)):
                pos["shares"] = None
            if total:
                pos["total"] = total
            pos["avail_d"] = max(pos["avail_d"], ready)
        return {key: slot for key, slot in positions.items() if slot["shares"] is not None}

    feeder_by_qc = verified_positions(feeder_quarterly_rows or [], feeder=True)
    nb_by_qc = verified_positions(northbound_rows or [], feeder=False)

    inst_by_qc: dict[tuple[str, str], dict[str, Any]] = {}
    for s in holder_structure_rows:
        if s.get("pub_date_source") != "jjgg_exact" or s.get("reconciled_ok") not in (1, "1"):
            continue
        q_d = str(s.get("report_date") or "")
        spub = str(s.get("published_at") or "")[:10]
        c = str(s.get("code") or "")
        if not c or len(q_d) != 10 or len(spub) != 10:
            continue
        if not (_is_finite(s.get("total_shares_yi")) and _is_finite(s.get("indiv_pct")) and _is_finite(s.get("wide_inst_shares"))):
            continue
        if not (float(s["total_shares_yi"]) > 0 and 0 <= float(s["indiv_pct"]) <= 100
                and float(s["wide_inst_shares"]) >= 0):
            continue
        eff_st_avail = report_ready(s, q_d, spub)
        if not eff_st_avail:
            continue
        inst_by_qc[(q_d, c)] = {
            "structure_pub": spub,
            "struct_avail_d": eff_st_avail,
            "total_shares_yi": float(s["total_shares_yi"]),
            "indiv_pct": float(s["indiv_pct"]),
            "internal_pct": float(s["internal_pct"]) if _is_finite(s.get("internal_pct")) else None,
            "reconciled_ok": int(s.get("reconciled_ok") or 0),
            "w_yi": float(s["wide_inst_shares"]) / 1e8,
        }

    reviews: list[dict[str, Any]] = []
    for q_d in sorted(gr_by_q.keys(), reverse=True):
        obs_d = cal.on_or_before(q_d)
        if not obs_d or obs_d not in valid_by_date:
            continue
        expected_codes = _expected_listed_codes_on_date(meta_map, obs_d)
        day_valid = valid_by_date.get(obs_d, {})
        if not expected_codes or not expected_codes.issubset(set(day_valid.keys())):
            continue

        common_r, named_by_c = _resolve_pit_anchor_for_date(indexed_hr, obs_d)
        if common_r is None:
            continue
        r0 = cal.on_or_before(common_r) or ""

        q_items = {it["code"]: it for it in gr_by_q[q_d]}
        # 明细表本应具有唯一 (code, quarter)。冲突快照不得依赖输入顺序取末行。
        if len(q_items) != len(gr_by_q[q_d]) or not expected_codes.issubset(q_items):
            continue

        h_sum_check = 0.0
        n_10 = 0
        n_report = 0
        unsupported_10 = 0
        net_lb_10 = 0.0
        net_report_lb = 0.0
        check_at_dates: list[str] = []

        # 直接联接 + 北向季度名义持有收紧（U_direct_hk = S_report + 0.01 - F_direct - HK，物理矛盾 fail-closed）
        direct_feeder_covered = 0
        northbound_covered = 0
        dhk_lb = 0.0
        n_dhk_breach = 0
        n_dhk_ge20 = 0
        dhk_when_dates: list[str] = []
        dhk_anomaly_codes: list[str] = []

        # 检查是否全部预期上市 ETF 均有中报结构上界
        has_all_struct = all((q_d, c) in inst_by_qc for c in expected_codes)
        n_struct = 0
        n_struct_ge20 = 0
        inst_lb = 0.0
        n_direct = 0
        n_direct_ge20 = 0
        direct_lb = 0.0
        direct_verified_etfs = 0
        direct_fallback_codes: list[str] = []
        struct_when_dates: list[str] = []

        # 当 cyrjg 与直接联接/北向并存时，保守合并上界 U_final = min(U_struct_direct, U_direct_hk)
        merged_lb = 0.0
        n_merged_breach = 0
        n_merged_ge20 = 0
        merged_when_dates: list[str] = []

        # 用于分主体/分层最坏情形非可加拆解
        px_by_c: dict[str, float] = {}
        u_rep_by_c: dict[str, float] = {}
        u_dhk_by_c: dict[str, float] = {}
        u_direct_by_c: dict[str, float] = {}
        u_final_by_c: dict[str, float] = {}
        tier_h_by_c: dict[tuple[str, str], float] = defaultdict(float)
        holder_h_by_c: dict[tuple[str, str], float] = defaultdict(float)
        holder_meta: dict[str, dict[str, str]] = {}
        seen_tiers: set[str] = set()

        for c in sorted(expected_codes):
            rec = day_valid[c]
            s_yi = rec["s_yi"]
            px = rec["px"]
            nr = named_by_c.get(c)
            anc = valid_by_cd.get((c, r0)) if r0 else None
            is_clean = _anchor_usable(nr, anc, rec, obs_d)
            h_eff = float(nr["h_yi"]) if (is_clean and nr is not None) else 0.0
            # 季末锚和需核验路径也可能在公告后才到达或被修订。
            extra_times = [t for t in (
                rec["close_first_seen_dt"], rec["shares_first_seen_dt"], rec["nav_first_seen_dt"], rec["last_revised_dt"]
            ) if t]
            if obs_d >= cutover and not rec["has_both_ts"]:
                break
            if nr:
                if nr["invalid_stamp"] or nr["last_missing_pub"] >= cutover:
                    break
                extra_times.extend(nr["ts_list"])
                extra_times.extend(nr["rev_list"])
                if anc:
                    times, _, proven = _collect_path_timestamps(
                        code=c, anc=anc, rec=rec, obs_d=obs_d, cutover=cutover,
                        pre_cutover_baseline_registered=True,
                        ts_nodes_by_code=state["ts_nodes_by_code"],
                        ts_node_js_by_code=state["ts_node_js_by_code"],
                    )
                    if obs_d >= cutover and not proven:
                        break
                    extra_times.extend(times)
            chk_d = q_items[c]["check_d"]
            if extra_times:
                latest = max(extra_times)
                ready = _pit_available_date(latest.isoformat(), cal)
                if not ready or ready > asof_date_limit or (asof_bj and latest > asof_bj):
                    break
                chk_d = max(chk_d, ready)
            h_sum_check += h_eff
            px_by_c[c] = px

            if is_clean and nr is not None:
                for t_k, t_val in nr.get("by_tier", {}).items():
                    if t_val > 0.0:
                        tier_h_by_c[(t_k, c)] += float(t_val)
                        seen_tiers.add(t_k)
                for h_name, h_info in nr.get("by_holder", {}).items():
                    hv = float(h_info.get("h_yi") or 0.0)
                    if hv > 0.0:
                        holder_h_by_c[(h_name, c)] += hv
                        if h_name not in holder_meta:
                            holder_meta[h_name] = {
                                "entity_tier": str(h_info.get("entity_tier") or ""),
                                "entity_label": str(h_info.get("entity_label") or ""),
                            }

            diff_10 = h_eff - s_yi - _pad_shares_yi(s_yi, 10)
            flag_10 = diff_10 > 0.0
            net_lb_10 += diff_10 * px
            if flag_10:
                n_10 += 1

            gi = q_items[c]
            check_at_dates.append(chk_d)
            u_rep = gi["s_report"] + 0.01
            u_rep_by_c[c] = u_rep
            rep_diff = h_eff - u_rep
            rep_hit = rep_diff > 0.0
            net_report_lb += rep_diff * px
            if rep_hit:
                n_report += 1
            if flag_10 and not rep_hit:
                unsupported_10 += 1

            # 联接 + 北向保守收紧（物理不可能事件 F_direct + HK > S_report + 0.01 严格 fail-closed）
            f_entry = feeder_by_qc.get((q_d, c))
            nb_entry = nb_by_qc.get((q_d, c))
            f_raw = f_entry["shares"] if f_entry else 0
            hk_raw = nb_entry["shares"] if nb_entry else 0
            exact_total = f_entry.get("total") if f_entry else None
            f_yi, hk_yi = f_raw / 1e8, hk_raw / 1e8
            dhk_chk_c = chk_d
            # 有同份报告总份额时，不能借 0.01 亿的展示容差掩盖总额越界或错季。
            if ((f_raw + hk_raw) / 1e8 > u_rep or (exact_total is not None and (
                    f_raw + hk_raw > exact_total or abs(exact_total / 1e8 - gi["s_report"]) > 0.01 + 1e-12))):
                dhk_anomaly_codes.append(c)
                u_dhk = u_rep
            else:
                if f_entry is not None and f_yi > 0.0:
                    direct_feeder_covered += 1
                    dhk_chk_c = max(dhk_chk_c, f_entry["avail_d"])
                if nb_entry is not None:
                    northbound_covered += 1
                    dhk_chk_c = max(dhk_chk_c, nb_entry["avail_d"])
                u_dhk = u_rep - f_yi - hk_yi
            u_dhk_by_c[c] = u_dhk
            dhk_val = (h_eff - u_dhk) * px
            dhk_lb += dhk_val
            if h_eff > u_dhk:
                n_dhk_breach += 1
            if dhk_val >= 20.0:
                n_dhk_ge20 += 1
            dhk_when_dates.append(dhk_chk_c)

            if has_all_struct:
                st_i = inst_by_qc[(q_d, c)]
                non_indiv_pct = min(100.0, max(0.0, 100.0 - st_i["indiv_pct"] + 0.02))
                upper_wide = max((st_i["total_shares_yi"] + 0.01) * non_indiv_pct / 100.0, st_i["w_yi"] + 0.01)
                wide_val = (h_eff - upper_wide) * px
                if h_eff > upper_wide:
                    n_struct += 1
                if wide_val >= 20.0:
                    n_struct_ge20 += 1
                inst_lb += wide_val

                # P1-1: 仅在 reconciled_ok == 1 且 watchlist 显式标注 feeder_verified == True 时应用 database_guard 直接机构上界
                is_feeder_ok = meta_map.get(c, {}).get("feeder_verified") is True and st_i["reconciled_ok"] == 1
                intern_pct = st_i.get("internal_pct")
                if is_feeder_ok and intern_pct is not None and 0.0 <= intern_pct <= 100.0 and intern_pct + st_i["indiv_pct"] <= 100.02:
                    direct_pct = min(100.0, max(0.0, 100.0 - st_i["indiv_pct"] - intern_pct + 0.02))
                    upper_direct = (st_i["total_shares_yi"] + 0.01) * direct_pct / 100.0
                    direct_verified_etfs += 1
                else:
                    upper_direct = upper_wide
                    direct_fallback_codes.append(c)

                u_direct_by_c[c] = upper_direct
                direct_val = (h_eff - upper_direct) * px
                if h_eff > upper_direct:
                    n_direct += 1
                if direct_val >= 20.0:
                    n_direct_ge20 += 1
                direct_lb += direct_val

                st_chk_c = max(st_i["struct_avail_d"], chk_d)
                struct_when_dates.append(st_chk_c)

                # 保守合并上界：U_final = min(U_struct_direct, U_direct_hk)，不重复扣联接、不在 cyrjg 上叠加扣 HK
                u_final = min(upper_direct, u_dhk)
                u_final_by_c[c] = u_final
                merged_val = (h_eff - u_final) * px
                merged_lb += merged_val
                if h_eff > u_final:
                    n_merged_breach += 1
                if merged_val >= 20.0:
                    n_merged_ge20 += 1
                merged_when_dates.append(max(st_chk_c, dhk_chk_c))

        if len(check_at_dates) != len(expected_codes) or h_sum_check <= 0.0:
            continue

        has_dhk = direct_feeder_covered > 0 or northbound_covered > 0
        if has_all_struct and has_dhk:
            bound_basis = "merged_conservative"
            u_basis_by_c = u_final_by_c
        elif has_all_struct:
            bound_basis = "struct_direct"
            u_basis_by_c = u_direct_by_c
        elif has_dhk:
            bound_basis = "direct_feeder_hk"
            u_basis_by_c = u_dhk_by_c
        else:
            bound_basis = "report_total"
            u_basis_by_c = u_rep_by_c

        tier_order = [t for t in ("A_HUIJIN", "B_POLICY") if t in seen_tiers] + sorted(
            t for t in seen_tiers if t not in ("A_HUIJIN", "B_POLICY")
        )
        by_tier_out: list[dict[str, Any]] = []
        for t_k in tier_order:
            t_net = 0.0
            t_pos = 0.0
            t_breach = 0
            for c in sorted(expected_codes):
                v_c = (tier_h_by_c.get((t_k, c), 0.0) - u_basis_by_c[c]) * px_by_c[c]
                t_net += v_c
                if v_c > 0.0:
                    t_breach += 1
                    t_pos += v_c
            by_tier_out.append(
                {
                    "entity_tier": t_k,
                    "net_lb_yi": round(t_net, 2),
                    "breach_count": t_breach,
                    "positive_only_lb_yi": round(t_pos, 2),
                }
            )

        by_holder_out: list[dict[str, Any]] = []
        for h_name in sorted(holder_meta.keys()):
            h_net = 0.0
            h_pos = 0.0
            h_breach = 0
            for c in sorted(expected_codes):
                v_c = (holder_h_by_c.get((h_name, c), 0.0) - u_basis_by_c[c]) * px_by_c[c]
                h_net += v_c
                if v_c > 0.0:
                    h_breach += 1
                    h_pos += v_c
            by_holder_out.append(
                {
                    "holder_name": h_name,
                    "entity_tier": holder_meta[h_name]["entity_tier"],
                    "entity_label": holder_meta[h_name]["entity_label"],
                    "net_lb_yi": round(h_net, 2),
                    "breach_count": h_breach,
                    "positive_only_lb_yi": round(h_pos, 2),
                }
            )
        by_holder_out.sort(key=lambda x: (-x["net_lb_yi"], x["holder_name"]))

        reviews.append(
            {
                "quarter_end": q_d,
                "obs_trade_date": obs_d,
                "anchor_report_date": common_r,
                "check_at": max(check_at_dates) if check_at_dates else None,
                "n_etf": len(expected_codes),
                "daily_breach_10": n_10,
                "report_breach": n_report,
                "unsupported_10": unsupported_10,
                "daily_net_lb_10_yi": round(net_lb_10, 2),
                "report_net_lb_yi": round(net_report_lb, 2),
                "direct_feeder_hk_lb_yi": round(dhk_lb, 2) if has_dhk else None,
                "direct_feeder_covered_etfs": direct_feeder_covered,
                "northbound_covered_etfs": northbound_covered,
                "direct_feeder_hk_breach": n_dhk_breach if has_dhk else None,
                "direct_feeder_hk_at_least_20yi": n_dhk_ge20 if has_dhk else None,
                "direct_feeder_hk_checked_at": max(dhk_when_dates) if (has_dhk and dhk_when_dates) else None,
                "direct_feeder_hk_anomalies": dhk_anomaly_codes,
                "struct_checked_at": max(struct_when_dates) if (has_all_struct and struct_when_dates) else None,
                "struct_breach": n_struct if has_all_struct else None,
                "struct_at_least_20yi": n_struct_ge20 if has_all_struct else None,
                "struct_inst_lb_yi": round(inst_lb, 2) if has_all_struct else None,
                "struct_direct_breach": n_direct if has_all_struct else None,
                "struct_direct_at_least_20yi": n_direct_ge20 if has_all_struct else None,
                "struct_direct_lb_yi": round(direct_lb, 2) if has_all_struct else None,
                "struct_direct_verified_etfs": direct_verified_etfs if has_all_struct else None,
                "struct_direct_fallback_codes": direct_fallback_codes if has_all_struct else [],
                "merged_conservative_lb_yi": (
                    round(merged_lb, 2)
                    if (has_all_struct and has_dhk)
                    else (round(direct_lb, 2) if has_all_struct else (round(dhk_lb, 2) if has_dhk else None))
                ),
                "merged_conservative_breach": (
                    n_merged_breach
                    if (has_all_struct and has_dhk)
                    else (n_direct if has_all_struct else (n_dhk_breach if has_dhk else None))
                ),
                "merged_conservative_at_least_20yi": (
                    n_merged_ge20
                    if (has_all_struct and has_dhk)
                    else (n_direct_ge20 if has_all_struct else (n_dhk_ge20 if has_dhk else None))
                ),
                "merged_conservative_checked_at": (
                    max(merged_when_dates)
                    if (has_all_struct and has_dhk and merged_when_dates)
                    else (
                        max(struct_when_dates)
                        if (has_all_struct and struct_when_dates)
                        else (max(dhk_when_dates) if (has_dhk and dhk_when_dates) else None)
                    )
                ),
                "entity_breakdown": {
                    "non_additive": True,
                    "bound_basis": bound_basis,
                    "note": "分主体/分层最坏情形下界独立按全池上限计算，不可直接相加得到总下界",
                    "by_tier": by_tier_out,
                    "by_holder": by_holder_out,
                },
            }
        )

    return reviews


def build_main_verdict_series(
    *,
    daily_logs: list[dict[str, Any]],
    etf_daily_rows: list[dict[str, Any]],
    active_settings: dict[str, Any] | None = None,
    etf_meta: dict[str, dict[str, Any]] | None = None,
    trading_calendar: list[str] | None = None,
    asof: datetime | None = None,
    provenance_cutover_date: str | None = None,
    pre_cutover_baseline_registered: bool = False,
) -> dict[str, dict[str, Any]]:
    """
    P1-2: 构造主核终判（main_verdict）逐日只读冻结快照序列，供 shadow_evidence_ledger 与副核并行冻结：
      - 记录 verdict_code、正式方向（+1/-1/0）、强档标志、核心估算与 31 只 ETF 完整横截面摘要；
      - 同步锁定当前活跃的 app_settings 标尺配置快照（auto_calibrate_thresholds / scale_bs_pct / alert_flow_yi）；
      - 纳入当日及前日（prev_d）份额/净值首见时间与修订时间（last_revised_at），衔接切分前基线快照。
    """
    if not daily_logs:
        return {}
    meta_map = _resolve_b2_etf_meta(etf_meta)
    cal = _CalendarAdapter(trading_calendar)
    cutover = str(provenance_cutover_date or PROVENANCE_CUTOVER_DATE)[:10]

    by_date_etfs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in etf_daily_rows:
        td = str(r.get("trade_date") or "")[:10]
        if len(td) == 10 and _pos_float(r.get("close")) is not None:
            by_date_etfs[td].append(r)

    settings_snap: dict[str, Any] = {}
    if isinstance(active_settings, dict):
        for k in ("auto_calibrate_thresholds", "scale_bs_pct", "alert_flow_yi", "provenance_cutover_date"):
            if k in active_settings:
                settings_snap[k] = active_settings[k]
    settings_snap.setdefault("provenance_cutover_date", cutover)

    logs_sorted = sorted(daily_logs, key=lambda x: str(x.get("trade_date") or ""))
    max_d = str(logs_sorted[-1]["trade_date"])[:10]
    effective_asof = _normalize_bj_dt(asof) if asof is not None else _session_close_dt(max_d)

    out: dict[str, dict[str, Any]] = {}
    for lg in logs_sorted:
        d = str(lg.get("trade_date") or "")[:10]
        if len(d) != 10 or not cal.is_session(d):
            continue
        prev_d = cal.prev_day(d)
        next_d = cal.next_day(d)
        earliest_next_close = f"{next_d}T15:00:00+08:00" if next_d else None
        floor_dt = _parse_bj_dt(earliest_next_close) if earliest_next_close else None

        stage = str(lg.get("data_stage") or "")
        vc = str(lg.get("verdict_code") or "")
        formal_dir = 1 if vc in ("STRONG_BUY", "MODERATE_BUY") else (-1 if vc in ("STRONG_SELL", "MODERATE_SELL") else 0)
        strong_flag = vc in ("STRONG_BUY", "STRONG_SELL")

        expected_codes = _expected_listed_codes_on_date(meta_map, d)
        day_rows = by_date_etfs.get(d, [])
        day_by_code = {str(r["code"]): r for r in day_rows if r.get("code")}
        prev_rows = by_date_etfs.get(prev_d, []) if prev_d else []
        prev_by_code = {str(r["code"]): r for r in prev_rows if r.get("code")}
        prev_expected_codes = _expected_listed_codes_on_date(meta_map, prev_d) if prev_d else set()
        prev_covered_by_baseline = bool(
            pre_cutover_baseline_registered and d >= cutover and prev_d is not None and prev_d < cutover
        )

        clock = _InputClock(proven=bool(expected_codes))
        etf_summary: list[dict[str, Any]] = []
        for c in sorted(expected_codes):
            er = day_by_code.get(c)
            if er is None:
                clock.proven = False
                continue
            clock.add(er, "shares_first_seen_at", "nav_first_seen_at")
            if c in prev_expected_codes:
                prv = prev_by_code.get(c)
                if prv is not None:
                    clock.add(prv, "shares_first_seen_at", "nav_first_seen_at", baseline=prev_covered_by_baseline)
                else:
                    clock.proven = False

            etf_summary.append(
                {
                    "code": c,
                    "share_delta": er.get("share_delta"),
                    "net_flow_yi": er.get("net_flow_yi"),
                    "nav": er.get("nav"),
                    "flow_status": er.get("flow_status"),
                    "split_factor": er.get("split_factor"),
                    "share_source": er.get("share_source"),
                }
            )

        lg_meta = lg.get("meta") if isinstance(lg.get("meta"), dict) else {}
        wave_reg = lg_meta.get("wave_regime") if isinstance(lg_meta.get("wave_regime"), dict) else {}

        times = clock.snapshot(d)
        ready_dt = _parse_bj_dt(times["data_ready_at"])
        gate_dt = max(floor_dt, ready_dt) if (floor_dt is not None and ready_dt is not None) else floor_dt
        is_settled = bool(gate_dt is not None and effective_asof >= gate_dt)

        if stage != "VERIFIED" or not vc:
            state_val = stage if stage and stage != "VERIFIED" else "INCOMPLETE"
            freeze_status = "INCOMPLETE"
            side_val: int | None = None
        elif not is_settled:
            state_val = "WAIT"
            freeze_status = "PREVIEW"
            side_val = None
        else:
            state_val = vc or "QUIET"
            freeze_status = "ELIGIBLE"
            side_val = formal_dir

        out[d] = {
            "module_name": "main_verdict",
            "trade_date": d,
            "available_date": next_d,
            "earliest_next_close": earliest_next_close,
            "data_stage": stage,
            "verdict_code": vc,
            "verdict_label": lg.get("verdict_label") or "",
            "formal_direction": formal_dir,
            "strong_flag": strong_flag,
            "strict_replay_state": state_val,
            "freeze_status": freeze_status,
            "side": side_val,
            "total_net_flow_yi": lg.get("total_net_flow_yi"),
            "nt_est_low_yi": lg.get("nt_est_low_yi"),
            "nt_est_mid_yi": lg.get("nt_est_mid_yi"),
            "nt_est_high_yi": lg.get("nt_est_high_yi"),
            "nt_confidence": lg.get("nt_confidence"),
            "evidence_tier": lg_meta.get("evidence_tier"),
            "wave_regime_code": wave_reg.get("regime_code"),
            "scale": lg.get("scale") if isinstance(lg.get("scale"), dict) else {},
            "active_settings_snapshot": settings_snap,
            "etf_pool_count": len(etf_summary),
            "etf_pool_summary": etf_summary,
            **times,
        }

    return out


def build_frozen_shadow_ledger_entries(
    *,
    hs300_series: dict[str, dict[str, Any]],
    reduction_series: dict[str, dict[str, Any]],
    asof: datetime,
    recent_days: int | None = 30,
    provenance_cutover_date: str = PROVENANCE_CUTOVER_DATE,
    hs300_rob_series: dict[str, dict[str, Any]] | None = None,
    hs300_floorrob_series: dict[str, dict[str, Any]] | None = None,
    main_verdict_series: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    A8 (v4.6.1 升级): 严格因果不可变影子台账条目生成器：
      - 历史回放（trade_date < cutover）：仅对已定格且 asof >= max(next_session 15:00, data_ready_at) 的观察日
        产出 record_kind='historical_replay'（拒绝脏时间戳 < 当日 15:00）；
      - 正式前瞻（trade_date >= cutover）：
          * 绝不受 recent_days=30 静默丢弃；
          * 必须 asof >= earliest_next_close 才触发入账；
          * 仅当 timestamps_proven == True 且无脏时间戳且 ready_at <= earliest_next_close 才允许写入 prospective_frozen；
          * 若 timestamps_proven == True 但 data_ready_at > earliest_next_close（晚到），到达后追加为 late_arrival；
          * 若 timestamps_proven == False 或脏时间戳，严禁 prospective_frozen，以 UNPROVEN_TIMESTAMP 记入 prospective_audit；
          * 任何 INCOMPLETE / NO_ANCHOR / UNIT_NOT_VERIFIED / MISSING_VOLUME / ERROR 均记入 prospective_audit。
    """
    asof_bj = _normalize_bj_dt(asof)
    cutover = str(provenance_cutover_date or PROVENANCE_CUTOVER_DATE)[:10]
    code_hash = get_sidecar_code_hash()
    recorded_iso = asof_bj.isoformat()
    entries: list[dict[str, Any]] = []

    # 生产同步同时传入五套序列。独立日历只补到期的缺样审计，不补造观察值。
    # 单模块离线调用仍按调用方传入的日期集合工作（包括测试用稀疏交易日历）。
    holidays, calendar_meta = load_holiday_calendar()
    # 暂定日历仍可安排预览与维护。观察日和截止日跨年时，两年都需有已核实的休市表。
    verified_years = verified_calendar_years(calendar_meta, holidays)
    due: dict[str, datetime] = {}
    full_run = all(x is not None for x in (main_verdict_series, hs300_rob_series, hs300_floorrob_series))
    if full_run:
        sessions = trading_days_between(cutover, asof_bj.date(), holidays=holidays)
        for observed, next_session in zip(sessions, sessions[1:]):
            planned = _session_close_dt(next_session)
            if planned <= asof_bj:
                due[observed] = planned

    def _collect(
        series: dict[str, dict[str, Any]] | None,
        module_name: str,
        settled_states: frozenset[str],
    ) -> None:
        if series is None:
            return
        param_hash = get_sidecar_param_hash(module_name)
        dates = sorted(series)
        if recent_days and recent_days > 0:
            dates = sorted(set(dates[-recent_days:]) | {d for d in dates if d >= cutover})

        for d in sorted(set(dates) | due.keys()):
            if full_run and d >= cutover and d not in due:
                continue
            rec = series.get(d, {})
            floor_dt = due.get(d) or _parse_bj_dt(rec.get("earliest_next_close"))
            if floor_dt is None or asof_bj < floor_dt:
                continue
            ready_dt = _parse_bj_dt(rec.get("data_ready_at"))
            st = str(rec.get("strict_replay_state") or "")
            side = rec.get("side")
            ts_proven = rec.get("timestamps_proven") is True and len(str(rec.get("data_ready_at")).strip()) > 10
            unverified_years = {d[:4], str(floor_dt.year)} - verified_years
            dirty = ready_dt is not None and ready_dt < _session_close_dt(d)
            unavailable = ready_dt is not None and asof_bj < ready_dt
            if d < cutover:
                if st not in settled_states or dirty or unavailable:
                    continue
                kind = "historical_replay"
            elif not rec or unavailable or st == "WAIT":
                # 未到达的结果、方向和半年候选不能随回拨时钟的审计载荷泄漏。
                if d not in due:
                    continue
                kind, st, side, ts_proven = "prospective_audit", "INCOMPLETE", None, False
                rec = {
                    "module_name": module_name, "trade_date": d, "strict_replay_state": st,
                    "freeze_status": "INCOMPLETE", "audit_reason": "missing_at_cutoff",
                    "earliest_next_close": floor_dt.isoformat(),
                }
            elif st not in settled_states:
                kind, side, ts_proven = "prospective_audit", None, False
                if st not in PROSPECTIVE_AUDIT_STATES:
                    rec = {**rec, "audit_reason": "unknown_state"}
                    st = "ERROR"
            elif dirty or not ts_proven or ready_dt is None or unverified_years:
                rec = {
                    **rec,
                    "audit_reason": "dirty_timestamp" if dirty else "timestamps_unproven",
                    "unproven_original_state": st,
                    "unproven_original_side": side,
                }
                if unverified_years:
                    rec["audit_reason"] = "calendar_unverified"
                    rec["unverified_calendar_years"] = sorted(int(y) for y in unverified_years)
                kind, st, side, ts_proven = "prospective_audit", "UNPROVEN_TIMESTAMP", None, False
            else:
                kind = "late_arrival" if ready_dt > floor_dt else "prospective_frozen"

            entries.append({
                "trade_date": d, "module_name": module_name,
                "code_hash": code_hash, "param_hash": param_hash, "record_kind": kind,
                "data_ready_at": rec.get("data_ready_at"), "earliest_next_close": floor_dt.isoformat(),
                "computed_at": recorded_iso, "recorded_at": recorded_iso, "published_at": recorded_iso,
                "timestamps_proven": ts_proven, "state": st, "side": side, "payload": rec,
            })

    _collect(hs300_series, "hs300_corroboration", HS300_SETTLED_STATES)
    _collect(hs300_rob_series, "hs300_corroboration_rob", HS300_SETTLED_STATES)
    _collect(hs300_floorrob_series, "hs300_corroboration_floorrob", HS300_SETTLED_STATES)
    _collect(reduction_series, "reduction_lower_bound", REDUCTION_SETTLED_STATES)
    _collect(main_verdict_series, "main_verdict", MAIN_VERDICT_SETTLED_STATES)
    return entries


def verified_calendar_years(
    calendar_meta: dict[str, Any], holidays: frozenset[str] | None = None
) -> set[str]:
    """API 和台账共用：已核验、有休市表且不属于暂定年份。"""
    if holidays is None:
        holidays, _ = load_holiday_calendar()
    return (
        {str(y) for y in calendar_meta.get("verified_years", [])}
        & {holiday[:4] for holiday in holidays}
    ) - {str(y) for y in calendar_meta.get("provisional_years", [])}
