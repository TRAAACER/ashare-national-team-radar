"""冻结规格与纯计算函数。对外兼容入口仍为 src.analyzer。"""
from __future__ import annotations

import math
from datetime import datetime
from statistics import median
from typing import Any

# ==============================================================================
# v4.1 锁定核心常量（含 V4_LOCKED_wcap 结构锚截顶）
# ==============================================================================
V4_LOCKED_BASE_SPEC: dict[str, Any] = {
    "use_ctl": True,
    "use_recon": True,
    "eff_mode": "both",
    "pos_mode": "both_counter",
    "prem_mode": "none",
    "m_buy": 1.0,
    "m_sell": 1.0,
    "w_zero": 0.005,
    "k_eff": 0.70,
    "e0": 0.20,
    "clip_log": 1.8,
    "k_shock": 0.40,
    "d0": 0.015,
    "weak_cap": True,
    "cap_w_by_struct": True,
}

V45_PROD_SPEC: dict[str, Any] = dict(
    V4_LOCKED_BASE_SPEC,
    f2_zombie_governance=True,
    unclamped_ctl=True,
    frenzy_guard=True,
)

M4_DIAG_SPEC: dict[str, Any] = {
    "use_ctl": True,
    "use_recon": True,
    "eff_mode": "none",
    "pos_mode": "none",
    "m_buy": 1.0,
    "m_sell": 1.0,
    "w_zero": 0.005,
    "k_eff": 0.0,
    "e0": 0.20,
    "clip_log": 1.8,
    "k_shock": 0.0,
    "d0": 0.015,
    "weak_cap": False,
}

SCENARIO_GRID_9: list[tuple[float, float]] = [
    (mb, ms) for mb in (0.5, 1.0, 2.0) for ms in (0.5, 1.0, 2.0)
]

V4_LAMP_WEIGHTS: dict[str, float] = {
    "nt_flow_signal": 0.35,
    "inventory_evidence": 0.20,
    "control_residual": 0.15,
    "primary_efficiency": 0.15,
    "counter_cyclical_context": 0.15,
}


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _is_finite(val: Any) -> bool:
    if val is None:
        return False
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False
    return not (math.isnan(f) or math.isinf(f))


def _days_between(d1: str, d2: str) -> int:
    return abs((datetime.strptime(d2, "%Y-%m-%d") - datetime.strptime(d1, "%Y-%m-%d")).days)


def _signed_days(d_from: str, d_to: str) -> int:
    return (datetime.strptime(d_to, "%Y-%m-%d") - datetime.strptime(d_from, "%Y-%m-%d")).days


