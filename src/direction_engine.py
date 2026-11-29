"""Layer 2 独立轻量方向引擎与统一终判决策契约（严格因果 PIT）：
保持 Layer 1 V4_LOCKED 守恒库存核为一级净申赎归因基准不变，Layer 2 独立融合并输出唯一终判 `decision`：
  1. 未截断对照残差 R_ff（识别与 Layer 1 反号的证据冲突 CONFLICT，支持精选对照池 + SZ50/SZ180/CYB 宽基风格基线 + 全指数同步暴增降权）
  2. 12 核跨标的/跨宽基组去重同步脉冲（斩杀静默期孤立单标的与单指数套利误报）
  3. 5 / 20 交易日多尺度持续性（含 R_ff 5 日滚动持续性）
  4. 严格 PIT 1~5 交易日短窗官方已执行 ETF 事件（须同时通过方向一致 + 市场/指数范围匹配，且绝不盖过 CONFLICT）
  5. E >= 0.15 散户混战底线否决阀（绝不把原始 E 或 Δlog E 作正向身份加分！无真实成交额不得绕过效率门槛）
  6. 覆盖全部 w_prior < 5%（含 h0=0 与 0<r0<5%）的三阶段新通道旁路分支（保留单 ETF weak_cap=2.5x，并列输出保守旧锚与新通道候选估算）
  7. 七态国家队证据等级徽章（已官宣确认 / 高证据核心 / 新通道候选 / 锚老化降级 / 证据冲突 / 证据不足 / 平静无信号）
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
        "desc": "近 1~5 个交易日存在方向一致且范围匹配的已执行官方主体 ETF 事件，市场级活跃状态已获官方背书。",
    },
    "HIGH_EVIDENCE_CORE": {
        "code": "HIGH_EVIDENCE_CORE",
        "label": "高证据核心",
        "tone": "high",
        "desc": "实名锚点有效且获得 12 核跨宽基同步脉冲或未截断对照残差正向印证，无散户混战或反号冲突。",
    },
    "NEW_CHANNEL_CANDIDATE": {
        "code": "NEW_CHANNEL_CANDIDATE",
        "label": "新通道候选",
        "tone": "candidate",
        "desc": "低基数/零实名（w_prior < 5%）精确指数出现 ≥2 家不同发行人同步放量冲击并通过真实成交效率检验，并列输出新通道候选提示。",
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
        "desc": "未截断对照残差反号、9 情景大额跨零、或触发 E < 0.15 散户混战否决阀，主结论与提醒均已降级拦截单边方向。",
    },
    "INSUFFICIENT_EVIDENCE": {
        "code": "INSUFFICIENT_EVIDENCE",
        "label": "证据不足",
        "tone": "insufficient",
        "desc": "份额尚未核实、缺少实名锚/正向对照印证，或仅为局部标的孤立申赎/账面静默线索，暂不升级为高证据方向结论。",
    },
    "NO_SIGNAL": {
        "code": "NO_SIGNAL",
        "label": "平静无信号",
        "tone": "quiet",
        "desc": "当日宽基资金流与对照残差均处常态区间，未见显著可识别国家队方向信号。",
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

BROAD_A_INDICES: frozenset[str] = frozenset(
    {"000300", "000016", "000010", "000905", "000852", "399006", "000688", "000510"}
)
SOE_THEME_INDICES: frozenset[str] = frozenset({"932038", "932039"})

VERDICT_LABELS_MAP: dict[str, str] = {
    "STRONG_BUY": "疑似国家队强力入场/护盘",
    "MODERATE_BUY": "疑似国家队温和净买入",
    "STRONG_SELL": "疑似国家队大额减持/降温",
    "MODERATE_SELL": "疑似国家队温和净流出",
    "ROTATION": "疑似国家队跨宽基调仓",
    "UNCERTAIN": "情景跨零分歧 · 谨慎采信",
    "CONFLICT": "证据冲突 · 谨慎采信单边方向",
    "ANOMALY_NEW_CHANNEL": "低基数新通道异动候选",
    "ISOLATED_FLOW": "局部标的申赎 · 12核未同步共振",
    "STEALTH_BUY_CLUE": "对照超额偏买线索（账面静默）",
    "STEALTH_SELL_CLUE": "对照超额偏卖线索（账面静默）",
    "QUIET": "未见显著可识别信号",
    "SHARES_PARTIAL": "沪深份额部分已出 · 待补全",
    "PRELIM_RESCUE": "收盘初判：疑似尾盘放量护盘（待份额核实）",
    "PRELIM_SELL": "收盘初判：疑似高位放量压盘（待份额核实）",
    "PRELIM_WATCH": "收盘初判：宽基显著放量异动（待份额核实）",
}


def _is_finite(val: Any) -> bool:
    if val is None:
        return False
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False
    return not (math.isnan(f) or math.isinf(f))


def infer_event_market_scope(ev: dict[str, Any]) -> str:
    """推断官方事件的市场/资产覆盖范围：A_BROAD / SOE_THEME / HK_THEME."""
    explicit = str(ev.get("market_scope") or "").strip().upper()
    if explicit in ("A_BROAD", "SOE_THEME", "HK_THEME"):
        return explicit
    title = str(ev.get("title") or "")
    t_set = {str(x) for x in (ev.get("target_indices") or []) if x}
    if "港股" in title or (t_set and t_set <= {"932039"}):
        return "HK_THEME"
    if t_set and t_set <= SOE_THEME_INDICES:
        return "SOE_THEME"
    if (
        "央企" in title
        and not (t_set & BROAD_A_INDICES)
        and not any(k in title for k in ("沪深300", "中证500", "中证1000", "宽基", "科创", "创业板", "上证50", "科技"))
    ):
        return "SOE_THEME"
    return "A_BROAD"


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
    # 兼容春节/国庆 7~10 天长假（5 个交易日跨春节最长 14~15 自然日），同时拦截稀疏夹具跨半月断档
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
                    "market_scope": infer_event_market_scope(ev),
                    "source": ev.get("source") or "",
                }
            )
    return active


def match_official_events_scope_and_direction(
    *,
    trade_date: str,
    verdict_code: str,
    F_center_raw: float | None,
    T_m: float,
    active_official_events: list[dict[str, Any]],
    index_flows: dict[str, dict[str, float]] | None = None,
    verified_new_channel_indices: set[str] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """
    对短窗内官方已执行 ETF 事件进行严格方向一致性 + 资产/市场范围匹配：
      - 返回 (official_scope_status, matched_events, background_events)
      - official_scope_status ∈ {"matched", "background", "unrelated", "none"}
      - 绝不允许：
          (1) 增持官宣事件背书 STRONG_SELL / MODERATE_SELL（或反向大流出）；
          (2) 港股主题/单主题央企红利事件 (HK_THEME) 在平静 A 股宽基日冒充 OFFICIAL_CONFIRMED。
    """
    if not active_official_events:
        return "none", [], []

    if verdict_code in ("STRONG_BUY", "MODERATE_BUY"):
        sig_dir = "buy"
    elif verdict_code in ("STRONG_SELL", "MODERATE_SELL"):
        sig_dir = "sell"
    elif verdict_code == "ROTATION":
        sig_dir = "rotation"
    else:
        sig_dir = "quiet"

    idx_flows = index_flows or {}
    nc_idxs = verified_new_channel_indices or set()
    matched: list[dict[str, Any]] = []
    background: list[dict[str, Any]] = []
    saw_unrelated = False

    def _has_same_dir_flow(check_idxs: set[str], ev_dir: str, min_net: float, min_nt: float) -> bool:
        for ix in check_idxs:
            fl = idx_flows.get(ix)
            if not fl:
                continue
            nf = float(fl.get("net_flow_yi") or 0.0)
            nt = float(fl.get("nt_mid_yi") or 0.0)
            if ev_dir == "buy" and (nf >= min_net or nt >= min_nt):
                return True
            if ev_dir == "sell" and (nf <= -min_net or nt <= -min_nt):
                return True
        return False

    for ev in active_official_events:
        ev_dir = "sell" if str(ev.get("action") or "增持") == "减持" else "buy"
        scope = infer_event_market_scope(ev)
        ev_targets = {str(x) for x in (ev.get("target_indices") or []) if x}

        # 1. 严格方向一致性守卫：官宣增持绝不能背书净卖出，官宣减持绝不能背书净买入
        if ev_dir == "buy" and (sig_dir == "sell" or (F_center_raw is not None and F_center_raw <= -T_m)):
            saw_unrelated = True
            background.append(ev)
            continue
        if ev_dir == "sell" and (sig_dir == "buy" or (F_center_raw is not None and F_center_raw >= T_m)):
            saw_unrelated = True
            background.append(ev)
            continue

        # 2. 按事件市场/指数范围严格匹配
        if scope == "HK_THEME":
            # 港股主题 ETF 事件不得背书 A 股宽基主池，除非监控池内实际存在同目标指数的同向显著流
            if ev_targets and idx_flows and _has_same_dir_flow(ev_targets, ev_dir, min_net=1.5, min_nt=1.0):
                matched.append(ev)
            else:
                saw_unrelated = True
                background.append(ev)
            continue

        if scope == "SOE_THEME":
            check_idxs = ev_targets or set(SOE_THEME_INDICES)
            if idx_flows:
                if sig_dir == ev_dir and _has_same_dir_flow(check_idxs, ev_dir, min_net=1.5, min_nt=1.0):
                    matched.append(ev)
                elif ev.get("publish_date") == trade_date and (F_center_raw is None or (ev_dir == "buy" and F_center_raw > 0) or (ev_dir == "sell" and F_center_raw < 0)) and _has_same_dir_flow(check_idxs, ev_dir, min_net=1.5, min_nt=1.0):
                    matched.append(ev)
                else:
                    background.append(ev)
            else:
                if sig_dir == ev_dir:
                    matched.append(ev)
                else:
                    background.append(ev)
            continue

        # scope == "A_BROAD"
        broad_targets = (ev_targets & BROAD_A_INDICES) or set(BROAD_A_INDICES)
        if sig_dir == ev_dir or sig_dir == "rotation":
            if not idx_flows or _has_same_dir_flow(broad_targets, ev_dir, min_net=2.0, min_nt=1.0):
                matched.append(ev)
            else:
                background.append(ev)
        elif ev_dir == "buy" and (nc_idxs & (ev_targets or BROAD_A_INDICES)):
            matched.append(ev)
        elif sig_dir == "quiet":
            # 静默日仅在「公告披露当日」且目标宽基指数确有显著同向机构净申赎且总体方向为正（如 2023-10-23 首日买入沪深300 +42.9亿）时才背书；
            # 后续静默尾日（如 2024-02-20 / 2025-04-11 负流入日）降为 background 背景，绝不误标 OFFICIAL_CONFIRMED！
            same_sign_total = F_center_raw is not None and (
                (ev_dir == "buy" and F_center_raw > 0.0) or (ev_dir == "sell" and F_center_raw < 0.0)
            )
            if (
                ev.get("publish_date") == trade_date
                and idx_flows
                and same_sign_total
                and _has_same_dir_flow(broad_targets, ev_dir, min_net=10.0, min_nt=5.0)
            ):
                matched.append(ev)
            else:
                background.append(ev)
        else:
            background.append(ev)

    if matched:
        return "matched", matched, background
    if background and not saw_unrelated:
        return "background", [], background
    if background:
        return "unrelated", [], background
    return "none", [], []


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
      - Stage 2（散户混战底线否决阀）：真实成交额可得时要求子池效率 E >= 0.15；缺失真实成交额（eff_idx is None）时严禁绕过波段效率门槛；
      - Stage 3（官方事件或核心波段共振）：
          (a) 1~5 交易日短窗内存在针对该指数（或 A 股宽基全域，排除港股/央企主题）的已执行官方 ETF 增持事件；或
          (b) 12 核同步处于强护盘波段（核心单日 >= max(25, 0.8*T_s) 或 5日核心累计 >= max(60, 1.5*T_s)），
              且核心同步买 >= 4 只、前日 60 日位置 <= 50%、且真实子池效率 eff_idx is not None 且 >= 0.20。
    保留单 ETF Layer 1 weak_cap=2.5x 不动，仅并列输出候选估算。
    """
    official_etf_buy_events = [e for e in active_official_events if e.get("action", "增持") == "增持"]
    official_indices: set[str] = set()
    _broad_all = ("000300", "000016", "000905", "000852", "399006", "000688", "000510")
    for ev in official_etf_buy_events:
        scope = infer_event_market_scope(ev)
        if scope == "HK_THEME":
            continue
        t_list = ev.get("target_indices") or []
        if t_list:
            for idx_c in t_list:
                official_indices.add(str(idx_c))
        elif scope == "A_BROAD":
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

        # Stage 2: 散户混战底线否决阀 E >= 0.15（仅真实成交额参与；无真实成交额不得绕过效率检验！）
        real_hits = [h for h in hits if h["amt_est"] == 0 and h["amount"] > 0]
        if real_hits:
            eff_idx: float | None = sum(abs(h["F_yi"]) * 1e8 for h in real_hits) / sum(h["amount"] for h in real_hits)
            if eff_idx < 0.15:
                continue
        else:
            eff_idx = None

        # Stage 3: 官方已执行 ETF 事件 OR 低位 12 核同步护盘波段共振（波段分支严格要求 eff_idx is not None and eff_idx >= 0.20！）
        has_off = bool(ex_idx in official_indices)
        has_wave = bool(core_wave_active and eff_idx is not None and eff_idx >= 0.20)
        if not (has_off or has_wave):
            continue

        efficiency_unverified = eff_idx is None
        q_peer = clean_q_by_idx.get(ex_idx)
        q_base = max(0.0, float(q_peer)) if q_peer is not None else 0.0
        tot_flow = sum(h["F_yi"] for h in hits)
        est_nc_yi: float | None
        if efficiency_unverified:
            est_nc_yi = None
        else:
            est_acc = 0.0
            for h in hits:
                excess_d = max(0.0, h["D_yi"] - q_base * h["S_prev_adj"])
                est_acc += excess_d * h["nav"] * 0.55
            est_nc_yi = round(est_acc, 1)
            # 扣除同指数对照流率后净超额不足 3.0 亿的微弱波动不升级为新通道候选（防止对照可解释的 +0.1~1.5 亿噪声）
            if est_nc_yi < 3.0:
                continue

        reason_parts = []
        if has_off:
            reason_parts.append("官宣ETF事件短窗")
        if has_wave:
            reason_parts.append("12核低位护盘波段共振")
        if efficiency_unverified:
            reason_parts.append("缺少真实成交额·效率未核实")
        candidates.append(
            {
                "exact_index": ex_idx,
                "group_id": hits[0]["group_id"],
                "codes": sorted(h["code"] for h in hits),
                "issuers": issuers,
                "issuer_count": len(issuers),
                "raw_flow_yi": round(tot_flow, 1),
                "est_new_channel_yi": est_nc_yi,
                "eff_E": round(eff_idx, 3) if eff_idx is not None else None,
                "efficiency_unverified": efficiency_unverified,
                "verified": not efficiency_unverified,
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
    accounting_verdict_label: str = "",
    index_flows: dict[str, dict[str, float]] | None = None,
    rolling_r_ff_history: list[float | None] | None = None,
) -> dict[str, Any]:
    """
    Layer 2 独立方向定性与统一终判契约 `decision`：
      - 绝不修改 Layer 1 保守估算金额；
      - 绝不把原始 E 或 Δlog E 作为正向身份加分，仅使用 E < 0.15 散户混战底线否决阀；
      - 严格统一 evidence_tier、direction_code (final_direction) 与 alert_kind 优先级，杜绝自相矛盾：
          1) 非 VERIFIED -> INSUFFICIENT_EVIDENCE；
          2) 存在 conflict_reasons -> CONFLICT 严格优先（官宣短窗仅保留作背景，绝不盖过冲突；新通道候选仅保留作旁路观察）；
          3) 已核实新通道候选（verified=True）且账面为 QUIET/MODERATE_BUY -> ANOMALY_NEW_CHANNEL；
          4) 12 核同步不足且非官宣匹配 -> ISOLATED_FLOW（不升级为高证据核心，不触发方向告警）；
          5) 账面 QUIET 下的极端独立 R_ff 双向线索 -> STEALTH_BUY_CLUE / STEALTH_SELL_CLUE（仅轻线索不弹单边告警）；
          6) 账面 QUIET -> ANCHOR_AGED（若后实名锚老化）或 OFFICIAL_CONFIRMED（仅当范围+方向命中）或 NO_SIGNAL（绝不标 HIGH_EVIDENCE_CORE！）；
          7) 有效单边/调仓信号 -> OFFICIAL_CONFIRMED（须范围+方向匹配）> ANCHOR_AGED > HIGH_EVIDENCE_CORE（须有实名锚+正向证据支撑）> INSUFFICIENT_EVIDENCE。
    """
    # 1. 12 核跨标的 & 跨宽基组去重同步脉冲
    core_sync_buy = 0
    core_sync_sell = 0
    buy_groups: set[str] = set()
    sell_groups: set[str] = set()
    core_F_yi = 0.0
    for r in core_rows:
        iv = inv_map.get(r["code"])
        if not iv or r.get("_F_yi") is None:
            continue
        df_v = float(iv.get("_center_dF_raw", 0.0))
        core_F_yi += df_v
        grp = str(r.get("group_id") or r.get("_exact_index") or r["code"])
        if df_v >= 1.0 or float(r["_F_yi"]) >= 2.0:
            core_sync_buy += 1
            buy_groups.add(grp)
        elif df_v <= -1.0 or float(r["_F_yi"]) <= -2.0:
            core_sync_sell += 1
            sell_groups.add(grp)

    # 2. 5/20 交易日多尺度持续性（严格按最近 5 / 20 个交易日槽位，含 R_ff 5 日滚动）
    win5 = [x for x in rolling_history[-5:] if x is not None]
    win20 = [x for x in rolling_history[-20:] if x is not None]
    cum5 = round(sum(win5), 1)
    cum20 = round(sum(win20), 1)
    buy_days_5 = sum(1 for x in win5 if x >= 0.45 * T_m)
    sell_days_5 = sum(1 for x in win5 if x <= -0.45 * T_m)
    buy_days_20 = sum(1 for x in win20 if x >= 0.45 * T_m)
    sell_days_20 = sum(1 for x in win20 if x <= -0.45 * T_m)

    r_ff_slots = [x for x in (rolling_r_ff_history or [])[-5:] if x is not None]
    r_ff_cum5 = round(sum(r_ff_slots), 1) if r_ff_slots else None
    r_ff_pos_5 = sum(1 for x in r_ff_slots if x > 0.0)
    r_ff_neg_5 = sum(1 for x in r_ff_slots if x < 0.0)

    # 3. 冲突检测（未截断自由流通 R_ff 反号 / 极高位暴涨狂热对照反超 / 9 情景大额跨零 / E < 0.15 散户混战底线否决阀）
    conflict_reasons: list[str] = []
    reason_codes: list[str] = []
    r_ff_pct = r_ff_info.get("r_ff_pct")
    r_ff_yi = r_ff_info.get("r_ff_yi")
    raw_excess_pct = r_ff_info.get("raw_excess_pct")
    retail_churn_veto = False
    r_ff_sign_conflict = False
    weak_core_sync = False

    if data_stage == "VERIFIED" and F_center_raw is not None:
        if verdict_code == "UNCERTAIN":
            conflict_reasons.append("9情景大额跨零分歧")
            reason_codes.append("SCENARIO_CROSS_ZERO")
        if abs(F_center_raw) >= T_m:
            # 散户混战底线否决阀（仅否决，绝不加分！）
            if E_core is not None and E_core < 0.15:
                retail_churn_veto = True
                conflict_reasons.append(f"核心一级效率 E={E_core*100:.1f}% < 15%（触发散户混战否决阀）")
                reason_codes.append("RETAIL_CHURN_VETO_E")
            # 规则 1：严格同口径自由流通残差 R_ff 反号检测
            if r_ff_pct is not None:
                if r_ff_yi is not None:
                    if F_center_raw >= T_m and r_ff_pct <= -0.35 and r_ff_yi <= -0.30 * T_m:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(
                            f"未截断对照残差反号 (R_ff={r_ff_pct:+.2f}%, {r_ff_yi:+.1f}亿)"
                        )
                        reason_codes.append("RFF_SIGN_CONFLICT")
                    elif F_center_raw <= -T_m and r_ff_pct >= 0.35 and r_ff_yi >= 0.30 * T_m:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(
                            f"未截断对照残差反号 (R_ff={r_ff_pct:+.2f}%, {r_ff_yi:+.1f}亿)"
                        )
                        reason_codes.append("RFF_SIGN_CONFLICT")
                else:
                    if F_center_raw >= T_m and r_ff_pct <= -0.50:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(f"未截断对照残差反号 (R_ff={r_ff_pct:+.2f}%)")
                        reason_codes.append("RFF_SIGN_CONFLICT")
                    elif F_center_raw <= -T_m and r_ff_pct >= 0.50:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(f"未截断对照残差反号 (R_ff={r_ff_pct:+.2f}%)")
                        reason_codes.append("RFF_SIGN_CONFLICT")
            # 规则 2：极高位暴涨日全市场申购狂热且对照组增幅显著反超核心高控盘池（如 2024-09-30），绝不误伤低位护盘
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
                reason_codes.append("EXTREME_HIGH_FRENZY_OVERTAKE")

            # 12 核跨标的 & 跨宽基组去重同步脉冲不足（如仅 1~2 只孤立套利，或温和日仅单一宽基组 <=3 只）
            dom_sync = core_sync_buy if F_center_raw > 0 else core_sync_sell
            dom_groups = len(buy_groups) if F_center_raw > 0 else len(sell_groups)
            if abs(F_center_raw) < 2.0 * T_s:
                if dom_sync <= 2 or (
                    verdict_code in ("MODERATE_BUY", "MODERATE_SELL") and dom_groups <= 1 and dom_sync <= 3
                ):
                    weak_core_sync = True
                    reason_codes.append("WEAK_CORE_SYNC")

    # 4. 新通道候选核实分离（缺失真实成交额仅留观察，不升格为核实候选）
    verified_nc = [c for c in new_channel_candidates if not c.get("efficiency_unverified", False)]
    has_verified_new_channel = len(verified_nc) > 0
    verified_nc_indices = {str(c.get("exact_index") or "") for c in verified_nc if c.get("exact_index")}

    # 5. 官方已执行 ETF 事件范围 & 方向一致性校验
    official_scope_status, matched_official_events, background_official_events = match_official_events_scope_and_direction(
        trade_date=trade_date,
        verdict_code=verdict_code,
        F_center_raw=F_center_raw,
        T_m=T_m,
        active_official_events=active_official_events,
        index_flows=index_flows,
        verified_new_channel_indices=verified_nc_indices,
    )
    has_matched_official = official_scope_status == "matched"
    if has_matched_official:
        reason_codes.append("OFFICIAL_EVENT_MATCHED")
    elif official_scope_status == "unrelated":
        reason_codes.append("OFFICIAL_EVENT_SCOPE_OR_DIR_MISMATCH")
    elif official_scope_status == "background":
        reason_codes.append("OFFICIAL_EVENT_BACKGROUND")

    anchor_aged = bool(direct_cap_active or (named_anchor_age_days is not None and named_anchor_age_days > 200))
    if anchor_aged:
        reason_codes.append("ANCHOR_AGED")

    # 6. 账面 QUIET 下的高门槛独立双向 R_ff 线索（仅作温和线索，绝不宣称确认买卖）
    stealth_clue: str | None = None
    if (
        data_stage == "VERIFIED"
        and verdict_code == "QUIET"
        and not conflict_reasons
        and not has_verified_new_channel
        and r_ff_info.get("available")
        and int(r_ff_info.get("n_indices") or 0) >= 2
        and not r_ff_info.get("whole_index_surge")
        and r_ff_pct is not None
        and r_ff_yi is not None
    ):
        if float(r_ff_pct) >= 1.5 and float(r_ff_yi) >= T_s:
            stealth_clue = "STEALTH_BUY_CLUE"
            reason_codes.append("STEALTH_RFF_BUY_CLUE")
        elif float(r_ff_pct) <= -1.5 and float(r_ff_yi) <= -T_s:
            stealth_clue = "STEALTH_SELL_CLUE"
            reason_codes.append("STEALTH_RFF_SELL_CLUE")

    # 正向核心支撑判定（防止无支撑/缺锚默认落入 HIGH_EVIDENCE_CORE）
    dom_sync_val = core_sync_buy if (F_center_raw or 0.0) >= 0 else core_sync_sell
    dom_groups_val = len(buy_groups) if (F_center_raw or 0.0) >= 0 else len(sell_groups)
    r_ff_aligned = False
    if r_ff_info.get("available") and r_ff_pct is not None and F_center_raw is not None:
        if F_center_raw >= T_m and float(r_ff_pct) > 0.0:
            r_ff_aligned = True
        elif F_center_raw <= -T_m and float(r_ff_pct) < 0.0:
            r_ff_aligned = True
        elif verdict_code == "ROTATION" and abs(float(r_ff_pct)) >= 0.15:
            r_ff_aligned = True
    has_positive_core_support = bool(
        named_anchor_age_days is not None
        and (
            r_ff_aligned
            or dom_groups_val >= 2
            or dom_sync_val >= 3
            or (verdict_code == "ROTATION" and core_sync_buy >= 1 and core_sync_sell >= 1)
        )
    )

    # 7. 统一终判优先级（evidence_tier、final_direction、alert_kind 单一真源，零矛盾！）
    nc_total_est_yi = round(sum(float(c["est_new_channel_yi"]) for c in verified_nc if c.get("est_new_channel_yi") is not None), 1)
    nc_total_raw_yi = round(sum(float(c["raw_flow_yi"]) for c in new_channel_candidates), 1)

    if data_stage != "VERIFIED":
        dir_code = verdict_code
        dir_label = accounting_verdict_label or VERDICT_LABELS_MAP.get(verdict_code, "待沪深官方份额核实")
        ev_code = "INSUFFICIENT_EVIDENCE"
        alert_kind = "prelim" if verdict_code in ("PRELIM_RESCUE", "PRELIM_SELL") else "none"
        reason_codes.append(f"STAGE_{data_stage}")
    elif conflict_reasons:
        # CONFLICT 永远优先于官宣短窗与新通道候选！
        ev_code = "CONFLICT"
        dir_code = "UNCERTAIN" if verdict_code == "UNCERTAIN" else "CONFLICT"
        dir_label = VERDICT_LABELS_MAP[dir_code]
        alert_kind = (
            "conflict"
            if (
                verdict_code in ("STRONG_BUY", "STRONG_SELL", "ROTATION")
                or (F_center_raw is not None and abs(F_center_raw) >= T_s)
            )
            else "none"
        )
    elif has_verified_new_channel and verdict_code == "QUIET":
        # 仅当 Layer 1 因低实名锚漏检（账面 QUIET）时，由 Layer 2 升格主方向为 ANOMALY_NEW_CHANNEL；
        # 若 Layer 1 已检出 STRONG_BUY / MODERATE_BUY，则保留买盘主方向并并列呈现新通道候选提示（防止覆盖真救市买盘如 2024-02-06！）
        dir_code = "ANOMALY_NEW_CHANNEL"
        dir_label = VERDICT_LABELS_MAP[dir_code]
        ev_code = "OFFICIAL_CONFIRMED" if has_matched_official else "NEW_CHANNEL_CANDIDATE"
        alert_kind = "candidate"
        reason_codes.append("NEW_CHANNEL_CANDIDATE_VERIFIED")
    elif weak_core_sync and verdict_code in ("MODERATE_BUY", "MODERATE_SELL") and not has_matched_official:
        dir_code = "ISOLATED_FLOW"
        dir_label = VERDICT_LABELS_MAP[dir_code]
        ev_code = "ANCHOR_AGED" if anchor_aged else "INSUFFICIENT_EVIDENCE"
        alert_kind = "none"
    elif stealth_clue is not None:
        dir_code = stealth_clue
        dir_label = VERDICT_LABELS_MAP[dir_code]
        ev_code = "ANCHOR_AGED" if anchor_aged else "INSUFFICIENT_EVIDENCE"
        alert_kind = "none"
    elif verdict_code == "QUIET":
        dir_code = "QUIET"
        dir_label = VERDICT_LABELS_MAP["QUIET"]
        if has_matched_official:
            ev_code = "OFFICIAL_CONFIRMED"
        elif anchor_aged:
            ev_code = "ANCHOR_AGED"
        else:
            ev_code = "NO_SIGNAL"
        alert_kind = "none"
    else:
        dir_code = verdict_code
        if has_matched_official:
            ev_code = "OFFICIAL_CONFIRMED"
        elif anchor_aged:
            ev_code = "ANCHOR_AGED"
        elif has_positive_core_support:
            ev_code = "HIGH_EVIDENCE_CORE"
        else:
            ev_code = "INSUFFICIENT_EVIDENCE"
            reason_codes.append("LACK_POSITIVE_SUPPORT")
        label_map = {
            "STRONG_BUY": "官宣背书 · 强力护盘/增持" if has_matched_official else VERDICT_LABELS_MAP["STRONG_BUY"],
            "MODERATE_BUY": "官宣背书 · 温和净买入" if has_matched_official else VERDICT_LABELS_MAP["MODERATE_BUY"],
            "STRONG_SELL": "官宣背书 · 显著净流出" if has_matched_official else VERDICT_LABELS_MAP["STRONG_SELL"],
            "MODERATE_SELL": "官宣背书 · 温和净流出" if has_matched_official else VERDICT_LABELS_MAP["MODERATE_SELL"],
            "ROTATION": VERDICT_LABELS_MAP["ROTATION"],
        }
        dir_label = label_map.get(verdict_code, accounting_verdict_label or VERDICT_LABELS_MAP.get(verdict_code, "未见显著可识别信号"))
        alert_kind = "directional" if verdict_code in ("STRONG_BUY", "STRONG_SELL", "ROTATION") else "none"

    ev_badge = dict(EVIDENCE_TIERS[ev_code])
    evidence_ids = [str(e.get("ann_id")) for e in matched_official_events if e.get("ann_id")]
    if not evidence_ids:
        evidence_ids = [str(e.get("ann_id")) for e in active_official_events if e.get("ann_id")]

    decision = {
        "accounting_verdict": verdict_code,
        "accounting_verdict_label": accounting_verdict_label or VERDICT_LABELS_MAP.get(verdict_code, verdict_code),
        "final_direction": dir_code,
        "final_direction_label": dir_label,
        "evidence_tier": ev_code,
        "evidence_badge": ev_badge,
        "alert_kind": alert_kind,
        "official_scope_status": official_scope_status,
        "overridden_by_layer2": bool(dir_code != verdict_code),
        "reason_codes": reason_codes,
        "evidence_ids": evidence_ids,
    }

    return {
        "decision": decision,
        "evidence_tier": ev_code,
        "evidence_badge": ev_badge,
        "direction_code": dir_code,
        "direction_label": dir_label,
        "alert_kind": alert_kind,
        "official_scope_status": official_scope_status,
        "reason_codes": reason_codes,
        "conflict_reasons": conflict_reasons,
        "retail_churn_veto": retail_churn_veto,
        "r_ff_sign_conflict": r_ff_sign_conflict,
        "weak_core_sync": weak_core_sync,
        "r_ff": r_ff_info,
        "core_sync": {
            "buy_count": core_sync_buy,
            "sell_count": core_sync_sell,
            "buy_group_count": len(buy_groups),
            "sell_group_count": len(sell_groups),
            "buy_groups": sorted(buy_groups),
            "sell_groups": sorted(sell_groups),
            "core_F_yi": round(core_F_yi, 1),
        },
        "multiscale": {
            "cum5_yi": cum5,
            "cum20_yi": cum20,
            "buy_days_5": buy_days_5,
            "sell_days_5": sell_days_5,
            "buy_days_20": buy_days_20,
            "sell_days_20": sell_days_20,
            "r_ff_cum5_yi": r_ff_cum5,
            "r_ff_pos_days_5": r_ff_pos_5,
            "r_ff_neg_days_5": r_ff_neg_5,
            "r_ff_valid_5": len(r_ff_slots),
        },
        "official_events_active": active_official_events,
        "official_events_matched": matched_official_events,
        "official_events_background": background_official_events,
        "new_channel_candidates": new_channel_candidates,
        "new_channel_verified_count": len(verified_nc),
        "new_channel_est_yi": nc_total_est_yi,
        "new_channel_raw_yi": nc_total_raw_yi,
        "has_new_channel_anomaly": has_verified_new_channel,
    }
