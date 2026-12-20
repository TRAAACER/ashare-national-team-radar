"""持仓看板的披露时点筛选与汇总，仅作只读显示。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from src.api_freeze import _parse_iso_bj, seen_by
from src.db import Database
from src.sidecar_evidence import _CalendarAdapter, _pit_available_date, compute_reduction_bound_post_review


logger = logging.getLogger(__name__)


def _visible_reports(
    rows: list[dict[str, Any]], now_bj: datetime, cal: _CalendarAdapter,
) -> list[dict[str, Any]]:
    """先按可用时点过滤，再逐代码取最新期，防止新报告遮住当时可见的旧报告。"""
    day = now_bj.date().isoformat()
    result = []
    for row in rows:
        if (row.get("report_date") or row.get("event_date") or "") > day or not seen_by(row, now_bj):
            continue
        pub = _parse_iso_bj(row.get("published_at"))
        avail = _pit_available_date(row.get("published_at"), cal)
        if not pub or pub > now_bj or not avail or avail > day:
            continue
        visible = dict(row)
        for key in ("updated_at", "fetched_at"):
            stamp = _parse_iso_bj(row.get(key))
            if stamp and stamp > now_bj:
                visible[key] = None
        result.append(visible)
    return result


def _latest_per_code(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        code = row["code"]
        if code not in result or row["report_date"] > result[code]["report_date"]:
            result[code] = row
    return result


def build_holdings(
    db: Database, cfg: dict[str, Any], etf_cfg_map: dict[str, Any],
    now_bj: datetime, cutoff: str | None,
) -> dict[str, Any]:
    etfs_cfg = cfg.get("etfs", [])

    if cutoff:
        logs = db.get_daily_logs(limit=1, end_date=cutoff)
        latest_log = logs[0] if logs else None
    else:
        latest_log = db.get_latest_daily_log()
    latest_etf_rows = db.get_etf_daily_by_date(latest_log["trade_date"]) if latest_log else []
    latest_px_map: dict[str, float] = {}
    latest_sh_map: dict[str, float] = {}
    for r in latest_etf_rows:
        if cutoff and not seen_by(r, now_bj):
            continue
        px = r.get("nav") or r.get("close")
        if px and float(px) > 0:
            latest_px_map[r["code"]] = float(px)
        if r.get("total_shares") and float(r["total_shares"]) > 0:
            latest_sh_map[r["code"]] = float(r["total_shares"]) / 1e8

    raw_all = db.get_all_holdings_raw()
    structs = db.get_all_holder_structure()
    gross = db.get_all_gross_flows()
    feeder_quarterly = db.get_aux_events("FEEDER_QUARTERLY", until_date=cutoff, limit=-1)
    northbound_quarterly = db.get_aux_events("NORTHBOUND_QUARTERLY", until_date=cutoff, limit=-1)
    events = db.get_aux_events("REPORT_PUB", until_date=cutoff, limit=-1)

    # 兼容旧库未迁移时回退读取 etf_holdings
    if not raw_all:
        legacy_latest = db.get_all_holdings() if cutoff else db.get_latest_holdings()
        raw_all = [
            {
                "code": r["code"],
                "etf_name": r.get("etf_name", r["code"]),
                "report_date": r["report_date"],
                "holder_rank": idx + 1,
                "holder_name": r["holder_name"],
                "holder_type": "",
                "hold_shares": r.get("hold_shares"),
                "hold_ratio": r.get("hold_ratio"),
                "entity_tier": "A_HUIJIN" if ("汇金" in (r.get("entity_label") or "")) else ("B_POLICY" if r.get("entity_label") else ""),
                "entity_label": r.get("entity_label") or "",
                "published_at": r.get("published_at") or "",
                "fetched_at": r.get("updated_at") or "",
            }
            for idx, r in enumerate(legacy_latest)
        ]

    if cutoff:
        cal = _CalendarAdapter()
        raw_all = _visible_reports(raw_all, now_bj, cal)
        structs = _visible_reports(structs, now_bj, cal)
        gross = _visible_reports(gross, now_bj, cal)
        feeder_quarterly = _visible_reports(feeder_quarterly, now_bj, cal)
        northbound_quarterly = _visible_reports(northbound_quarterly, now_bj, cal)
        events = _visible_reports(events, now_bj, cal)
        inv_latest = db.get_inventory_by_date(latest_log["trade_date"]) if latest_log else {}
    else:
        inv_latest = db.get_latest_inventory_by_code()

    named_by_code = _latest_per_code(raw_all)
    raw_latest = [
        r for r in raw_all if r["report_date"] == named_by_code[r["code"]]["report_date"]
    ]
    raw_latest.sort(key=lambda r: (r["code"], r.get("holder_rank") or 0))
    struct_latest = _latest_per_code(structs)
    gross_flows_latest = _latest_per_code([
        g for g in gross if g.get("period_creation_yi") is not None and g.get("period_redemption_yi") is not None
    ])

    all_periods = sorted({r["report_date"] for r in raw_all}, reverse=True)
    report_dates = sorted({r["report_date"] for r in raw_latest}, reverse=True)
    fetched_dates = sorted({r.get("fetched_at") or "" for r in raw_latest if r.get("fetched_at")}, reverse=True)
    latest_rd = report_dates[0] if report_dates else None
    struct_rds = sorted({s["report_date"] for s in struct_latest.values()}, reverse=True)
    latest_struct_rd = struct_rds[0] if struct_rds else None

    # 双时钟：独立追踪实名 Top-10 锚龄与 cyrjg 结构锚龄（绝不混用单一时钟掩盖实名过期；严格对齐 as_of）
    as_of_naive = now_bj.replace(tzinfo=None)

    def _calc_age_days(rd_str: str | None) -> int | None:
        if not rd_str:
            return None
        try:
            return max(0, (as_of_naive - datetime.strptime(rd_str, "%Y-%m-%d")).days)
        except Exception:
            return None

    named_anchor_age_days = _calc_age_days(latest_rd)
    struct_anchor_age_days = _calc_age_days(latest_struct_rd)
    anchor_age_days = named_anchor_age_days if named_anchor_age_days is not None else struct_anchor_age_days

    cand_precise_label = "北京诚旸投资（诚通旗下平台·私募产品资金权属待核）"

    def _norm_cand_label(lbl: str | None) -> str:
        s = str(lbl or "").strip()
        if not s or s == "北京诚旸投资(观察)":
            return cand_precise_label
        return s

    tier_labels = {
        "A_HUIJIN": "汇金主力",
        "B_POLICY": "政策国家队",
        "B_CANDIDATE": "观察候选 · 北京诚旸",
        "C_LONGTERM": "社保/养老长线",
    }

    entity_codes: dict[str, set[str]] = {}
    by_entity: dict[str, dict[str, Any]] = {}
    by_etf: dict[str, dict[str, Any]] = {}
    candidate_holders: list[dict[str, Any]] = []
    longterm_holders: list[dict[str, Any]] = []
    tier_val_sum: dict[str, float] = {"A_HUIJIN": 0.0, "B_POLICY": 0.0, "B_CANDIDATE": 0.0, "C_LONGTERM": 0.0}
    total_est_yi = 0.0

    # 按 ETF 整理最新一期全量前十大行
    raw_by_code: dict[str, list[dict[str, Any]]] = {}
    for r in raw_latest:
        raw_by_code.setdefault(r["code"], []).append(r)

    for r in raw_latest:
        tier = str(r.get("entity_tier") or "")
        if tier not in tier_labels:
            continue
        code = r["code"]
        sh = float(r["hold_shares"]) if r.get("hold_shares") is not None else 0.0
        px = latest_px_map.get(code, 0.0)
        est_val = round(sh * px / 1e8, 2) if (sh > 0 and px > 0) else 0.0
        item_out = {
            **r,
            "est_value_yi": est_val,
            "entity_category": tier_labels.get(tier, tier),
        }
        if tier in tier_val_sum:
            tier_val_sum[tier] = round(tier_val_sum[tier] + est_val, 2)

        if tier == "B_CANDIDATE":
            item_out["entity_label"] = _norm_cand_label(item_out.get("entity_label"))
            candidate_holders.append(item_out)
            continue
        if tier == "C_LONGTERM":
            longterm_holders.append(item_out)
            continue

        # 仅 Tier A + Tier B 计入主估算国家队实名汇总
        total_est_yi += est_val
        el = r.get("entity_label") or tier_labels.get(tier, tier)
        ent = by_entity.setdefault(
            el,
            {
                "entity_label": el,
                "entity_tier": tier,
                "entity_category": tier_labels.get(tier, ""),
                "etf_count": 0,
                "est_value_yi": 0.0,
            },
        )
        entity_codes.setdefault(el, set()).add(code)
        ent["etf_count"] = len(entity_codes[el])
        ent["est_value_yi"] = round(ent["est_value_yi"] + est_val, 2)

        ef = by_etf.setdefault(
            code,
            {
                "code": code,
                "etf_name": r.get("etf_name") or etf_cfg_map.get(code, {}).get("name", code),
                "report_date": r["report_date"],
                "nt_ratio_sum": 0.0,
                "nt_value_yi": 0.0,
                "holders": [],
            },
        )
        ef["nt_ratio_sum"] = round(ef["nt_ratio_sum"] + float(r.get("hold_ratio") or 0.0), 2)
        ef["nt_value_yi"] = round(ef["nt_value_yi"] + est_val, 2)
        ef["holders"].append(item_out)

    # 构建 31 只宽基 ETF 完整双锚底牌 + 实时库存视图
    dual_anchor_etfs: list[dict[str, Any]] = []
    for e in etfs_cfg:
        code = e["code"]
        r_list = raw_by_code.get(code, [])
        named_rd = r_list[0]["report_date"] if r_list else None
        ab_rows = [x for x in r_list if x.get("entity_tier") in ("A_HUIJIN", "B_POLICY")]
        cand_rows = [x for x in r_list if x.get("entity_tier") == "B_CANDIDATE"]
        c_rows = [x for x in r_list if x.get("entity_tier") == "C_LONGTERM"]
        px = latest_px_map.get(code, 0.0)
        ab_ratio = round(sum(float(x.get("hold_ratio") or 0.0) for x in ab_rows), 2)
        ab_sh_yi = round(sum(float(x.get("hold_shares") or 0.0) for x in ab_rows) / 1e8, 2)
        ab_val_yi = round(ab_sh_yi * px, 2) if px > 0 else 0.0

        st = struct_latest.get(code)
        iv = inv_latest.get(code)
        gf = gross_flows_latest.get(code)
        dual_anchor_etfs.append(
            {
                "code": code,
                "etf_name": e["name"],
                "group_id": e["group"],
                "huijin_core": bool(e.get("huijin_core")),
                "named_report_date": named_rd,
                "nt_ab_ratio": ab_ratio,
                "nt_ab_shares_yi": ab_sh_yi,
                "nt_ab_value_yi": ab_val_yi,
                "holders_ab": [
                    {
                        "entity_tier": x.get("entity_tier"),
                        "entity_label": x.get("entity_label"),
                        "holder_name": x.get("holder_name"),
                        "hold_ratio": x.get("hold_ratio"),
                        "hold_shares_yi": round(float(x["hold_shares"]) / 1e8, 2) if x.get("hold_shares") else None,
                    }
                    for x in ab_rows
                ],
                "holders_candidate": [
                    {
                        "entity_tier": "B_CANDIDATE",
                        "entity_label": _norm_cand_label(x.get("entity_label")),
                        "holder_name": x.get("holder_name"),
                        "hold_ratio": x.get("hold_ratio"),
                        "hold_shares_yi": round(float(x["hold_shares"]) / 1e8, 2) if x.get("hold_shares") else None,
                    }
                    for x in cand_rows
                ],
                "holders_longterm": [
                    {
                        "entity_tier": "C_LONGTERM",
                        "entity_label": x.get("entity_label") or "社保/基本养老",
                        "holder_name": x.get("holder_name"),
                        "hold_ratio": x.get("hold_ratio"),
                    }
                    for x in c_rows
                ],
                "struct_report_date": st["report_date"] if st else None,
                "inst_pct": st.get("inst_pct") if st else None,
                "indiv_pct": st.get("indiv_pct") if st else None,
                "internal_pct": st.get("internal_pct") if st else None,
                "inst_includes_internal": st.get("inst_includes_internal") if st else None,
                "wide_inst_yi": round(float(st["wide_inst_shares"]) / 1e8, 2) if (st and st.get("wide_inst_shares") is not None) else None,
                "direct_inst_yi": round(float(st["direct_inst_shares"]) / 1e8, 2) if (st and st.get("direct_inst_shares") is not None) else None,
                "reconciled_ok": st.get("reconciled_ok") if st else None,
                "inv_date": iv.get("trade_date") if iv else None,
                "anchor_status": iv.get("anchor_status") if iv else None,
                "w_prior": iv.get("w_prior") if iv else None,
                "h_est_yi": round(float(iv["h_est_yi"]), 2) if (iv and iv.get("h_est_yi") is not None) else None,
                "h_low_yi": round(float(iv["h_low_yi"]), 2) if (iv and iv.get("h_low_yi") is not None) else None,
                "h_high_yi": round(float(iv["h_high_yi"]), 2) if (iv and iv.get("h_high_yi") is not None) else None,
                "total_shares_yi": round(latest_sh_map[code], 2) if code in latest_sh_map else None,
                "gross_flow_period": gf.get("report_date") if gf else None,
                "gross_purchase_yi": gf.get("period_creation_yi") if gf else None,
                "gross_redemption_yi": gf.get("period_redemption_yi") if gf else None,
                "gross_offset_kc": gf.get("offset_ratio") if gf else None,
                "gross_reconciled_ok": gf.get("reconciled_ok") if gf else None,
            }
        )
    dual_anchor_etfs.sort(
        key=lambda x: (
            -(x["h_est_yi"] or 0.0),
            -(x["nt_ab_value_yi"] or 0.0),
            x["code"],
        )
    )

    # 汇总最新同一季报期的总申赎、跨期抵消率 min(C,R)/max(C,R) 以及真实日频抵消率 K_c = C - Σmax(D_t, 0)
    gf_latest_period = max((g["report_date"] for g in gross_flows_latest.values()), default=None)
    gf_same_period = [
        g for g in gross_flows_latest.values() if gf_latest_period and g.get("report_date") == gf_latest_period
    ]
    gf_vals = [g for g in gf_same_period if g.get("offset_ratio") is not None]
    gf_tot_buy = round(sum(float(g.get("period_creation_yi") or 0.0) for g in gf_same_period), 1)
    gf_tot_red = round(sum(float(g.get("period_redemption_yi") or 0.0) for g in gf_same_period), 1)
    gf_tot_k = round(min(gf_tot_buy, gf_tot_red), 1)
    gf_tot_c = round(max(gf_tot_buy, gf_tot_red), 1)
    gf_agg_kc = round(gf_tot_k / gf_tot_c, 4) if gf_tot_c > 0 else None

    # 精确计算季内日频抵消率 K_c / C = (C - Σmax(D_t, 0)) / C（仅统计季内无折算且连续完备 ETF）
    daily_offset_by_code: dict[str, tuple[float, float]] = {}
    # 已于稍后修订的记录不能进入历史 K_c 或事后披露核算。K_c 若遇缺口整只跳过，
    # 避免只删掉一笔正申购、低估季内正流量。两处共用同一份时点数据。
    daily_rows = db.get_all_etf_daily(end_date=cutoff)
    unavailable: set[tuple[str, str]] = set()
    if cutoff:
        unavailable = {
            (r["code"], r["trade_date"]) for r in daily_rows if not seen_by(r, now_bj)
        }
        daily_rows = [r for r in daily_rows if (r["code"], r["trade_date"]) not in unavailable]
    if gf_latest_period and len(gf_latest_period) == 10:
        yr_s, mm_s = gf_latest_period[:4], gf_latest_period[5:7]
        q_start_mm = {"03": "01", "06": "04", "09": "07", "12": "10"}.get(mm_s)
        if q_start_mm:
            q_start_d = f"{yr_s}-{q_start_mm}-01"
            hidden_codes = {code for code, day in unavailable if q_start_d <= day <= gf_latest_period}
            q_rows = (
                r for r in daily_rows
                if q_start_d <= r["trade_date"] <= gf_latest_period and r["code"] not in hidden_codes
            )
            q_by_code: dict[str, list[dict[str, Any]]] = {}
            for qr in q_rows:
                q_by_code.setdefault(qr["code"], []).append(qr)
            for g in gf_same_period:
                c_code = g["code"]
                c_yi = float(g.get("period_creation_yi") or 0.0)
                c_rows = q_by_code.get(c_code) or []
                if c_yi <= 0 or len(c_rows) < 40:
                    continue
                if any(r.get("flow_status") != "ok" or r.get("share_delta") is None for r in c_rows):
                    continue
                sum_pos_d_yi = sum(max(0.0, float(r["share_delta"]) / 1e8) for r in c_rows)
                k_c_yi = max(0.0, min(c_yi, c_yi - sum_pos_d_yi))
                daily_offset_by_code[c_code] = (round(k_c_yi, 2), round(k_c_yi / c_yi, 4))

    for item in dual_anchor_etfs:
        do_val = daily_offset_by_code.get(item["code"])
        item["daily_offset_k_yi"] = do_val[0] if do_val else None
        item["daily_offset_kc"] = do_val[1] if do_val else None

    if daily_offset_by_code:
        tot_k_daily = sum(v[0] for v in daily_offset_by_code.values())
        tot_c_daily = sum(
            float(g.get("period_creation_yi") or 0.0)
            for g in gf_same_period
            if g["code"] in daily_offset_by_code
        )
        agg_daily_kc = round(tot_k_daily / tot_c_daily, 4) if tot_c_daily > 0 else None
    else:
        agg_daily_kc = None

    # B2 披露后季末总量、中报非个人宽上界与直接机构上界（database_guard）事后复核 + A7 2026H1 披露制度变更说明
    review_error = None
    try:
        reduction_bound_review = compute_reduction_bound_post_review(
            etf_daily_rows=daily_rows,
            holdings_raw_rows=raw_all,
            gross_flows_rows=gross,
            holder_structure_rows=structs,
            report_pub_events=events,
            feeder_quarterly_rows=feeder_quarterly,
            northbound_rows=northbound_quarterly,
            etf_meta=etf_cfg_map,
            asof=now_bj,
            provenance_cutover_date=db.get_provenance_cutover_date(),
        )
    except Exception:
        logger.exception("B2 持仓事后复核失败")
        review_error = "持仓事后复核计算失败，请检查数据与运行日志"
        reduction_bound_review = []

    core_codes_h = {e["code"] for e in etfs_cfg if e.get("huijin_core")}
    target_struct_rd = latest_struct_rd if (latest_struct_rd and latest_struct_rd >= "2026-06-30") else ""
    core_struct_cur = sum(
        1
        for cc in core_codes_h
        if target_struct_rd and str((struct_latest.get(cc) or {}).get("report_date") or "") >= target_struct_rd
    )
    core_named_cur = sum(
        1
        for cc in core_codes_h
        if target_struct_rd and any(str(r.get("report_date") or "") >= target_struct_rd for r in raw_by_code.get(cc, []))
    )
    regime_active = bool(
        target_struct_rd
        and core_codes_h
        and core_struct_cur == len(core_codes_h)
        and core_named_cur == 0
    )
    disclosure_regime_note = {
        "active": regime_active,
        "code": "NAMED_TOP10_DISCLOSURE_REGIME" if regime_active else "",
        "named_anchor_report_date": latest_rd,
        "struct_anchor_report_date": latest_struct_rd,
        "title": (
            f"{latest_struct_rd} 公开定期报告未披露实名前十大（已启用双锚守恒与跨期减持下界约束）"
            if regime_active
            else ""
        ),
        "detail": (
            f"实名持仓继续锚定 {latest_rd or '2025-12-31'}，结合 {latest_struct_rd} 机构持仓结构上界与跨期减持下界联合约束，不将未披露前十解释为零持仓。"
            if regime_active
            else ""
        ),
    }

    return {
        "latest_report_date": latest_rd,
        "latest_struct_report_date": latest_struct_rd,
        "struct_covered_etfs": len(struct_latest),
        "last_fetched_at": fetched_dates[0] if fetched_dates else None,
        "anchor_age_days": anchor_age_days,
        "named_anchor_report_date": latest_rd,
        "named_anchor_age_days": named_anchor_age_days,
        "struct_anchor_report_date": latest_struct_rd,
        "struct_anchor_age_days": struct_anchor_age_days,
        "period_count": len(all_periods),
        "available_periods": all_periods,
        "total_nt_value_yi": round(total_est_yi, 2),
        "covered_etfs": len(by_etf),
        "by_tier_summary": tier_val_sum,
        "by_entity": sorted(by_entity.values(), key=lambda x: x["est_value_yi"], reverse=True),
        "by_etf": sorted(by_etf.values(), key=lambda x: x["nt_value_yi"], reverse=True),
        "candidate_holders": sorted(candidate_holders, key=lambda x: float(x.get("hold_ratio") or 0.0), reverse=True),
        "longterm_holders": sorted(longterm_holders, key=lambda x: float(x.get("hold_ratio") or 0.0), reverse=True),
        "dual_anchor_etfs": dual_anchor_etfs,
        "gross_flows_summary": {
            "latest_period": gf_latest_period,
            "covered_etfs": len(gf_same_period),
            "total_purchase_yi": gf_tot_buy,
            "total_redemption_yi": gf_tot_red,
            "aggregate_offset_kc": gf_agg_kc,
            "valid_kc_count": len(gf_vals),
            "aggregate_daily_offset_kc": agg_daily_kc,
            "daily_offset_valid_etfs": len(daily_offset_by_code),
        },
        "feeder_quarterly": feeder_quarterly,
        "reduction_bound_review": reduction_bound_review,
        "disclosure_regime_note": disclosure_regime_note,
        "reduction_bound_review_error": review_error,
        "weight_overrides": (
            {c: round(min(0.98, e["nt_ratio_sum"] / 100.0), 4)
             for c, e in by_etf.items() if e["nt_ratio_sum"] > 0}
            if cutoff else db.get_nt_weight_overrides()
        ),
    }
