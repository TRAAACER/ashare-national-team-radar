"""只读视图层的副核时钟与台账解析，绝不向分析缓存或台账写回。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from src.config import PROVENANCE_CUTOVER_DATE
from src.db import Database
from src.revision_evidence import build_revision_diff as _build_revision_diff
from src.sidecar_evidence import BEIJING_TZ, HS300_SETTLED_STATES, REDUCTION_SETTLED_STATES
from src.sidecar_evidence import verified_calendar_years
from src.trading_calendar import load_holiday_calendar, next_trading_day


def _parse_iso_bj(val: Any) -> datetime | None:
    s = str(val or "").strip()
    if not s:
        return None
    try:
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            dt = datetime.strptime(s, "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=BEIJING_TZ)
            return dt
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=BEIJING_TZ) if dt.tzinfo is None else dt.astimezone(BEIJING_TZ)
    except (ValueError, OverflowError):
        return None


def seen_by(row: dict[str, Any], now_bj: datetime) -> bool:
    """显式历史查询保留旧历史行。切换日后缺少首次到达证明的输入不提前展示。"""
    source_day = str(row.get("trade_date") or row.get("publish_date") or row.get("published_at") or "")[:10]
    if source_day >= PROVENANCE_CUTOVER_DATE:
        if not row.get("first_seen_at"):
            return False
        # 日行情的首次出现不代表份额和净值也在同一时刻披露。
        if row.get("trade_date"):
            for field, clock in (("total_shares", "shares_first_seen_at"), ("nav", "nav_first_seen_at")):
                if row.get(field) is not None and not row.get(clock):
                    return False
    for key in ("first_seen_at", "last_revised_at", "shares_first_seen_at", "nav_first_seen_at"):
        value = row.get(key)
        if value:
            dt = _parse_iso_bj(value)
            if dt is None or dt > now_bj:
                return False
    return True


def _index_official_frozen_ledger(
    entries: list[dict[str, Any]],
    *,
    as_of_bj: datetime | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """
    按 (trade_date, module_name) 建立权威定格台账索引：
    - 若传入 as_of_bj，仅纳入 recorded_at <= as_of_bj 的已落账记录（零未来台账泄漏）；
    - 优先级 prospective_frozen > late_arrival > historical_replay（同优先级取北京时间最早原定格，
      永不用 prospective_audit / revision_audit 覆盖原定格）。
    """
    priority = {"prospective_frozen": 3, "late_arrival": 2, "historical_replay": 1}
    as_of_ref = (
        (as_of_bj.replace(tzinfo=BEIJING_TZ) if as_of_bj.tzinfo is None else as_of_bj.astimezone(BEIJING_TZ))
        if as_of_bj is not None
        else None
    )
    out: dict[tuple[str, str], dict[str, Any]] = {}
    first: dict[tuple[str, str], tuple[int, datetime]] = {}
    for ent in entries:
        rk = str(ent.get("record_kind") or "")
        prio = priority.get(rk, 0)
        if prio <= 0:
            continue
        rec_dt = _parse_iso_bj(ent.get("recorded_at"))
        if rec_dt is None or (as_of_ref is not None and rec_dt > as_of_ref):
            continue
        k = (str(ent.get("trade_date") or ""), str(ent.get("module_name") or ""))
        payload = ent.get("payload")
        if isinstance(payload, dict) and payload.get("trade_date", k[0]) != k[0]:
            continue
        rank = (-prio, rec_dt)
        if k not in first or rank < first[k]:
            first[k] = rank
            out[k] = ent
    return out


def _apply_live_freeze_clock(
    sidecar_obj: dict[str, Any] | None,
    now_bj: datetime,
    *,
    prior_settled_hs300: dict[str, Any] | None = None,
    cutover_date: str | None = None,
    trade_date: str | None = None,
    frozen_ledger_by_key: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """
    统一副核 4 态时钟门控与不可变台账视图解析：
      - INCOMPLETE : 缺数/未核验单位/无实名锚
      - PREVIEW    : now < max(next_session 15:00+08:00, data_ready_at) -> 降级为 WAIT 预览并回滚半年候选计数（零次日泄漏）
      - ELIGIBLE   : now >= max(next_session 15:00+08:00, data_ready_at) 且尚未入账 -> 升格为定格候选态
      - FROZEN     : 已写入不可变 shadow_evidence_ledger 且 recorded_at <= now -> 以原定格记录为主视图，
                     若上游输入事后修订导致重算分歧则单独附挂 revision_diff，绝不覆盖原定格结论。
    """
    if trade_date and frozen_ledger_by_key:
        # 日志重算丢失整个副核对象时，已有定格仍然有效。仅恢复该日志同交易日的模块。
        restored = dict(sidecar_obj or {}) if isinstance(sidecar_obj, dict) else {}
        for key in ("hs300_corroboration", "hs300_corroboration_rob",
                    "hs300_corroboration_floorrob", "reduction_lower_bound"):
            if (trade_date, key) in frozen_ledger_by_key and not isinstance(restored.get(key), dict):
                restored[key] = {"trade_date": trade_date, "strict_replay_state": "INCOMPLETE"}
        if restored:
            sidecar_obj = restored
    if not isinstance(sidecar_obj, dict):
        return sidecar_obj
    now_ref = now_bj.replace(tzinfo=BEIJING_TZ) if now_bj.tzinfo is None else now_bj.astimezone(BEIJING_TZ)
    ledger_map = frozen_ledger_by_key or {}
    verified_years: set[str] | None = None

    def _adjust_mod(mod: Any, module_name: str, settled: frozenset[str], is_hs300_mod: bool) -> Any:
        nonlocal verified_years
        if not isinstance(mod, dict):
            return mod
        adj = dict(mod)
        td = str(trade_date or adj.get("trade_date") or "")[:10]
        orig_state = str(adj.get("strict_replay_state") or "")

        # 补齐独立交易日历次日收盘门槛（兼容尚未重算的旧日志行）
        earliest_s = adj.get("earliest_next_close")
        if not earliest_s and len(td) == 10:
            try:
                nxt = next_trading_day(td)
            except (ValueError, OverflowError):
                nxt = None
            if nxt:
                earliest_s = f"{nxt}T15:00:00+08:00"
                adj["available_date"] = nxt
                adj["earliest_next_close"] = earliest_s

        floor_dt = _parse_iso_bj(earliest_s)
        ready_dt = _parse_iso_bj(adj.get("data_ready_at"))
        gate_dt = max(floor_dt, ready_dt) if (floor_dt is not None and ready_dt is not None) else floor_dt
        adj["effective_gate_at"] = gate_dt.isoformat(timespec="seconds") if gate_dt is not None else None

        rev_dt = _parse_iso_bj(adj.get("last_revised_at"))
        invalid_time = (
            floor_dt is None
            or (bool(adj.get("data_ready_at")) and ready_dt is None)
            or (bool(adj.get("last_revised_at")) and rev_dt is None)
        )
        unseen = invalid_time or any(t and t > now_ref for t in (ready_dt, rev_dt))

        is_previewable_wait = (orig_state == "WAIT" and bool(adj.get("provisional_ready")))

        # --- Case 0: 优先查询不可变影子台账；若在 now_ref 时该日已正式定格（recorded_at <= now_ref），
        #     直接以不可变定格记录为主视图，防止事后输入修订把 data_ready_at 推向未来从而导致已定格日倒退为 PREVIEW 或泄漏未来修订 ---
        fe = ledger_map.get((td, module_name))
        if fe is not None:
            rec_dt = _parse_iso_bj(fe.get("recorded_at"))
            fe_floor_dt = _parse_iso_bj(fe.get("earliest_next_close") or earliest_s)
            fe_ready_dt = _parse_iso_bj(fe.get("data_ready_at"))
            fe_gate_dt = (
                max(fe_floor_dt, fe_ready_dt)
                if (fe_floor_dt is not None and fe_ready_dt is not None)
                else fe_floor_dt
            )
            fe_gate_iso = fe_gate_dt.isoformat(timespec="seconds") if fe_gate_dt is not None else None
            if (
                rec_dt is not None and fe_gate_dt is not None
                and fe_gate_dt <= rec_dt <= now_ref
                and (not fe.get("data_ready_at") or fe_ready_dt is not None)
            ):
                recomputed_for_diff = dict(adj)
                if is_previewable_wait:
                    prov_st = str(adj.get("provisional_state") or "")
                    if prov_st in settled:
                        recomputed_for_diff["strict_replay_state"] = prov_st
                        recomputed_for_diff["side"] = adj.get("provisional_side")
                        if is_hs300_mod:
                            recomputed_for_diff["watch_reason"] = adj.get("provisional_watch_reason")
                            settled_cands = adj.get("settled_semiannual_large_buy_candidates")
                            if isinstance(settled_cands, dict):
                                recomputed_for_diff["semiannual_large_buy_candidates"] = settled_cands
                        recomputed_for_diff["is_provisional"] = False

                # 即使历史回放只变化了幅度或候选榜，也不能将重算值冒充原定格。
                payload = fe.get("payload")
                frozen_view = dict(payload) if isinstance(payload, dict) else {}
                frozen_view.update(
                    trade_date=td,
                    strict_replay_state=fe.get("state", frozen_view.get("strict_replay_state")),
                    side=fe.get("side", frozen_view.get("side")),
                    is_provisional=False,
                    freeze_status="FROZEN",
                    frozen_at=fe.get("recorded_at"),
                    ledger_recorded_at=fe.get("recorded_at"),
                    ledger_record_kind=fe.get("record_kind"),
                    effective_gate_at=fe_gate_iso,
                )
                frozen_view.pop("revision_diff", None)
                if not unseen:
                    diff = _build_revision_diff(fe, recomputed_for_diff)
                    if diff is not None:
                        frozen_view["revision_diff"] = diff
                return frozen_view

        if unseen:
            # 时钟回拨到数据首次可见/修订之前，没有旧快照就只返回等待外壳。
            # 保留旧客户端的 B2 READY 就绪枚举，不含方向、幅度、明细、未来时间戳或榜单。
            return {
                "trade_date": td, "earliest_next_close": earliest_s,
                "strict_replay_state": "INCOMPLETE" if invalid_time else "WAIT",
                "freeze_status": "INCOMPLETE",
                "is_provisional": not invalid_time, "provisional_ready": False,
                "side": None, "provisional_side": None,
                "provisional_state": ("READY" if cutover_date is None and not is_hs300_mod
                                      and orig_state == "READY" and not invalid_time else None),
            }

        if orig_state == "CALIBRATION_WINDOW":
            adj["freeze_status"] = "CALIBRATION"
            return adj

        if orig_state not in settled and not is_previewable_wait:
            adj["freeze_status"] = "INCOMPLETE"
            return adj

        if cutover_date and td >= cutover_date:
            # 前瞻的时间戳未获证时不能在 API 中假称 ELIGIBLE；原始结果仍可在审计台账检查。
            close = _parse_iso_bj(f"{td}T15:00:00+08:00")
            if (
                adj.get("timestamps_proven") is not True or len(str(adj.get("data_ready_at") or "")) <= 10
                or ready_dt is None or close is None or ready_dt < close
            ):
                return {
                    "trade_date": td, "earliest_next_close": earliest_s, "freeze_status": "INCOMPLETE",
                    "strict_replay_state": "UNPROVEN_TIMESTAMP", "side": None,
                    "is_provisional": False, "provisional_ready": False,
                }

        # --- Case 1: 当前时刻早于定格门槛 -> 强制降级为 PREVIEW (WAIT) 并回滚半年候选 ---
        if gate_dt is not None and now_ref < gate_dt:
            if orig_state in settled:
                if not adj.get("provisional_state"):
                    adj["provisional_state"] = orig_state
                if "provisional_side" not in adj or (adj["provisional_side"] is None and mod.get("side") is not None):
                    adj["provisional_side"] = mod.get("side")
                if "provisional_watch_reason" not in adj and mod.get("watch_reason") is not None:
                    adj["provisional_watch_reason"] = mod.get("watch_reason")
            adj["strict_replay_state"] = "WAIT"
            adj["freeze_status"] = "PREVIEW"
            adj["side"] = None
            if is_hs300_mod:
                adj["watch_reason"] = None
                prior_cands = adj.get("prior_semiannual_large_buy_candidates")
                cur_c = adj.pop("semiannual_large_buy_candidates", None)
                if isinstance(prior_cands, dict):
                    adj["semiannual_large_buy_candidates"] = prior_cands
                elif module_name == "hs300_corroboration" and isinstance(prior_settled_hs300, dict):
                    prev_c = prior_settled_hs300.get("semiannual_large_buy_candidates")
                    if isinstance(prev_c, dict) and (not isinstance(cur_c, dict) or prev_c.get("period") == cur_c.get("period")):
                        adj["semiannual_large_buy_candidates"] = prev_c
            adj["is_provisional"] = True
            adj["provisional_ready"] = True
            return adj

        # 日历暂定可展示预览，截止日仍未核实时不得升级。已存在的有效原账由 Case 0 优先处理。
        if td >= (cutover_date or PROVENANCE_CUTOVER_DATE) and floor_dt is not None:
            if verified_years is None:
                holidays, calendar_meta = load_holiday_calendar()
                verified_years = verified_calendar_years(calendar_meta=calendar_meta, holidays=holidays)
            missing_years = {td[:4], str(floor_dt.year)} - verified_years
            if missing_years:
                return {
                    "trade_date": td, "earliest_next_close": earliest_s, "freeze_status": "INCOMPLETE",
                    "strict_replay_state": "UNPROVEN_TIMESTAMP", "audit_reason": "calendar_unverified",
                    "unverified_calendar_years": sorted(int(y) for y in missing_years if y.isdigit()),
                    "side": None, "is_provisional": False, "provisional_ready": False,
                }

        # --- Case 2: 当前时刻已到达/越过定格门槛且尚未入账 -> 升格为 ELIGIBLE ---
        if is_previewable_wait and gate_dt is not None and now_ref >= gate_dt:
            prov_st = str(adj.get("provisional_state") or "")
            if prov_st in settled:
                adj["strict_replay_state"] = prov_st
                adj["side"] = adj.get("provisional_side")
                if is_hs300_mod:
                    adj["watch_reason"] = adj.get("provisional_watch_reason")
                    settled_cands = adj.get("settled_semiannual_large_buy_candidates")
                    if isinstance(settled_cands, dict):
                        adj["semiannual_large_buy_candidates"] = settled_cands
                adj["is_provisional"] = False
                adj["freeze_status"] = "ELIGIBLE"
            else:
                adj["freeze_status"] = "INCOMPLETE"
                return adj
        else:
            adj["is_provisional"] = False
            adj["freeze_status"] = "ELIGIBLE"

        return adj

    out = dict(sidecar_obj)
    out["hs300_corroboration"] = _adjust_mod(
        sidecar_obj.get("hs300_corroboration"), "hs300_corroboration", HS300_SETTLED_STATES, True
    )
    if "hs300_corroboration_rob" in sidecar_obj:
        out["hs300_corroboration_rob"] = _adjust_mod(
            sidecar_obj.get("hs300_corroboration_rob"), "hs300_corroboration_rob", HS300_SETTLED_STATES, True
        )
    if "hs300_corroboration_floorrob" in sidecar_obj:
        out["hs300_corroboration_floorrob"] = _adjust_mod(
            sidecar_obj.get("hs300_corroboration_floorrob"), "hs300_corroboration_floorrob", HS300_SETTLED_STATES, True
        )
    out["reduction_lower_bound"] = _adjust_mod(
        sidecar_obj.get("reduction_lower_bound"), "reduction_lower_bound", REDUCTION_SETTLED_STATES, False
    )
    # 分析缓存保留盘后升格所需的两份内部快照，公开视图只给出时钟选中的一份。
    for name, module in out.items():
        if name in ("hs300_corroboration", "hs300_corroboration_rob", "hs300_corroboration_floorrob") and isinstance(module, dict):
            module.pop("settled_semiannual_large_buy_candidates", None)
            module.pop("prior_semiannual_large_buy_candidates", None)
    return out


def gate_logs(
    db: Database, items: list[dict[str, Any]], now_bj: datetime, *, cards: bool = False,
) -> list[dict[str, Any]]:
    """列表、详情和批注回显共用主判快照投影。卡片不取副核，详情独立读取。"""
    if not items:
        return []
    first = min(r["trade_date"] for r in items)
    older = [] if cards else db.get_daily_logs(limit=6, end_date=first)
    start = older[-1]["trade_date"] if older else first
    frozen_ledger_map = _index_official_frozen_ledger(
        db.get_shadow_ledger_entries(
            start_date=start, end_date=max(r["trade_date"] for r in items),
            module_name="main_verdict" if cards else None, limit=None,
        ),
        as_of_bj=now_bj,
    )
    if cards:
        return [{**row, **main_verdict_view(row, frozen_ledger_map)} for row in items]
    cutover = db.get_provenance_cutover_date()
    gated_items: list[dict[str, Any]] = []
    # 按日期升序先求相邻前日定格快照以便旧行候选回滚，再恢复原倒序输出
    items_asc = sorted(items, key=lambda x: str(x.get("trade_date") or ""))
    prev_settled_hs: dict[str, Any] | None = None
    if items_asc:
        first_d = str(items_asc[0].get("trade_date") or "")
        for ol in older:
            if str(ol.get("trade_date") or "") < first_d:
                osc = _apply_live_freeze_clock(
                    (ol.get("meta") or {}).get("sidecar_evidence"),
                    now_bj,
                    frozen_ledger_by_key=frozen_ledger_map, cutover_date=cutover, trade_date=ol["trade_date"],
                )
                oh = (osc or {}).get("hs300_corroboration") if isinstance(osc, dict) else None
                if isinstance(oh, dict) and oh.get("strict_replay_state") in HS300_SETTLED_STATES:
                    prev_settled_hs = oh
                    break
    gated_by_date: dict[str, dict[str, Any]] = {}
    for it in items_asc:
        it_copy = {**it, **main_verdict_view(it, frozen_ledger_map)}
        meta_obj = dict(it.get("meta") or {}) if isinstance(it.get("meta"), dict) else {}
        if "sidecar_evidence" in meta_obj or frozen_ledger_map:
            sc_g = _apply_live_freeze_clock(
                meta_obj.get("sidecar_evidence"),
                now_bj,
                prior_settled_hs300=prev_settled_hs, cutover_date=cutover, trade_date=it["trade_date"],
                frozen_ledger_by_key=frozen_ledger_map,
            )
            if sc_g is not None:
                meta_obj["sidecar_evidence"] = sc_g
            h_cur = (sc_g or {}).get("hs300_corroboration") if isinstance(sc_g, dict) else None
            if isinstance(h_cur, dict) and h_cur.get("strict_replay_state") in HS300_SETTLED_STATES:
                prev_settled_hs = h_cur
        it_copy["meta"] = meta_obj
        gated_by_date[str(it_copy.get("trade_date") or "")] = it_copy
    for it in items:
        gated_items.append(gated_by_date.get(str(it.get("trade_date") or ""), it))
    return gated_items


_MAIN_FIELDS = (
    "data_stage", "verdict_code", "verdict_label", "total_net_flow_yi",
    "nt_est_low_yi", "nt_est_mid_yi", "nt_est_high_yi", "nt_confidence",
)


def main_verdict_view(
    log: dict[str, Any], ledger: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """主判日报保留当前重算全文，独立返回当时可见的原账要点。

    冻结主判没有逐项灯号、摘要或用户笔记的历史副本。绝不从日报拼接缺失字段。
    ledger 必须先经 _index_official_frozen_ledger 按请求时点筛选。
    """
    result: dict[str, Any] = {
        "main_verdict_source": "CURRENT_RECOMPUTATION",
        "frozen_main_verdict": None,
        "main_verdict_differs": None,
        "main_verdict_changed_fields": [],
    }
    day = log.get("trade_date")
    entry = ledger.get((day, "main_verdict"))
    if not entry:
        return result
    raw = entry.get("payload")
    if not isinstance(raw, dict) or raw.get("trade_date", day) != day:
        return result
    code = raw.get("verdict_code") or entry.get("state")
    if not code or (entry.get("state") and entry["state"] != code):
        return result
    recorded = _parse_iso_bj(entry.get("recorded_at"))
    floor = _parse_iso_bj(entry.get("earliest_next_close") or raw.get("earliest_next_close"))
    ready_raw = entry.get("data_ready_at") or raw.get("data_ready_at")
    ready = _parse_iso_bj(ready_raw)
    if not recorded or not floor or recorded < floor or (ready_raw and (not ready or recorded < ready)):
        return result
    frozen = {
        key: raw.get(key) for key in _MAIN_FIELDS + (
            "side", "formal_direction", "strong_flag", "evidence_tier", "wave_regime_code",
        )
    }
    frozen.update(
        trade_date=day, verdict_code=code, freeze_status="FROZEN",
        recorded_at=entry["recorded_at"], record_kind=entry["record_kind"],
    )
    changed = [
        key for key in _MAIN_FIELDS
        if (key in raw or key == "verdict_code") and log.get(key) != frozen[key]
    ]
    result.update(
        frozen_main_verdict=frozen, main_verdict_differs=bool(changed),
        main_verdict_changed_fields=changed,
    )
    return result
