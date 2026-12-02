"""GJDJK v4.0 统一量化核心分析引擎（V4_LOCKED）：
1. 精确官方 NAV 拆合份与净流估值（叠加份额方向交叉确认，0 分红/暴涨误报，缺 NAV 时启发式隔离）
2. 严格 PIT（无 early break）双锚点解析（实名 Tier A+B Top-10 + 后实名 cyrjg 直接机构上界）与披露日重放修订（不计入当日交易）
3. 断锚冷启动安全比例截顶初始化（严格 (direct_inst_shares/1e8)/total_shares_yi 单位换算，杜绝 1e8 失真）
4. 守恒库存递推（0 <= L_t <= H_t <= U_t <= S_t）+ 同精确指数对照残差 + 对称真实成交效率/流冲击/双向逆周期调制 + 弱通道 2.5x 赔率守卫（彻底删除旧版鸽笼与零匹配回退）
5. 真实 9 条联合情景路径 (m_buy, m_sell) in {0.5, 1.0, 2.0}^2 + M4 诊断对照留档
6. 无内生性 t-1 AUM 稳健 MAD 双锚标尺（默认 b_s=0.65%/b_m=0.26%，支持 0.60%/0.65%/0.70% 档位）与统一状态机（含 UNCERTAIN 跨零拒判）
7. 带滞回缓冲的动态高证据核心通道 E_t^hi + 固定权重永不重归一化 5 维信号灯（灯 5 去自耦合 + 方向感知 nt_confidence 反向扣分）+ 独立 12 核 tail_badge
"""

from __future__ import annotations

import bisect
import math
import re
from collections import defaultdict
from datetime import datetime
from statistics import median
from typing import Any

from src.config import get_control_etf_map, get_etf_map, get_group_map, load_watchlist
from src.db import Database
from src.direction_engine import (
    INDEX_STYLE_MAP,
    WaveRegimeTracker,
    compute_untruncated_control_residual,
    detect_new_channel_candidates,
    evaluate_direction_layer,
    infer_event_market_scope,
    resolve_active_official_events,
)
from src.fetchers.holdings_ann import load_policy_events_seed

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