def _sample_std(vals: list[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.012
    mean_v = sum(vals) / n
    var = sum((x - mean_v) ** 2 for x in vals) / (n - 1)
    return math.sqrt(max(0.0, var))


def _weighted_median(pairs: list[tuple[float, float]]) -> float | None:
    """计算严格有限正权重序列的加权中位数（用于 F2 对照池僵尸零流降权）."""
    clean = [
        (float(v), float(w))
        for v, w in pairs
        if _is_finite(v) and _is_finite(w) and float(w) > 0.0
    ]
    if not clean:
        return None
    clean.sort(key=lambda x: x[0])
    total_w = sum(w for _, w in clean)
    if total_w <= 0.0:
        return None
    half = 0.5 * total_w
    cum = 0.0
    for i, (v, w) in enumerate(clean):
        cum += w
        if abs(cum - half) <= 1e-12 and i + 1 < len(clean):
            return 0.5 * (v + clean[i + 1][0])
        if cum >= half:
            return v
    return clean[-1][0]


def _odds(p: float, m: float) -> float:
    p = _clamp(p, 0.0, 1.0)
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    return (p * m) / (1.0 - p + p * m)


def _describe_volume_ratio(ratio: float) -> str:
    if ratio >= 2.2:
        return f"巨量暴增（常态{ratio:.1f}倍）"
    if ratio >= 1.55:
        return f"显著放量 +{round((ratio - 1) * 100)}%"
    if ratio >= 1.25:
        return f"温和放量 +{round((ratio - 1) * 100)}%"
    if ratio >= 0.80:
        return "量能常态"
    return f"缩量 -{round((1 - ratio) * 100)}%"


def detect_split_factor(
    *,
    p_nav: float | None,
    nav: float | None,
    nav_pct: float | None,
    p_sh: float | None,
    sh: float | None,
    p_cl: float | None,
    cl: float | None,
    fhsp: str = "",
) -> tuple[bool, float, str]:
    """
    v4.0 §3.3 Step 1 精确折算/拆合份判定：
      1) 首选官方 NAV + nav_pct（小数）+ 份额同向跳变交叉确认，抓全中小比例折算且对 >5% 大额现金分红（即使缺 fhsp）与暴涨日 0 误报；
         返回 (True, implied_a, "split_adjusted")。
      2) 若缺失 nav_pct，回退至价格比率启发式（|sh_ratio-1|>0.35 且总规模变化 <8%），
         此时无精确折算比例故隔离当日净流，返回 (True, p_cl/cl, "split")。
      3) 否则返回 (False, 1.0, "ok")。
    """
    if not (_is_finite(p_sh) and _is_finite(sh) and float(p_sh) > 0 and float(sh) > 0):
        return False, 1.0, "missing_shares"
    sh_ratio = float(sh) / float(p_sh)

    if _is_finite(p_nav) and _is_finite(nav) and _is_finite(nav_pct) and float(p_nav) > 0 and float(nav) > 0:
        implied_a = (float(p_nav) * (1.0 + float(nav_pct))) / float(nav)
        if abs(implied_a - 1.0) > 0.05 and "分红" not in (fhsp or ""):
            same_dir = (sh_ratio - 1.0) * (implied_a - 1.0) > 0.0
            reduces_jump = abs(sh_ratio / implied_a - 1.0) < abs(sh_ratio - 1.0)
            if same_dir and reduces_jump:
                return True, implied_a, "split_adjusted"
        return False, 1.0, "ok"

    # 无 nav_pct 时回退启发式并隔离当日流量（flow_status='split', D_t=NULL）
    ratio_chg = abs(sh_ratio - 1.0)
    if (
        ratio_chg > 0.35
        and _is_finite(p_cl)
        and _is_finite(cl)
        and float(p_cl) > 0
        and float(cl) > 0
        and abs((float(sh) * float(cl)) / (float(p_sh) * float(p_cl)) - 1.0) < 0.08
    ):
        return True, float(p_cl) / float(cl), "split"
    return False, 1.0, "ok"


def resolve_pit_snap(snaps: list[dict[str, Any]], trade_date: str) -> dict[str, Any] | None:
    """严格 PIT 查询：先过滤 published_at <= trade_date，再取最大 (report_date, published_at)，绝不用 break."""
    valid = [s for s in snaps if (s.get("published_at") or s["report_date"]) <= trade_date]
    if not valid:
        return None
    return max(valid, key=lambda s: (s["report_date"], s.get("published_at") or s["report_date"]))


def extract_struct_ratio(ss: dict[str, Any] | None) -> float | None:
    """
    从 cyrjg 结构锚快照提取无量纲直接机构上界比例 r_struct in [0, 1]（严格统一亿份口径）：
      - 优先 direct_inst（仅当 inst_includes_internal in (0, 1) 且 reconciled_ok == 1）；
      - 否则保守回退 wide_inst；缺失返回 None。
    """
    if not ss:
        return None
    tot_yi = ss.get("total_shares_yi")
    if not (_is_finite(tot_yi) and float(tot_yi) > 0.0):
        return None
    tot_f = float(tot_yi)
    dir_yi = ss.get("direct_inst_yi")
    if not _is_finite(dir_yi) and _is_finite(ss.get("direct_inst_shares")):
        dir_yi = float(ss["direct_inst_shares"]) / 1e8
    wide_yi = ss.get("wide_inst_yi")
    if not _is_finite(wide_yi) and _is_finite(ss.get("wide_inst_shares")):
        wide_yi = float(ss["wide_inst_shares"]) / 1e8

    use_direct = (
        ss.get("inst_includes_internal") in (0, 1)
        and int(ss.get("reconciled_ok", 1)) == 1
        and _is_finite(dir_yi)
    )
    if use_direct:
        return _clamp(float(dir_yi) / tot_f, 0.0, 1.0)
    if _is_finite(wide_yi):
        return _clamp(float(wide_yi) / tot_f, 0.0, 1.0)
    return None


def compute_effective_pit_anchor(
    *,
    ns: dict[str, Any] | None,
    ss: dict[str, Any] | None,
    trade_date: str,
    w_zero: float = 0.005,
    cap_w_by_struct: bool = True,
) -> dict[str, Any]:
    """
    统一生产与回测的双锚 PIT 解析核（消除研究/生产分叉 B10，修复 A5a 两处真 Bug + 拆双时钟）：
      1) Bug 1 修复（STRUCT_ONLY 退出锁死）：绝不将总直接机构比例 r_struct 直接传作 update_high_evidence_channel
         的 anchor_r；改用受结构截顶且随实名年龄衰减的有效实名锚 min(r_ab, r_struct) * exp(-named_age_days / 240)；
      2) Bug 2 修复（V4_LOCKED_wcap）：STRUCT_ONLY 期同步启用 w_prior = min(w_prior, r_struct)；
      3) 拆分实名锚时钟 named_age_days 与结构锚时钟 struct_age_days。
    """
    has_match_ab = bool(ns and (ns.get("has_match_ab") or ns.get("has_nt_match")))
    r_ab = (
        float(ns["r_ab"])
        if (ns and _is_finite(ns.get("r_ab")))
        else (float(ns["nt_ratio"]) if (ns and _is_finite(ns.get("nt_ratio"))) else 0.0)
    )
    w_prior = r_ab if has_match_ab else float(w_zero)
    r_struct = extract_struct_ratio(ss)

    named_rd = str(ns["report_date"]) if ns else None
    struct_rd = str(ss["report_date"]) if ss else None
    named_age_days = max(0, _signed_days(named_rd, trade_date)) if named_rd else None
    struct_age_days = max(0, _signed_days(struct_rd, trade_date)) if struct_rd else None

    if ss and (not ns or ss["report_date"] > ns["report_date"]):
        anc_status = "STRUCT_ONLY"
        anc_rd = struct_rd
        if cap_w_by_struct and r_struct is not None:
            w_prior = min(w_prior, r_struct)
        # 修复 A5a Bug 1：受结构截顶且随实名锚年龄衰减的有效实名锚，绝不直接传总机构比例 r_struct！
        if has_match_ab and named_age_days is not None:
            capped_named = min(r_ab, r_struct) if r_struct is not None else r_ab
            anc_r_for_chan = _clamp(capped_named * math.exp(-named_age_days / 240.0), 0.0, 1.0)
        else:
            anc_r_for_chan = 0.0
    elif ns:
        anc_status = str(ns.get("status") or ("MATCHED" if has_match_ab else "INCOMPLETE"))
        anc_rd = named_rd
        anc_r_for_chan = r_ab
    else:
        anc_status = "NO_REPORT"
        anc_rd = None
        anc_r_for_chan = 0.0

    return {
        "ns": ns,
        "ss": ss,
        "has_match_ab": has_match_ab,
        "r_ab": r_ab,
        "r_struct": r_struct,
        "w_prior": w_prior,
        "anchor_status": anc_status,
        "anchor_report_date": anc_rd,
        "anchor_r_for_chan": anc_r_for_chan,
        "named_report_date": named_rd,
        "named_age_days": named_age_days,
        "struct_report_date": struct_rd,
        "struct_age_days": struct_age_days,
    }


def init_cold_start_inventory(
    *,
    S_start_yi: float,
    r_named: float,
    direct_inst_shares: float | None = None,
    wide_inst_shares: float | None = None,
    struct_total_shares_yi: float | None = None,
    inst_includes_internal: int = -1,
    reconciled_ok: int = 1,
    exact_named_H_yi: float | None = None,
    is_exact_named_date: bool = False,
) -> dict[str, float]:
    """
    v4.0 §3.3 Step 2 断锚冷启动安全比例截顶初始化（严格统一亿份口径）：
      - direct_inst_shares / wide_inst_shares 单位为【份】，total_shares_yi 单位为【亿份】，
        换算无量纲机构比例时必须先将 shares 除以 1e8 再除以 total_shares_yi！
      - 无条件保证 0 <= L_0 <= H_0 <= U_0 <= S_start_yi。
    """
    S0 = max(0.0, float(S_start_yi)) if _is_finite(S_start_yi) else 0.0
    if S0 <= 0.0:
        return {"r_0": 0.0, "r_struct": 1.0, "H_0": 0.0, "L_0": 0.0, "U_0": 0.0}

    if is_exact_named_date and _is_finite(exact_named_H_yi):
        H0 = _clamp(float(exact_named_H_yi), 0.0, S0)
        return {"r_0": H0 / S0, "r_struct": 1.0, "H_0": H0, "L_0": H0, "U_0": H0}

    r_n = _clamp(float(r_named), 0.0, 1.0) if _is_finite(r_named) else 0.005
    r_struct = 1.0
    if _is_finite(struct_total_shares_yi) and float(struct_total_shares_yi) > 0.0:
        tot_yi = float(struct_total_shares_yi)
        use_direct = (
            inst_includes_internal in (0, 1)
            and int(reconciled_ok) == 1
            and _is_finite(direct_inst_shares)
        )
        if use_direct:
            r_struct = _clamp((float(direct_inst_shares) / 1e8) / tot_yi, 0.0, 1.0)
        elif _is_finite(wide_inst_shares):
            r_struct = _clamp((float(wide_inst_shares) / 1e8) / tot_yi, 0.0, 1.0)

    r_0 = min(r_n, r_struct)
    H_0 = _clamp(r_0 * S0, 0.0, S0)
    return {"r_0": r_0, "r_struct": r_struct, "H_0": H_0, "L_0": 0.0, "U_0": S0}


def step_v4_dH(
    *,
    D: float,
    S_prev: float,
    S_now: float,
    H_prev: float,
    w_prior: float,
    q_ctl: float | None,
    n_ctl: int,
    eff_E: float | None,
    amt_est: int,
    pos_prev: float,
    z_ret: float,
    spec: dict[str, Any],
    prem: float = 0.0,
    ctl_downweight: float = 1.0,
) -> float:
    """v4.1 统一生产/回测单步守恒库存递推核（严格保证 0 <= H_prev + dH <= S_now 且同向有界）."""
    if not _is_finite(D) or not _is_finite(S_prev) or not _is_finite(S_now) or abs(float(D)) < 1e-9 or float(S_prev) <= 0:
        return 0.0
    D_f = float(D)
    S_p = float(S_prev)
    S_n = float(S_now)
    H_p = _clamp(float(H_prev), 0.0, S_p)
    p = _clamp(H_p / S_p, 0.0, 1.0)
    lo = max(min(0.0, D_f), -H_p)
    hi = min(max(0.0, D_f), S_n - H_p)

    if D_f < 0:
        a = p
        m = float(spec["m_sell"])
    else:
        a = 0.5 * p + 0.5 * w_prior
        m = float(spec["m_buy"])

    eff_mode = spec["eff_mode"]
    k_eff = float(spec.get("k_eff", 0.5))
    e0 = float(spec.get("e0", 0.15))
    clip_log = float(spec.get("clip_log", 1.5))
    k_shock = float(spec.get("k_shock", 0.0))
    d0 = float(spec.get("d0", 0.015))

    m_eff = 1.0
    if _is_finite(eff_E) and int(amt_est) == 0:
        m_eff = math.exp(k_eff * _clamp(math.log((float(eff_E) + 0.01) / e0), -clip_log, clip_log))

    if eff_mode == "both":
        m *= m_eff
    elif eff_mode == "sell_only" and D_f < 0:
        m *= m_eff

    if k_shock > 0.0:
        rel_d = abs(D_f) / S_p
        m *= math.exp(k_shock * _clamp(math.log((rel_d + 0.002) / d0), -1.5, 1.5))

    pos_mode = spec["pos_mode"]
    low = _clamp((0.40 - pos_prev) / 0.40, 0.0, 1.0)
    high = _clamp((pos_prev - 0.70) / 0.30, 0.0, 1.0)
    z_plus = _clamp(z_ret / 2.0, 0.0, 1.0)
    z_minus = _clamp(-z_ret / 2.0, 0.0, 1.0)
    if pos_mode == "gpt" and D_f < 0:
        m *= math.exp(-0.8 * low * z_plus + 0.4 * high * z_plus)
    elif pos_mode == "both_counter":
        if D_f < 0:
            m *= math.exp(-0.8 * low * z_plus + 0.4 * high * z_plus)
        else:
            m *= math.exp(0.5 * low * z_minus - 0.6 * high * z_plus)

    if spec.get("prem_mode") == "mild" and _is_finite(prem):
        dir_p = float(prem) * (1.0 if D_f > 0 else -1.0)
        m *= math.exp(_clamp(dir_p * 40.0, -0.35, 0.35))

    # 弱通道赔率上限守卫（w_prior < 0.05 且 p < 0.05 时最多放大 2.5 倍）
    if spec.get("weak_cap") and w_prior < 0.05 and p < 0.05:
        base_m = float(spec["m_sell"] if D_f < 0 else spec["m_buy"])
        m = min(m, 2.5 * base_m)

    dH = _clamp(D_f * _odds(a, m), lo, hi)

    if spec.get("use_ctl") and q_ctl is not None and n_ctl > 0:
        if w_prior >= 0.20 or p >= 0.20:
            dH_ctl = _clamp(D_f - float(q_ctl) * (S_p - H_p), lo, hi)
            lam = (0.50 if n_ctl >= 2 else 0.25) * _clamp(float(ctl_downweight), 0.25, 1.0)
            dH = _clamp((1.0 - lam) * dH + lam * dH_ctl, lo, hi)
        elif spec.get("open_entry") and D_f > 0 and _is_finite(eff_E) and int(amt_est) == 0:
            rel_d = D_f / S_p
            excess = rel_d - max(0.0, float(q_ctl))
            if excess > 0.03 and float(eff_E) >= 0.35 and pos_prev <= 0.45:
                dH_ctl = _clamp(D_f - max(0.0, float(q_ctl)) * S_p, lo, hi)
                lam_open = 0.35 if n_ctl >= 2 else 0.20
                dH = _clamp((1.0 - lam_open) * dH + lam_open * dH_ctl, lo, hi)

    return dH


def update_high_evidence_channel(
    *,
    is_huijin_core: bool,
    was_in_channel: bool,
    low_streak_prev: int,
    p_prev: float,
    anchor_r: float,
) -> tuple[bool, int]:
    """v4.0 §3.2 #4 动态高证据核心通道 E_t^hi 带滞回缓冲判定契约（严格因果，p_prev 对拆合份不变）."""
    p = _clamp(float(p_prev), 0.0, 1.0) if _is_finite(p_prev) else 0.0
    anc = _clamp(float(anchor_r), 0.0, 1.0) if _is_finite(anchor_r) else 0.0
    if not is_huijin_core:
        if p >= 0.45:
            return True, 0
        if p < 0.35:
            return False, 0
        return bool(was_in_channel), 0

    if was_in_channel:
        if p < 0.25 and anc < 0.35:
            streak = int(low_streak_prev) + 1
            if streak >= 5:
                return False, streak
            return True, streak
        return True, 0
    if p >= 0.35:
        return True, 0
    return False, int(low_streak_prev)


def _compute_adaptive_thresholds(
    *,
    auto_enabled: bool,
    static_cfg: dict[str, Any],
    aum_prev_yi: float,
    hist_nt_ratios: list[float],
    b_s_pct: float = 0.65,
    manual_alert_flow_yi: float | None = None,
) -> dict[str, Any]:
    """
    v4.0 §3.4 无内生性稳健双锚标尺（分母严格取前日 t-1 总规模 A_prev）：
      - 锁定默认 b_s = 0.65%（支持设置切换 0.60% / 0.65% / 0.70%），b_m = 0.40 * b_s = 0.26%；
      - 滚动 120 个已核实日 R_120 = {|F_hat_k| / A_prev_k}，用 median + 2*1.4826*MAD 抗极端波段漂移；
      - 权重 w_hist = clip((n - 20) / 160, 0, 0.25) 线性渐进，零断崖跳变；
      - 硬下限 T_m >= 12.0亿，T_s >= max(30.0亿, 1.85 * T_m)。
    """
    bs_clamped = _clamp(float(b_s_pct) if _is_finite(b_s_pct) else 0.65, 0.40, 1.00)
    b_s = bs_clamped / 100.0
    b_m = 0.40 * b_s

    if not auto_enabled or not _is_finite(aum_prev_yi) or float(aum_prev_yi) <= 500.0:
        t_s = max(30.0, float(manual_alert_flow_yi if manual_alert_flow_yi is not None else static_cfg.get("strong_flow_yi", 120.0)))
        t_m = max(12.0, round(t_s * 0.40, 1))
        rot = round(max(12.0, 0.65 * t_m), 1)
        a_val = round(float(aum_prev_yi), 1) if _is_finite(aum_prev_yi) and float(aum_prev_yi) > 0 else 0.0
        return {
            "mode": "manual" if not auto_enabled else "auto",
            "version": "v4.0",
            "b_s_pct": round(bs_clamped, 2),
            "b_m_pct": round(b_m * 100.0, 3),
            "T_m": round(t_m, 1),
            "T_s": round(t_s, 1),
            "medium_flow_yi": round(t_m, 1),
            "strong_flow_yi": round(t_s, 1),
            "rotation_side_yi": rot,
            "alert_flow_yi": round(t_s, 1),
            "aum_prev_yi": a_val,
            "pool_aum_yi": a_val,
            "hist_weight": 0.0,
            "strong_aum_pct": round(t_s / a_val * 100.0, 2) if a_val > 0 else 0.0,
            "pool_strong_aum_pct": round(t_s / a_val * 100.0, 2) if a_val > 0 else 0.0,
        }

    A = float(aum_prev_yi)
    n = len(hist_nt_ratios)
    w_hist = _clamp((n - 20) / 160.0, 0.0, 0.25)
    if n >= 20:
        r120 = hist_nt_ratios[-120:]
        med = float(median(r120))
        mad = float(median([abs(x - med) for x in r120]))
        q_m = _clamp(med, 0.5 * b_m, 1.5 * b_m)
        q_s = _clamp(med + 2.0 * 1.4826 * mad, 0.5 * b_s, 1.5 * b_s)
    else:
        q_m, q_s = b_m, b_s

    t_m_raw = max(12.0, A * ((1.0 - w_hist) * b_m + w_hist * q_m))
    t_s_raw = max(30.0, A * max(1.85 * (t_m_raw / A), (1.0 - w_hist) * b_s + w_hist * q_s))
    t_m = round(t_m_raw, 1)
    t_s = round(t_s_raw, 1)
    rot = round(max(12.0, 0.65 * t_m_raw), 1)
    return {
        "mode": "auto",
        "version": "v4.0",
        "b_s_pct": round(bs_clamped, 2),
        "b_m_pct": round(b_m * 100.0, 3),
        "T_m": t_m,
        "T_s": t_s,
        "medium_flow_yi": t_m,
        "strong_flow_yi": t_s,
        "rotation_side_yi": rot,
        "alert_flow_yi": t_s,
        "aum_prev_yi": round(A, 1),
        "pool_aum_yi": round(A, 1),
        "hist_weight": round(w_hist, 4),
        "strong_aum_pct": round(t_s / A * 100.0, 2) if A > 0 else 0.0,
        "pool_strong_aum_pct": round(t_s / A * 100.0, 2) if A > 0 else 0.0,
    }


def evaluate_v4_lamp5_counter_cyclical(
    *,
    pos60_prev_pct: float,
    market_pct: float,
    F_hat_yi: float | None,
    T_m: float,
    vol_ratio: float = 1.0,
    data_stage: str = "VERIFIED",
) -> dict[str, Any]:
    """v4.0 §3.5 灯 5（逆周期位置与量能）：彻底删除旧版大额净流自耦合白送同向灯分支."""
    pos = _clamp(float(pos60_prev_pct), 0.0, 100.0) if _is_finite(pos60_prev_pct) else 50.0
    pct = float(market_pct) if _is_finite(market_pct) else 0.0
    vr = float(vol_ratio) if _is_finite(vol_ratio) else 1.0
    tm = max(1.0, float(T_m)) if _is_finite(T_m) else 12.0

    if data_stage == "VERIFIED" and F_hat_yi is not None and _is_finite(F_hat_yi):
        f_val = float(F_hat_yi)
        if pos >= 85.0 and f_val >= tm:
            return {
                "id": "counter_cyclical_context",
                "name": "逆周期位置与量能",
                "state": "neutral",
                "score": 20.0,
                "value_text": f"极高位申购警惕追涨 (60日分位 {pos:.0f}%)",
                "threshold_text": "低位≤40%托盘 · 回调承接 · 高位≥75%降温",
                "detail": f"沪深300 处于近60日价格区间 {pos:.0f}% 极高位，此时净买入不具备低位托底特征，显式降分警示追涨风险。",
            }
        if pos <= 40.0 and f_val >= tm:
            score = round(_clamp(74.0 + (40.0 - min(pos, 40.0)) * 0.5 + abs(min(0.0, pct)) * 8.0, 74.0, 100.0), 1)
            return {
                "id": "counter_cyclical_context",
                "name": "逆周期位置与量能",
                "state": "buy",
                "score": score,
                "value_text": f"低位逆势托盘 (60日分位 {pos:.0f}%)",
                "threshold_text": "低位≤40%托盘 · 回调承接 · 高位≥75%降温",
                "detail": f"沪深300 前日处于近60日价格区间 {pos:.0f}%（当日 {pct:+.2f}%），配合国家队净买入 {f_val:+.1f}亿，逆周期护盘特征显著。",
            }
        if pos < 75.0 and pct <= -0.35 and f_val >= tm:
            score = round(_clamp(70.0 + abs(min(0.0, pct)) * 8.0, 70.0, 94.0), 1)
            return {
                "id": "counter_cyclical_context",
                "name": "逆周期位置与量能",
                "state": "buy",
                "score": score,
                "value_text": f"回调逆势承接 (60日分位 {pos:.0f}%)",
                "threshold_text": "低位≤40%托盘 · 回调承接 · 高位≥75%降温",
                "detail": f"沪深300 前日处于近60日价格区间 {pos:.0f}% 且当日回撤 {pct:+.2f}%，配合国家队净买入 {f_val:+.1f}亿，呈现回调承接特征。",
            }
        if pct <= -0.35 and f_val >= tm:
            return {
                "id": "counter_cyclical_context",
                "name": "逆周期位置与量能",
                "state": "neutral",
                "score": 28.0,
                "value_text": f"中高位回调承接 (60日分位 {pos:.0f}%)",
                "threshold_text": "低位≤40%托盘 · 回调承接 · 高位≥75%降温",
                "detail": f"沪深300 处于近60日区间 {pos:.0f}% 中高位，虽当日回撤 {pct:+.2f}% 且净买入 {f_val:+.1f}亿，位置偏高按中性观察。",
            }
        if pos >= 75.0 and f_val <= -tm:
            score = round(_clamp(72.0 + max(0.0, pos - 75.0) * 0.7 + max(0.0, pct) * 8.0, 72.0, 100.0), 1)
            return {
                "id": "counter_cyclical_context",
                "name": "逆周期位置与量能",
                "state": "sell",
                "score": score,
                "value_text": f"高位逢高降温 (60日分位 {pos:.0f}%)",
                "threshold_text": "低位≤40%托盘 · 回调承接 · 高位≥75%降温",
                "detail": f"沪深300 前日处于近60日价格区间 {pos:.0f}%（当日 {pct:+.2f}%），配合国家队净卖出 {f_val:+.1f}亿，符合逆周期降温特征。",
            }
        if pos > 40.0 and pct >= 0.60 and f_val <= -tm:
            score = round(_clamp(68.0 + max(0.0, pct) * 8.0, 68.0, 94.0), 1)
            return {
                "id": "counter_cyclical_context",
                "name": "逆周期位置与量能",
                "state": "sell",
                "score": score,
                "value_text": f"反弹逢涨减仓 (60日分位 {pos:.0f}%)",
                "threshold_text": "低位≤40%托盘 · 回调承接 · 高位≥75%降温",
                "detail": f"沪深300 前日处于近60日价格区间 {pos:.0f}% 且当日反弹 {pct:+.2f}%，配合国家队净卖出 {f_val:+.1f}亿，呈现逢涨减仓特征。",
            }
        if pct >= 0.60 and f_val <= -tm:
            return {
                "id": "counter_cyclical_context",
                "name": "逆周期位置与量能",
                "state": "neutral",
                "score": 30.0,
                "value_text": f"低位反弹净流出 (60日分位 {pos:.0f}%)",
                "threshold_text": "低位≤40%托盘 · 回调承接 · 高位≥75%降温",
                "detail": f"沪深300 处于近60日区间 {pos:.0f}% 低位，当日反弹 {pct:+.2f}% 出现净流出 {f_val:+.1f}亿，不构成高位降温信号。",
            }
        return {
            "id": "counter_cyclical_context",
            "name": "逆周期位置与量能",
            "state": "neutral",
            "score": 24.0,
            "value_text": f"位置中性 (60日分位 {pos:.0f}%)",
            "threshold_text": "低位≤40%托盘 · 回调承接 · 高位≥75%降温",
            "detail": f"沪深300 前日处于近60日价格区间 {pos:.0f}%（当日 {pct:+.2f}%），未见明显低位护盘或高位减仓信号。",
        }

    # 未核实日（MARKET_PRELIM / SHARES_PARTIAL）盘面逆周期初判
    if pos <= 40.0 and pct <= 0.50 and vr >= 1.35:
        score = round(_clamp(65.0 + abs(min(0.0, pct)) * 10.0, 65.0, 92.0), 1)
        return {
            "id": "counter_cyclical_context",
            "name": "逆周期位置与量能",
            "state": "buy",
            "score": score,
            "value_text": f"低位放量疑似托盘 (60日分位 {pos:.0f}%)",
            "threshold_text": "低位≤40%放量托盘 / 高位≥75%巨量降温",
            "detail": f"沪深300 位于60日区间 {pos:.0f}%（{pct:+.2f}%），核心宽基量比 {vr:.2f}x 显著放量，待份额核实。",
        }
    if pos < 75.0 and pct <= -0.60 and vr >= 1.35:
        score = round(_clamp(65.0 + abs(min(0.0, pct)) * 10.0, 65.0, 92.0), 1)
        return {
            "id": "counter_cyclical_context",
            "name": "逆周期位置与量能",
            "state": "buy",
            "score": score,
            "value_text": f"回调放量疑似承接 (60日分位 {pos:.0f}%)",
            "threshold_text": "低位≤40%放量托盘 / 高位≥75%巨量降温",
            "detail": f"沪深300 位于60日区间 {pos:.0f}%（{pct:+.2f}%），回撤伴随核心宽基量比 {vr:.2f}x 放量，待份额核实。",
        }
    if pos >= 75.0 and pct >= 0.0 and vr >= 1.80:
        return {
            "id": "counter_cyclical_context",
            "name": "逆周期位置与量能",
            "state": "sell",
            "score": 65.0,
            "value_text": f"高位巨量留意派发 (60日分位 {pos:.0f}%)",
            "threshold_text": "低位≤40%放量托盘 / 高位≥75%巨量降温",
            "detail": f"沪深300 位于60日区间 {pos:.0f}% 高位且宽基巨量（{vr:.2f}x），关注盘后份额是否净赎回。",
        }
    return {
        "id": "counter_cyclical_context",
        "name": "逆周期位置与量能",
        "state": "neutral",
        "score": 20.0,
        "value_text": f"盘面常态 (60日分位 {pos:.0f}%)",
        "threshold_text": "低位≤40%放量托盘 / 高位≥75%巨量降温",
        "detail": f"沪深300 位于60日区间 {pos:.0f}%（{pct:+.2f}%），无份额前量价关系保持中性待核实。",
    }


def compute_v4_nt_confidence(
    *,
    lamps: list[dict[str, Any]],
    F_hat_yi: float | None,
    verdict_code: str,
    data_stage: str = "VERIFIED",
    prelim_dir: str | None = None,
    rotation_score: float | None = None,
) -> float:
    """v4.0 §3.5 固定权重方向感知综合强度分（永不重归一化，反向亮灯显式扣分，覆盖全状态边界）."""
    if verdict_code == "ROTATION":
        if rotation_score is not None and _is_finite(rotation_score):
            return round(_clamp(float(rotation_score), 0.0, 100.0), 1)
        raw = sum(
            V4_LAMP_WEIGHTS.get(l["id"], 0.0)
            * (0.0 if l.get("state") == "na" else _clamp(float(l.get("score") or 0.0), 0.0, 100.0))
            for l in lamps
        )
        return round(_clamp(raw, 0.0, 100.0), 1)

    d_star: str | None = None
    if data_stage == "VERIFIED" and F_hat_yi is not None and _is_finite(F_hat_yi) and abs(float(F_hat_yi)) > 1e-9:
        d_star = "buy" if float(F_hat_yi) > 0.0 else "sell"
    elif data_stage != "VERIFIED" and prelim_dir in ("buy", "sell"):
        d_star = prelim_dir

    total = 0.0
    for l in lamps:
        w = V4_LAMP_WEIGHTS.get(l["id"], 0.0)
        st = str(l.get("state") or "na")
        sc = _clamp(float(l.get("score") or 0.0), 0.0, 100.0)
        if st == "na":
            contrib = 0.0
        elif d_star is None:
            contrib = min(sc, 45.0) if st == "neutral" else 0.0
        elif st == d_star:
            contrib = sc
        elif st == "neutral":
            contrib = min(sc, 45.0)
        else:
            # 反向亮灯显式扣分，严禁异向正向相加
            contrib = -sc
        total += w * contrib

    score = _clamp(total, 0.0, 100.0)
    if verdict_code == "UNCERTAIN":
        score = min(score, 49.0)
    elif d_star is None:
        score = min(score, 45.0)
    return round(score, 1)


def _compute_causal_series_features(series: list[tuple[str, float, float | None]]) -> dict[str, dict[str, float]]:
    """
    给定按 trade_date 升序排列的 (trade_date, price, pct_chg_pct_or_None) 序列，
    计算严格因果（t-1 及以前，零当日泄露）pos60_prev (0..1)、sigma20_prev (>=0.004) 与当日 ret (小数)。
    """
    out: dict[str, dict[str, float]] = {}
    closes: list[float] = []
    rets: list[float] = []
    for i, (d, px, pct) in enumerate(series):
        if pct is not None and _is_finite(pct):
            ret = float(pct) / 100.0
        elif i > 0 and closes[i - 1] > 0:
            ret = (px - closes[i - 1]) / closes[i - 1]
        else:
            ret = 0.0

        if i >= 20:
            w60 = closes[max(0, i - 60):i]
            lo60, hi60 = min(w60), max(w60)
            pos_prev = (closes[i - 1] - lo60) / (hi60 - lo60) if hi60 > lo60 else 0.5
            sig20 = _sample_std(rets[i - 20:i])
        else:
            pos_prev = 0.5
            sig20 = 0.012

        out[d] = {
            "close": px,
            "ret": ret,
            "pos_prev": _clamp(pos_prev, 0.0, 1.0),
            "sigma20_prev": max(sig20, 0.004),
        }
        closes.append(px)
        rets.append(ret)
    return out
