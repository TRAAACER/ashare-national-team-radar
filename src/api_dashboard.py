"""看板时间切片、窗口汇总及日志列表的显式轻量投影。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import HTTPException

from src.api_freeze import _parse_iso_bj, _apply_live_freeze_clock, _index_official_frozen_ledger, main_verdict_view, seen_by
from src.db import Database
from src.sidecar_evidence import HS300_SETTLED_STATES, REDUCTION_SETTLED_STATES
from src.sync_service import SyncService


def as_of_cutoff(as_of: Any, now_bj: datetime) -> str | None:
    """显式历史查询不返回当天未收盘的日志。普通实时请求保持原交互。"""
    if not isinstance(as_of, str) or not as_of.strip():
        return None
    day = now_bj.date()
    if now_bj.hour < 15 and day > date.min:
        day -= timedelta(days=1)
    return day.isoformat()


def visible_announcements(
    db: Database, limit: int, until: str | None, now: datetime | None,
) -> list[dict[str, Any]]:
    """回看只展示当时可见的公告版本。不能让事后修订挤掉更早的可见公告。"""
    rows = db.get_announcements(limit=-1 if now else limit, until_date=until)
    if now is None:
        return rows
    visible = []
    for row in rows:
        # 日期精度的披露保守放到当天结束。有到达时间也不能早于发布。
        published = _parse_iso_bj(row.get("publish_date"))
        if published and published <= now and seen_by(row, now):
            item = dict(row)
            created = _parse_iso_bj(item.get("created_at"))
            if created and created > now:
                item["created_at"] = None
            visible.append(item)
            if len(visible) == limit:
                break
    return visible


def _recent_then_older(db: Database, recent: list[dict[str, Any]], cutoff: str) -> Iterator[dict[str, Any]]:
    """先复用趋势区，仍缺已核实副核时才向前分页，避免全量解码。"""
    yield from recent
    if not recent:
        return
    cursor = recent[-1]["trade_date"]
    while cursor > "0001-01-01":
        until = (date.fromisoformat(cursor) - timedelta(days=1)).isoformat()
        page = db.get_daily_logs(limit=64, end_date=min(cutoff, until))
        if not page:
            break
        yield from page
        cursor = page[-1]["trade_date"]


def compact_log(row: dict[str, Any]) -> dict[str, Any]:
    """仅供卡片使用，副核、逐腿明细与其他大对象由详情接口独立读取。"""
    def pick(obj: dict[str, Any], names: str) -> dict[str, Any]:
        return {name: obj[name] for name in names.split() if name in obj}

    card = pick(row, "trade_date data_stage hs300_pct nt_confidence total_net_flow_yi "
                     "nt_est_low_yi nt_est_mid_yi nt_est_high_yi verdict_code verdict_label "
                     "auto_summary user_note user_tags user_tags_list rotation_desc")
    meta = row.get("meta") or {}
    card_meta = pick(meta, "completeness_pct tail_badge")
    wave = meta.get("wave_regime") or (meta.get("direction_layer") or {}).get("wave_regime")
    if wave:
        card_meta["wave_regime"] = pick(wave, "regime_code regime_label regime_tone regime_days cum5_yi cum10_yi")
    card["meta"] = card_meta
    card["lamps"] = [pick(lamp, "name state value_text") for lamp in row.get("lamps") or []]
    card["group_flows"] = [
        pick(group, "group_name net_flow_yi nt_est_high_yi nt_est_low_yi nt_est_mid_yi")
        for group in row.get("group_flows") or []
    ]
    return card


def build_dashboard(
    db: Database, sync_service: SyncService, cfg: dict[str, Any], days: int, benchmark: str,
    flow_scope: str, td_norm: str | None, trade_date_invalid: bool, now_bj: datetime,
    as_of_day: str | None,
) -> dict[str, Any]:
    benchmarks_all = cfg.get("benchmarks", [])
    benchmarks_meta = [b for b in benchmarks_all if b.get("dashboard_visible", True)]
    bm_meta_map = {b["code"]: b for b in benchmarks_meta}
    if not bm_meta_map:
        raise HTTPException(503, detail="请在监控池配置中启用至少一个看板基准")
    if benchmark not in bm_meta_map:
        benchmark = "000300" if "000300" in bm_meta_map else next(iter(bm_meta_map))
    bm_info = bm_meta_map[benchmark]
    etfs_cfg = cfg.get("etfs", [])
    core_pool_count = sum(1 for e in etfs_cfg if e.get("huijin_core"))

    sel_group_id = bm_info.get("group")
    effective_scope = "ALL" if (flow_scope != "GROUP" or not sel_group_id or sel_group_id == "SOE") else "GROUP"

    trade_date_invalid = trade_date_invalid or bool(td_norm and as_of_day and td_norm > as_of_day)
    if trade_date_invalid:
        latest = None
    elif td_norm:
        latest = db.get_daily_log(td_norm)
    elif as_of_day:
        candidates = db.get_daily_logs(limit=1, end_date=as_of_day)
        latest = candidates[0] if candidates else None
    else:
        latest = db.get_latest_daily_log()
    as_of_date = latest["trade_date"] if latest else None
    cutoff_date = as_of_date or td_norm or as_of_day

    # 窗口统计只读标量，避免每次切日期都展开五年嵌套 JSON。
    cutoff = cutoff_date or "9999-12-31"
    with db.connect() as conn:
        dates = conn.execute(
            "SELECT trade_date FROM daily_logs WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT 1500",
            (as_of_day or "9999-12-31",),
        ).fetchall()
        available_dates = [r["trade_date"] for r in dates]
        rows = [] if trade_date_invalid else conn.execute(
            """SELECT total_net_flow_yi, nt_est_mid_yi, verdict_code, rotation_desc
                 FROM daily_logs WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT 1250""",
            (cutoff,),
        ).fetchall()
    chronological = [dict(row) for row in reversed(rows)]
    recent = [] if trade_date_invalid else db.get_daily_logs(limit=days, end_date=cutoff)
    trend_slice = reversed(recent)

    sel_bm_rows = {}
    if recent:
        with db.connect() as conn:
            bm_rows = conn.execute(
                "SELECT * FROM benchmark_daily WHERE code = ? AND trade_date BETWEEN ? AND ?",
                (benchmark, recent[-1]["trade_date"], recent[0]["trade_date"]),
            )
            sel_bm_rows = {r["trade_date"]: dict(r) for r in bm_rows}

    cum_flow = 0.0
    cum_nt_mid = 0.0
    missing_flow_days = 0
    trend: list[dict[str, Any]] = []
    for lg in trend_slice:
        d = lg["trade_date"]
        if effective_scope == "GROUP":
            g_match = next((g for g in (lg.get("group_flows") or []) if g.get("group_id") == sel_group_id), None)
            bar_flow = g_match.get("net_flow_yi") if g_match else None
            bar_nt_low = g_match.get("nt_est_low_yi") if g_match else None
            bar_nt_mid = g_match.get("nt_est_mid_yi") if g_match else None
            bar_nt_high = g_match.get("nt_est_high_yi") if g_match else None
        else:
            bar_flow = lg.get("total_net_flow_yi")
            bar_nt_low = lg.get("nt_est_low_yi")
            bar_nt_mid = lg.get("nt_est_mid_yi")
            bar_nt_high = lg.get("nt_est_high_yi")

        if bar_flow is None:
            missing_flow_days += 1
        else:
            cum_flow = round(cum_flow + bar_flow, 2)
        if bar_nt_mid is not None:
            cum_nt_mid = round(cum_nt_mid + bar_nt_mid, 2)

        bm_r = sel_bm_rows.get(d) or {}
        if as_of_day and not seen_by(bm_r, now_bj):
            bm_r = {}
        lg_meta = lg.get("meta") or {}
        trend.append(
            {
                "trade_date": d,
                "data_stage": lg["data_stage"],
                "total_net_flow_yi": bar_flow,
                "nt_est_low_yi": bar_nt_low,
                "nt_est_mid_yi": bar_nt_mid,
                "nt_est_high_yi": bar_nt_high,
                "cum_flow_yi": cum_flow,
                "cum_nt_mid_yi": cum_nt_mid,
                "benchmark_close": bm_r.get("close"),
                "benchmark_pct": bm_r.get("pct_chg"),
                "hs300_close": lg.get("hs300_close"),
                "hs300_pct": lg.get("hs300_pct"),
                "sh_index_close": lg.get("sh_index_close"),
                "sh_index_pct": lg.get("sh_index_pct"),
                "verdict_code": lg.get("verdict_code"),
                "verdict_label": lg.get("verdict_label"),
                "nt_confidence": lg.get("nt_confidence"),
                "evidence_tier": lg_meta.get("evidence_tier"),
                "wave_regime_code": (lg_meta.get("wave_regime") or {}).get("regime_code"),
            }
        )

    def _window_sum(n: int) -> dict[str, Any]:
        sub = [x for x in chronological[-n:] if x.get("total_net_flow_yi") is not None]
        return {
            "days": len(sub),
            "as_of_date": as_of_date,
            "net_flow_yi": round(sum(x["total_net_flow_yi"] for x in sub), 1),
            "nt_mid_yi": round(sum((x.get("nt_est_mid_yi") or 0.0) for x in sub), 1),
            "buy_days": sum(1 for x in sub if x.get("verdict_code") in ("STRONG_BUY", "MODERATE_BUY")),
            "sell_days": sum(1 for x in sub if x.get("verdict_code") in ("STRONG_SELL", "MODERATE_SELL")),
            "rotation_days": sum(
                1 for x in sub if x.get("verdict_code") == "ROTATION" or bool((x.get("rotation_desc") or "").strip())
            ),
            "conflict_days": sum(1 for x in sub if x.get("verdict_code") in ("CONFLICT", "UNCERTAIN")),
            "pullback_days": sum(1 for x in sub if x.get("verdict_code") == "WAVE_PULLBACK"),
            "candidate_days": sum(1 for x in sub if x.get("verdict_code") == "ANOMALY_NEW_CHANNEL"),
        }

    etf_details = db.get_etf_daily_by_date(latest["trade_date"]) if latest else []
    if as_of_day:
        etf_details = [r for r in etf_details if seen_by(r, now_bj)]
    if latest and etf_details:
        inv_by_code = db.get_inventory_by_date(latest["trade_date"])
        for r in etf_details:
            iv = inv_by_code.get(r["code"])
            if iv:
                r["h_est_yi"] = iv.get("h_est_yi")
                r["h_low_yi"] = iv.get("h_low_yi")
                r["h_high_yi"] = iv.get("h_high_yi")
                r["nt_dF_yi"] = iv.get("nt_dF_yi")
                r["nt_dF_low_yi"] = iv.get("nt_dF_low_yi")
                r["nt_dF_high_yi"] = iv.get("nt_dF_high_yi")
                r["anchor_status"] = iv.get("anchor_status")
                r["ctl_residual_pct"] = iv.get("ctl_residual_pct")

    latest_benchmarks = db.get_benchmarks_by_date(latest["trade_date"]) if latest else {}

    # 池外宽基异动雷达（仅观察，不计入国家队估算金额；严格截断至 cutoff_date）
    radar_raw = (
        []
        if trade_date_invalid
        else db.get_aux_events("OUT_OF_POOL_RADAR", until_date=cutoff_date, limit=-1 if as_of_day else 30)
    )
    radar_items: list[dict[str, Any]] = []
    radar_date: str | None = None
    if as_of_day:
        latest_benchmarks = {k: v for k, v in latest_benchmarks.items() if seen_by(v, now_bj)}
        radar_raw = [
            ev for ev in radar_raw
            if seen_by(ev, now_bj)
            and (pub := _parse_iso_bj(ev.get("published_at"))) is not None
            and pub <= now_bj and pub.date().isoformat() <= as_of_day
        ][:30]
    if radar_raw:
        radar_date = radar_raw[0].get("event_date") or radar_raw[0].get("published_at")
        for ev in radar_raw:
            ev_d = ev.get("event_date") or ev.get("published_at")
            if ev_d != radar_date:
                continue
            p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            d_sh_yi = p.get("share_delta_yi") if p.get("share_delta_yi") is not None else p.get("delta_shares_yi")
            rel_p = p.get("rel_change_pct") if p.get("rel_change_pct") is not None else p.get("rel_pct")
            radar_items.append(
                {
                    "trade_date": radar_date,
                    "code": ev.get("code"),
                    "name": p.get("name") or ev.get("code"),
                    "exchange": p.get("exchange") or ev.get("source") or "",
                    "delta_shares_yi": d_sh_yi,
                    "total_shares_yi": p.get("total_shares_yi"),
                    "rel_pct": rel_p,
                    "title": ev.get("title") or "",
                }
            )
    latest_meta = (latest or {}).get("meta") or {}
    active_official_events = latest_meta.get("official_events_active") or []
    scoped_official_events = (
        latest_meta.get("scoped_official_events")
        or (latest_meta.get("direction_layer") or {}).get("official_events_scoped")
        or []
    )
    cutover = db.get_provenance_cutover_date()
    frozen_ledger_map = _index_official_frozen_ledger(
        db.get_shadow_ledger_entries(end_date=cutoff, limit=None),
        as_of_bj=now_bj,
    )

    # 严格零前视检索 <= cutoff_date 的最近已定格副核观察（同时为当日降级预览提供前一日候选回滚锚）
    ready_hs300: dict[str, Any] | None = None
    ready_hs300_rob: dict[str, Any] | None = None
    ready_floorrob: dict[str, Any] | None = None
    ready_rb: dict[str, Any] | None = None
    prior_settled_hs300_before_latest: dict[str, Any] | None = None
    for lg in _recent_then_older(db, recent, cutoff):
        lg_d = str(lg.get("trade_date") or "")
        sc = _apply_live_freeze_clock(
            (lg.get("meta") or {}).get("sidecar_evidence"),
            now_bj,
            frozen_ledger_by_key=frozen_ledger_map, cutover_date=cutover, trade_date=lg_d,
        )
        if not isinstance(sc, dict):
            continue
        h_obj = sc.get("hs300_corroboration")
        if isinstance(h_obj, dict) and h_obj.get("strict_replay_state") in HS300_SETTLED_STATES:
            if ready_hs300 is None:
                ready_hs300 = h_obj
            if prior_settled_hs300_before_latest is None and (not as_of_date or lg_d < as_of_date):
                prior_settled_hs300_before_latest = h_obj
        if ready_hs300_rob is None:
            hr_obj = sc.get("hs300_corroboration_rob")
            if isinstance(hr_obj, dict) and hr_obj.get("strict_replay_state") in HS300_SETTLED_STATES:
                ready_hs300_rob = hr_obj
        if ready_floorrob is None:
            fl = sc.get("hs300_corroboration_floorrob")
            if isinstance(fl, dict) and fl.get("strict_replay_state") in HS300_SETTLED_STATES:
                ready_floorrob = fl
        if ready_rb is None:
            r_obj = sc.get("reduction_lower_bound")
            if isinstance(r_obj, dict) and r_obj.get("strict_replay_state") in REDUCTION_SETTLED_STATES:
                ready_rb = r_obj
        if (
            ready_hs300 is not None
            and ready_rb is not None
            and ready_hs300_rob is not None and ready_floorrob is not None
            and (prior_settled_hs300_before_latest is not None or not as_of_date)
        ):
            break

    sidecar_evidence = _apply_live_freeze_clock(
        latest_meta.get("sidecar_evidence"),
        now_bj,
        prior_settled_hs300=prior_settled_hs300_before_latest, cutover_date=cutover, trade_date=as_of_date,
        frozen_ledger_by_key=frozen_ledger_map,
    )
    # 统一顶层 sidecar_evidence 与嵌套 latest.meta.sidecar_evidence，彻底消除同请求内外口径分裂
    main_view = main_verdict_view(latest or {}, frozen_ledger_map)
    if isinstance(latest, dict):
        latest = {**latest, **main_view}
        meta_copy = dict(latest.get("meta") or {})
        if sidecar_evidence is not None:
            meta_copy["sidecar_evidence"] = sidecar_evidence
        latest["meta"] = meta_copy

    ready_dates = [
        str(x["trade_date"]) for x in (ready_hs300, ready_hs300_rob, ready_floorrob, ready_rb) if isinstance(x, dict) and x.get("trade_date")
    ]
    latest_ready_sidecar = (
        {
            "trade_date": max(ready_dates),
            "hs300_corroboration": ready_hs300,
            "hs300_corroboration_rob": ready_hs300_rob,
            "hs300_corroboration_floorrob": ready_floorrob,
            "reduction_lower_bound": ready_rb,
        }
        if ready_dates
        else None
    )

    return {
        **main_view,
        "latest": latest,
        "as_of_date": as_of_date,
        "latest_benchmarks": latest_benchmarks,
        "etf_details": etf_details,
        "trend": trend,
        "missing_flow_days": missing_flow_days,
        "benchmark_selected": bm_info,
        "benchmarks_meta": benchmarks_meta,
        "flow_scope": effective_scope,
        "available_dates": available_dates[:1500],
        "window_stats": {
            "d5": _window_sum(5),
            "d20": _window_sum(20),
            "d60": _window_sum(60),
            "d250": _window_sum(250),
            "d1250": _window_sum(1250),
        },
        "groups_meta": cfg.get("groups", []),
        "etf_total_count": len(etfs_cfg),
        "core_pool_count": core_pool_count,
        "out_of_pool_radar": {"trade_date": radar_date, "items": radar_items},
        "active_official_events": active_official_events,
        "scoped_official_events": scoped_official_events,
        "sidecar_evidence": sidecar_evidence,
        "latest_ready_sidecar": latest_ready_sidecar,
        "recent_announcements": (
            []
            if trade_date_invalid
            else visible_announcements(db, 5, cutoff_date, now_bj if as_of_day else None)
        ),
        "sync_status": ({"latest_trade_date": as_of_date, "historical_view": True}
                        if as_of_day else sync_service.get_status()),
    }