class NationalTeamAnalyzer:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.cfg = load_watchlist()
        self.etf_map = get_etf_map()
        self.control_etf_map = get_control_etf_map()
        self.group_map = get_group_map()
        self.thresholds = self.cfg.get("thresholds", {})
        # 严格 12 只静态汇金宽基核心池（用于 VERIFIED 完备性硬门控与 12 核 tail_badge 口径）
        self.huijin_core_codes: set[str] = {
            c for c, m in self.etf_map.items() if bool(m.get("huijin_core"))
        }
        self.exact_index_map: dict[str, str] = {
            c: str(m.get("exact_index") or self.group_map.get(m.get("group", ""), {}).get("benchmark") or "000300")
            for c, m in self.etf_map.items()
        }
        self.latest_scale: dict[str, Any] = {}

    def _load_control_pool_daily_q(
        self, trading_calendar: list[str] | None = None
    ) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """
        读取精选对照池 control_etf_daily 并用官方 NAV 精确拆合份计算逐日同精确指数对照流率 q_j：
          - 严格校验相邻交易日连续性（prev_r['d'] == prev_td_map[d]），绝不在中间缺日时跨多日合并流率；
          - 严格要求前日 p_nav > 0，绝不回退默认 p_nav=1.0 扭曲 1.5 亿规模门槛；
          - 返回 {(trade_date, exact_index): [{code, q_j, q_j_unclamped, aum_prev_yi, insurer_risk, style}, ...]}。
        """
        raw = self.db.get_all_control_etf_daily()
        if not raw:
            return {}
        by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in raw:
            by_code[r["code"]].append(r)

        cal_sorted = sorted(set(trading_calendar or []))
        prev_td_map: dict[str, str] = {
            cal_sorted[i]: cal_sorted[i - 1] for i in range(1, len(cal_sorted))
        }

        out: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for code, series in by_code.items():
            series.sort(key=lambda x: x["trade_date"])
            meta = self.control_etf_map.get(code, {})
            ex_idx = str(meta.get("exact_index") or (series[0].get("exact_index") or ""))
            if not ex_idx:
                continue
            ins_risk = bool(meta.get("insurer_risk", False))
            style = INDEX_STYLE_MAP.get(ex_idx, "broad")
            prev_r: dict[str, Any] | None = None
            zero_flow_hist: list[int] = []
            for row in series:
                d = row["trade_date"]
                sh = float(row["total_shares"]) if _is_finite(row.get("total_shares")) and float(row["total_shares"]) > 0 else None
                nav = float(row["nav"]) if _is_finite(row.get("nav")) and float(row["nav"]) > 0 else None
                nav_pct = float(row["nav_pct_chg"]) / 100.0 if _is_finite(row.get("nav_pct_chg")) else None
                fhsp = str(row.get("fhsp") or "")
                if sh is not None and prev_r is not None:
                    if prev_td_map:
                        expected_prev = prev_td_map.get(d)
                        is_adjacent = expected_prev is not None and prev_r["d"] == expected_prev
                    else:
                        gap = _days_between(prev_r["d"], d)
                        is_adjacent = 0 < gap <= 5
                    p_sh = prev_r["sh"]
                    p_nav = prev_r["nav"]
                    if is_adjacent and p_nav is not None and p_nav > 0:
                        is_sp, a_t, sp_st = detect_split_factor(
                            p_nav=p_nav,
                            nav=nav,
                            nav_pct=nav_pct,
                            p_sh=p_sh,
                            sh=sh,
                            p_cl=p_nav,
                            cl=nav,
                            fhsp=fhsp,
                        )
                        if sp_st in ("ok", "split_adjusted"):
                            sp_adj = (p_sh * a_t if is_sp else p_sh) / 1e8
                            d_yi = (sh - (p_sh * a_t if is_sp else p_sh)) / 1e8
                            aum_prev = (p_sh / 1e8) * p_nav
                            z20 = (
                                sum(zero_flow_hist[-20:]) / len(zero_flow_hist[-20:])
                                if len(zero_flow_hist) >= 5
                                else 0.0
                            )
                            if sp_adj > 0 and aum_prev >= 1.5:
                                q_raw = d_yi / sp_adj
                                q_j = _clamp(q_raw, -0.10, 0.10)
                                q_j_unclamped = _clamp(q_raw, -0.50, 0.50)
                                out[(d, ex_idx)].append(
                                    {
                                        "code": code,
                                        "q_j": q_j,
                                        "q_j_unclamped": q_j_unclamped,
                                        "aum_prev_yi": aum_prev,
                                        "d_yi": d_yi,
                                        "zero_rate_20d": z20,
                                        "insurer_risk": ins_risk,
                                        "style": style,
                                    }
                                )
                            zero_flow_hist.append(1 if abs(d_yi) < 1e-4 else 0)
                if sh is not None:
                    prev_r = {"d": d, "sh": sh, "nav": nav}
        return out

    @staticmethod
    def _extract_explicit_halt_date(title: str) -> str | None:
        """从停牌公告标题解析显式停牌日期（如 '2023年7月18日停牌'），若无显式日期返回 None."""
        m = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日[^，。；]{0,12}(?:停牌|折算|合并|分拆)", title)
        if m:
            try:
                return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            except Exception:
                return None
        return None

    def _load_pit_halt_split_map(self) -> dict[str, list[tuple[str, str, str | None]]]:
        """
        加载 JJGG 官方本基金停牌/折算/合并公告，返回 code -> [(published_at, event_date, explicit_halt_date), ...]：
          - 剔除纯复牌/恢复交易/合并结果公告（不含停牌字样）与历史遗留估值调整噪声；
          - 严格按 published_at <= d 因果豁免。
        """
        events = self.db.get_aux_events("HALT_SPLIT", limit=5000)
        by_code: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
        _bad_val_kw = ("估值调整", "估值方法", "停牌证券", "停牌股票", "停牌个股", "调整估值")
        for ev in events:
            c = str(ev.get("code") or "")
            title = str(ev.get("title") or "")
            if any(bk in title for bk in _bad_val_kw):
                continue
            if any(rk in title for rk in ("复牌", "恢复交易", "合并结果")) and "停牌" not in title:
                continue
            pub_d = str(ev.get("published_at") or ev.get("event_date") or "")[:10]
            eff_d = str(ev.get("event_date") or pub_d)[:10]
            if c and len(pub_d) == 10 and len(eff_d) == 10:
                exp_d = self._extract_explicit_halt_date(title)
                by_code[c].append((pub_d, eff_d, exp_d))
        return by_code

    def _load_all_pit_announcements(self) -> list[dict[str, Any]]:
        """合并库内官方事件与静态可审计种子（严格 PIT 使用，绝不前视）."""
        merged: dict[str, dict[str, Any]] = {}
        for ev in load_policy_events_seed():
            merged[ev["ann_id"]] = ev
        for ev in self.db.get_all_announcements_chronological():
            merged[ev["ann_id"]] = ev
        return sorted(merged.values(), key=lambda x: (x["publish_date"], x["ann_id"]))

    def _is_huijin_core(self, code: str) -> bool:
        return code in self.huijin_core_codes

    @staticmethod
    def _resolve_point_in_time_anchor(
        code: str,
        trade_date: str,
        holdings_timeline: dict[str, list[dict[str, Any]]],
    ) -> dict[str, Any] | None:
        """严格时点一致（Point-in-Time）底牌查询（无 early break，防乱序修订漏报）."""
        return resolve_pit_snap(holdings_timeline.get(code, []), trade_date)

    def _compute_all_causal_benchmarks(
        self, by_code_etf: dict[str, list[dict[str, Any]]]
    ) -> tuple[
        dict[str, dict[str, dict[str, Any]]],
        dict[tuple[str, str], dict[str, float]],
        dict[tuple[str, str], dict[str, float]],
    ]:
        """
        构建全部基准指数（含 000010 上证180）的严格因果特征，以及每只 ETF 自身复权净值序列的严格因果回退特征。
        严禁跨指数错配替代（如 560070/560170 或 000010 缺失时统一回退 ETF 自身复权 NAV）。
        """
        bm_by_date: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        bm_feat: dict[tuple[str, str], dict[str, float]] = {}

        for bm in self.cfg.get("benchmarks", []):
            bm_code = bm["code"]
            series = self.db.get_all_benchmarks(bm_code, limit=None)
            pts: list[tuple[str, float, float | None]] = []
            for row in series:
                bm_by_date[row["trade_date"]][bm_code] = row
                c = row.get("close")
                if _is_finite(c) and float(c) > 0:
                    pts.append((row["trade_date"], float(c), row.get("pct_chg")))
            feats = _compute_causal_series_features(pts)
            for d, fv in feats.items():
                bm_feat[(bm_code, d)] = fv

        # 每只 ETF 自身复权净值序列回退特征（acc_nav 优先，否则 nav_pct_chg 连乘，否则复权 close）
        etf_self_feat: dict[tuple[str, str], dict[str, float]] = {}
        for code, series in by_code_etf.items():
            pts_self: list[tuple[str, float, float | None]] = []
            adj_px = 1.0
            for r in series:
                d = r["trade_date"]
                acc_nav = r.get("acc_nav")
                nav_pct = r.get("nav_pct_chg")
                pct_c = r.get("pct_chg")
                cl = r.get("close")
                if _is_finite(acc_nav) and float(acc_nav) > 0:
                    val_px = float(acc_nav)
                    val_pct = float(nav_pct) if _is_finite(nav_pct) else None
                elif _is_finite(nav_pct):
                    adj_px *= (1.0 + float(nav_pct) / 100.0)
                    val_px = adj_px
                    val_pct = float(nav_pct)
                elif _is_finite(pct_c):
                    adj_px *= (1.0 + float(pct_c) / 100.0)
                    val_px = adj_px
                    val_pct = float(pct_c)
                elif _is_finite(cl) and float(cl) > 0:
                    val_px = float(cl)
                    val_pct = None
                else:
                    continue
                pts_self.append((d, val_px, val_pct))
            feats_self = _compute_causal_series_features(pts_self)
            for d, fv in feats_self.items():
                etf_self_feat[(code, d)] = fv

        return bm_by_date, bm_feat, etf_self_feat

    def recompute_all(
        self,
        target_dates: set[str] | None = None,
        min_log_date: str | None = None,
        lease_owner_id: str | None = None,
        enable_wave_regime: bool = True,
        spec_mode: str = "v4.5",
    ) -> int:
        """
        v4.5 全量严格因果重算引擎（兼容 spec_mode='v4_locked'）：
          1) Step 1：精确 NAV 拆合份与净申赎、20日中位数常态量比、DB 5日尾盘基线、真实成交效率 eff_ratio；
          2) Step 2 & 3 & 4：单趟因果按日期正序推进（F2 对照池僵尸零流降权 + 9情景库存守恒 + F3 狂热日库存缓冲隔离 + Layer 2 三速引擎）；
          3) 单次原子短事务发布 etf_daily 派生列 + etf_inventory_daily + daily_logs（100% 保护 user_notes）。
        """
        raw_rows = self.db.get_all_etf_daily()
        if not raw_rows:
            return 0

        by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in raw_rows:
            by_code[r["code"]].append(r)

        derived_updates: list[dict[str, Any]] = []
        enriched_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
        row_idx: dict[tuple[str, str], dict[str, Any]] = {}
        earliest_code_date: dict[str, str] = {}
        latest_code_date: dict[str, str] = {}
        first_share_dates: list[str] = []
        main_zero20: dict[tuple[str, str], float] = {}

        # === Step 1: 精确拆合份、净流、20日中位量比、5日尾盘基线、真实成交效率 ===
        for code, series in by_code.items():
            series.sort(key=lambda x: x["trade_date"])
            amt_window: list[float] = []
            tail_amt_window: list[float] = []
            zero_flow_hist_m: list[int] = []
            prev_share_row: dict[str, Any] | None = None
            prev_trading_had_missing_shares = False
            prev_close_val: float | None = None

            for row in series:
                d = row["trade_date"]
                close = float(row["close"]) if _is_finite(row.get("close")) and float(row["close"]) > 0 else 0.0
                if close <= 0:
                    # 忽略任何无有效收盘价的幽灵行（如周末净值/停牌残留），避免伪造交易日日志或破坏停牌豁免
                    continue
                if code not in earliest_code_date:
                    earliest_code_date[code] = d
                latest_code_date[code] = d

                nav = float(row["nav"]) if _is_finite(row.get("nav")) and float(row["nav"]) > 0 else close
                nav_pct = float(row["nav_pct_chg"]) / 100.0 if _is_finite(row.get("nav_pct_chg")) else None
                fhsp = str(row.get("fhsp") or "")

                pct_chg = row.get("pct_chg")
                if not _is_finite(pct_chg) and prev_close_val and prev_close_val > 0 and close > 0:
                    pct_chg = round((close - prev_close_val) / prev_close_val * 100.0, 3)
                    row["pct_chg"] = pct_chg
                if close > 0:
                    prev_close_val = close

                amt = float(row["amount"]) if _is_finite(row.get("amount")) else 0.0
                amt_est = int(row.get("amount_is_estimated") or 0)
                if len(amt_window) >= 5:
                    med20 = float(median(amt_window[-20:]))
                    amt_ratio = (amt / med20) if med20 > 0 else 1.0
                else:
                    med20 = amt if amt > 0 else None
                    amt_ratio = 1.0 if amt > 0 else None
                if amt > 0:
                    amt_window.append(amt)

                # DB 持久化的近 5 个完整日尾盘基线
                tail_amt = row.get("tail_amount")
                tail_share = row.get("tail_share")
                tail_ma5: float | None = None
                tail_ratio: float | None = row.get("tail_ratio") if _is_finite(row.get("tail_ratio")) else None
                if _is_finite(tail_amt) and _is_finite(tail_share) and float(tail_amt) >= 0:
                    t_amt_f = float(tail_amt)
                    if len(tail_amt_window) >= 2:
                        base_t = sum(tail_amt_window[-5:]) / len(tail_amt_window[-5:])
                        tail_ma5 = round(base_t, 2) if base_t > 0 else None
                        tail_ratio = round(t_amt_f / base_t, 3) if base_t > 0 else None
                    elif tail_ratio and tail_ratio > 0 and t_amt_f > 0:
                        tail_ma5 = round(t_amt_f / tail_ratio, 2)
                    else:
                        tail_ma5 = None
                        tail_ratio = None
                    if t_amt_f > 0:
                        tail_amt_window.append(t_amt_f)
                else:
                    tail_ma5 = None
                    tail_ratio = None

                total_shares = float(row["total_shares"]) if _is_finite(row.get("total_shares")) and float(row["total_shares"]) > 0 else None
                share_delta: float | None = None
                net_flow_yi: float | None = None
                D_yi: float | None = None
                F_yi: float | None = None
                S_prev_yi: float | None = None
                aum_prev_yi: float | None = None
                split_factor = 1.0
                is_split = False
                flow_status = "missing_shares"

                # A_prev = S_{t-1} * P_{t-1} 严格依赖前一日数据，即使当日尚未公布份额（MARKET_PRELIM / SHARES_PARTIAL）也应精确计算
                gap_days_prev: int | None = None
                p_sh = 0.0
                p_cl = close
                p_nav = close
                if prev_share_row is not None:
                    gap_days_prev = _days_between(prev_share_row["trade_date"], d)
                    p_sh = float(prev_share_row["total_shares"])
                    p_cl = float(prev_share_row["close"]) if _is_finite(prev_share_row.get("close")) and float(prev_share_row["close"]) > 0 else close
                    p_nav = float(prev_share_row["nav"]) if _is_finite(prev_share_row.get("nav")) and float(prev_share_row["nav"]) > 0 else p_cl
                    if gap_days_prev <= 12 and not prev_trading_had_missing_shares:
                        S_prev_yi = p_sh / 1e8
                        aum_prev_yi = S_prev_yi * p_nav if p_nav > 0 else None

                if total_shares is not None:
                    first_share_dates.append(d)
                    if prev_share_row is None:
                        flow_status = "missing_prev"
                    elif gap_days_prev is not None and gap_days_prev > 12:
                        flow_status = "gap_too_large"
                    elif prev_trading_had_missing_shares:
                        # 前一交易日有行情但缺失官方份额：严禁将跨多日份额差额合并冒充单日流量，标 gap 且单日流量置 NULL
                        flow_status = "gap"
                    else:
                        is_sp, a_t, sp_status = detect_split_factor(
                            p_nav=p_nav,
                            nav=nav,
                            nav_pct=nav_pct,
                            p_sh=p_sh,
                            sh=total_shares,
                            p_cl=p_cl,
                            cl=close,
                            fhsp=fhsp,
                        )
                        is_split = is_sp
                        split_factor = a_t
                        if sp_status == "split_adjusted":
                            adj_prev_sh = a_t * p_sh
                            share_delta = total_shares - adj_prev_sh
                            D_yi = share_delta / 1e8
                            if nav > 0:
                                F_yi = D_yi * nav
                                net_flow_yi = round(F_yi, 3)
                                flow_status = "split_adjusted"
                            else:
                                share_delta = D_yi = None
                                flow_status = "missing_price"
                        elif sp_status == "split":
                            # 缺官方 NAV 复权涨跌幅的启发式折算：隔离当日流量置 NULL
                            flow_status = "split"
                            share_delta = None
                            D_yi = None
                            F_yi = None
                            net_flow_yi = None
                        elif nav > 0:
                            share_delta = total_shares - p_sh
                            D_yi = share_delta / 1e8
                            F_yi = D_yi * nav
                            net_flow_yi = round(F_yi, 3)
                            flow_status = "ok"
                        else:
                            flow_status = "missing_price"

                    prev_share_row = {"trade_date": d, "total_shares": total_shares, "close": close, "nav": nav}
                    prev_trading_had_missing_shares = False
                else:
                    if prev_share_row is not None:
                        prev_trading_had_missing_shares = True

                if flow_status in ("ok", "split_adjusted") and D_yi is not None:
                    z20_m = (
                        sum(zero_flow_hist_m[-20:]) / len(zero_flow_hist_m[-20:])
                        if len(zero_flow_hist_m) >= 5
                        else 0.0
                    )
                    main_zero20[(code, d)] = z20_m
                    zero_flow_hist_m.append(1 if abs(float(D_yi)) < 1e-4 else 0)

                eff_ratio: float | None = None
                if F_yi is not None and amt > 0 and amt_est == 0:
                    eff_ratio = round(abs(F_yi) * 1e8 / amt, 6)

                row["amount_ma20"] = round(med20, 2) if med20 is not None else None
                row["amount_ratio"] = round(amt_ratio, 3) if amt_ratio is not None else None
                row["share_delta"] = round(share_delta, 2) if share_delta is not None else None
                row["net_flow_yi"] = net_flow_yi
                row["flow_status"] = flow_status
                row["split_factor"] = round(split_factor, 6)
                row["eff_ratio"] = eff_ratio
                row["tail_ma5"] = tail_ma5
                row["tail_ratio"] = tail_ratio
                # 内部高精度未舍入字段供 V4_LOCKED 引擎使用
                row["_nav_eff"] = nav
                row["_S_yi"] = total_shares / 1e8 if total_shares is not None else None
                row["_S_prev_yi"] = S_prev_yi
                row["_aum_prev_yi"] = aum_prev_yi
                row["_D_yi"] = D_yi
                row["_F_yi"] = F_yi
                row["_a_t"] = split_factor
                row["_is_split"] = is_split
                row["_amt_est"] = amt_est
                row["_exact_index"] = self.exact_index_map.get(code, "000300")

                derived_updates.append(
                    {
                        "trade_date": d,
                        "code": code,
                        "pct_chg": row.get("pct_chg"),
                        "amount_ma20": row["amount_ma20"],
                        "amount_ratio": row["amount_ratio"],
                        "share_delta": row["share_delta"],
                        "net_flow_yi": row["net_flow_yi"],
                        "flow_status": row["flow_status"],
                        "split_factor": row["split_factor"],
                        "eff_ratio": row["eff_ratio"],
                        "tail_ma5": row["tail_ma5"],
                        "tail_ratio": row["tail_ratio"],
                    }
                )
                enriched_by_date[d].append(row)
                row_idx[(code, d)] = row

        # === 构建严格因果基准特征 + ETF 自身复权 NAV 回退 ===
        bm_by_date, bm_feat, etf_self_feat = self._compute_all_causal_benchmarks(by_code)

        def _get_etf_market_feat(code: str, d: str) -> dict[str, float]:
            ex_idx = self.exact_index_map.get(code, "")
            if ex_idx and (ex_idx, d) in bm_feat:
                return bm_feat[(ex_idx, d)]
            # 560070/560170 或 000010 不可得时严禁跨指数借用，回退 ETF 自身复权 NAV 序列
            if (code, d) in etf_self_feat:
                return etf_self_feat[(code, d)]
            return {"close": 0.0, "ret": 0.0, "pos_prev": 0.5, "sigma20_prev": 0.012}

        # === 加载双锚点时间线 ===
        named_snaps = self.db.get_holdings_timeline()
        # 若使用 etf_holdings_raw，补充传入 earliest_code_date 使上市交易公告书 PIT 精确对齐
        if self.db.get_all_holdings_raw():
            named_snaps = self.db.get_holdings_raw_timeline(first_trade_map=earliest_code_date)
        struct_snaps = self.db.get_holder_structure_timeline()

        # 判断是否处于断锚冷启动状态（本地首个有效份额日晚于最新定期实名报告期，如 d_start > 2025-12-31）
        d_first_share = min(first_share_dates) if first_share_dates else ""
        std_named_rds = [
            s["report_date"]
            for c, lst in named_snaps.items()
            for s in lst
            if s.get("is_std", True) or c in self.huijin_core_codes
        ]
        all_named_rds = std_named_rds or [s["report_date"] for lst in named_snaps.values() for s in lst]
        max_named_rd = max(all_named_rds) if all_named_rds else ""
        cold_start_broken_anchor = bool(d_first_share and max_named_rd and d_first_share > max_named_rd)

        settings = self.db.get_settings()
        auto_calibrate = bool(settings.get("auto_calibrate_thresholds", True))
        b_s_pct = float(settings.get("scale_bs_pct", 0.65))
        manual_alert_flow = float(settings.get("alert_flow_yi", 150.0))

        dates_sorted = sorted(enriched_by_date.keys())
        date_to_idx = {d: i for i, d in enumerate(dates_sorted)}
        bm_cal_dates = [td for (bc, td) in bm_feat.keys() if bc == "000300"]
        trading_calendar = sorted(set(dates_sorted) | set(bm_cal_dates))
        cal_date_to_idx = {d: i for i, d in enumerate(trading_calendar)}
        global_first_date = dates_sorted[0] if dates_sorted else ""
        full_universe_mode = len(earliest_code_date) >= 15

        # 加载精选对照池流率（严格相邻交易日）、JJGG 官方停牌/折算公告、以及官方主体事件（严格 PIT 零前视）
        control_pool_q = self._load_control_pool_daily_q(trading_calendar=trading_calendar)
        halt_split_map = self._load_pit_halt_split_map()
        all_pit_announcements = self._load_all_pit_announcements()

        # === Step 2, 3 & 4: 单趟全因果按日期正序推进（9联合情景 + M4 + 对照池治理 + 狂热防护 + Layer 2 三速引擎）===
        base_spec = V4_LOCKED_BASE_SPEC if spec_mode == "v4_locked" else V45_PROD_SPEC
        use_f2_gov = bool(base_spec.get("f2_zombie_governance"))
        use_unclamped_ctl = bool(base_spec.get("unclamped_ctl"))
        use_frenzy_guard = bool(base_spec.get("frenzy_guard"))

        all_paths: dict[str, dict[str, Any]] = {}
        for mb, ms in SCENARIO_GRID_9:
            key = f"b{int(round(mb * 10)):02d}_s{int(round(ms * 10)):02d}"
            all_paths[key] = dict(base_spec, m_buy=mb, m_sell=ms)
        all_paths["M4"] = dict(M4_DIAG_SPEC)
        center_key = "b10_s10"
        grid_keys = [f"b{int(round(mb * 10)):02d}_s{int(round(ms * 10)):02d}" for mb, ms in SCENARIO_GRID_9]

        path_states: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in all_paths}
        ctl_cache: dict[tuple[str, str], tuple[float | None, int, float]] = {}
        day_pit_info: dict[str, dict[str, dict[str, Any]]] = {}
        day_q_by_idx: dict[str, dict[str, tuple[float | None, int, bool]]] = {}
        day_style_base: dict[str, dict[str, float | None]] = {}
        day_etf_inv: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        inventory_rows_to_write: list[dict[str, Any]] = []
        frenzy_dates: set[str] = set()

        # 动态高证据核心通道 E_t^hi 状态（仅依 center 路径严格因果更新）
        hi_channel_state: dict[str, tuple[bool, int]] = {
            c: (c in self.huijin_core_codes, 0) for c in self.etf_map
        }
        day_hi_channel: dict[str, set[str]] = {}

        hist_nt_ratios: list[float] = []
        rolling_F_slots: list[float | None] = []
        rolling_core_F_slots: list[float | None] = []
        rolling_r_ff_slots: list[float | None] = []
        wave_tracker = WaveRegimeTracker(
            cooldown_trading_days=5,
            weekly_wave_mult=2.5,
            confirm_10d_mult=3.5,
            flash_mult=2.0,
        )
        last_valid_aum_by_code: dict[str, tuple[str, float]] = {}
        buy_streak = 0
        sell_streak = 0
        daily_logs_all: dict[str, dict[str, Any]] = {}
        prev_processed_date: str | None = None

        def _trading_day_gap(d1: str, d2: str) -> int:
            if d1 in cal_date_to_idx and d2 in cal_date_to_idx:
                return cal_date_to_idx[d2] - cal_date_to_idx[d1]
            i1 = bisect.bisect_left(trading_calendar, d1)
            i2 = bisect.bisect_left(trading_calendar, d2)
            return i2 - i1

        for d in dates_sorted:
            day_rows = enriched_by_date[d]
            pit_info: dict[str, dict[str, Any]] = {}
            for r in day_rows:
                code = r["code"]
                ns = resolve_pit_snap(named_snaps.get(code, []), d)
                ss = resolve_pit_snap(struct_snaps.get(code, []), d)
                pit_info[code] = compute_effective_pit_anchor(
                    ns=ns,
                    ss=ss,
                    trade_date=d,
                    w_zero=base_spec["w_zero"],
                    cap_w_by_struct=True,
                )
            day_pit_info[d] = pit_info

            # 更新当日动态高证据核心通道 E_t^hi（严格使用 t-1 滞后库存占比 p_prev + 修复后的受限衰减实名锚）
            e_hi_today: set[str] = set()
            center_state_map = path_states[center_key]
            for r in day_rows:
                code = r["code"]
                cst = center_state_map.get(code)
                if cst is not None and cst["S_last"] > 0:
                    p_prev_chan = _clamp(cst["H"] / cst["S_last"], 0.0, 1.0)
                else:
                    p_prev_chan = pit_info[code]["r_ab"] if pit_info[code]["has_match_ab"] else 0.0
                was_in, prev_streak = hi_channel_state.get(code, (code in self.huijin_core_codes, 0))
                new_in, new_streak = update_high_evidence_channel(
                    is_huijin_core=self._is_huijin_core(code),
                    was_in_channel=was_in,
                    low_streak_prev=prev_streak,
                    p_prev=p_prev_chan,
                    anchor_r=pit_info[code]["anchor_r_for_chan"],
                )
                hi_channel_state[code] = (new_in, new_streak)
                if new_in:
                    e_hi_today.add(code)
            day_hi_channel[d] = e_hi_today

            # 整理当日主池同精确指数行（严格依 t-1 PIT 持仓与外生官方事件筛选对照，杜绝按当日正流入 D_t>0 剔除对照带来的单边选择偏差）
            by_idx: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in day_rows:
                if (
                    r["flow_status"] in ("ok", "split_adjusted")
                    and _is_finite(r["_S_prev_yi"])
                    and float(r["_S_prev_yi"]) > 0
                    and _is_finite(r["_D_yi"])
                ):
                    by_idx[r["_exact_index"]].append(r)

            # 仅当短窗内存在外生已执行官方 ETF 事件明确覆盖某低锚指数（且属于 A 股宽基/央企，不含港股）时，排除该指数主池低锚标的防止新通道污染对照
            pit_ev_today = resolve_active_official_events(
                trade_date=d,
                dates_sorted=dates_sorted,
                date_to_idx=date_to_idx,
                announcements=all_pit_announcements,
                window_trading_days=5,
            )
            exog_nc_target_indices: set[str] = set()
            for ev_p in pit_ev_today:
                if ev_p.get("action", "增持") != "增持":
                    continue
                if infer_event_market_scope(ev_p) == "HK_THEME":
                    continue
                for tidx in (ev_p.get("target_indices") or []):
                    exog_nc_target_indices.add(str(tidx))
            excluded_nc_controls: set[str] = {
                r["code"]
                for r in day_rows
                if r["_exact_index"] in exog_nc_target_indices and pit_info[r["code"]]["w_prior"] < 0.05
            }

            hs300_bm_d = bm_by_date.get(d, {}).get("000300") or {}
            hs300_pct_d = float(hs300_bm_d["pct_chg"]) if _is_finite(hs300_bm_d.get("pct_chg")) else 0.0
            hs300_pos60_d = bm_feat.get(("000300", d), {"pos_prev": 0.5})["pos_prev"] * 100.0

            # 整理当日精选对照池（区分纯净标的与商业险资大户污染标的）及宽基风格基线
            style_q_clean: dict[str, list[tuple[float, float]]] = defaultdict(list)
            q_by_idx_d: dict[str, tuple[float | None, int, bool]] = {}
            all_indices_today = set(by_idx.keys()) | {
                ex for (td_c, ex) in control_pool_q.keys() if td_c == d
            }
            for ex_idx in all_indices_today:
                clean_peers_w: list[tuple[float, float]] = []
                risky_peers_w: list[tuple[float, float]] = []
                for pr in by_idx.get(ex_idx, []):
                    pc = pr["code"]
                    if pc in excluded_nc_controls:
                        continue
                    p_info = pit_info[pc]
                    p_hist = p_info["r_ab"] if p_info["has_match_ab"] else 0.0
                    aum_p = float(pr["_aum_prev_yi"]) if _is_finite(pr["_aum_prev_yi"]) else 0.0
                    if p_hist <= 0.15 and aum_p >= 3.0:
                        sp_peer = float(pr["_S_prev_yi"]) * float(pr["_a_t"]) if pr["_is_split"] else float(pr["_S_prev_yi"])
                        if sp_peer > 0:
                            denom = max(0.5, 1.0 - p_hist)
                            d_yi_p = float(pr["_D_yi"])
                            q_j = _clamp((d_yi_p / sp_peer) / denom, -0.50, 0.50)
                            if use_f2_gov:
                                z20_p = main_zero20.get((pc, d), 0.0)
                                is_zz_p = abs(d_yi_p) < 1e-4 and (z20_p > 0.50 or aum_p < 5.0)
                                w_p = 0.35 if is_zz_p else 1.0
                            else:
                                w_p = 1.0
                            clean_peers_w.append((q_j, w_p))
                for cr in control_pool_q.get((d, ex_idx), []):
                    q_l2 = cr.get("q_j_unclamped", cr["q_j"])
                    if use_f2_gov:
                        d_yi_c = float(cr.get("d_yi", 0.0))
                        z20_c = float(cr.get("zero_rate_20d", 0.0))
                        aum_c = float(cr.get("aum_prev_yi", 0.0))
                        is_zz_c = abs(d_yi_c) < 1e-4 and (z20_c > 0.50 or aum_c < 5.0)
                        w_c = 0.35 if is_zz_c else 1.0
                    else:
                        w_c = 1.0
                    if cr["insurer_risk"]:
                        risky_peers_w.append((q_l2, w_c))
                    else:
                        clean_peers_w.append((q_l2, w_c))
                use_peers_w = clean_peers_w if clean_peers_w else risky_peers_w
                if use_f2_gov:
                    q_idx_val = _weighted_median(use_peers_w) if use_peers_w else None
                else:
                    q_idx_val = float(median([v for v, _ in use_peers_w])) if use_peers_w else None

                hi_rel = [
                    float(pr["_D_yi"]) / (float(pr["_S_prev_yi"]) * float(pr["_a_t"]) if pr["_is_split"] else float(pr["_S_prev_yi"]))
                    for pr in by_idx.get(ex_idx, [])
                    if pit_info[pr["code"]]["w_prior"] >= 0.20
                    and (float(pr["_S_prev_yi"]) * float(pr["_a_t"]) if pr["_is_split"] else float(pr["_S_prev_yi"])) > 0
                ]
                whole_surge = bool(
                    q_idx_val is not None
                    and hi_rel
                    and abs(q_idx_val) >= 0.025
                    and (q_idx_val * float(median(hi_rel))) > 0
                    and abs(float(median(hi_rel))) >= 0.025
                )
                q_by_idx_d[ex_idx] = (q_idx_val, len(use_peers_w), whole_surge)
                if clean_peers_w:
                    st_k = INDEX_STYLE_MAP.get(ex_idx, "broad")
                    style_q_clean[st_k].extend(clean_peers_w)

            day_q_by_idx[d] = q_by_idx_d
            if use_f2_gov:
                day_style_base[d] = {
                    st_k: _weighted_median(vals) if vals else None
                    for st_k, vals in style_q_clean.items()
                }
            else:
                day_style_base[d] = {
                    st_k: float(median([v for v, _ in vals])) if vals else None
                    for st_k, vals in style_q_clean.items()
                }

            # 为每只 ETF 构建去自身同精确指数对照 q_ctl（融合主池低控盘 + 精选对照池）
            for r in day_rows:
                code = r["code"]
                ex_idx = r["_exact_index"]
                clean_peers_ew: list[tuple[float, float]] = []
                risky_peers_ew: list[tuple[float, float]] = []
                q_bound = 0.50 if use_unclamped_ctl else 0.10
                for pr in by_idx.get(ex_idx, []):
                    pc = pr["code"]
                    if pc == code or pc in excluded_nc_controls:
                        continue
                    p_info = pit_info[pc]
                    p_hist = p_info["r_ab"] if p_info["has_match_ab"] else 0.0
                    aum_p = float(pr["_aum_prev_yi"]) if _is_finite(pr["_aum_prev_yi"]) else 0.0
                    if p_hist <= 0.15 and aum_p >= 3.0:
                        sp_peer = float(pr["_S_prev_yi"]) * float(pr["_a_t"]) if pr["_is_split"] else float(pr["_S_prev_yi"])
                        if sp_peer > 0:
                            denom = max(0.5, 1.0 - p_hist)
                            d_yi_p = float(pr["_D_yi"])
                            q_j = _clamp((d_yi_p / sp_peer) / denom, -q_bound, q_bound)
                            if use_f2_gov:
                                z20_p = main_zero20.get((pc, d), 0.0)
                                is_zz_p = abs(d_yi_p) < 1e-4 and (z20_p > 0.50 or aum_p < 5.0)
                                w_p = 0.35 if is_zz_p else 1.0
                            else:
                                w_p = 1.0
                            clean_peers_ew.append((q_j, w_p))
                for cr in control_pool_q.get((d, ex_idx), []):
                    q_c_val = cr.get("q_j_unclamped", cr["q_j"]) if use_unclamped_ctl else cr["q_j"]
                    if use_f2_gov:
                        d_yi_c = float(cr.get("d_yi", 0.0))
                        z20_c = float(cr.get("zero_rate_20d", 0.0))
                        aum_c = float(cr.get("aum_prev_yi", 0.0))
                        is_zz_c = abs(d_yi_c) < 1e-4 and (z20_c > 0.50 or aum_c < 5.0)
                        w_c = 0.35 if is_zz_c else 1.0
                    else:
                        w_c = 1.0
                    if cr["insurer_risk"]:
                        risky_peers_ew.append((q_c_val, w_c))
                    else:
                        clean_peers_ew.append((q_c_val, w_c))
                peers_ew = clean_peers_ew if clean_peers_ew else risky_peers_ew
                if use_f2_gov:
                    q_ctl = _weighted_median(peers_ew) if peers_ew else None
                else:
                    q_ctl = float(median([v for v, _ in peers_ew])) if peers_ew else None
                _, _, idx_surge = q_by_idx_d.get(ex_idx, (None, 0, False))
                if use_unclamped_ctl:
                    ctl_dw = 0.50 if (idx_surge and hs300_pos60_d < 75.0 and hs300_pct_d < 3.0) else 1.0
                else:
                    ctl_dw = 0.50 if idx_surge else 1.0
                ctl_cache[(d, code)] = (q_ctl, len(peers_ew), ctl_dw)

            # 逐 ETF 在 10 条路径（9 联合情景 + M4 诊断）上推进守恒状态（先算今日候选步，再做狂热因果门控并提交状态）
            pending_commits: list[dict[str, Any]] = []
            for r in day_rows:
                code = r["code"]
                S_now_raw = r["_S_yi"]
                info = pit_info[code]
                ns = info["ns"]
                ss = info["ss"]
                w_prior = info["w_prior"]

                if not _is_finite(S_now_raw) or float(S_now_raw) <= 0:
                    continue
                S_now = float(S_now_raw)
                a_t = float(r["_a_t"])
                is_sp = bool(r["_is_split"])
                D_raw = r["_D_yi"]
                S_prev_raw = r["_S_prev_yi"]
                nav_eff = float(r["_nav_eff"])
                q_c, n_c, ctl_dw = ctl_cache.get((d, code), (None, 0, 1.0))
                bf = _get_etf_market_feat(code, d)
                z_r = bf["ret"] / bf["sigma20_prev"]

                scen_dF_map: dict[str, float] = {}
                center_rec: dict[str, Any] = {}
                center_p_prev = 0.0
                m4_dF = 0.0
                path_tentatives: dict[str, dict[str, Any]] = {}

                for pkey, spec in all_paths.items():
                    st_map = path_states[pkey]
                    st = st_map.get(code)
                    rev_yi = 0.0
                    p_prev_step = 0.0
                    has_valid_flow = False
                    D_f_val = 0.0

                    if st is None:
                        is_exact_rd = bool(ns and info["has_match_ab"] and ns["report_date"] == d)
                        exact_h = float(ns["H_ab_yi"]) if (ns and _is_finite(ns.get("H_ab_yi"))) else (
                            float(ns["nt_shares"]) / 1e8 if (ns and _is_finite(ns.get("nt_shares"))) else None
                        )
                        ss_for_init = ss if (ss and (not ns or ss["report_date"] >= ns["report_date"])) else None
                        init_res = init_cold_start_inventory(
                            S_start_yi=S_now,
                            r_named=w_prior,
                            direct_inst_shares=ss_for_init.get("direct_inst_shares") if ss_for_init else None,
                            wide_inst_shares=ss_for_init.get("wide_inst_shares") if ss_for_init else None,
                            struct_total_shares_yi=ss_for_init.get("total_shares_yi") if ss_for_init else None,
                            inst_includes_internal=int(ss_for_init.get("inst_includes_internal", -1)) if ss_for_init else -1,
                            reconciled_ok=int(ss_for_init.get("reconciled_ok", 1)) if ss_for_init else 1,
                            exact_named_H_yi=exact_h,
                            is_exact_named_date=is_exact_rd,
                        )
                        H0, L0, U0 = init_res["H_0"], init_res["L_0"], init_res["U_0"]
                        p_prev_step = _clamp(H0 / S_now, 0.0, 1.0) if S_now > 0 else 0.0
                        st = {
                            "H": H0,
                            "L": L0,
                            "U": U0,
                            "S_last": S_now,
                            "r_hot": 0.0,
                            "last_named_rd": ns["report_date"] if ns else "",
                            "last_struct_rd": ss["report_date"] if ss else "",
                            "H_hist": {d: (H0, L0, U0)},
                            "dates_seen": [d],
                        }
                        st_map[code] = st
                        dH_step = 0.0
                        dF_step = 0.0
                        path_tentatives[pkey] = {
                            "is_cold": True,
                            "H_tent": H0,
                            "L_tent": L0,
                            "U_tent": U0,
                            "has_valid_flow": False,
                            "D_f": 0.0,
                            "dH_step": 0.0,
                            "dF_step": 0.0,
                            "rev_yi": 0.0,
                        }
                    else:
                        if is_sp and a_t > 0:
                            st["H"] *= a_t
                            st["L"] *= a_t
                            st["U"] *= a_t
                            st["S_last"] *= a_t
                            st["r_hot"] = float(st.get("r_hot", 0.0)) * a_t

                        # 披露日重放状态修订（不计入当日交易，不回写过去每日预测）
                        if spec.get("use_recon"):
                            need_replay_rd: str | None = None
                            anchor_bounds: tuple[float, float] | None = None
                            is_complete_no_match_replay = False

                            if ns and ns["report_date"] > st["last_named_rd"]:
                                st["last_named_rd"] = ns["report_date"]
                                if ns["report_date"] >= st["dates_seen"][0]:
                                    need_replay_rd = ns["report_date"]
                                    if info["has_match_ab"]:
                                        h_ab = float(ns["H_ab_yi"]) if _is_finite(ns.get("H_ab_yi")) else float(ns.get("nt_shares", 0.0)) / 1e8
                                        anchor_bounds = (h_ab, h_ab)
                                    elif ns.get("status") == "COMPLETE_NO_MATCH" and _is_finite(ns.get("h10_yi")):
                                        anchor_bounds = (0.0, float(ns["h10_yi"]))
                                        is_complete_no_match_replay = True

                            if ss and ss["report_date"] > st["last_struct_rd"]:
                                st["last_struct_rd"] = ss["report_date"]
                                if (not ns or ss["report_date"] > ns["report_date"]) and ss["report_date"] >= st["dates_seen"][0]:
                                    use_dir = (
                                        ss.get("inst_includes_internal") in (0, 1)
                                        and int(ss.get("reconciled_ok", 1)) == 1
                                        and _is_finite(ss.get("direct_inst_yi"))
                                    )
                                    cap_u = float(ss["direct_inst_yi"]) if use_dir else (
                                        float(ss["wide_inst_yi"]) if _is_finite(ss.get("wide_inst_yi")) else None
                                    )
                                    if cap_u is not None:
                                        need_replay_rd = ss["report_date"]
                                        anchor_bounds = (0.0, cap_u)
                                        is_complete_no_match_replay = False

                            if need_replay_rd is not None and anchor_bounds is not None:
                                cand_dates = [dt for dt in st["dates_seen"] if dt <= need_replay_rd]
                                if cand_dates:
                                    anc_d = cand_dates[-1]
                                    H_old_anc, _, _ = st["H_hist"][anc_d]
                                    S_anc = float(row_idx[(code, anc_d)]["_S_yi"])
                                    Lb = _clamp(anchor_bounds[0], 0.0, S_anc)
                                    Ub = _clamp(anchor_bounds[1], Lb, S_anc)
                                    H_rep = _clamp(H_old_anc, Lb, Ub)
                                    L_rep = Lb
                                    rep_hot = 0.0
                                    ss_same = next(
                                        (
                                            x for x in struct_snaps.get(code, [])
                                            if x["report_date"] == need_replay_rd and x["published_at"] <= d
                                        ),
                                        None,
                                    )
                                    if is_complete_no_match_replay and ns and _is_finite(ns.get("h10_yi")):
                                        u_cap_list = [S_anc, 2.5 * float(ns["h10_yi"])]
                                        if ss_same and _is_finite(ss_same.get("wide_inst_yi")):
                                            u_cap_list.append(float(ss_same["wide_inst_yi"]))
                                        U_rep = _clamp(min(u_cap_list), H_rep, S_anc)
                                    elif ns and ns["report_date"] == need_replay_rd and info["has_match_ab"]:
                                        U_rep = (
                                            _clamp(float(ss_same["wide_inst_yi"]), Lb, S_anc)
                                            if (ss_same and _is_finite(ss_same.get("wide_inst_yi")))
                                            else S_anc
                                        )
                                    else:
                                        U_rep = Ub

                                    anc_idx = st["dates_seen"].index(anc_d)
                                    for rep_d in st["dates_seen"][anc_idx + 1:]:
                                        rr = row_idx[(code, rep_d)]
                                        if rr["_is_split"] and float(rr["_a_t"]) > 0:
                                            ra = float(rr["_a_t"])
                                            H_rep *= ra
                                            L_rep *= ra
                                            U_rep *= ra
                                            rep_hot *= ra
                                        if spec.get("frenzy_guard"):
                                            rep_hot *= 0.95
                                        if (
                                            _is_finite(rr["_D_yi"])
                                            and _is_finite(rr["_S_prev_yi"])
                                            and float(rr["_S_prev_yi"]) > 0
                                            and _is_finite(rr["_S_yi"])
                                        ):
                                            rr_sp_adj = float(rr["_S_prev_yi"]) * float(rr["_a_t"]) if rr["_is_split"] else float(rr["_S_prev_yi"])
                                            rr_sn = float(rr["_S_yi"])
                                            rr_d = float(rr["_D_yi"])
                                            d_eff_r = rr_d
                                            if spec.get("frenzy_guard") and rr_d < 0.0 and rep_hot > 0.0:
                                                abs_r = min(rep_hot, abs(rr_d))
                                                rep_hot -= abs_r
                                                d_eff_r = rr_d + abs_r
                                            rq_c, rn_c, r_ctl_dw = ctl_cache.get((rep_d, code), (None, 0, 1.0))
                                            rbf = _get_etf_market_feat(code, rep_d)
                                            rz_r = rbf["ret"] / rbf["sigma20_prev"]
                                            dH_r = step_v4_dH(
                                                D=d_eff_r,
                                                S_prev=rr_sp_adj,
                                                S_now=rr_sn,
                                                H_prev=H_rep,
                                                w_prior=w_prior,
                                                q_ctl=rq_c,
                                                n_ctl=rn_c,
                                                eff_E=rr["eff_ratio"],
                                                amt_est=int(rr["_amt_est"]),
                                                pos_prev=rbf["pos_prev"],
                                                z_ret=rz_r,
                                                spec=spec,
                                                ctl_downweight=r_ctl_dw,
                                            )
                                            if spec.get("frenzy_guard") and rep_d in frenzy_dates and rr_d > 0.0:
                                                dH_r = 0.0
                                                rep_hot += rr_d
                                            H_rep = _clamp(H_rep + dH_r, 0.0, rr_sn)
                                            L_rep = max(0.0, L_rep + min(0.0, rr_d))
                                            U_rep = min(rr_sn, U_rep + max(0.0, rr_d))
                                        elif _is_finite(rr["_S_yi"]) and float(rr["_S_yi"]) > 0:
                                            rr_sn = float(rr["_S_yi"])
                                            H_rep = _clamp(H_rep, 0.0, rr_sn)
                                            L_rep = 0.0
                                            U_rep = rr_sn
                                    if is_sp and a_t > 0:
                                        H_rep *= a_t
                                        L_rep *= a_t
                                        U_rep *= a_t
                                        rep_hot *= a_t
                                    rev_yi = H_rep - st["H"]
                                    st["H"] = H_rep
                                    st["L"] = L_rep
                                    st["U"] = U_rep
                                    st["r_hot"] = rep_hot

                        if spec.get("frenzy_guard"):
                            st["r_hot"] = float(st.get("r_hot", 0.0)) * 0.95

                        if not _is_finite(D_raw) or not _is_finite(S_prev_raw) or float(S_prev_raw) <= 0:
                            p_prev_step = _clamp(st["H"] / st["S_last"], 0.0, 1.0) if st["S_last"] > 0 else 0.0
                            dH_step = 0.0
                            dF_step = 0.0
                            H_tent = _clamp(st["H"], 0.0, S_now)
                            L_tent = 0.0
                            U_tent = S_now
                        else:
                            has_valid_flow = True
                            D_f_val = float(D_raw)
                            D_eff = D_f_val
                            if spec.get("frenzy_guard") and D_f_val < 0.0 and float(st.get("r_hot", 0.0)) > 0.0:
                                absorbed = min(float(st["r_hot"]), abs(D_f_val))
                                st["r_hot"] = float(st["r_hot"]) - absorbed
                                D_eff = D_f_val + absorbed
                            S_prev_adj = float(S_prev_raw) * a_t if is_sp else float(S_prev_raw)
                            p_prev_step = _clamp(st["H"] / S_prev_adj, 0.0, 1.0) if S_prev_adj > 0 else 0.0
                            dH_step = step_v4_dH(
                                D=D_eff,
                                S_prev=S_prev_adj,
                                S_now=S_now,
                                H_prev=st["H"],
                                w_prior=w_prior,
                                q_ctl=q_c,
                                n_ctl=n_c,
                                eff_E=r["eff_ratio"],
                                amt_est=int(r["_amt_est"]),
                                pos_prev=bf["pos_prev"],
                                z_ret=z_r,
                                spec=spec,
                                ctl_downweight=ctl_dw,
                            )
                            H_tent = _clamp(st["H"] + dH_step, 0.0, S_now)
                            L_tent = max(0.0, st["L"] + min(0.0, D_f_val))
                            U_tent = min(S_now, st["U"] + max(0.0, D_f_val))
                            dF_step = dH_step * nav_eff

                        path_tentatives[pkey] = {
                            "is_cold": False,
                            "H_tent": H_tent,
                            "L_tent": L_tent,
                            "U_tent": U_tent,
                            "has_valid_flow": has_valid_flow,
                            "D_f": D_f_val,
                            "dH_step": dH_step,
                            "dF_step": dF_step,
                            "rev_yi": rev_yi,
                        }

                    if pkey == "M4":
                        m4_dF = dF_step
                    else:
                        scen_dF_map[pkey] = dF_step
                        if pkey == center_key:
                            center_p_prev = p_prev_step
                            center_rec = {
                                "H": path_tentatives[pkey]["H_tent"],
                                "L": path_tentatives[pkey]["L_tent"],
                                "U": path_tentatives[pkey]["U_tent"],
                                "rev_yi": rev_yi,
                                "dH": dH_step,
                                "dF": dF_step,
                            }

                ctl_res_pct: float | None = None
                if q_c is not None and _is_finite(D_raw) and _is_finite(S_prev_raw) and float(S_prev_raw) > 0:
                    sp_a = float(S_prev_raw) * a_t if is_sp else float(S_prev_raw)
                    if sp_a > 0:
                        ctl_res_pct = round((float(D_raw) / sp_a - q_c) * 100.0, 4)

                etf_df_lo = min(scen_dF_map.values())
                etf_df_hi = max(scen_dF_map.values())
                inv_entry = {
                    "trade_date": d,
                    "code": code,
                    "anchor_status": info["anchor_status"],
                    "anchor_report_date": info["anchor_report_date"],
                    "w_prior": round(w_prior, 6),
                    "h_est_yi": round(center_rec["H"], 4),
                    "h_low_yi": round(center_rec["L"], 4),
                    "h_high_yi": round(center_rec["U"], 4),
                    "inventory_revision_yi": round(center_rec["rev_yi"], 4),
                    "nt_dH_yi": round(center_rec["dH"], 4),
                    "nt_dF_yi": round(center_rec["dF"], 3),
                    "nt_dF_low_yi": round(etf_df_lo, 3),
                    "nt_dF_high_yi": round(etf_df_hi, 3),
                    "m4_dF_yi": round(m4_dF, 3),
                    "ctl_residual_pct": ctl_res_pct,
                    "_scen_dF": scen_dF_map,
                    "_center_dF_raw": center_rec["dF"],
                    "_m4_dF_raw": m4_dF,
                    "_rev_raw": center_rec["rev_yi"],
                    "_p_prev_for_ctl": center_p_prev,
                    "_has_match_ab": info["has_match_ab"],
                    "_named_rd": info["named_report_date"],
                    "_named_age": info["named_age_days"],
                    "_struct_rd": info["struct_report_date"],
                    "_struct_age": info["struct_age_days"],
                }
                day_etf_inv[d][code] = inv_entry
                pending_commits.append(
                    {
                        "code": code,
                        "S_now": S_now,
                        "inv_entry": inv_entry,
                        "path_tentatives": path_tentatives,
                    }
                )

            if len(day_rows) < 5:
                for pc in pending_commits:
                    c_code = pc["code"]
                    c_snow = pc["S_now"]
                    for pkey, tent in pc["path_tentatives"].items():
                        if not tent["is_cold"]:
                            st = path_states[pkey][c_code]
                            st["H"] = tent["H_tent"]
                            st["L"] = tent["L_tent"]
                            st["U"] = tent["U_tent"]
                            st["S_last"] = c_snow
                            st["H_hist"][d] = (st["H"], st["L"], st["U"])
                            st["dates_seen"].append(d)
                    inventory_rows_to_write.append(pc["inv_entry"])
                continue

            # 固定交易日历槽位对齐：若相邻两个处理日之间存在中间交易日缺数（且非稀疏跨月断档），补入 verified=False 占位槽，严禁借老日凑满 5/10 日；
            # 若间隔 > 25 天（稀疏测试库跨季/跨年断档），同步重置滚动槽位与连买/连卖计数，与 WaveRegimeTracker._reset_on_sparse_gap 对齐。
            if prev_processed_date is not None:
                if _days_between(prev_processed_date, d) <= 25:
                    p_idx = cal_date_to_idx.get(prev_processed_date)
                    c_idx = cal_date_to_idx.get(d)
                    if p_idx is not None and c_idx is not None and c_idx > p_idx + 1:
                        for miss_d in trading_calendar[p_idx + 1 : c_idx]:
                            rolling_F_slots.append(None)
                            rolling_core_F_slots.append(None)
                            rolling_r_ff_slots.append(None)
                            buy_streak = 0
                            sell_streak = 0
                            if enable_wave_regime:
                                wave_tracker.commit_day(
                                    trade_date=miss_d,
                                    data_stage="MISSING",
                                    F_center_raw=None,
                                    T_m=12.0,
                                    T_s=30.0,
                                    final_direction="MISSING",
                                    wave_regime={},
                                )
                else:
                    rolling_F_slots.clear()
                    rolling_core_F_slots.clear()
                    rolling_r_ff_slots.clear()
                    buy_streak = 0
                    sell_streak = 0
            prev_processed_date = d

            # 1. 严格逐代码完备性门控（零前视 PIT：优先精确停牌日期匹配，无显式日期时缩窄为 0~3 交易日且 <=7 自然日，绝不窥视未来复牌日）
            row_by_code = {r["code"]: r for r in day_rows}
            expected_codes: list[str] = []
            exempt_halt_codes: list[str] = []
            for code in self.etf_map:
                first_d = earliest_code_date.get(code)
                if first_d is None:
                    if full_universe_mode and code in self.huijin_core_codes:
                        expected_codes.append(code)
                elif first_d <= d:
                    if code not in row_by_code:
                        has_jjgg_halt = False
                        for pub_d, eff_d, exp_d in halt_split_map.get(code, ()):
                            if pub_d > d:
                                continue
                            if exp_d is not None:
                                if exp_d == d:
                                    has_jjgg_halt = True
                                    break
                            else:
                                if eff_d == d or (
                                    0 <= _trading_day_gap(pub_d, d) <= 3
                                    and 0 <= _signed_days(pub_d, d) <= 7
                                ):
                                    has_jjgg_halt = True
                                    break
                        if has_jjgg_halt:
                            exempt_halt_codes.append(code)
                            continue
                    expected_codes.append(code)
            if not expected_codes:
                expected_codes = [r["code"] for r in day_rows]

            def _is_code_share_complete(c: str) -> bool:
                rr = row_by_code.get(c)
                if rr is None:
                    return False
                if rr.get("share_source") == "szse_snapshot":
                    return False
                st_f = rr.get("flow_status")
                if st_f in ("ok", "split_adjusted"):
                    return True
                if (
                    st_f == "missing_prev"
                    and earliest_code_date.get(c) == d
                    and d > global_first_date
                    and _is_finite(rr.get("total_shares"))
                    and float(rr["total_shares"]) > 0
                ):
                    return True
                return False

            exp_sh = [c for c in expected_codes if self.etf_map.get(c, {}).get("exchange") == "SH"]
            exp_sz = [c for c in expected_codes if self.etf_map.get(c, {}).get("exchange") == "SZ"]
            exp_core = [c for c in expected_codes if c in self.huijin_core_codes]

            sh_ok = [c for c in exp_sh if _is_code_share_complete(c)]
            sz_ok = [c for c in exp_sz if _is_code_share_complete(c)]
            missing_core_codes = sorted(c for c in exp_core if not _is_code_share_complete(c))
            missing_codes = sorted(c for c in expected_codes if not _is_code_share_complete(c))

            sh_ready = len(exp_sh) > 0 and (len(sh_ok) / len(exp_sh)) >= 0.90
            sz_ready = len(exp_sz) > 0 and (len(sz_ok) / len(exp_sz)) >= 0.90
            core_ready = len(exp_core) > 0 and len(missing_core_codes) == 0
            has_any_shares = (len(sh_ok) + len(sz_ok)) >= max(3, int(len(expected_codes) * 0.30))
            completeness_pct = round((len(sh_ok) + len(sz_ok)) / max(1, len(expected_codes)) * 100.0, 1)

            if sh_ready and sz_ready and core_ready:
                data_stage = "VERIFIED"
            elif sh_ready or sz_ready or has_any_shares:
                data_stage = "SHARES_PARTIAL"
            else:
                data_stage = "MARKET_PRELIM"

            # 2. 按完整预期池计算严格前日 t-1 总规模 A_prev（停牌/暂缺标的沿用近15日最后有效规模，防止分母骤缩）
            aum_prev_yi = 0.0
            full_pool_for_aum = set(expected_codes) | set(exempt_halt_codes) | set(row_by_code.keys())
            for code in full_pool_for_aum:
                rr_a = row_by_code.get(code)
                if rr_a is not None and _is_finite(rr_a.get("_aum_prev_yi")) and float(rr_a["_aum_prev_yi"]) > 0:
                    aum_prev_yi += float(rr_a["_aum_prev_yi"])
                elif code in last_valid_aum_by_code:
                    prev_d_a, prev_aum = last_valid_aum_by_code[code]
                    if 0 < _signed_days(prev_d_a, d) <= 15:
                        aum_prev_yi += prev_aum

            for r in day_rows:
                if _is_finite(r.get("_S_yi")) and float(r["_S_yi"]) > 0 and _is_finite(r.get("_nav_eff")) and float(r["_nav_eff"]) > 0:
                    last_valid_aum_by_code[r["code"]] = (d, float(r["_S_yi"]) * float(r["_nav_eff"]))
                elif _is_finite(r.get("_aum_prev_yi")) and float(r["_aum_prev_yi"]) > 0:
                    last_valid_aum_by_code[r["code"]] = (d, float(r["_aum_prev_yi"]))

            day_scale = _compute_adaptive_thresholds(
                auto_enabled=auto_calibrate,
                static_cfg=self.thresholds,
                aum_prev_yi=aum_prev_yi,
                hist_nt_ratios=hist_nt_ratios,
                b_s_pct=b_s_pct,
                manual_alert_flow_yi=manual_alert_flow,
            )
            self.latest_scale = day_scale

            # 3. 聚合 9 情景全池 & 双时钟
            inv_map_d = day_etf_inv.get(d, {})
            pit_map_d = day_pit_info.get(d, {})
            has_flow_rows = any(r.get("_F_yi") is not None for r in day_rows)
            tot_scen_sums = {k: 0.0 for k in grid_keys}
            m4_total_raw = 0.0
            rev_total_raw = 0.0
            direct_cap_active = False
            anchor_dates_used: set[str] = set()
            anchor_ages_used: list[int] = []
            named_anchor_dates_used: set[str] = set()
            named_anchor_ages_used: list[int] = []
            struct_anchor_dates_used: set[str] = set()
            struct_anchor_ages_used: list[int] = []

            for r in day_rows:
                pi_r = pit_map_d.get(r["code"])
                if not pi_r:
                    continue
                if pi_r["anchor_status"] == "STRUCT_ONLY":
                    direct_cap_active = True
                if pi_r.get("anchor_report_date"):
                    ard = pi_r["anchor_report_date"]
                    anchor_dates_used.add(ard)
                    anchor_ages_used.append(max(0, _signed_days(ard, d)))
                if pi_r.get("named_report_date"):
                    named_anchor_dates_used.add(pi_r["named_report_date"])
                    if pi_r.get("named_age_days") is not None:
                        named_anchor_ages_used.append(int(pi_r["named_age_days"]))
                if pi_r.get("struct_report_date"):
                    struct_anchor_dates_used.add(pi_r["struct_report_date"])
                    if pi_r.get("struct_age_days") is not None:
                        struct_anchor_ages_used.append(int(pi_r["struct_age_days"]))

            if has_flow_rows:
                for r in day_rows:
                    code = r["code"]
                    iv = inv_map_d.get(code)
                    if not iv:
                        continue
                    for gk in grid_keys:
                        tot_scen_sums[gk] += iv["_scen_dF"].get(gk, 0.0)
                    m4_total_raw += iv["_m4_dF_raw"]
                    rev_total_raw += iv["_rev_raw"]

                F_center_raw = tot_scen_sums[center_key]
                F_min_raw = min(tot_scen_sums.values())
                F_max_raw = max(tot_scen_sums.values())
                nt_mid = round(F_center_raw, 1)
                nt_low = round(F_min_raw, 1)
                nt_high = round(F_max_raw, 1)
            else:
                F_center_raw = F_min_raw = F_max_raw = None
                nt_mid = nt_low = nt_high = None

            T_m = float(day_scale["T_m"])
            T_s = float(day_scale["T_s"])

            # 计算严格因果 R_ff，并判定 F3 狂热/冲突流入日库存隔离门控
            r_ff_info = (
                compute_untruncated_control_residual(
                    day_rows=day_rows,
                    inv_map=inv_map_d,
                    q_by_idx=day_q_by_idx.get(d, {}),
                    style_base_by_style=day_style_base.get(d, {}),
                )
                if data_stage == "VERIFIED"
                else {
                    "available": False,
                    "r_ff_yi": None,
                    "r_ff_pct": None,
                    "n_indices": 0,
                    "used_style_fallback": False,
                    "whole_index_surge": False,
                }
            )

            is_frenzy_inflow_day = False
            if (
                use_frenzy_guard
                and data_stage == "VERIFIED"
                and F_center_raw is not None
                and F_center_raw >= T_m
                and r_ff_info.get("available")
            ):
                rff_pct_d = r_ff_info.get("r_ff_pct")
                rff_yi_d = r_ff_info.get("r_ff_yi")
                raw_ex_d = r_ff_info.get("raw_excess_pct")
                rff_sign_conf_d = False
                if rff_pct_d is not None:
                    if rff_yi_d is not None:
                        rff_sign_conf_d = float(rff_pct_d) <= -0.35 and float(rff_yi_d) <= -0.30 * T_m
                    else:
                        rff_sign_conf_d = float(rff_pct_d) <= -0.50
                high_frenzy_overtake_d = bool(
                    not rff_sign_conf_d
                    and F_center_raw >= T_s
                    and r_ff_info.get("whole_index_surge")
                    and raw_ex_d is not None
                    and float(raw_ex_d) <= -1.0
                    and (
                        hs300_pos60_d >= 85.0
                        or (
                            hs300_pct_d >= 3.0
                            and (hs300_pos60_d >= 75.0 or (rff_pct_d is not None and float(rff_pct_d) < 0.0))
                        )
                    )
                )
                is_frenzy_inflow_day = bool(rff_sign_conf_d or high_frenzy_overtake_d)
                if is_frenzy_inflow_day:
                    frenzy_dates.add(d)

            # 正式提交当日 10 条路径库存状态（狂热流入日保留当日 nt_est_mid_yi 供 Layer 2 判 CONFLICT，但库存不吸收 D_f>0 而转入 r_hot 缓冲）
            for pc in pending_commits:
                c_code = pc["code"]
                c_snow = pc["S_now"]
                inv_e = pc["inv_entry"]
                for pkey, tent in pc["path_tentatives"].items():
                    if tent["is_cold"]:
                        continue
                    spec_p = all_paths[pkey]
                    st = path_states[pkey][c_code]
                    if (
                        spec_p.get("frenzy_guard")
                        and is_frenzy_inflow_day
                        and tent["has_valid_flow"]
                        and tent["D_f"] > 0.0
                    ):
                        st["r_hot"] = float(st.get("r_hot", 0.0)) + tent["D_f"]
                        st["H"] = _clamp(st["H"], 0.0, c_snow)
                    else:
                        st["H"] = tent["H_tent"]
                    st["L"] = tent["L_tent"]
                    st["U"] = tent["U_tent"]
                    st["S_last"] = c_snow
                    st["H_hist"][d] = (st["H"], st["L"], st["U"])
                    st["dates_seen"].append(d)
                cst_c = path_states[center_key][c_code]
                inv_e["h_est_yi"] = round(cst_c["H"], 4)
                inv_e["h_low_yi"] = round(cst_c["L"], 4)
                inv_e["h_high_yi"] = round(cst_c["U"], 4)
                inventory_rows_to_write.append(inv_e)

            # 核心池当日估算净额与同步计数（供 Layer 2 新通道旁路分支与方向层使用）
            core_rows_d = [r for r in day_rows if self._is_huijin_core(r["code"])]
            core_F_today = sum(
                float(inv_map_d[r["code"]]["_center_dF_raw"])
                for r in core_rows_d
                if r["code"] in inv_map_d and r.get("_F_yi") is not None
            )
            core_sync_buy_today = sum(
                1
                for r in core_rows_d
                if r["code"] in inv_map_d
                and r.get("_F_yi") is not None
                and (float(inv_map_d[r["code"]]["_center_dF_raw"]) >= 1.0 or float(r["_F_yi"]) >= 2.0)
            )

            # 仅对已完备 VERIFIED 日推进历史标尺与连买/连卖；非 VERIFIED 日必须重置 streak 并按严格交易日槽位记 None！
            if data_stage == "VERIFIED" and F_center_raw is not None and F_min_raw is not None and F_max_raw is not None:
                if aum_prev_yi > 500.0:
                    hist_nt_ratios.append(abs(F_center_raw) / aum_prev_yi)
                rolling_F_slots.append(F_center_raw)
                rolling_core_F_slots.append(core_F_today)
                if F_center_raw >= 0.45 * T_m and F_min_raw > 0.0:
                    buy_streak += 1
                    sell_streak = 0
                elif F_center_raw <= -0.45 * T_m and F_max_raw < 0.0:
                    sell_streak += 1
                    buy_streak = 0
                else:
                    buy_streak = 0
                    sell_streak = 0
            else:
                buy_streak = 0
                sell_streak = 0
                rolling_F_slots.append(None)
                rolling_core_F_slots.append(None)

            cum5 = sum(x for x in rolling_F_slots[-5:] if x is not None)
            cum20 = sum(x for x in rolling_F_slots[-20:] if x is not None)
            core_cum5 = sum(x for x in rolling_core_F_slots[-5:] if x is not None)

            streak_info = {
                "buy_streak": buy_streak,
                "sell_streak": sell_streak,
                "nt_5d_yi": round(cum5, 1),
                "nt_20d_yi": round(cum20, 1),
            }

            # Layer 2 前置计算：严格 PIT 短窗官方已执行 ETF 事件、R_ff 槽位、以及 <5% 三阶段新通道候选
            active_official_events = pit_ev_today
            rolling_r_ff_slots.append(
                float(r_ff_info["r_ff_yi"])
                if data_stage == "VERIFIED" and r_ff_info.get("available") and r_ff_info.get("r_ff_yi") is not None
                else None
            )
            clean_q_map_d = {k: v[0] for k, v in day_q_by_idx.get(d, {}).items()}
            new_channel_candidates = (
                detect_new_channel_candidates(
                    day_rows=day_rows,
                    pit_info=day_pit_info.get(d, {}),
                    etf_map=self.etf_map,
                    active_official_events=active_official_events,
                    core_F_yi=core_F_today,
                    core_cum5_yi=core_cum5,
                    core_sync_buy=core_sync_buy_today,
                    T_s=T_s,
                    hs300_pos60_prev=round(hs300_pos60_d, 1),
                    clean_q_by_idx=clean_q_map_d,
                )
                if data_stage == "VERIFIED"
                else []
            )

            r_ff_val_today = (
                float(r_ff_info["r_ff_yi"])
                if data_stage == "VERIFIED" and r_ff_info.get("available") and r_ff_info.get("r_ff_yi") is not None
                else None
            )
            wave_context = (
                wave_tracker.snapshot_for_day(
                    d,
                    F_center_raw if data_stage == "VERIFIED" else None,
                    T_m,
                    T_s,
                    F_min_raw=F_min_raw if data_stage == "VERIFIED" else None,
                    F_max_raw=F_max_raw if data_stage == "VERIFIED" else None,
                    r_ff_yi=r_ff_val_today,
                    scen_sums=tot_scen_sums if (data_stage == "VERIFIED" and has_flow_rows) else None,
                )
                if enable_wave_regime
                else None
            )

            log_obj = self._build_daily_log(
                trade_date=d,
                rows=day_rows,
                inv_map=inv_map_d,
                e_hi_codes=day_hi_channel.get(d, set()),
                benchmarks=bm_by_date.get(d, {}),
                bm_feat=bm_feat,
                data_stage=data_stage,
                sh_ready=sh_ready,
                sz_ready=sz_ready,
                completeness_pct=completeness_pct,
                missing_codes=missing_codes,
                missing_core_codes=missing_core_codes,
                day_scale=day_scale,
                F_center_raw=F_center_raw,
                F_min_raw=F_min_raw,
                F_max_raw=F_max_raw,
                nt_low=nt_low,
                nt_mid=nt_mid,
                nt_high=nt_high,
                m4_total_yi=round(m4_total_raw, 1) if has_flow_rows else None,
                rev_total_yi=round(rev_total_raw, 2),
                direct_cap_active=direct_cap_active,
                cold_start_broken_anchor=cold_start_broken_anchor,
                anchor_dates_used=anchor_dates_used,
                anchor_ages_used=anchor_ages_used,
                named_anchor_dates_used=named_anchor_dates_used,
                named_anchor_ages_used=named_anchor_ages_used,
                struct_anchor_dates_used=struct_anchor_dates_used,
                struct_anchor_ages_used=struct_anchor_ages_used,
                streak_info=streak_info,
                rolling_F_slots=list(rolling_F_slots),
                rolling_r_ff_slots=list(rolling_r_ff_slots),
                active_official_events=active_official_events,
                r_ff_info=r_ff_info,
                new_channel_candidates=new_channel_candidates,
                grid_keys=grid_keys,
                center_key=center_key,
                wave_context=wave_context,
                scen_sums_raw=tot_scen_sums if has_flow_rows else None,
            )
            dl_meta = (log_obj.get("meta") or {}).get("direction_layer") or {}
            day_slot_to_commit = dl_meta.pop("day_slot", None) if isinstance(dl_meta, dict) else None
            if enable_wave_regime:
                wave_tracker.commit_day(
                    trade_date=d,
                    data_stage=data_stage,
                    F_center_raw=F_center_raw,
                    T_m=T_m,
                    T_s=T_s,
                    final_direction=log_obj["verdict_code"],
                    wave_regime=(log_obj.get("meta") or {}).get("wave_regime") or {},
                    F_min_raw=F_min_raw,
                    F_max_raw=F_max_raw,
                    r_ff_yi=r_ff_val_today,
                    scen_sums=tot_scen_sums if (data_stage == "VERIFIED" and has_flow_rows) else None,
                    has_conflict=bool(dl_meta.get("conflict_reasons")),
                    conflict_reasons=dl_meta.get("conflict_reasons") or [],
                    core_sync=dl_meta.get("core_sync") or {},
                    day_slot=day_slot_to_commit,
                )
            daily_logs_all[d] = log_obj

        if target_dates:
            dates_to_write = [d for d in dates_sorted if d in target_dates and d in daily_logs_all]
        elif min_log_date:
            dates_to_write = [d for d in dates_sorted if d >= min_log_date and d in daily_logs_all]
        else:
            dates_to_write = [d for d in dates_sorted if d in daily_logs_all]

        logs_to_write = [daily_logs_all[d] for d in dates_to_write]

        return self.db.publish_analysis_results(
            derived_rows=derived_updates,
            daily_logs=logs_to_write,
            min_log_date=min_log_date,
            inventory_rows=inventory_rows_to_write,
            lease_owner_id=lease_owner_id,
        )

    def _build_daily_log(
        self,
        *,
        trade_date: str,
        rows: list[dict[str, Any]],
        inv_map: dict[str, dict[str, Any]],
        e_hi_codes: set[str],
        benchmarks: dict[str, dict[str, Any]],
        bm_feat: dict[tuple[str, str], dict[str, float]],
        data_stage: str,
        sh_ready: bool,
        sz_ready: bool,
        completeness_pct: float,
        missing_codes: list[str],
        missing_core_codes: list[str],
        day_scale: dict[str, Any],
        F_center_raw: float | None,
        F_min_raw: float | None,
        F_max_raw: float | None,
        nt_low: float | None,
        nt_mid: float | None,
        nt_high: float | None,
        m4_total_yi: float | None,
        rev_total_yi: float,
        direct_cap_active: bool,
        cold_start_broken_anchor: bool,
        anchor_dates_used: set[str],
        anchor_ages_used: list[int],
        named_anchor_dates_used: set[str],
        named_anchor_ages_used: list[int],
        struct_anchor_dates_used: set[str],
        struct_anchor_ages_used: list[int],
        streak_info: dict[str, Any],
        rolling_F_slots: list[float | None],
        rolling_r_ff_slots: list[float | None],
        active_official_events: list[dict[str, Any]],
        r_ff_info: dict[str, Any],
        new_channel_candidates: list[dict[str, Any]],
        grid_keys: list[str],
        center_key: str,
        wave_context: dict[str, Any] | None = None,
        scen_sums_raw: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        # 基准与严格因果 60 日位置
        sh_bm = benchmarks.get("000001") or {}
        hs300_bm = benchmarks.get("000300") or {}
        zz1000_bm = benchmarks.get("000852") or {}
        cyb_bm = benchmarks.get("399006") or {}
        hs300_pct = hs300_bm.get("pct_chg")
        sh_pct = sh_bm.get("pct_chg")
        market_pct = float(hs300_pct) if _is_finite(hs300_pct) else (float(sh_pct) if _is_finite(sh_pct) else 0.0)
        hs300_bf = bm_feat.get(("000300", trade_date), {"pos_prev": 0.5, "ret": 0.0, "sigma20_prev": 0.012})
        hs300_pos60_prev = round(hs300_bf["pos_prev"] * 100.0, 1)

        # 量能热度（核心池相对近20日中位数）
        all_giants = [r for r in rows if self.etf_map.get(r["code"], {}).get("core_giant")]
        core_pool_rows = [r for r in rows if self._is_huijin_core(r["code"])]
        vol_strong = float(self.thresholds.get("volume_strong_ratio", 1.80))
        vol_med = float(self.thresholds.get("volume_medium_ratio", 1.35))

        tot_amt_now = sum((r.get("amount") or 0.0) for r in all_giants)
        tot_amt_base = sum((r.get("amount_ma20") or 0.0) for r in all_giants if r.get("amount_ma20"))
        weighted_vol_ratio = (tot_amt_now / tot_amt_base) if tot_amt_base > 0 else 1.0

        core_amt_now = sum((r.get("amount") or 0.0) for r in core_pool_rows)
        core_amt_base = sum((r.get("amount_ma20") or 0.0) for r in core_pool_rows if r.get("amount_ma20"))
        core_vol_ratio = (core_amt_now / core_amt_base) if core_amt_base > 0 else weighted_vol_ratio
        effective_vol_ratio = max(weighted_vol_ratio, core_vol_ratio)
        vol_desc = _describe_volume_ratio(weighted_vol_ratio)

        # 8 大宽基分组聚合（真实 9 情景未舍入路径求和后再取 min/center/max）
        group_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            meta = self.etf_map.get(r["code"], {})
            gid = r.get("group_id") or meta.get("group") or "OTHER"
            group_buckets[gid].append(r)

        group_flows: list[dict[str, Any]] = []
        g_nt_centers_raw: dict[str, float] = {}
        for g_cfg in self.cfg.get("groups", []):
            gid = g_cfg["id"]
            g_rows = group_buckets.get(gid, [])
            flow_rows = [r for r in g_rows if r.get("_F_yi") is not None]
            g_net = round(sum(float(r["_F_yi"]) for r in flow_rows), 2) if flow_rows else None
            g_amt_yi = round(sum((r.get("amount") or 0.0) for r in g_rows) / 1e8, 2)
            g_med_base = sum((r.get("amount_ma20") or 0.0) for r in g_rows if r.get("amount_ma20"))
            g_vol_ratio = round((sum((r.get("amount") or 0.0) for r in g_rows) / g_med_base), 2) if g_med_base > 0 else 1.0

            giants = [r for r in g_rows if self.etf_map.get(r["code"], {}).get("core_giant") and r.get("_F_yi") is not None]
            g_pos = sum(1 for r in giants if float(r["_F_yi"]) >= 0.8)
            g_neg = sum(1 for r in giants if float(r["_F_yi"]) <= -0.8)
            sync_ratio = round(max(g_pos, g_neg) / len(giants), 2) if len(giants) >= 2 else 0.0

            bm_code = g_cfg.get("benchmark", "000300")
            bm_row = benchmarks.get(bm_code) or {}
            idx_pct = bm_row.get("pct_chg")
            idx_pos60 = round(bm_feat.get((bm_code, trade_date), hs300_bf)["pos_prev"] * 100.0, 1)

            if flow_rows:
                g_scens = {k: 0.0 for k in grid_keys}
                for r in flow_rows:
                    iv = inv_map.get(r["code"])
                    if iv:
                        for gk in grid_keys:
                            g_scens[gk] += iv["_scen_dF"].get(gk, 0.0)
                g_c_raw = g_scens[center_key]
                g_nt_centers_raw[gid] = g_c_raw
                g_nt_mid: float | None = round(g_c_raw, 1)
                g_nt_low: float | None = round(min(g_scens.values()), 1)
                g_nt_high: float | None = round(max(g_scens.values()), 1)
            else:
                g_nt_low = g_nt_mid = g_nt_high = None

            group_flows.append(
                {
                    "group_id": gid,
                    "group_name": g_cfg["name"],
                    "benchmark_code": bm_code,
                    "purity": g_cfg.get("purity", ""),
                    "color": g_cfg.get("color", "#2563EB"),
                    "etf_count": len(g_rows),
                    "shares_ready": len(flow_rows),
                    "index_pct": idx_pct,
                    "index_pos60": idx_pos60,
                    "net_flow_yi": g_net,
                    "nt_est_low_yi": g_nt_low,
                    "nt_est_mid_yi": g_nt_mid,
                    "nt_est_high_yi": g_nt_high,
                    "amount_yi": g_amt_yi,
                    "avg_amount_ratio": g_vol_ratio,
                    "volume_desc": _describe_volume_ratio(g_vol_ratio),
                    "giant_sync_ratio": sync_ratio,
                }
            )

        valid_group_flows = [g for g in group_flows if g["net_flow_yi"] is not None]
        if valid_group_flows:
            total_net_flow_yi: float | None = round(sum(float(g["net_flow_yi"]) for g in valid_group_flows), 2)
            gross_inflow_yi: float | None = round(sum(max(0.0, float(g["net_flow_yi"])) for g in valid_group_flows), 2)
            gross_outflow_yi: float | None = round(sum(abs(min(0.0, float(g["net_flow_yi"]))) for g in valid_group_flows), 2)
        else:
            total_net_flow_yi = gross_inflow_yi = gross_outflow_yi = None

        core_flow_rows = [r for r in core_pool_rows if r.get("_F_yi") is not None]
        core_net_flow_yi = round(sum(float(r["_F_yi"]) for r in core_flow_rows), 2) if core_flow_rows else None

        # 国家队分组正负腿（用于 §3.4 统一调仓判定）
        G_in = sum(max(0.0, v) for v in g_nt_centers_raw.values())
        G_out = sum(max(0.0, -v) for v in g_nt_centers_raw.values())

        T_m = float(day_scale["T_m"])
        T_s = float(day_scale["T_s"])
        rot_side = max(12.0, 0.65 * T_m)
        b_st = streak_info.get("buy_streak", 0)
        s_st = streak_info.get("sell_streak", 0)
        cum5 = float(streak_info.get("nt_5d_yi", 0.0))

        # === §3.4 统一方向状态机 ===
        has_rotation = False
        is_pure_rotation = False
        rotation_matched_yi = 0.0
        rotation_desc = ""
        prelim_dir = "neutral"

        if data_stage == "VERIFIED" and F_center_raw is not None and F_min_raw is not None and F_max_raw is not None:
            if G_in >= rot_side and G_out >= rot_side and abs(F_center_raw) <= 0.55 * (G_in + G_out):
                has_rotation = True
                rotation_matched_yi = round(min(G_in, G_out), 1)
                out_groups = sorted(
                    [g for g in group_flows if (g.get("nt_est_mid_yi") or 0.0) <= -5.0],
                    key=lambda x: x["nt_est_mid_yi"],
                )[:2]
                in_groups = sorted(
                    [g for g in group_flows if (g.get("nt_est_mid_yi") or 0.0) >= 5.0],
                    key=lambda x: x["nt_est_mid_yi"],
                    reverse=True,
                )[:2]
                out_txt = "、".join(f"{g['group_name']}({g['nt_est_mid_yi']:+.1f}亿)" for g in out_groups) or "大盘宽基"
                in_txt = "、".join(f"{g['group_name']}({g['nt_est_mid_yi']:+.1f}亿)" for g in in_groups) or "中小/新宽基"
                rotation_desc = f"{out_txt} → {in_txt}（跨指数调仓约 {rotation_matched_yi:.0f}亿）"
                is_pure_rotation = abs(F_center_raw) <= 0.30 * (G_in + G_out) and abs(F_center_raw) < T_s

            if is_pure_rotation:
                verdict_code, verdict_label = "ROTATION", "跨宽基资金调仓"
            elif F_center_raw >= T_s and F_min_raw >= 0.65 * T_m:
                verdict_code, verdict_label = "STRONG_BUY", "疑似国家队大额买入"
            elif F_center_raw <= -T_s and F_max_raw <= -0.65 * T_m:
                verdict_code = "STRONG_SELL"
                verdict_label = "疑似国家队逢高减仓" if hs300_pos60_prev >= 55.0 else "疑似国家队大额卖出"
            elif (F_center_raw >= T_m and F_min_raw > 0.0) or (b_st >= 3 and cum5 >= 1.75 * T_s and F_min_raw > 0.0):
                verdict_code, verdict_label = "MODERATE_BUY", "疑似国家队温和买入"
            elif (F_center_raw <= -T_m and F_max_raw < 0.0) or (s_st >= 3 and cum5 <= -1.75 * T_s and F_max_raw < 0.0):
                verdict_code, verdict_label = "MODERATE_SELL", "疑似国家队温和卖出"
            elif (F_min_raw < 0.0 < F_max_raw) and abs(F_center_raw) >= T_m:
                verdict_code, verdict_label = "UNCERTAIN", "估算分歧较大 · 暂先观察"
            else:
                verdict_code, verdict_label = "QUIET", "暂无明显异动"
        else:
            # 未核实日（MARKET_PRELIM / SHARES_PARTIAL）严禁进入正式方向告警
            if (hs300_pos60_prev <= 40.0 or market_pct <= -0.50) and market_pct <= 0.50:
                prelim_dir = "buy"
            elif hs300_pos60_prev >= 75.0 and market_pct >= 0.0:
                prelim_dir = "sell"
            else:
                prelim_dir = "neutral"

        # === §3.5 固定权重五维透明信号灯（永不重归一化）===
        bs_tag = f"动态标尺({day_scale.get('b_s_pct', 0.65):.2f}%)" if day_scale.get("mode") == "auto" else "手动阈值"

        # --- 灯 1: nt_flow_signal (35%) ---
        if data_stage != "VERIFIED" or F_center_raw is None or F_min_raw is None or F_max_raw is None:
            lamp1 = {
                "id": "nt_flow_signal",
                "name": "国家队估算净买卖",
                "state": "na",
                "score": 0.0,
                "value_text": f"部分覆盖 {completeness_pct:.0f}%" if data_stage == "SHARES_PARTIAL" else "待交易所披露",
                "threshold_text": f"{bs_tag}：温和 ±{T_m:.0f}亿 / 强信号 ±{T_s:.0f}亿",
                "detail": "官方份额尚未全部披露，暂不评分。",
            }
        else:
            abs_f = abs(F_center_raw)
            if verdict_code == "ROTATION":
                l1_state = "neutral"
                l1_score = round(_clamp(58.0 + (G_in + G_out) / 4.0, 58.0, 88.0), 1)
                l1_detail = f"国家队估算净额 {nt_mid:+.1f}亿（情景区间 {nt_low:+.1f}~{nt_high:+.1f}亿），但不同宽基方向对冲约 {rotation_matched_yi:.0f}亿，整体呈调仓结构。"
            elif verdict_code == "UNCERTAIN":
                l1_state = "neutral"
                l1_score = 35.0
                l1_detail = f"国家队中心估算 {nt_mid:+.1f}亿，但各情景区间 [{nt_low:+.1f}, {nt_high:+.1f}]亿 一正一负分歧较大，暂不判定单边方向。"
            elif verdict_code in ("STRONG_BUY", "STRONG_SELL"):
                l1_state = "buy" if F_center_raw > 0 else "sell"
                l1_score = round(_clamp(84.0 + (abs_f - T_s) / max(5.0, T_s * 0.12), 84.0, 100.0), 1)
                l1_detail = f"国家队估算 {nt_mid:+.1f}亿（情景区间 {nt_low:+.1f}~{nt_high:+.1f}亿），突破{bs_tag}强信号线 ±{T_s:.0f}亿且各情景方向一致。"
            elif verdict_code in ("MODERATE_BUY", "MODERATE_SELL"):
                l1_state = "buy" if F_center_raw > 0 else "sell"
                l1_score = round(_clamp(62.0 + max(0.0, abs_f - T_m) / max(1.0, T_s - T_m) * 22.0, 62.0, 84.0), 1)
                l1_detail = f"国家队估算 {nt_mid:+.1f}亿（情景区间 {nt_low:+.1f}~{nt_high:+.1f}亿），达到{bs_tag}温和线 ±{T_m:.0f}亿且各情景方向一致。"
            else:
                l1_state = "neutral"
                l1_score = round(_clamp(abs_f / max(1.0, T_m) * 40.0, 5.0, 40.0), 1)
                l1_detail = f"国家队估算 {nt_mid:+.1f}亿（情景区间 {nt_low:+.1f}~{nt_high:+.1f}亿），处于常态观望区间。"

            if has_rotation and not is_pure_rotation:
                l1_detail += f"（伴随跨宽基对冲约 {rotation_matched_yi:.0f}亿）"
            if b_st >= 3 and cum5 >= 1.75 * T_s and F_min_raw > 0:
                l1_score = min(100.0, round(l1_score + 8.0, 1))
                l1_detail += f"（已连买 {b_st} 日，5日累计 {cum5:+.1f}亿）"
            elif s_st >= 3 and cum5 <= -1.75 * T_s and F_max_raw < 0:
                l1_score = min(100.0, round(l1_score + 8.0, 1))
                l1_detail += f"（已连卖 {s_st} 日，5日累计 {cum5:+.1f}亿）"

            lamp1 = {
                "id": "nt_flow_signal",
                "name": "国家队估算净买卖",
                "state": l1_state,
                "score": l1_score,
                "value_text": f"{nt_mid:+.1f}亿 [{nt_low:+.1f}~{nt_high:+.1f}]",
                "threshold_text": f"{bs_tag}：温和 ±{T_m:.0f}亿 / 强信号 ±{T_s:.0f}亿",
                "detail": l1_detail,
            }

        # --- 灯 2: inventory_evidence (20%)，独立按高证据通道 E_t^hi 与 300 四巨头自身净方向判定 ---
        hs300_giants = [r for r in rows if r["code"] in {"510300", "510310", "510330", "159919"}]
        hi_pool_codes = e_hi_codes if e_hi_codes else self.huijin_core_codes
        if data_stage == "VERIFIED" and F_center_raw is not None:
            F_hi = sum(
                inv_map[c]["_center_dF_raw"]
                for c in hi_pool_codes
                if c in inv_map
            )
            purity = abs(F_hi) / max(abs(F_center_raw), 1.0)
            g300_buy = sum(1 for r in hs300_giants if inv_map.get(r["code"], {}).get("_center_dF_raw", 0.0) >= 1.0)
            g300_sell = sum(1 for r in hs300_giants if inv_map.get(r["code"], {}).get("_center_dF_raw", 0.0) <= -1.0)
            hi_min_amt = max(8.0, 0.45 * T_m)
            hi_buy_sig = (F_hi >= hi_min_amt and (g300_buy >= 3 or purity >= 0.55)) or (g300_buy >= 3 and F_hi > 1.0)
            hi_sell_sig = (F_hi <= -hi_min_amt and (g300_sell >= 3 or purity >= 0.55)) or (g300_sell >= 3 and F_hi < -1.0)
            if hi_buy_sig and not hi_sell_sig:
                l2_state = "buy"
                l2_score = round(_clamp(58.0 + g300_buy * 8.0 + min(purity, 1.0) * 18.0, 60.0, 100.0), 1)
            elif hi_sell_sig and not hi_buy_sig:
                l2_state = "sell"
                l2_score = round(_clamp(58.0 + g300_sell * 8.0 + min(purity, 1.0) * 18.0, 60.0, 100.0), 1)
            else:
                l2_state = "neutral"
                l2_score = round(_clamp(min(purity, 1.0) * 30.0 + max(g300_buy, g300_sell) * 4.0, 10.0, 44.0), 1)
            dom_g300 = g300_buy if l2_state == "buy" else (g300_sell if l2_state == "sell" else max(g300_buy, g300_sell))
            lamp2 = {
                "id": "inventory_evidence",
                "name": "核心持仓验证",
                "state": l2_state,
                "score": l2_score,
                "value_text": f"核心池 {F_hi:+.1f}亿 ({min(100, round(purity * 100))}%) · 沪深300 {dom_g300}/4",
                "threshold_text": f"核心通道占比≥55% 或 沪深300四主力≥3只同步",
                "detail": f"核心重仓通道（{len(hi_pool_codes)}只）贡献 {F_hi:+.1f}亿（占比 {min(100, round(purity * 100))}%），沪深300四只主力 ETF 中 {g300_buy} 买 / {g300_sell} 卖。",
            }
        else:
            vol_spike_300 = sum(1 for r in hs300_giants if (r.get("amount_ratio") or 1.0) >= 1.45)
            hi_rows_p = [r for r in rows if r["code"] in hi_pool_codes]
            vol_spike_hi = sum(1 for r in hi_rows_p if (r.get("amount_ratio") or 1.0) >= 1.45)
            spike_ratio = vol_spike_hi / max(1, len(hi_rows_p))
            if (vol_spike_300 >= 3 or spike_ratio >= 0.45) and prelim_dir in ("buy", "sell"):
                l2_state = prelim_dir
                l2_score = round(_clamp(58.0 + vol_spike_300 * 9.0 + spike_ratio * 20.0, 60.0, 94.0), 1)
            else:
                l2_state = "neutral"
                l2_score = round(_clamp(spike_ratio * 42.0, 10.0, 42.0), 1)
            lamp2 = {
                "id": "inventory_evidence",
                "name": "核心持仓验证",
                "state": l2_state,
                "score": l2_score,
                "value_text": f"沪深300放量 {vol_spike_300}/4 · 核心 {vol_spike_hi}/{max(1, len(hi_rows_p))}",
                "threshold_text": "沪深300四主力 ≥3/4 放量同步",
                "detail": f"份额未全部披露，先看盘面放量：沪深300四主力 {vol_spike_300}/4 放量，核心通道 {vol_spike_hi}/{max(1, len(hi_rows_p))} 放量。",
            }

        # --- 灯 3: control_residual (15%)，跨可用精确指数独立按残差符号亮灯 ---
        if data_stage != "VERIFIED":
            lamp3 = {
                "id": "control_residual",
                "name": "同指数对照资金差",
                "state": "na",
                "score": 0.0,
                "value_text": "待份额核实",
                "threshold_text": "温和 ±0.8% / 强信号 ±1.5%",
                "detail": "官方份额尚未全部披露，暂不评分。",
            }
        else:
            idx_res_buckets: dict[str, list[float]] = defaultdict(list)
            for r in rows:
                code = r["code"]
                iv = inv_map.get(code)
                if not iv or iv.get("ctl_residual_pct") is None:
                    continue
                if (iv.get("w_prior") or 0.0) >= 0.20 or (iv.get("_p_prev_for_ctl") or 0.0) >= 0.20:
                    idx_res_buckets[r["_exact_index"]].append(float(iv["ctl_residual_pct"]))
            idx_medians = [float(median(vals)) for vals in idx_res_buckets.values() if vals]
            if not idx_medians:
                lamp3 = {
                    "id": "control_residual",
                    "name": "同指数对照资金差",
                    "state": "neutral",
                    "score": 30.0,
                    "value_text": "无可用对照池",
                    "threshold_text": "温和 ±0.8% / 强信号 ±1.5%",
                    "detail": "当日暂无可配对的同指数普通 ETF 对照，暂按中性 30 分处理。",
                }
            else:
                ctl_res_pct = float(median(idx_medians))
                if ctl_res_pct >= 1.5:
                    l3_state = "buy"
                    l3_score = round(_clamp(82.0 + (ctl_res_pct - 1.5) * 8.0, 82.0, 100.0), 1)
                elif ctl_res_pct >= 0.8:
                    l3_state = "buy"
                    l3_score = round(_clamp(62.0 + (ctl_res_pct - 0.8) / 0.7 * 20.0, 62.0, 82.0), 1)
                elif ctl_res_pct <= -1.5:
                    l3_state = "sell"
                    l3_score = round(_clamp(82.0 + (abs(ctl_res_pct) - 1.5) * 8.0, 82.0, 100.0), 1)
                elif ctl_res_pct <= -0.8:
                    l3_state = "sell"
                    l3_score = round(_clamp(62.0 + (abs(ctl_res_pct) - 0.8) / 0.7 * 20.0, 62.0, 82.0), 1)
                else:
                    l3_state = "neutral"
                    l3_score = round(_clamp(20.0 + abs(ctl_res_pct) / 0.8 * 22.0, 18.0, 42.0), 1)
                lamp3 = {
                    "id": "control_residual",
                    "name": "同指数对照资金差",
                    "state": l3_state,
                    "score": l3_score,
                    "value_text": f"超额 {ctl_res_pct:+.2f}% ({len(idx_medians)}指数)",
                    "threshold_text": "温和 ±0.8% / 强信号 ±1.5%",
                    "detail": f"核心宽基相对同指数普通 ETF 的超额申赎率中位数为 {ctl_res_pct:+.2f}%（覆盖 {len(idx_medians)} 个指数），用于剔除市场整体情绪干扰。",
                }

        # --- 灯 4: primary_efficiency (15%)，改口为「申赎集中度（散户过滤）」，仅真实成交额 ---
        E_core: float | None = None
        if data_stage != "VERIFIED" or F_center_raw is None:
            lamp4 = {
                "id": "primary_efficiency",
                "name": "申赎集中度（散户过滤）",
                "state": "na",
                "score": 0.0,
                "value_text": "待份额核实",
                "threshold_text": "散户杂波警戒 <15% / 大单集中 ≥38%",
                "detail": "官方份额尚未全部披露，暂不评分。",
            }
        else:
            eff_rows = [
                r for r in rows
                if r["code"] in e_hi_codes
                and int(r.get("_amt_est") or 0) == 0
                and (r.get("amount") or 0.0) > 0
                and r.get("_F_yi") is not None
            ]
            if not eff_rows:
                # 空集兜底回退静态 12 只 huijin_core 真实成交额
                eff_rows = [
                    r for r in core_pool_rows
                    if int(r.get("_amt_est") or 0) == 0
                    and (r.get("amount") or 0.0) > 0
                    and r.get("_F_yi") is not None
                ]
            if not eff_rows:
                lamp4 = {
                    "id": "primary_efficiency",
                    "name": "申赎集中度（散户过滤）",
                    "state": "na",
                    "score": 0.0,
                    "value_text": "成交额为估算值，暂不评分",
                    "threshold_text": "散户杂波警戒 <15% / 大单集中 ≥38%",
                    "detail": "核心池成交额为估算值，本项暂不评分。",
                }
            else:
                sum_flow_yuan = sum(abs(float(r["_F_yi"])) * 1e8 for r in eff_rows)
                sum_amt_yuan = sum(float(r["amount"]) for r in eff_rows)
                E_core = sum_flow_yuan / sum_amt_yuan if sum_amt_yuan > 0 else 0.0
                above_noise = abs(F_center_raw) >= 0.45 * T_m
                if above_noise and E_core >= 0.50:
                    l4_state = "buy" if F_center_raw > 0 else "sell"
                    l4_score = round(_clamp(84.0 + (E_core - 0.50) * 50.0, 84.0, 100.0), 1)
                    l4_detail = f"核心池（{len(eff_rows)}只）申赎集中度 {E_core*100:.1f}%，明显高于散户分散交易阈值（15%），资金集中特征明显。"
                elif above_noise and E_core >= 0.38:
                    l4_state = "buy" if F_center_raw > 0 else "sell"
                    l4_score = round(_clamp(62.0 + (E_core - 0.38) / 0.12 * 22.0, 62.0, 84.0), 1)
                    l4_detail = f"核心池（{len(eff_rows)}只）申赎集中度 {E_core*100:.1f}%，高于常态换手水平。"
                else:
                    l4_state = "neutral"
                    l4_score = round(_clamp((E_core / 0.38) * 38.0, 12.0, 42.0), 1)
                    if above_noise and E_core < 0.15:
                        l4_detail = f"核心池申赎集中度仅 {E_core*100:.1f}%（低于 15%），散户零散换手偏多，触发杂波过滤。"
                    elif not above_noise and E_core >= 0.38:
                        l4_detail = f"核心池申赎集中度 {E_core*100:.1f}%，但当日估算净额仅 {nt_mid:+.1f}亿，规模偏小暂按中性观察。"
                    else:
                        l4_detail = f"核心池（{len(eff_rows)}只）申赎集中度 {E_core*100:.1f}%，处于常态换手区间。"
                lamp4 = {
                    "id": "primary_efficiency",
                    "name": "申赎集中度（散户过滤）",
                    "state": l4_state,
                    "score": l4_score,
                    "value_text": f"集中度 {E_core*100:.1f}% ({len(eff_rows)}只)",
                    "threshold_text": "散户杂波警戒 <15% / 大单集中 ≥38%",
                    "detail": l4_detail,
                }

        # --- 灯 5: counter_cyclical_context (15%)，严格因果 pos60_prev + 彻底去自耦合 ---
        lamp5 = evaluate_v4_lamp5_counter_cyclical(
            pos60_prev_pct=hs300_pos60_prev,
            market_pct=market_pct,
            F_hat_yi=F_center_raw,
            T_m=T_m,
            vol_ratio=effective_vol_ratio,
            data_stage=data_stage,
        )

        lamps = [lamp1, lamp2, lamp3, lamp4, lamp5]

        # 未核实日结论补全（需借助 lamp2/lamp5 盘面初判结果）
        if data_stage != "VERIFIED":
            if data_stage == "SHARES_PARTIAL":
                verdict_code = "SHARES_PARTIAL"
                verdict_label = f"部分份额待补全（{completeness_pct:.0f}%）"
            else:
                buy_lamps_p = sum(1 for l in lamps if l["state"] == "buy")
                sell_lamps_p = sum(1 for l in lamps if l["state"] == "sell")
                if buy_lamps_p >= 2 and effective_vol_ratio >= vol_med:
                    verdict_code, verdict_label = "PRELIM_RESCUE", "盘面放量疑似买入（待份额核实）"
                elif sell_lamps_p >= 2 and effective_vol_ratio >= vol_strong and hs300_pos60_prev >= 75.0:
                    verdict_code, verdict_label = "PRELIM_SELL", "盘面放量疑似卖出（待份额核实）"
                elif effective_vol_ratio >= vol_med:
                    verdict_code, verdict_label = "PRELIM_WATCH", "盘面显著放量（待份额核实）"
                else:
                    verdict_code, verdict_label = "QUIET", "盘面平稳（待份额核实）"

        # 方向感知综合强度分（永不重归一化，反向亮灯扣分）
        rot_score_val: float | None = None
        if verdict_code == "ROTATION":
            rot_score_val = round(_clamp(48.0 + (rotation_matched_yi / max(1.0, T_m)) * 26.0, 48.0, 95.0), 1)
        nt_confidence = compute_v4_nt_confidence(
            lamps=lamps,
            F_hat_yi=F_center_raw,
            verdict_code=verdict_code,
            data_stage=data_stage,
            prelim_dir=prelim_dir if verdict_code in ("PRELIM_RESCUE", "PRELIM_SELL") else None,
            rotation_score=rot_score_val,
        )

        # === 独立扩展角标：12 只静态汇金核心池尾盘 30 分脉冲（0% 权重，绝不改主分）===
        tail_share_hi = float(self.thresholds.get("tail_share_high", 0.22))
        tail_ratio_hi = float(self.thresholds.get("tail_ratio_high", 1.80))
        core_tail_rows = [
            r for r in core_pool_rows
            if _is_finite(r.get("tail_share")) and _is_finite(r.get("tail_amount"))
        ]
        if len(core_tail_rows) >= 4:
            tot_tail = sum(float(r["tail_amount"]) for r in core_tail_rows)
            tot_day_t = sum((float(r["amount"]) if _is_finite(r.get("amount")) else 0.0) for r in core_tail_rows)
            avg_tail_share = (
                (tot_tail / tot_day_t)
                if tot_day_t > 0
                else (sum(float(r["tail_share"]) for r in core_tail_rows) / len(core_tail_rows))
            )
            base_rows = [r for r in core_tail_rows if _is_finite(r.get("tail_ma5")) and float(r["tail_ma5"]) > 0]
            if base_rows:
                sum_tail_b = sum(float(r["tail_amount"]) for r in base_rows)
                sum_ma5_b = sum(float(r["tail_ma5"]) for r in base_rows)
                avg_tail_ratio: float | None = (sum_tail_b / sum_ma5_b) if sum_ma5_b > 0 else None
            else:
                ratio_rows = [r for r in core_tail_rows if _is_finite(r.get("tail_ratio"))]
                w_tot = sum(float(r["tail_amount"]) for r in ratio_rows)
                avg_tail_ratio = (
                    sum(float(r["tail_ratio"]) * float(r["tail_amount"]) for r in ratio_rows) / w_tot
                    if w_tot > 0
                    else None
                )
            tail_active = (avg_tail_share >= tail_share_hi) or (
                avg_tail_ratio is not None and avg_tail_ratio >= tail_ratio_hi
            )
            ratio_str = f" · {avg_tail_ratio:.2f}倍" if avg_tail_ratio is not None else ""
            tail_badge: dict[str, Any] = {
                "available": True,
                "active": bool(tail_active),
                "tail_share_pct": round(avg_tail_share * 100.0, 1),
                "tail_ratio": round(avg_tail_ratio, 2) if avg_tail_ratio is not None else None,
                "core_count": len(core_tail_rows),
                "label": f"主力尾盘活跃 {avg_tail_share*100:.1f}%{ratio_str}" if tail_active else f"主力尾盘 {avg_tail_share*100:.1f}%{ratio_str}",
                "detail": (
                    f"12只主力核心 ETF 在 14:30~15:00 尾盘成交占比 {avg_tail_share*100:.1f}%"
                    + (f"（为近5日均值 {avg_tail_ratio:.2f} 倍）" if avg_tail_ratio is not None else "")
                    + ("，尾盘资金明显脉冲（仅作辅助参考）。" if tail_active else "，尾盘节奏平稳（仅作辅助参考）。")
                ),
            }
        else:
            tail_badge = {
                "available": False,
                "active": False,
                "tail_share_pct": None,
                "tail_ratio": None,
                "core_count": len(core_tail_rows),
                "label": "",
                "detail": "",
            }

        # Top Movers（按国家队估算绝对额或全池净申赎排序）
        sorted_etfs = sorted(
            rows,
            key=lambda x: (
                abs(inv_map.get(x["code"], {}).get("_center_dF_raw", 0.0))
                if x["code"] in inv_map and x.get("_F_yi") is not None
                else (abs(float(x["_F_yi"])) if x.get("_F_yi") is not None else (x.get("amount_ratio") or 0.0))
            ),
            reverse=True,
        )
        top_movers = [
            {
                "code": r["code"],
                "name": r.get("name") or self.etf_map.get(r["code"], {}).get("name", r["code"]),
                "group_id": r.get("group_id") or self.etf_map.get(r["code"], {}).get("group", ""),
                "pct_chg": r.get("pct_chg"),
                "amount_yi": round((r.get("amount") or 0.0) / 1e8, 2),
                "amount_ratio": r.get("amount_ratio"),
                "net_flow_yi": r.get("net_flow_yi"),
                "nt_dF_yi": inv_map.get(r["code"], {}).get("nt_dF_yi"),
                "eff_ratio": r.get("eff_ratio"),
                "tail_share": r.get("tail_share"),
            }
            for r in sorted_etfs[:6]
        ]

        named_anchor_rd = max(named_anchor_dates_used) if named_anchor_dates_used else None
        named_anchor_age = (
            round(sum(named_anchor_ages_used) / len(named_anchor_ages_used))
            if named_anchor_ages_used
            else None
        )
        struct_anchor_rd = max(struct_anchor_dates_used) if struct_anchor_dates_used else None
        struct_anchor_age = (
            round(sum(struct_anchor_ages_used) / len(struct_anchor_ages_used))
            if struct_anchor_ages_used
            else None
        )

        # 汇总各精确指数净申赎与国家队估算中值（供官方事件范围匹配）
        index_flows: dict[str, dict[str, float]] = {}
        for r in rows:
            ex_idx = str(r.get("_exact_index") or "")
            if not ex_idx or r.get("_F_yi") is None:
                continue
            slot = index_flows.setdefault(ex_idx, {"net_flow_yi": 0.0, "nt_mid_yi": 0.0})
            slot["net_flow_yi"] += float(r["_F_yi"])
            iv_r = inv_map.get(r["code"])
            if iv_r and iv_r.get("_center_dF_raw") is not None:
                slot["nt_mid_yi"] += float(iv_r["_center_dF_raw"])

        # === Layer 2 独立方向引擎与统一终判（不修改 Layer 1 保守估算金额，终判统一写回 verdict_code/verdict_label）===
        accounting_verdict_code = verdict_code
        accounting_verdict_label = verdict_label
        direction_layer = evaluate_direction_layer(
            trade_date=trade_date,
            data_stage=data_stage,
            verdict_code=accounting_verdict_code,
            accounting_verdict_label=accounting_verdict_label,
            F_center_raw=F_center_raw,
            F_min_raw=F_min_raw,
            F_max_raw=F_max_raw,
            T_m=T_m,
            T_s=T_s,
            core_rows=core_pool_rows,
            inv_map=inv_map,
            r_ff_info=r_ff_info,
            E_core=E_core,
            active_official_events=active_official_events,
            new_channel_candidates=new_channel_candidates,
            rolling_history=rolling_F_slots,
            rolling_r_ff_history=rolling_r_ff_slots,
            direct_cap_active=direct_cap_active,
            named_anchor_age_days=named_anchor_age,
            hs300_pos60_prev=hs300_pos60_prev,
            hs300_pct=market_pct,
            index_flows=index_flows,
            wave_context=wave_context,
            scen_sums_raw=scen_sums_raw,
        )
        decision = direction_layer["decision"]
        final_verdict_code = decision["final_direction"]
        final_verdict_label = decision["final_direction_label"]

        # 当 Layer 2 终判降级为冲突、波段内回吐或孤立单日脉冲时，同步收紧展示强度分上界，避免文案与分数矛盾
        if final_verdict_code == "CONFLICT" and nt_confidence > 49.0:
            nt_confidence = 49.0
        elif final_verdict_code == "WAVE_PULLBACK" and nt_confidence > 48.0:
            nt_confidence = 48.0
        elif final_verdict_code == "ISOLATED_FLOW" and nt_confidence > 45.0:
            nt_confidence = 45.0

        auto_summary = self._build_concise_summary(
            verdict_code=final_verdict_code,
            accounting_verdict=accounting_verdict_code,
            data_stage=data_stage,
            nt_mid=nt_mid,
            nt_low=nt_low,
            nt_high=nt_high,
            total_net=total_net_flow_yi,
            vol_desc=vol_desc,
            hs300_pos60=hs300_pos60_prev,
            rotation_desc=rotation_desc,
            streak_info=streak_info,
            missing_core_codes=missing_core_codes,
            tail_badge=tail_badge,
            rev_total_yi=rev_total_yi,
            direction_layer=direction_layer,
        )

        meta = {
            "estimator_version": "v4.5.0",
            "engine_revision": "v4.5.0",
            "core_pool_size": len(self.huijin_core_codes),
            "hi_channel_codes": sorted(e_hi_codes),
            "core_net_flow_yi": core_net_flow_yi,
            "completeness_pct": completeness_pct,
            "missing_codes": missing_codes,
            "missing_core_codes": missing_core_codes,
            "anchor_report_date": max(anchor_dates_used) if anchor_dates_used else None,
            "anchor_age_days": round(sum(anchor_ages_used) / len(anchor_ages_used)) if anchor_ages_used else None,
            "named_anchor_report_date": named_anchor_rd,
            "named_anchor_age_days": named_anchor_age,
            "struct_anchor_report_date": struct_anchor_rd,
            "struct_anchor_age_days": struct_anchor_age,
            "has_rotation": has_rotation,
            "rotation_matched_yi": rotation_matched_yi,
            "feature_mask": [l["id"] for l in lamps if l["state"] != "na"],
            "tail_badge": tail_badge,
            "inventory_revision_total_yi": rev_total_yi,
            "m4_total_yi": m4_total_yi,
            "direct_inst_cap_active": direct_cap_active,
            "cold_start_broken_anchor": cold_start_broken_anchor,
            "aum_prev_yi": day_scale.get("aum_prev_yi"),
            "accounting_verdict": accounting_verdict_code,
            "accounting_verdict_label": accounting_verdict_label,
            "final_direction": final_verdict_code,
            "final_direction_label": final_verdict_label,
            "alert_kind": decision["alert_kind"],
            "alert_transition_eligible": decision.get("alert_transition_eligible", False),
            "episode_id": decision.get("episode_id"),
            "wave_transition": decision.get("wave_transition", "NONE"),
            "trend_phase": decision.get("trend_phase", "NEUTRAL"),
            "trend_phase_label": decision.get("trend_phase_label", ""),
            "official_scope_status": decision["official_scope_status"],
            "decision": decision,
            "wave_regime": direction_layer["wave_regime"],
            "window_5": direction_layer["window_5"],
            "window_10": direction_layer["window_10"],
            "daily_event": direction_layer["daily_event"],
            "evidence_tier": direction_layer["evidence_tier"],
            "evidence_badge": direction_layer["evidence_badge"],
            "direction_layer": direction_layer,
            "new_channel_candidates": new_channel_candidates,
            "official_events_active": active_official_events,
            "r_ff_yi": r_ff_info.get("r_ff_yi"),
            "r_ff_pct": r_ff_info.get("r_ff_pct"),
            "E_core": round(E_core, 4) if E_core is not None else None,
        }

        return {
            "trade_date": trade_date,
            "data_stage": data_stage,
            "sh_shares_ready": sh_ready,
            "sz_shares_ready": sz_ready,
            "sh_index_close": sh_bm.get("close"),
            "sh_index_pct": sh_pct,
            "hs300_close": hs300_bm.get("close"),
            "hs300_pct": hs300_pct,
            "zz1000_pct": zz1000_bm.get("pct_chg"),
            "cyb_pct": cyb_bm.get("pct_chg"),
            "total_net_flow_yi": total_net_flow_yi,
            "gross_inflow_yi": gross_inflow_yi,
            "gross_outflow_yi": gross_outflow_yi,
            "nt_est_low_yi": nt_low,
            "nt_est_mid_yi": nt_mid,
            "nt_est_high_yi": nt_high,
            "nt_confidence": nt_confidence,
            "verdict_code": final_verdict_code,
            "verdict_label": final_verdict_label,
            "rotation_desc": rotation_desc,
            "lamps": lamps,
            "group_flows": group_flows,
            "top_movers": top_movers,
            "scale": day_scale,
            "meta": meta,
            "auto_summary": auto_summary,
        }

    def get_current_scale(self) -> dict[str, Any]:
        """读取最新已持久化 v4.0 标尺（与当前设置 mode 与 b_s_pct 一致时直接返回，否则按库内日志重算）."""
        settings = self.db.get_settings()
        auto_calibrate = bool(settings.get("auto_calibrate_thresholds", True))
        b_s_pct = round(float(settings.get("scale_bs_pct", 0.65)), 2)
        manual_alert_flow = float(settings.get("alert_flow_yi", 150.0))
        expected_mode = "auto" if auto_calibrate else "manual"

        latest = self.db.get_latest_daily_log()
        if (
            latest
            and isinstance(latest.get("scale"), dict)
            and latest["scale"].get("version") == "v4.0"
            and latest["scale"].get("mode") == expected_mode
            and (
                (
                    auto_calibrate
                    and abs(float(latest["scale"].get("b_s_pct", 0.65)) - b_s_pct) < 1e-4
                    and float(latest["scale"].get("aum_prev_yi") or 0.0) > 500.0
                )
                or (
                    not auto_calibrate
                    and abs(float(latest["scale"].get("alert_flow_yi", -1.0)) - manual_alert_flow) < 1e-4
                )
            )
        ):
            return latest["scale"]

        # 按库内已核实日志序列快速重算当前标尺
        logs_desc = self.db.get_daily_logs(limit=1500)
        if not logs_desc:
            return _compute_adaptive_thresholds(
                auto_enabled=auto_calibrate,
                static_cfg=self.thresholds,
                aum_prev_yi=0.0,
                hist_nt_ratios=[],
                b_s_pct=b_s_pct,
                manual_alert_flow_yi=manual_alert_flow,
            )
        logs_asc = list(reversed(logs_desc))
        hist_r: list[float] = []
        last_scale: dict[str, Any] = {}
        for lg in logs_asc:
            meta = lg.get("meta") or {}
            sc = lg.get("scale") or {}
            a_prev = meta.get("aum_prev_yi") or sc.get("aum_prev_yi") or sc.get("pool_aum_yi") or 0.0
            last_scale = _compute_adaptive_thresholds(
                auto_enabled=auto_calibrate,
                static_cfg=self.thresholds,
                aum_prev_yi=float(a_prev),
                hist_nt_ratios=hist_r,
                b_s_pct=b_s_pct,
                manual_alert_flow_yi=manual_alert_flow,
            )
            if lg.get("data_stage") == "VERIFIED" and lg.get("nt_est_mid_yi") is not None and float(a_prev) > 500.0:
                hist_r.append(abs(float(lg["nt_est_mid_yi"])) / float(a_prev))
        return last_scale

    @staticmethod
    def _build_concise_summary(
        *,
        verdict_code: str,
        accounting_verdict: str = "",
        data_stage: str,
        nt_mid: float | None,
        nt_low: float | None,
        nt_high: float | None,
        total_net: float | None,
        vol_desc: str,
        hs300_pos60: float,
        rotation_desc: str,
        streak_info: dict[str, Any],
        missing_core_codes: list[str],
        tail_badge: dict[str, Any],
        rev_total_yi: float,
        direction_layer: dict[str, Any] | None = None,
    ) -> str:
        if data_stage != "VERIFIED" or nt_mid is None or total_net is None:
            warn_txt = (
                f"核心池尚缺 {len(missing_core_codes)} 只官方份额，暂不进入正式方向判定；"
                if missing_core_codes and data_stage == "SHARES_PARTIAL"
                else ""
            )
            return f"{warn_txt}今日市场{vol_desc}，沪深300处于近60日 {hs300_pos60:.0f}% 分位；待沪深交易所盘后公布完整份额后正式核实。"

        tail_txt = f"；{tail_badge['label']}" if tail_badge.get("active") else ""
        rev_txt = f"（当日含定期报告底牌库存校准修订 {rev_total_yi:+.1f}亿份，不计入当日交易）" if abs(rev_total_yi) >= 0.5 else ""
        dl = direction_layer or {}
        l2_notes: list[str] = []
        off_status = dl.get("official_scope_status") or "none"
        if dl.get("official_events_matched"):
            ents = "、".join(sorted({str(e.get("entity") or "官方") for e in dl["official_events_matched"]}))
            l2_notes.append(f"近5日有{ents}官方增持公告印证")
        elif dl.get("official_events_active") and off_status in ("background", "unrelated"):
            ents = "、".join(sorted({str(e.get("entity") or "官方") for e in dl["official_events_active"]}))
            l2_notes.append(f"近5日有{ents}官方背景公告（范围与当日宽基未完全匹配）")
        if dl.get("has_new_channel_anomaly"):
            nc_est = dl.get("new_channel_est_yi", 0.0)
            l2_notes.append(f"关注低持仓宽基新通道异动（估算 +{nc_est:.1f}亿）")
        if dl.get("conflict_reasons"):
            l2_notes.append("冲突原因：" + "；".join(dl["conflict_reasons"]))
        l2_txt = f"；{'；'.join(l2_notes)}" if l2_notes else ""

        if verdict_code == "CONFLICT":
            return (
                f"当日估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿），全池净申赎 {total_net:+.1f}亿，"
                f"但各项信号存在冲突，暂不作单边方向判断{l2_txt}{tail_txt}。{rev_txt}"
            )
        if verdict_code == "ANOMALY_NEW_CHANNEL":
            nc_est = dl.get("new_channel_est_yi", 0.0)
            return (
                f"传统重仓 ETF 估算仅 {nt_mid:+.1f}亿（全池 {total_net:+.1f}亿），"
                f"但其他低持仓宽基出现多家基金公司同步放量（候选估算 +{nc_est:.1f}亿），疑似新动向通道，待定期报告核实{l2_txt}{tail_txt}。{rev_txt}"
            )
        if verdict_code == "WAVE_PULLBACK":
            wr = dl.get("wave_regime") or {}
            reg_lbl = wr.get("regime_label") or "波段期间"
            why = wr.get("anti_whipsaw_reason") or "单日出现反向资金波动，主方向暂未改变"
            if reg_lbl == "走势平稳":
                lead_txt = "近期走势平稳，今日出现单日反向资金波动"
            elif "放缓" in reg_lbl:
                lead_txt = f"{reg_lbl}，今日出现单日反向资金波动"
            elif reg_lbl == "波段期间":
                lead_txt = "波段期间出现单日反向资金波动"
            else:
                lead_txt = f"{reg_lbl}期间出现单日反向资金波动"
            return (
                f"{lead_txt}：今日估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿）；"
                f"{why}{l2_txt}{tail_txt}。{rev_txt}"
            )
        if verdict_code == "ISOLATED_FLOW":
            wr = dl.get("wave_regime") or {}
            if wr.get("anti_whipsaw_applied") and wr.get("anti_whipsaw_reason"):
                return (
                    f"今日估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿）；"
                    f"{wr['anti_whipsaw_reason']}{l2_txt}{tail_txt}。{rev_txt}"
                )
            return (
                f"今日估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿），"
                f"但核心主力未形成同步共振，暂按局部零散申赎处理{l2_txt}{tail_txt}。{rev_txt}"
            )
        if verdict_code in ("STEALTH_BUY_CLUE", "STEALTH_SELL_CLUE"):
            r_ff_d = dl.get("r_ff") or {}
            dir_w = "偏买" if verdict_code == "STEALTH_BUY_CLUE" else "偏卖"
            return (
                f"全池净申赎 {total_net:+.1f}亿，核心持仓变化不大（{nt_mid:+.1f}亿），"
                f"但相对普通宽基存在明显{dir_w}超额资金（差值 {r_ff_d.get('r_ff_pct', 0):+.2f}%，约 {r_ff_d.get('r_ff_yi', 0):+.1f}亿），"
                f"先作温和观察线索{tail_txt}。{rev_txt}"
            )
        if verdict_code == "ROTATION":
            return f"宽基之间明显分化调仓（{rotation_desc}），国家队口径净估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿）{l2_txt}{tail_txt}。{rev_txt}"
        if verdict_code == "UNCERTAIN":
            return f"国家队中心估算 {nt_mid:+.1f}亿，但各情景区间 [{nt_low:+.1f}, {nt_high:+.1f}]亿 一正一负分歧较大，暂不判定单边方向（全池 {total_net:+.1f}亿）{l2_txt}{tail_txt}。{rev_txt}"

        wr_d = dl.get("wave_regime") or {}
        w5_d = wr_d.get("window_5") or {}
        w10_d = wr_d.get("window_10") or {}
        tm_code = str(wr_d.get("trigger_mode") or "")
        tm_map = {
            "WEEKLY_WAVE": f"近5日偏{'买' if (wr_d.get('cum5_yi') or 0) >= 0 else '卖'}波段中（5日累计 {wr_d.get('cum5_yi', 0):+.1f}亿），",
            "TREND_CONFIRMED_10D": f"近5日与近10日趋势共振（5日 {wr_d.get('cum5_yi', 0):+.1f}亿 / 10日 {wr_d.get('cum10_yi', 0):+.1f}亿），",
            "FLASH_EXTREME": "今日出现单日大额异动，",
            "WEEKLY_WAVE_AND_FLASH": f"波段期间叠加单日大额脉冲（5日累计 {wr_d.get('cum5_yi', 0):+.1f}亿），",
            "FLASH_OFFICIAL": "获官方公告印证，",
            "WAVE_REVERSAL": f"近5日波段出现方向切换（5日累计 {wr_d.get('cum5_yi', 0):+.1f}亿），",
        }
        tm_lead = tm_map.get(tm_code, "")
        tp_lbl = wr_d.get("trend_phase_label") or ""
        w10_note = (
            f"；10日累计 {wr_d.get('cum10_yi', 0):+.1f}亿（{tp_lbl}）"
            if w10_d.get("valid_days") and tp_lbl
            else ""
        )

        streak_txt = ""
        if streak_info.get("buy_streak", 0) >= 3:
            streak_txt = f"；已连续买入 {streak_info['buy_streak']} 天（5日累计 {streak_info['nt_5d_yi']:+.1f}亿）"
        elif streak_info.get("sell_streak", 0) >= 3:
            streak_txt = f"；已连续卖出 {streak_info['sell_streak']} 天（5日累计 {streak_info['nt_5d_yi']:+.1f}亿）"

        act_word = "买入" if nt_mid >= 0 else "卖出"
        return (
            f"{tm_lead}今日国家队估算净{act_word} {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿）；"
            f"市场{vol_desc}，沪深300处于近60日 {hs300_pos60:.0f}% 分位{w10_note}{streak_txt}{l2_txt}{tail_txt}。{rev_txt}"
        )
