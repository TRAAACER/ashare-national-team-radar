"""Layer 2 独立轻量方向引擎（严格因果 PIT）：
保持 Layer 1 V4_LOCKED 守恒库存核为一级净申赎归因基准不变，Layer 2 独立融合：
  1. 未截断对照残差 R_ff（识别与 Layer 1 反号的证据冲突 CONFLICT，支持精选对照池 + SZ50/SZ180/CYB 宽基风格基线 + 全指数同步暴增降权）
  2. 12 核跨标的同步脉冲（斩杀静默期孤立单标的套利误报）
  3. 5 / 20 交易日多尺度持续性
  4. 严格 PIT 1~5 交易日短窗官方已执行 ETF 事件（绝不永久固化）
  5. E >= 0.15 散户混战底线否决阀（绝不把原始 E 或 Δlog E 作正向身份加分！）
  6. 覆盖全部 w_prior < 5%（含 h0=0 与 0<r0<5%）的三阶段新通道旁路分支（保留单 ETF weak_cap=2.5x，并列输出保守旧锚与新通道候选估算）
  7. 五级国家队证据等级徽章（已官宣确认 / 证据冲突 / 新通道候选 / 锚老化降级 / 高证据核心）
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
from statistics import median
from typing import Any

EVIDENCE_TIERS: dict[str, dict[str, str]] = {
    "OFFICIAL_CONFIRMED": {
        "code": "OFFICIAL_CONFIRMED",
        "label": "已官宣确认",
        "tone": "official",
        "desc": "近 1~5 个交易日存在已执行的官方主体 ETF 事件，市场级活跃状态已获官方背书。",
    },
    "HIGH_EVIDENCE_CORE": {
        "code": "HIGH_EVIDENCE_CORE",
        "label": "高证据核心",
        "tone": "high",
        "desc": "实名锚点有效且 12 核同步脉冲与未截断对照残差一致，无散户混战或反号冲突。",
    },
    "NEW_CHANNEL_CANDIDATE": {
        "code": "NEW_CHANNEL_CANDIDATE",
        "label": "新通道候选",
        "tone": "candidate",
        "desc": "低基数/零实名（w_prior < 5%）精确指数出现 ≥2 家不同发行人同步放量冲击并叠加共振，并列输出新通道候选提示。",
    },
    "ANCHOR_AGED": {
        "code": "ANCHOR_AGED",
        "label": "锚老化降级",
        "tone": "aged",
        "desc": "已进入后实名结构锚期（STRUCT_ONLY）或实名底牌距今超 200 天，主体身份确定性降级，仅作结构上界参考。",
    },
    "CONFLICT": {
        "code": "CONFLICT",
        "label": "证据冲突",
        "tone": "conflict",
        "desc": "未截断对照残差反号、9 情景大额跨零、或触发 E < 0.15 散户混战否决阀，方向定性降级提示分歧。",
    },
}

# 宽基风格映射（供无纯净同指数对照的 SZ50 / SZ180 / CYB 叠加普通宽基风格基线）
INDEX_STYLE_MAP: dict[str, str] = {
    "000300": "large",
    "000016": "large",
    "000010": "large",
    "000905": "mid",
    "000852": "small",
    "399006": "growth",
    "000688": "growth",
    "000510": "broad",
}


def _is_finite(val: Any) -> bool:
    if val is None:
        return False
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False
    return not (math.isnan(f) or math.isinf(f))


def resolve_active_official_events(
    trade_date: str,
    dates_sorted: list[str],
    date_to_idx: dict[str, int],
    announcements: list[dict[str, Any]],
    window_trading_days: int = 5,
) -> list[dict[str, Any]]:
    """
    严格 PIT 短窗（1~5 交易日）激活查询：
      - 仅采纳 is_executed_etf == True 且 publish_date <= trade_date 的官方事件；
      - 交易日间隔 0 <= gap_td <= window_trading_days - 1（即披露当日及其后最多 4 个交易日），到期自动失效绝不永久固化。
    """
    cur_idx = date_to_idx.get(trade_date)
    if cur_idx is None or not announcements:
        return []
    win_start_idx = max(0, cur_idx - max(1, window_trading_days) + 1)
    win_start_date = dates_sorted[win_start_idx]
    # 兼容春节/国庆 7~10 天长假（5 个交易日跨春节最长 14~15 自然日，如 2024-02-06 -> 2024-02-20），同时拦截稀疏夹具跨半月断档（如 09-13 -> 09-30 的 17 天）
    max_cal_days = max(15, max(1, window_trading_days) * 2 + 5)
    try:
        dt_trade = datetime.strptime(trade_date[:10], "%Y-%m-%d")
    except Exception:
        dt_trade = None

    active: list[dict[str, Any]] = []
    for ev in announcements:
        if not ev.get("is_executed_etf"):
            continue
        pub_d = str(ev.get("publish_date") or "")[:10]
        if len(pub_d) != 10:
            continue
        if win_start_date <= pub_d <= trade_date:
            if dt_trade is not None:
                try:
                    cal_gap = (dt_trade - datetime.strptime(pub_d, "%Y-%m-%d")).days
                    if cal_gap < 0 or cal_gap > max_cal_days:
                        continue
                except Exception:
                    pass
            active.append(
                {
                    "ann_id": ev.get("ann_id", ""),
                    "publish_date": pub_d,
                    "entity": ev.get("matched_keyword") or ev.get("org_name") or "",
                    "title": ev.get("title") or "",
                    "action": ev.get("action") or "增持",
                    "asset_scope": ev.get("asset_scope") or "ETF",
                    "stage": ev.get("stage") or "已执行",
                    "target_indices": list(ev.get("target_indices") or []),
                    "source": ev.get("source") or "",
                }
            )
    return active


def detect_new_channel_candidates(
    *,
    day_rows: list[dict[str, Any]],
    pit_info: dict[str, dict[str, Any]],
    etf_map: dict[str, dict[str, Any]],
    active_official_events: list[dict[str, Any]],
    core_F_yi: float,
    core_cum5_yi: float,
    core_sync_buy: int,
    T_s: float,
    hs300_pos60_prev: float,
    clean_q_by_idx: dict[str, float | None],
) -> list[dict[str, Any]]:
    """
    覆盖全部 w_prior < 5%（含 h0=0 与 0<r0<5%）的三阶段新通道旁路分支：
      - Stage 1（跨发行人同步冲击）：同精确指数中 >= 2 家不同基金公司发行人同步出现显著净申购（单只 F >= 1.5亿 且 份额跳升 >= 1.5%）；
      - Stage 2（散户混战底线否决阀）：当真实成交额可得时，受冲击子池的流加权效率 E >= 0.15（杜绝纯散户对倒）；
      - Stage 3（官方事件或核心波段共振）：
          (a) 1~5 交易日短窗内存在针对该指数（或宽基全域）的已执行官方 ETF 增持事件；或
          (b) 12 核同步处于强护盘波段（核心单日 >= max(25, 0.8*T_s) 或 5日核心累计 >= max(60, 1.5*T_s)），
              且核心同步买 >= 4 只、前日 60 日位置 <= 50%、且子池 E >= 0.20（杜绝高位 A500 发行潮与 2022H2 误报）。
    保留单 ETF Layer 1 weak_cap=2.5x 不动，仅并列输出候选估算。
    """
    # 收集当前被已执行官方 ETF 事件覆盖的目标指数集合
    official_etf_buy_events = [e for e in active_official_events if e.get("action", "增持") == "增持"]
    official_indices: set[str] = set()
    _broad_all = ("000300", "000016", "000905", "000852", "399006", "000688", "000510")
    for ev in official_etf_buy_events:
        t_list = ev.get("target_indices") or []
        if t_list:
            for idx_c in t_list:
                official_indices.add(str(idx_c))
        else:
            ev_title = str(ev.get("title") or "")
            if not any(k in ev_title for k in ("央企", "港股", "红利")):
                official_indices.update(_broad_all)

    low_anchor_by_idx: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in day_rows:
        code = r["code"]
        if r.get("flow_status") not in ("ok", "split_adjusted"):
            continue
        D_yi = r.get("_D_yi")
        F_yi = r.get("_F_yi")
        S_prev = r.get("_S_prev_yi")
        if not (_is_finite(D_yi) and _is_finite(F_yi) and _is_finite(S_prev) and float(S_prev) > 0):
            continue
        pinfo = pit_info.get(code) or {}
        w_prior = float(pinfo.get("w_prior", 0.0))
        if w_prior >= 0.05:
            continue
        sp_adj = float(S_prev) * float(r.get("_a_t", 1.0)) if r.get("_is_split") else float(S_prev)
        if sp_adj <= 0:
            continue
        rel_d = float(D_yi) / sp_adj
        if float(F_yi) >= 1.5 and rel_d >= 0.015:
            meta = etf_map.get(code, {})
            low_anchor_by_idx[r["_exact_index"]].append(
                {
                    "code": code,
                    "name": meta.get("name", code),
                    "group_id": r.get("group_id") or meta.get("group", ""),
                    "issuer": meta.get("issuer") or code[:2],
                    "F_yi": float(F_yi),
                    "D_yi": float(D_yi),
                    "S_prev_adj": sp_adj,
                    "nav": float(r.get("_nav_eff") or r.get("nav") or r.get("close") or 1.0),
                    "rel_d": rel_d,
                    "amount": float(r.get("amount") or 0.0),
                    "amt_est": int(r.get("_amt_est") or 0),
                    "w_prior": w_prior,
                }
            )

    core_wave_active = (
        (core_F_yi >= max(25.0, 0.80 * T_s) or core_cum5_yi >= max(60.0, 1.50 * T_s))
        and core_sync_buy >= 4
        and hs300_pos60_prev <= 50.0
    )

    candidates: list[dict[str, Any]] = []
    for ex_idx, hits in low_anchor_by_idx.items():
        issuers = sorted({h["issuer"] for h in hits if h["issuer"]})
        # Stage 1: 同精确指数至少 2 家不同发行人同步冲击（绝不因单一 ETF 如 588000 误触发）
        if len(issuers) < 2:
            continue

        # Stage 2: 散户混战底线否决阀 E >= 0.15（仅真实成交额参与；缺失真实成交额时不作正向加分）
        real_hits = [h for h in hits if h["amt_est"] == 0 and h["amount"] > 0]
        if real_hits:
            eff_idx = sum(abs(h["F_yi"]) * 1e8 for h in real_hits) / sum(h["amount"] for h in real_hits)
            if eff_idx < 0.15:
                continue
        else:
            eff_idx = None

        # Stage 3: 官方已执行 ETF 事件 OR 低位 12 核同步护盘波段共振
        has_off = bool(ex_idx in official_indices)
        has_wave = bool(core_wave_active and (eff_idx is None or eff_idx >= 0.20))
        if not (has_off or has_wave):
            continue

        q_peer = clean_q_by_idx.get(ex_idx)
        q_base = max(0.0, float(q_peer)) if q_peer is not None else 0.0
        tot_flow = sum(h["F_yi"] for h in hits)
        est_nc_yi = 0.0
        for h in hits:
            excess_d = max(0.0, h["D_yi"] - q_base * h["S_prev_adj"])
            est_nc_yi += excess_d * h["nav"] * 0.55

        reason_parts = []
        if has_off:
            reason_parts.append("官宣ETF事件短窗")
        if has_wave:
            reason_parts.append("12核低位护盘波段共振")
        candidates.append(
            {
                "exact_index": ex_idx,
                "group_id": hits[0]["group_id"],
                "codes": sorted(h["code"] for h in hits),
                "issuers": issuers,
                "issuer_count": len(issuers),
                "raw_flow_yi": round(tot_flow, 1),
                "est_new_channel_yi": round(est_nc_yi, 1),
                "eff_E": round(eff_idx, 3) if eff_idx is not None else None,
                "trigger_reason": " + ".join(reason_parts),
            }
        )

    candidates.sort(key=lambda x: x["raw_flow_yi"], reverse=True)
    return candidates


def compute_untruncated_control_residual(
    *,
    day_rows: list[dict[str, Any]],
    inv_map: dict[str, dict[str, Any]],
    q_by_idx: dict[str, tuple[float | None, int, bool]],
    style_base_by_style: dict[str, float | None],
) -> dict[str, Any]:
    """
    计算未截断自由流通对照残差 R_ff（不截断到 [0, D]，允许反号以识别零售狂热日/套利日证据冲突 CONFLICT）：
      - 优先同精确指数纯净对照池 q_ctl（不采用 Layer 1 的 ±10% 截断）；
      - 对无纯净同指数对照（或仅 1 只单对照）的 SZ50 (000016) / SZ180 (000010) / CYB (399006)，叠加普通宽基风格基线 q_style；
      - 当全指数同步暴增（|q_ctl| >= 2.5% 且与高控盘标的同向暴冲）时降权对照（weight=0.5）并标注 whole_index_surge；
      - r_ff_pct 严格定义为规模加权自由流通残差率 R_ff_yi / AUM_eval * 100%，保证 r_ff_pct 与 r_ff_yi 数学符号恒一致；
        同时输出 raw_excess_pct = median(D/S - q_eff)*100% 供极高位暴涨日对照反超诊断。
    """
    r_ff_yi_total = 0.0
    aum_eval_total = 0.0
    raw_excess_buckets: dict[str, list[float]] = defaultdict(list)
    used_style_fallback = False
    whole_index_surge = False
    n_evaluated = 0

    for r in day_rows:
        code = r["code"]
        iv = inv_map.get(code)
        if not iv or r.get("flow_status") not in ("ok", "split_adjusted"):
            continue
        if (iv.get("w_prior") or 0.0) < 0.20 and (iv.get("_p_prev_for_ctl") or 0.0) < 0.20:
            continue
        D_yi = r.get("_D_yi")
        S_prev = r.get("_S_prev_yi")
        if not (_is_finite(D_yi) and _is_finite(S_prev) and float(S_prev) > 0):
            continue
        sp_adj = float(S_prev) * float(r.get("_a_t", 1.0)) if r.get("_is_split") else float(S_prev)
        if sp_adj <= 0:
            continue

        ex_idx = r["_exact_index"]
        q_c, n_c, idx_surge = q_by_idx.get(ex_idx, (None, 0, False))
        q_eff: float | None = q_c
        weight = 1.0
        if ex_idx in ("000016", "000010", "399006"):
            st_key = INDEX_STYLE_MAP.get(ex_idx)
            q_style = style_base_by_style.get(st_key) if st_key else None
            if q_eff is None and q_style is not None:
                q_eff = q_style
                weight = 0.60
                used_style_fallback = True
            elif q_eff is not None and n_c <= 1 and q_style is not None:
                q_eff = 0.5 * q_eff + 0.5 * q_style
                weight = 0.80
                used_style_fallback = True
        if q_eff is None:
            continue
        if idx_surge:
            whole_index_surge = True
            weight *= 0.50

        h_prev = max(0.0, float(iv.get("_p_prev_for_ctl") or 0.0) * sp_adj)
        nav = float(r.get("_nav_eff") or r.get("nav") or r.get("close") or 1.0)
        # 未截断自由流通超额流：R_ff = D - q_eff * (S_prev - H_prev)（允许反号！）
        r_ff_d = float(D_yi) - float(q_eff) * max(0.0, sp_adj - h_prev)
        r_ff_yi_total += r_ff_d * nav * weight
        aum_eval_total += sp_adj * nav * weight
        raw_ex_pct = (float(D_yi) / sp_adj - float(q_eff)) * 100.0
        raw_excess_buckets[ex_idx].append(raw_ex_pct)
        n_evaluated += 1

    if n_evaluated == 0 or aum_eval_total <= 0.0:
        return {
            "available": False,
            "r_ff_yi": None,
            "r_ff_pct": None,
            "raw_excess_pct": None,
            "n_indices": 0,
            "used_style_fallback": False,
            "whole_index_surge": False,
        }
    raw_idx_meds = [float(median(v)) for v in raw_excess_buckets.values() if v]
    r_ff_pct_val = round(r_ff_yi_total / aum_eval_total * 100.0, 3)
    return {
        "available": True,
        "r_ff_yi": round(r_ff_yi_total, 1),
        "r_ff_pct": r_ff_pct_val,
        "raw_excess_pct": round(float(median(raw_idx_meds)), 3) if raw_idx_meds else None,
        "n_indices": len(raw_idx_meds),
        "used_style_fallback": used_style_fallback,
        "whole_index_surge": whole_index_surge,
    }


def evaluate_direction_layer(
    *,
    trade_date: str,
    data_stage: str,
    verdict_code: str,
    F_center_raw: float | None,
    F_min_raw: float | None,
    F_max_raw: float | None,
    T_m: float,
    T_s: float,
    core_rows: list[dict[str, Any]],
    inv_map: dict[str, dict[str, Any]],
    r_ff_info: dict[str, Any],
    E_core: float | None,
    active_official_events: list[dict[str, Any]],
    new_channel_candidates: list[dict[str, Any]],
    rolling_history: list[float | None],
    direct_cap_active: bool,
    named_anchor_age_days: int | None,
    hs300_pos60_prev: float = 50.0,
    hs300_pct: float = 0.0,
) -> dict[str, Any]:
    """
    Layer 2 独立方向定性与五级国家队证据等级输出：
      - 绝不修改 Layer 1 保守估算金额；
      - 绝不把原始 E 或 Δlog E 作为正向身份加分，仅使用 E < 0.15 散户混战底线否决阀；
      - 输出三维呈现维度 ② 所需的 evidence_tier、evidence_badge、direction_code、direction_label、
        conflict_reasons、core_sync、multiscale、new_channel_summary。
    """
    # 1. 12 核跨标的同步脉冲
    core_sync_buy = 0
    core_sync_sell = 0
    core_F_yi = 0.0
    for r in core_rows:
        iv = inv_map.get(r["code"])
        if not iv or r.get("_F_yi") is None:
            continue
        df_v = float(iv.get("_center_dF_raw", 0.0))
        core_F_yi += df_v
        if df_v >= 1.0 or float(r["_F_yi"]) >= 2.0:
            core_sync_buy += 1
        elif df_v <= -1.0 or float(r["_F_yi"]) <= -2.0:
            core_sync_sell += 1

    # 2. 5/20 交易日多尺度持续性（严格按最近 5 / 20 个交易日槽位）
    win5 = [x for x in rolling_history[-5:] if x is not None]
    win20 = [x for x in rolling_history[-20:] if x is not None]
    cum5 = round(sum(win5), 1)
    cum20 = round(sum(win20), 1)
    buy_days_5 = sum(1 for x in win5 if x >= 0.45 * T_m)
    sell_days_5 = sum(1 for x in win5 if x <= -0.45 * T_m)
    buy_days_20 = sum(1 for x in win20 if x >= 0.45 * T_m)
    sell_days_20 = sum(1 for x in win20 if x <= -0.45 * T_m)

    # 3. 冲突检测（未截断自由流通 R_ff 反号 / 极高位暴涨狂热对照反超 / 9 情景大额跨零 / E < 0.15 散户混战底线否决阀）
    conflict_reasons: list[str] = []
    r_ff_pct = r_ff_info.get("r_ff_pct")
    r_ff_yi = r_ff_info.get("r_ff_yi")
    raw_excess_pct = r_ff_info.get("raw_excess_pct")
    retail_churn_veto = False
    r_ff_sign_conflict = False
    weak_core_sync = False

    if data_stage == "VERIFIED" and F_center_raw is not None:
        if verdict_code == "UNCERTAIN":
            conflict_reasons.append("9情景大额跨零分歧")
        if abs(F_center_raw) >= T_m:
            # 散户混战底线否决阀（仅否决，绝不加分！）
            if E_core is not None and E_core < 0.15:
                retail_churn_veto = True
                conflict_reasons.append(f"核心一级效率 E={E_core*100:.1f}% < 15%（触发散户混战否决阀）")
            # 规则 1：严格同口径自由流通残差 R_ff 反号检测（如 2024-10-08 R_ff=-201.9亿 / -1.18% 与正向估算反号）
            if r_ff_pct is not None:
                if r_ff_yi is not None:
                    if F_center_raw >= T_m and r_ff_pct <= -0.35 and r_ff_yi <= -0.30 * T_m:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(
                            f"未截断对照残差反号 (R_ff={r_ff_pct:+.2f}%, {r_ff_yi:+.1f}亿)"
                        )
                    elif F_center_raw <= -T_m and r_ff_pct >= 0.35 and r_ff_yi >= 0.30 * T_m:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(
                            f"未截断对照残差反号 (R_ff={r_ff_pct:+.2f}%, {r_ff_yi:+.1f}亿)"
                        )
                else:
                    if F_center_raw >= T_m and r_ff_pct <= -0.50:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(f"未截断对照残差反号 (R_ff={r_ff_pct:+.2f}%)")
                    elif F_center_raw <= -T_m and r_ff_pct >= 0.50:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(f"未截断对照残差反号 (R_ff={r_ff_pct:+.2f}%)")
            # 规则 2：极高位暴涨日全市场申购狂热且对照组增幅显著反超核心高控盘池（如 2024-09-30 +8.48% 狂热日），绝不误伤低位护盘
            if (
                not r_ff_sign_conflict
                and F_center_raw >= T_s
                and r_ff_info.get("whole_index_surge")
                and raw_excess_pct is not None
                and raw_excess_pct <= -1.0
                and (hs300_pos60_prev >= 85.0 or hs300_pct >= 3.0)
            ):
                r_ff_sign_conflict = True
                conflict_reasons.append(
                    f"极高位暴涨日全指数申购狂热且对照反超 (原超额 {raw_excess_pct:+.2f}%)"
                )
            # 12 核跨标的同步脉冲不足（如仅 1~2 只孤立套利）
            dom_sync = core_sync_buy if F_center_raw > 0 else core_sync_sell
            if dom_sync <= 2 and abs(F_center_raw) < 2.0 * T_s:
                weak_core_sync = True

    # 4. 五级国家队证据等级判定（严格优先级）
    has_official = len(active_official_events) > 0
    has_new_channel = len(new_channel_candidates) > 0
    anchor_aged = bool(direct_cap_active or (named_anchor_age_days is not None and named_anchor_age_days > 200))

    if has_official:
        ev_code = "OFFICIAL_CONFIRMED"
    elif conflict_reasons:
        ev_code = "CONFLICT"
    elif has_new_channel:
        ev_code = "NEW_CHANNEL_CANDIDATE"
    elif anchor_aged:
        ev_code = "ANCHOR_AGED"
    else:
        ev_code = "HIGH_EVIDENCE_CORE"

    ev_badge = dict(EVIDENCE_TIERS[ev_code])

    # 5. Layer 2 方向定性（与 Layer 1 互补，新增 ANOMALY_NEW_CHANNEL 提示）
    nc_total_est_yi = round(sum(c["est_new_channel_yi"] for c in new_channel_candidates), 1)
    nc_total_raw_yi = round(sum(c["raw_flow_yi"] for c in new_channel_candidates), 1)

    if data_stage != "VERIFIED":
        dir_code = verdict_code
        dir_label = "待沪深官方份额核实"
    elif has_new_channel and verdict_code in ("QUIET", "MODERATE_BUY"):
        dir_code = "ANOMALY_NEW_CHANNEL"
        dir_label = "低基数新通道异动候选"
    elif conflict_reasons and not has_official:
        dir_code = "CONFLICT"
        dir_label = "证据冲突 · 谨慎采信单边方向"
    elif weak_core_sync and verdict_code in ("MODERATE_BUY", "MODERATE_SELL") and not has_official:
        dir_code = "ISOLATED_FLOW"
        dir_label = "局部标的申赎 · 12核未同步共振"
    else:
        dir_code = verdict_code
        label_map = {
            "STRONG_BUY": "强护盘/增持信号" if not has_official else "官宣背书 · 强增持信号",
            "MODERATE_BUY": "温和净买入信号",
            "STRONG_SELL": "显著净流出/降温信号",
            "MODERATE_SELL": "温和净流出信号",
            "ROTATION": "跨宽基资金分化/疑似调仓",
            "UNCERTAIN": "情景跨零分歧 · 待观察",
            "QUIET": "未见显著可识别信号",
        }
        dir_label = label_map.get(verdict_code, "未见显著可识别信号")

    return {
        "evidence_tier": ev_code,
        "evidence_badge": ev_badge,
        "direction_code": dir_code,
        "direction_label": dir_label,
        "conflict_reasons": conflict_reasons,
        "retail_churn_veto": retail_churn_veto,
        "r_ff_sign_conflict": r_ff_sign_conflict,
        "weak_core_sync": weak_core_sync,
        "r_ff": r_ff_info,
        "core_sync": {
            "buy_count": core_sync_buy,
            "sell_count": core_sync_sell,
            "core_F_yi": round(core_F_yi, 1),
        },
        "multiscale": {
            "cum5_yi": cum5,
            "cum20_yi": cum20,
            "buy_days_5": buy_days_5,
            "sell_days_5": sell_days_5,
            "buy_days_20": buy_days_20,
            "sell_days_20": sell_days_20,
        },
        "official_events_active": active_official_events,
        "new_channel_candidates": new_channel_candidates,
        "new_channel_est_yi": nc_total_est_yi,
        "new_channel_raw_yi": nc_total_raw_yi,
        "has_new_channel_anomaly": has_new_channel,
    }
