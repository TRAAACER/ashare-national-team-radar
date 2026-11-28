"""GJDJK v4.0 五年全量实证回测、特征检验与模型消融引擎（严格 Point-in-Time，零未来函数）。

读取独立离线库 data/backtest_5y.db（只读），不触碰生产库 data/gjdjk.db。
输出完整消融报告与 CSV 结果至 data/v4_backtest_out/。

核心检验：
  1. 15 次真实历史折算/拆合份的精确复权比例校验（基于官方 NAV + nav_pct_chg）
  2. 5 年同精确指数配对特征胜率与块 Bootstrap 检验（决策五维信号灯第 4 维！）
  3. 8 个真实双边实名半年度（2021H2 -> 2025H2）真实 ΔH 精度检验 + 2026H1 机构上界检验 + 2026Q3-Q4 稳定性
  4. M0(v3.1.1) / M1 / M2 / M3 / M4 / M5_gpt / M5_sym / M5_prem / M6_v4 全面消融
  5. 5 年历史关键节点与状态机告警频率检验（2023-10-23, 2024-02, 2025-04-07/08, 2025-11 A500, 2026H1, 2026-07-31, 2026-11-27）
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import DATA_DIR, load_watchlist

BT_DB = DATA_DIR / "backtest_5y.db"
OUT_DIR = DATA_DIR / "v4_backtest_out"

# 严格精确跟踪指数映射（510180=上证180, 560070/560170 各自独立央企指数，绝不与上证50/上证综指混用）
EXACT_INDEX_MAP: dict[str, str] = {
    "510300": "000300", "510310": "000300", "510330": "000300", "159919": "000300", "510360": "000300",
    "510050": "000016", "510100": "000016", "510850": "000016",
    "510180": "000010",  # 华安上证180ETF，无同指数对照
    "510500": "000905", "512500": "000905", "159922": "000905", "510510": "000905",
    "512100": "000852", "159845": "000852", "560010": "000852", "159629": "000852", "159633": "000852",
    "159915": "399006", "159977": "399006", "159952": "399006",
    "588000": "000688", "588080": "000688", "588050": "000688",
    "563360": "000510", "159352": "000510", "159361": "000510", "159338": "000510", "512050": "000510",
    "560070": "932039",  # 央企股东回报，无同指数对照
    "560170": "932038",  # 央企科技引领，无同指数对照
}

# 清洗后的实体分类：剔除误匹配“恒丰银行-丰利系列”，纳入经证实的国新新格局央企私募；
# 北京诚旸投资按审慎证据原则单列 B_CANDIDATE 观察，绝不计入主估算 Tier A+B
def classify_entity_clean(holder_name: str) -> tuple[str, str]:
    """返回 (tier, label): tier in ('A_HUIJIN', 'B_POLICY', 'B_CANDIDATE', 'C_LONGTERM', '')."""
    h = holder_name or ""
    if "中央汇金投资" in h:
        return "A_HUIJIN", "中央汇金投资"
    if "中央汇金资产" in h or "汇金资管单一资产管理计划" in h or "汇金资管单" in h:
        return "A_HUIJIN", "中央汇金资产/单一资管"
    if "国新投资" in h or "国新央企新发展格局" in h or "国新新格局" in h:
        return "B_POLICY", "国新系"
    if "诚通金控" in h:
        return "B_POLICY", "诚通金控"
    if "中国证券金融" in h or "中证金融资产管理" in h:
        return "B_POLICY", "证金系"
    if any(k in h for k in ("梧桐树投资", "北京凤山", "北京坤藤")):
        return "B_POLICY", "外管局系"
    if "北京诚旸投资" in h:
        return "B_CANDIDATE", "北京诚旸投资(观察)"
    if "全国社保基金" in h or "基本养老保险" in h:
        return "C_LONGTERM", "社保/基本养老"
    return "", ""


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _is_finite(val: Any) -> bool:
    """安全判定标量是否为非空有限浮点数（彻底杜绝 pandas dict 中 float('nan') 绕过 is None 或 nan or 0.0 污染）."""
    if val is None:
        return False
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False
    return not (math.isnan(f) or math.isinf(f))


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
) -> tuple[bool, float]:
    """精确折算/拆合份判定：官方 NAV + nav_pct 结合份额方向交叉确认，严防大额分红误报拆份.

    返回 (is_split, a_t)，其中 a_t 表示 1 份前日份额折算为多少份当日份额（如 2合1 -> a_t ≈ 0.5；1拆2 -> a_t ≈ 2.0）。
    """
    if not (_is_finite(p_sh) and _is_finite(sh) and float(p_sh) > 0 and float(sh) > 0):
        return False, 1.0
    sh_ratio = float(sh) / float(p_sh)

    # 1. 首选：官方 NAV + 复权日增长率 nav_pct + 份额方向交叉确认
    if _is_finite(p_nav) and _is_finite(nav) and _is_finite(nav_pct) and float(p_nav) > 0 and float(nav) > 0:
        implied_a = (float(p_nav) * (1.0 + float(nav_pct))) / float(nav)
        if abs(implied_a - 1.0) > 0.05 and "分红" not in (fhsp or ""):
            # 真实拆合份必然伴随总份额沿同向跳变，且应用 implied_a 后残差严格小于未调整变动；
            # 现金分红即使缺 fhsp 标注，sh_ratio ≈ 1.0 亦不会通过本交叉确认！
            same_dir = (sh_ratio - 1.0) * (implied_a - 1.0) > 0.0
            reduces_jump = abs(sh_ratio / implied_a - 1.0) < abs(sh_ratio - 1.0)
            if same_dir and reduces_jump:
                return True, implied_a
        return False, 1.0

    # 2. 备用启发式（仅当缺失 nav_pct 时）
    ratio_chg = abs(sh_ratio - 1.0)
    if (
        ratio_chg > 0.35
        and _is_finite(p_cl)
        and _is_finite(cl)
        and float(p_cl) > 0
        and float(cl) > 0
        and abs((float(sh) * float(cl)) / (float(p_sh) * float(p_cl)) - 1.0) < 0.08
    ):
        return True, float(p_cl) / float(cl)
    return False, 1.0


def _odds(p: float, m: float) -> float:
    p = _clamp(p, 0.0, 1.0)
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    return (p * m) / (1.0 - p + p * m)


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
    prem: float,
    spec: dict[str, Any],
) -> float:
    """单步守恒库存递推核（公开供回测与单元测试共用，严格保证 H_prev + dH in [0, S_now] 且同向有界）."""
    if not _is_finite(D) or not _is_finite(S_prev) or not _is_finite(S_now) or abs(D) < 1e-9 or S_prev <= 0:
        return 0.0
    p = _clamp(H_prev / S_prev, 0.0, 1.0)
    lo = max(min(0.0, D), -H_prev)
    hi = min(max(0.0, D), S_now - H_prev)

    if D < 0:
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
    if _is_finite(eff_E) and amt_est == 0:
        m_eff = math.exp(k_eff * _clamp(math.log((float(eff_E) + 0.01) / e0), -clip_log, clip_log))

    if eff_mode == "sell_only" and D < 0:
        m *= m_eff
    elif eff_mode == "both":
        m *= m_eff

    if k_shock > 0.0:
        rel_d = abs(D) / S_prev
        m *= math.exp(k_shock * _clamp(math.log((rel_d + 0.002) / d0), -1.5, 1.5))

    pos_mode = spec["pos_mode"]
    low = _clamp((0.40 - pos_prev) / 0.40, 0.0, 1.0)
    high = _clamp((pos_prev - 0.70) / 0.30, 0.0, 1.0)
    z_plus = _clamp(z_ret / 2.0, 0.0, 1.0)
    z_minus = _clamp(-z_ret / 2.0, 0.0, 1.0)

    if pos_mode == "gpt" and D < 0:
        m *= math.exp(-0.8 * low * z_plus + 0.4 * high * z_plus)
    elif pos_mode == "both_counter":
        if D < 0:
            m *= math.exp(-0.8 * low * z_plus + 0.4 * high * z_plus)
        else:
            m *= math.exp(0.5 * low * z_minus - 0.6 * high * z_plus)

    if spec.get("prem_mode") == "mild" and _is_finite(prem):
        dir_p = float(prem) * (1.0 if D > 0 else -1.0)
        m *= math.exp(_clamp(dir_p * 40.0, -0.35, 0.35))

    if spec.get("weak_cap") and w_prior < 0.05 and p < 0.05:
        base_m = float(spec["m_sell"] if D < 0 else spec["m_buy"])
        m = min(m, 2.5 * base_m)

    dH = _clamp(D * _odds(a, m), lo, hi)

    if spec["use_ctl"] and q_ctl is not None and n_ctl > 0:
        if w_prior >= 0.20 or p >= 0.20:
            dH_ctl = _clamp(D - q_ctl * (S_prev - H_prev), lo, hi)
            lam = 0.50 if n_ctl >= 2 else 0.25
            dH = _clamp((1.0 - lam) * dH + lam * dH_ctl, lo, hi)
        elif spec.get("open_entry") and D > 0 and _is_finite(eff_E) and amt_est == 0:
            rel_d = D / S_prev
            excess = rel_d - max(0.0, q_ctl)
            if excess > 0.03 and float(eff_E) >= 0.35 and pos_prev <= 0.45:
                dH_ctl = _clamp(D - max(0.0, q_ctl) * S_prev, lo, hi)
                lam_open = 0.35 if n_ctl >= 2 else 0.20
                dH = _clamp((1.0 - lam_open) * dH + lam_open * dH_ctl, lo, hi)

    return dH


V4_LAMP_WEIGHTS: dict[str, float] = {
    "nt_flow_signal": 0.35,
    "inventory_evidence": 0.20,
    "control_residual": 0.15,
    "primary_efficiency": 0.15,
    "counter_cyclical_context": 0.15,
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
    """v4.0 §3.3 Step 2 断锚冷启动安全比例截顶初始化参考实现（严格统一亿份口径）.

    注意：etf_holder_structure 中 direct_inst_shares / wide_inst_shares 单位为【份】，
    而 total_shares_yi 单位为【亿份】，换算比例时必须先将 shares 除以 1e8！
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

    # 静态 12 只 huijin_core：连续 5 日同时满足 p_prev < 0.25 且 PIT 锚点 < 0.35 才暂降；回升至 >= 0.35 恢复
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
        if (pos <= 40.0 or pct <= -0.35) and f_val >= tm:
            score = round(_clamp(74.0 + (40.0 - min(pos, 40.0)) * 0.5 + abs(min(0.0, pct)) * 8.0, 74.0, 100.0), 1)
            return {"id": "counter_cyclical_context", "state": "buy", "score": score}
        if (pos >= 75.0 or pct >= 0.60) and f_val <= -tm:
            score = round(_clamp(72.0 + max(0.0, pos - 75.0) * 0.7 + max(0.0, pct) * 8.0, 72.0, 100.0), 1)
            return {"id": "counter_cyclical_context", "state": "sell", "score": score}
        if pos >= 85.0 and f_val >= tm:
            # 极高位净买显式降分警示追涨（不白送 buy 灯）
            return {"id": "counter_cyclical_context", "state": "neutral", "score": 20.0}
        # 中位平盘日无论 |F_hat| 多大均严守 neutral，彻底杜绝与灯 1 重复计票
        return {"id": "counter_cyclical_context", "state": "neutral", "score": 24.0}

    # 未核实日（MARKET_PRELIM / SHARES_PARTIAL）盘面逆周期初判
    if (pos <= 40.0 or pct <= -0.60) and pct <= 0.50 and vr >= 1.35:
        score = round(_clamp(65.0 + abs(min(0.0, pct)) * 10.0, 65.0, 92.0), 1)
        return {"id": "counter_cyclical_context", "state": "buy", "score": score}
    if pos >= 75.0 and pct >= 0.0 and vr >= 1.80:
        return {"id": "counter_cyclical_context", "state": "sell", "score": 65.0}
    return {"id": "counter_cyclical_context", "state": "neutral", "score": 20.0}


def compute_v4_nt_confidence(
    *,
    lamps: list[dict[str, Any]],
    F_hat_yi: float | None,
    verdict_code: str,
    data_stage: str = "VERIFIED",
    prelim_dir: str | None = None,
    rotation_score: float | None = None,
) -> float:
    """v4.0 §3.5 固定权重方向感知综合强度分参考实现（永不重归一化，反向亮灯显式扣分）."""
    if verdict_code == "ROTATION":
        if rotation_score is not None and _is_finite(rotation_score):
            return round(_clamp(float(rotation_score), 0.0, 100.0), 1)
        raw = sum(
            V4_LAMP_WEIGHTS.get(l["id"], 0.0) * (0.0 if l.get("state") == "na" else _clamp(float(l.get("score") or 0.0), 0.0, 100.0))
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


def _days_between(d1: str, d2: str) -> int:
    return abs((datetime.strptime(d2, "%Y-%m-%d") - datetime.strptime(d1, "%Y-%m-%d")).days)


def load_data(db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cfg = load_watchlist()
    etf_meta = {e["code"]: e for e in cfg["etfs"]}
    huijin_core = {e["code"] for e in cfg["etfs"] if e.get("huijin_core")}

    # 1. Benchmarks + strictly causal pos60_prev & sigma20_prev
    bm_df = pd.read_sql_query("SELECT * FROM benchmark_daily ORDER BY code, trade_date", conn)
    bm_feat: dict[tuple[str, str], dict[str, float]] = {}
    for code, grp in bm_df.groupby("code"):
        grp = grp.sort_values("trade_date").reset_index(drop=True)
        closes = grp["close"].to_numpy(dtype=float)
        rets = grp["pct_chg"].fillna(0.0).to_numpy(dtype=float) / 100.0
        dates = grp["trade_date"].tolist()
        for i, d in enumerate(dates):
            # Strictly causal t-1 window (zero same-day leakage into pos_prev/sigma_prev)
            if i >= 20:
                w60 = closes[max(0, i - 60):i]
                lo60, hi60 = float(np.min(w60)), float(np.max(w60))
                pos_prev = (closes[i - 1] - lo60) / (hi60 - lo60) if hi60 > lo60 else 0.5
                sig20 = float(np.std(rets[i - 20:i], ddof=1))
            else:
                pos_prev = 0.5
                sig20 = 0.012
            # v3.1.1 also uses same-day inclusive pos60
            w60_inc = closes[max(0, i - 59):i + 1]
            lo_i, hi_i = float(np.min(w60_inc)), float(np.max(w60_inc))
            pos_inc = (closes[i] - lo_i) / (hi_i - lo_i) if hi_i > lo_i else 0.5
            bm_feat[(code, d)] = {
                "close": closes[i],
                "ret": rets[i],
                "pos_prev": _clamp(pos_prev, 0.0, 1.0),
                "pos_inc": _clamp(pos_inc, 0.0, 1.0),
                "sigma20_prev": max(sig20, 0.004),
            }

    # 2. ETF daily + exact split adjustment via official NAV + nav_pct_chg
    etf_df = pd.read_sql_query("SELECT * FROM etf_daily ORDER BY code, trade_date", conn)
    etf_df["exact_index"] = etf_df["code"].map(EXACT_INDEX_MAP)
    etf_df["bm_code"] = etf_df["group_id"].map({g["id"]: g["benchmark"] for g in cfg["groups"]})

    panel_rows: list[dict[str, Any]] = []
    splits_log: list[dict[str, Any]] = []
    for code, grp in etf_df.groupby("code"):
        grp = grp.sort_values("trade_date").reset_index(drop=True)
        amt_win: list[float] = []
        prev_row: dict[str, Any] | None = None
        for _, r in grp.iterrows():
            d = r["trade_date"]
            close = float(r["close"]) if pd.notna(r["close"]) else 0.0
            nav = float(r["nav"]) if pd.notna(r["nav"]) and float(r["nav"]) > 0 else close
            nav_pct = float(r["nav_pct_chg"]) / 100.0 if pd.notna(r["nav_pct_chg"]) else None
            amt = float(r["amount"]) if pd.notna(r["amount"]) else 0.0
            amt_est = int(r["amount_is_estimated"] or 0)
            sh = float(r["total_shares"]) if pd.notna(r["total_shares"]) and float(r["total_shares"]) > 0 else None
            fhsp = str(r["fhsp"] or "")

            # 20d median amount strictly causal (t-1 and before)
            if len(amt_win) >= 5:
                med20 = float(median(amt_win[-20:]))
                amt_ratio = amt / med20 if med20 > 0 else 1.0
            else:
                med20 = amt if amt > 0 else 0.0
                amt_ratio = 1.0
            if amt > 0:
                amt_win.append(amt)

            a_t = 1.0
            is_split = False
            D_yi: float | None = None  # 亿份
            F_yi: float | None = None  # 亿元 (NAV valued)
            F_close_yi: float | None = None
            S_prev_yi: float | None = None
            flow_status = "missing_shares"

            if sh is not None:
                if prev_row is None or prev_row["sh"] is None:
                    flow_status = "missing_prev"
                else:
                    gap = _days_between(prev_row["d"], d)
                    p_sh = prev_row["sh"]
                    p_nav = prev_row["nav"]
                    p_cl = prev_row["close"]
                    S_prev_yi = p_sh / 1e8
                    if gap > 12:
                        flow_status = "gap"
                    else:
                        is_split, a_t = detect_split_factor(
                            p_nav=p_nav,
                            nav=nav,
                            nav_pct=nav_pct,
                            p_sh=p_sh,
                            sh=sh,
                            p_cl=p_cl,
                            cl=close,
                            fhsp=fhsp,
                        )

                        if is_split:
                            adj_prev_sh = a_t * p_sh
                            D_raw = (sh - adj_prev_sh) / 1e8
                            rel_resid = (sh - adj_prev_sh) / adj_prev_sh
                            splits_log.append({
                                "code": code, "trade_date": d, "a_t": round(a_t, 5),
                                "p_sh_yi": round(p_sh / 1e8, 3), "sh_yi": round(sh / 1e8, 3),
                                "adj_p_sh_yi": round(adj_prev_sh / 1e8, 3),
                                "D_adj_yi": round(D_raw, 3), "rel_resid_pct": round(rel_resid * 100, 2),
                                "fhsp": fhsp,
                            })
                            D_yi = D_raw
                            F_yi = D_yi * nav
                            F_close_yi = D_yi * close
                            flow_status = "split_adjusted"
                        else:
                            D_yi = (sh - p_sh) / 1e8
                            F_yi = D_yi * nav
                            F_close_yi = D_yi * close
                            flow_status = "ok"

            prem = (close - nav) / nav if (nav > 0 and close > 0) else 0.0
            eff_E = (abs(F_yi) * 1e8 / amt) if (F_yi is not None and amt > 0 and amt_est == 0) else None
            aum_prev_yi = (S_prev_yi * prev_row["nav"]) if (S_prev_yi is not None and prev_row is not None) else None

            panel_rows.append({
                "trade_date": d,
                "code": code,
                "group_id": r["group_id"],
                "exact_index": EXACT_INDEX_MAP[code],
                "bm_code": r["bm_code"],
                "close": close,
                "nav": nav,
                "pct_chg": float(r["pct_chg"]) if pd.notna(r["pct_chg"]) else 0.0,
                "amount": amt,
                "amount_est": amt_est,
                "amount_ratio": amt_ratio,
                "S_yi": sh / 1e8 if sh is not None else None,
                "S_prev_yi": S_prev_yi,
                "aum_prev_yi": aum_prev_yi,
                "a_t": a_t,
                "is_split": is_split,
                "D_yi": D_yi,
                "F_yi": F_yi,
                "F_close_yi": F_close_yi,
                "flow_status": flow_status,
                "prem": prem,
                "eff_E": eff_E,
                "huijin_core": code in huijin_core,
                "core_giant": bool(etf_meta[code].get("core_giant")),
                "base_nt_weight": float(etf_meta[code].get("base_nt_weight", 0.25)),
            })
            if sh is not None:
                prev_row = {"d": d, "sh": sh, "nav": nav, "close": close}

    panel_df = pd.DataFrame(panel_rows)

    # 3. Holdings raw (rank-keyed, clean entity classification)
    hr_df = pd.read_sql_query("SELECT * FROM etf_holdings_raw ORDER BY code, report_date, holder_rank", conn)
    tiers = hr_df["holder_name"].apply(classify_entity_clean)
    hr_df["tier"] = [t[0] for t in tiers]
    hr_df["clean_label"] = [t[1] for t in tiers]

    # Build clean report snapshots per (code, report_date)
    # Include both: standard semi-annual/annual AND listing announcements (published at listing <= first_trade)
    first_trade_map = panel_df.groupby("code")["trade_date"].min().to_dict()
    named_snaps: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (code, rd), grp in hr_df.groupby(["code", "report_date"]):
        is_std = rd[5:10] in ("06-30", "12-31")
        if is_std:
            pub_at = str(grp["published_at"].iloc[0])
        else:
            # 上市交易公告书：上市前必公开，保守取上市首日生效
            ft = first_trade_map.get(code, rd)
            pub_at = max(rd, ft)

        # Tier A + B = 狭义国家队（汇金 + 政策央企 + 证金 + 外管局），不含商业银行丰利误匹配
        nt_ab = grp[grp["tier"].isin(["A_HUIJIN", "B_POLICY"])]
        nt_a = grp[grp["tier"] == "A_HUIJIN"]
        nt_abc = grp[grp["tier"].isin(["A_HUIJIN", "B_POLICY", "C_LONGTERM"])]
        nt_orig = grp[grp["entity_label"] != ""]  # 原版口径（仅用于 M0 对照）

        n_rows = len(grp)
        rank10_row = grp[grp["holder_rank"] == 10]
        h10_yi = float(rank10_row["hold_shares"].iloc[0]) / 1e8 if (len(rank10_row) > 0 and pd.notna(rank10_row["hold_shares"].iloc[0])) else None

        named_snaps[code].append({
            "code": code,
            "report_date": rd,
            "published_at": pub_at,
            "is_std": is_std,
            "n_rows": n_rows,
            "H_ab_yi": float(nt_ab["hold_shares"].fillna(0).sum()) / 1e8,
            "r_ab": float(nt_ab["hold_ratio"].fillna(0).sum()) / 100.0,
            "H_a_yi": float(nt_a["hold_shares"].fillna(0).sum()) / 1e8,
            "r_a": float(nt_a["hold_ratio"].fillna(0).sum()) / 100.0,
            "H_abc_yi": float(nt_abc["hold_shares"].fillna(0).sum()) / 1e8,
            "r_abc": float(nt_abc["hold_ratio"].fillna(0).sum()) / 100.0,
            "H_orig_yi": float(nt_orig["hold_shares"].fillna(0).sum()) / 1e8,
            "r_orig": float(nt_orig["hold_ratio"].fillna(0).sum()) / 100.0,
            "has_match_ab": len(nt_ab) > 0,
            "has_match_orig": len(nt_orig) > 0,
            "h10_yi": h10_yi,
            "status": "MATCHED" if len(nt_ab) > 0 else ("COMPLETE_NO_MATCH" if n_rows >= 10 else "INCOMPLETE"),
        })
    for code in named_snaps:
        named_snaps[code].sort(key=lambda x: (x["report_date"], x["published_at"]))

    # 4. Holder structure (cyrjg) — including 2026-06-30!
    hs_df = pd.read_sql_query("SELECT * FROM etf_holder_structure ORDER BY code, report_date", conn)
    struct_snaps: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for _, r in hs_df.iterrows():
        struct_snaps[r["code"]].append({
            "code": r["code"],
            "report_date": r["report_date"],
            "published_at": r["published_at"],
            "inst_pct": r["inst_pct"],
            "indiv_pct": r["indiv_pct"],
            "internal_pct": r["internal_pct"],
            "total_shares_yi": r["total_shares_yi"],
            "inst_includes_internal": int(r["inst_includes_internal"]),
            "wide_inst_yi": float(r["wide_inst_shares"]) / 1e8 if pd.notna(r["wide_inst_shares"]) else None,
            "direct_inst_yi": float(r["direct_inst_shares"]) / 1e8 if pd.notna(r["direct_inst_shares"]) else None,
        })

    # 5. Gross flows (gmbd)
    gf_df = pd.read_sql_query("SELECT * FROM etf_gross_flows ORDER BY code, report_date", conn)

    conn.close()
    return {
        "cfg": cfg,
        "etf_meta": etf_meta,
        "huijin_core": huijin_core,
        "bm_feat": bm_feat,
        "panel_df": panel_df,
        "splits_log": splits_log,
        "named_snaps": named_snaps,
        "struct_snaps": struct_snaps,
        "gf_df": gf_df,
    }


def _latest_pit_snap(snaps: list[dict[str, Any]], trade_date: str) -> dict[str, Any] | None:
    """严格 PIT：先过滤 published_at <= trade_date，再取最大 (report_date, published_at)，绝不用 break！"""
    valid = [s for s in snaps if s["published_at"] <= trade_date]
    if not valid:
        return None
    return max(valid, key=lambda s: (s["report_date"], s["published_at"]))


# ==============================================================================
# EXPERIMENT 1: 5-YEAR PAIRED FEATURE DISCRIMINATION (DECIDES LAMP 4!)
# ==============================================================================
def run_feature_tests(data: dict[str, Any]) -> dict[str, Any]:
    panel = data["panel_df"]
    named_snaps = data["named_snaps"]

    # Attach PIT historical NT ratio to every (code, trade_date)
    # Build lookup by (code, trade_date)
    df = panel[panel["flow_status"].isin(["ok", "split_adjusted"]) & (panel["S_prev_yi"] > 0)].copy()
    pit_r: list[float] = []
    for code, d in zip(df["code"], df["trade_date"]):
        s = _latest_pit_snap(named_snaps.get(code, []), d)
        pit_r.append(s["r_ab"] if s else 0.0)
    df["pit_r"] = pit_r
    df["rel_flow"] = df["D_yi"].abs() / df["S_prev_yi"]
    df["signed_rel_flow"] = df["D_yi"] / df["S_prev_yi"]
    df["turnover"] = df["amount"] / (df["aum_prev_yi"] * 1e8)
    df["abs_prem"] = df["prem"].abs()
    df["dir_prem"] = df["prem"] * np.sign(df["D_yi"])  # positive if buying at premium or selling at discount

    # Regimes across 5 years
    def _regime(d: str) -> str:
        if d <= "2023-06-30":
            return "1_2021-2023H1_Quiet"
        if d <= "2024-06-30":
            return "2_2023H2-2024H1_BuyWave1"
        if d <= "2025-06-30":
            return "3_2024H2-2025H1_BuyWave2"
        if d <= "2025-12-31":
            return "4_2025H2_QuietA500"
        if d <= "2026-06-30":
            return "5_2026H1_SellWave"
        return "6_2026H2_BuyWave3"

    df["regime"] = df["trade_date"].apply(_regime)

    # Strictly symmetric paired comparison (zero asymmetric flow-selection bias!)
    # Run BOTH:
    #   1) Primary high-contrast tier: pit_r >= 0.45 vs pit_r <= 0.15 (covers 2024-09-02 ~ 2026-11-27, 4 regimes)
    #   2) Full 5-year tier: pit_r >= 0.20 vs pit_r <= 0.10 (covers 2021-10-11 ~ 2026-11-27, all 6 regimes)
    #   3) Symmetric active-flow robustness check: BOTH arms require |D|/S >= 0.1%
    rng = np.random.default_rng(42)

    def _win(a: float, b: float) -> float:
        return 1.0 if a > b else (0.5 if a == b else 0.0)

    def _block_boot_ci(sub: pd.DataFrame, col: str, n_boot: int = 1000, blk: int = 5) -> tuple[float, float, float]:
        if len(sub) == 0:
            return 0.0, 0.0, 0.0
        by_d = sub.groupby("trade_date")[col].mean().sort_index()
        vals = by_d.to_numpy()
        cnts = sub.groupby("trade_date")[col].count().sort_index().to_numpy()
        mean_val = float(sub[col].mean())
        n = len(vals)
        if n < 5:
            return mean_val, mean_val, mean_val
        n_blocks = (n + blk - 1) // blk
        boots = np.empty(n_boot)
        for b in range(n_boot):
            starts = rng.integers(0, n, size=n_blocks)
            idx = np.concatenate([(np.arange(s, s + blk) % n) for s in starts])[:n]
            boots[b] = float(np.sum(vals[idx] * cnts[idx]) / np.sum(cnts[idx]))
        return mean_val, float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))

    def _run_symmetric_pairs(hi_thresh: float, lo_thresh: float, all_label: str, min_rel_flow_both: float = 0.0) -> list[dict[str, Any]]:
        pair_records: list[dict[str, Any]] = []
        for (d, ex_idx), g in df.groupby(["trade_date", "exact_index"]):
            g_real = g[g["amount_est"] == 0]
            hi = g_real[g_real["pit_r"] >= hi_thresh]
            lo = g_real[g_real["pit_r"] <= lo_thresh]
            if min_rel_flow_both > 0.0:
                hi = hi[hi["rel_flow"] >= min_rel_flow_both]
                lo = lo[lo["rel_flow"] >= min_rel_flow_both]
            if len(hi) == 0 or len(lo) == 0:
                continue
            hi_E = hi["eff_E"].dropna().median()
            lo_E = lo["eff_E"].dropna().median()
            if pd.isna(hi_E) or pd.isna(lo_E):
                continue
            pair_records.append({
                "trade_date": d,
                "regime": g["regime"].iloc[0],
                "exact_index": ex_idx,
                "eff_win": _win(float(hi_E), float(lo_E)),
                "eff_diff": float(hi_E - lo_E),
                "rel_flow_win": _win(float(hi["rel_flow"].median()), float(lo["rel_flow"].median())),
                "vol_ratio_win": _win(float(hi["amount_ratio"].median()), float(lo["amount_ratio"].median())),
                "turnover_win": _win(float(hi["turnover"].median()), float(lo["turnover"].median())),
                "dir_prem_win": _win(float(hi["dir_prem"].median()), float(lo["dir_prem"].median())),
                "dir_prem_hi_bps": float(hi["dir_prem"].median() * 10000),
                "dir_prem_lo_bps": float(lo["dir_prem"].median() * 10000),
            })
        pdf = pd.DataFrame(pair_records)
        rows_out: list[dict[str, Any]] = []
        for reg_name in [all_label] + sorted(pdf["regime"].unique()):
            sub = pdf if reg_name == all_label else pdf[pdf["regime"] == reg_name]
            row: dict[str, Any] = {
                "regime": reg_name,
                "date_span": f"{sub['trade_date'].min()}~{sub['trade_date'].max()}",
                "n_pairs": len(sub),
                "n_days": sub["trade_date"].nunique(),
            }
            for col in ["eff_win", "rel_flow_win", "vol_ratio_win", "turnover_win", "dir_prem_win"]:
                m, lo_ci, hi_ci = _block_boot_ci(sub, col)
                row[col] = round(m * 100, 1)
                row[f"{col}_ci"] = f"{lo_ci*100:.1f}%~{hi_ci*100:.1f}%"
            row["eff_diff_med"] = round(float(sub["eff_diff"].median()), 3)
            row["prem_hi_bps"] = round(float(sub["dir_prem_hi_bps"].median()), 1)
            row["prem_lo_bps"] = round(float(sub["dir_prem_lo_bps"].median()), 1)
            rows_out.append(row)
        return rows_out

    summary_rows = _run_symmetric_pairs(0.45, 0.15, "ALL_2024_2026_HI45")
    summary_rows_5y = _run_symmetric_pairs(0.20, 0.10, "ALL_5Y_HI20")
    summary_rows_active = _run_symmetric_pairs(0.45, 0.15, "ALL_SYM_ACTIVE", min_rel_flow_both=0.001)

    # Core-pool flow-weighted efficiency E_core percentiles by period (for transparent Lamp 4 calibration)
    core_real = df[df["huijin_core"] & (df["amount_est"] == 0) & (df["amount"] > 0)]
    day_e_core = core_real.groupby("trade_date").apply(
        lambda g: float(g["F_yi"].abs().sum() * 1e8 / g["amount"].sum()), include_groups=False
    )
    e_core_percentiles: dict[str, dict[str, float]] = {}
    for lbl, sub_s in [
        ("2021_2024_IS", day_e_core[day_e_core.index <= "2024-12-31"]),
        ("2025_OOS", day_e_core[(day_e_core.index >= "2025-01-01") & (day_e_core.index <= "2025-12-31")]),
        ("2026_OOS", day_e_core[day_e_core.index >= "2026-01-01"]),
        ("ALL_5Y", day_e_core),
    ]:
        if len(sub_s) > 0:
            qs = np.percentile(sub_s, [50, 75, 90])
            e_core_percentiles[lbl] = {"n_days": int(len(sub_s)), "p50": round(float(qs[0]), 3), "p75": round(float(qs[1]), 3), "p90": round(float(qs[2]), 3)}

    # Also test: Can Efficiency E + Control Residual separate Feb 2024 ZZ1000 TRUE new entry vs Nov-Dec 2025 A500 FALSE retail surge?
    zz1000_feb24 = df[(df["group_id"] == "ZZ1000") & (df["trade_date"].between("2024-01-15", "2024-02-29")) & (df["F_yi"] > 1.0)]
    a500_nov25 = df[(df["group_id"] == "A500") & (df["trade_date"].between("2025-11-01", "2025-12-31")) & (df["F_yi"] > 1.0)]
    kc50_nov26 = df[(df["code"] == "588000") & (df["trade_date"].between("2026-10-01", "2026-11-27")) & (df["F_yi"].abs() > 1.0)]

    case_cmp = {
        "ZZ1000_2024JanFeb_TrueNTEntry": {
            "n": len(zz1000_feb24),
            "med_E": round(float(zz1000_feb24["eff_E"].median()), 3) if len(zz1000_feb24) else None,
            "med_vol_ratio": round(float(zz1000_feb24["amount_ratio"].median()), 2) if len(zz1000_feb24) else None,
            "med_prem_bps": round(float(zz1000_feb24["prem"].median() * 10000), 1) if len(zz1000_feb24) else None,
            "med_rel_flow_pct": round(float(zz1000_feb24["rel_flow"].median() * 100), 2) if len(zz1000_feb24) else None,
        },
        "A500_2025NovDec_RetailLaunchSurge": {
            "n": len(a500_nov25),
            "med_E": round(float(a500_nov25["eff_E"].median()), 3) if len(a500_nov25) else None,
            "med_vol_ratio": round(float(a500_nov25["amount_ratio"].median()), 2) if len(a500_nov25) else None,
            "med_prem_bps": round(float(a500_nov25["prem"].median() * 10000), 1) if len(a500_nov25) else None,
            "med_rel_flow_pct": round(float(a500_nov25["rel_flow"].median() * 100), 2) if len(a500_nov25) else None,
        },
        "588000_2026Q4_MixedChurn": {
            "n": len(kc50_nov26),
            "med_E": round(float(kc50_nov26["eff_E"].median()), 3) if len(kc50_nov26) else None,
            "med_vol_ratio": round(float(kc50_nov26["amount_ratio"].median()), 2) if len(kc50_nov26) else None,
            "med_prem_bps": round(float(kc50_nov26["prem"].median() * 10000), 1) if len(kc50_nov26) else None,
            "med_rel_flow_pct": round(float(kc50_nov26["rel_flow"].median() * 100), 2) if len(kc50_nov26) else None,
        },
    }
    return {
        "paired_table": summary_rows,
        "paired_table_full_5y": summary_rows_5y,
        "paired_table_sym_active": summary_rows_active,
        "e_core_percentiles": e_core_percentiles,
        "case_comparison": case_cmp,
    }


# ==============================================================================
# EXPERIMENT 2: 5-YEAR STRICT PIT SIMULATION OF ALL MODEL VARIANTS
# ==============================================================================
V4_LOCKED_BASE_SPEC: dict[str, Any] = {
    "kind": "inv",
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
}

SCENARIO_GRID_9: list[tuple[float, float]] = [
    (mb, ms) for mb in (0.5, 1.0, 2.0) for ms in (0.5, 1.0, 2.0)
]


def scenario_model_name(mb: float, ms: float) -> str:
    if mb == 1.0 and ms == 1.0:
        return "V4_LOCKED"
    return f"V4_LOCKED_b{int(round(mb * 10)):02d}_s{int(round(ms * 10)):02d}"


def simulate_models(data: dict[str, Any], model_filter: set[str] | None = None) -> dict[str, pd.DataFrame]:
    panel = data["panel_df"]
    bm_feat = data["bm_feat"]
    named_snaps = data["named_snaps"]
    struct_snaps = data["struct_snaps"]

    dates = sorted(panel[panel["trade_date"] >= "2021-10-08"]["trade_date"].unique())
    by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    code_date_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in panel[panel["trade_date"] >= "2021-10-08"].to_dict("records"):
        by_date[rec["trade_date"]].append(rec)
        code_date_rows[rec["code"]].append(rec)
    for c in code_date_rows:
        code_date_rows[c].sort(key=lambda x: x["trade_date"])

    row_idx: dict[tuple[str, str], dict[str, Any]] = {
        (r["code"], r["trade_date"]): r for r in panel.to_dict("records")
    }

    model_specs: dict[str, dict[str, Any]] = {
        "M0_v311": {"kind": "v311", "clean_entity": False},
        "M0c_v311_clean": {"kind": "v311", "clean_entity": True},
        "M1_static_fix": {"kind": "static_fix"},
        "M2_inv_base": {"kind": "inv", "use_ctl": False, "use_recon": False, "eff_mode": "none", "pos_mode": "none", "prem_mode": "none", "m_buy": 1.0, "m_sell": 1.0, "w_zero": 0.005},
        "M3_inv_ctl": {"kind": "inv", "use_ctl": True, "use_recon": False, "eff_mode": "none", "pos_mode": "none", "prem_mode": "none", "m_buy": 1.0, "m_sell": 1.0, "w_zero": 0.005},
        "M4_inv_recon": {"kind": "inv", "use_ctl": True, "use_recon": True, "eff_mode": "none", "pos_mode": "none", "prem_mode": "none", "m_buy": 1.0, "m_sell": 1.0, "w_zero": 0.005},
        "M5_gpt": {"kind": "inv", "use_ctl": True, "use_recon": True, "eff_mode": "sell_only", "pos_mode": "gpt", "prem_mode": "none", "m_buy": 1.0, "m_sell": 1.0, "w_zero": 0.005},
        "M5_eff_sym": {"kind": "inv", "use_ctl": True, "use_recon": True, "eff_mode": "both", "pos_mode": "none", "prem_mode": "none", "m_buy": 1.0, "m_sell": 1.0, "w_zero": 0.005, "k_eff": 0.5, "e0": 0.15, "clip_log": 1.5, "k_shock": 0.0, "d0": 0.015},
        "M5_eff_sym_pos": {"kind": "inv", "use_ctl": True, "use_recon": True, "eff_mode": "both", "pos_mode": "both_counter", "prem_mode": "none", "m_buy": 1.0, "m_sell": 1.0, "w_zero": 0.005, "k_eff": 0.5, "e0": 0.15, "clip_log": 1.5, "k_shock": 0.0, "d0": 0.015},
        "M5_eff_prem": {"kind": "inv", "use_ctl": True, "use_recon": True, "eff_mode": "both", "pos_mode": "both_counter", "prem_mode": "mild", "m_buy": 1.0, "m_sell": 1.0, "w_zero": 0.005, "k_eff": 0.5, "e0": 0.15, "clip_log": 1.5, "k_shock": 0.0, "d0": 0.015},
        "V4_LOCKED": dict(V4_LOCKED_BASE_SPEC),
        "V4_LOCKED_no_ctl": dict(V4_LOCKED_BASE_SPEC, use_ctl=False),
        "V4_LOCKED_wcap": dict(V4_LOCKED_BASE_SPEC, cap_w_by_struct=True),
        "M6_v4_open": {"kind": "inv", "use_ctl": True, "use_recon": True, "eff_mode": "both", "pos_mode": "both_counter", "prem_mode": "none", "m_buy": 1.0, "m_sell": 1.0, "w_zero": 0.005, "open_entry": True},
        "M4_sell2": {"kind": "inv", "use_ctl": True, "use_recon": True, "eff_mode": "none", "pos_mode": "none", "prem_mode": "none", "m_buy": 1.0, "m_sell": 2.0, "w_zero": 0.005},
        "M4_sell05": {"kind": "inv", "use_ctl": True, "use_recon": True, "eff_mode": "none", "pos_mode": "none", "prem_mode": "none", "m_buy": 1.0, "m_sell": 0.5, "w_zero": 0.005},
    }
    # Add full 9-scenario joint grid for V4_LOCKED: (m_buy, m_sell) in {0.5, 1.0, 2.0}^2
    for mb, ms in SCENARIO_GRID_9:
        sname = scenario_model_name(mb, ms)
        if sname not in model_specs:
            model_specs[sname] = dict(V4_LOCKED_BASE_SPEC, m_buy=mb, m_sell=ms)

    results_dfs: dict[str, pd.DataFrame] = {}

    # Precompute cumulative abs delta safely (strictly guard against float('nan')!)
    cum_abs_by_code: dict[str, dict[str, tuple[float, float]]] = defaultdict(dict)
    for code, rows in code_date_rows.items():
        run_abs = 0.0
        for r in rows:
            s_val = r["S_yi"]
            d_val = r["D_yi"]
            if _is_finite(s_val):
                if _is_finite(d_val):
                    run_abs += abs(float(d_val))
                cum_abs_by_code[code][r["trade_date"]] = (float(s_val), run_abs)

    # --- Simulate v3.1.1 & M1_static_fix ---
    for mname in ("M0_v311", "M0c_v311_clean", "M1_static_fix"):
        if model_filter is not None and mname not in model_filter:
            continue
        spec = model_specs[mname]
        out_rows = []
        f_col = "F_close_yi" if mname == "M0_v311" else "F_yi"
        for d in dates:
            day_rows = by_date[d]
            g_sync_pos: dict[str, float] = {}
            g_sync_neg: dict[str, float] = {}
            g_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in day_rows:
                g_buckets[r["group_id"]].append(r)
            for gid, grows in g_buckets.items():
                giants = [r for r in grows if r["core_giant"] and _is_finite(r[f_col])]
                if len(giants) >= 2:
                    g_sync_pos[gid] = round(sum(1 for r in giants if float(r[f_col]) >= 0.8) / len(giants), 2)
                    g_sync_neg[gid] = round(sum(1 for r in giants if float(r[f_col]) <= -0.8) / len(giants), 2)
                else:
                    g_sync_pos[gid] = 0.0
                    g_sync_neg[gid] = 0.0

            for r in day_rows:
                code = r["code"]
                D = r["D_yi"]
                F = r[f_col]
                if not _is_finite(D) or not _is_finite(F) or abs(float(F)) < 0.05:
                    out_rows.append({"trade_date": d, "code": code, "dH_yi": 0.0, "dF_yi": 0.0, "H_yi": np.nan, "L_yi": np.nan, "U_yi": np.nan, "rev_yi": 0.0})
                    continue
                D_f, F_f = float(D), float(F)

                snap = _latest_pit_snap(named_snaps.get(code, []), d)
                use_clean = spec.get("clean_entity", True)
                has_m = (snap["has_match_ab"] if use_clean else snap["has_match_orig"]) if snap else False
                obs_w = min(0.98, snap["r_ab"] if use_clean else snap["r_orig"]) if snap else 0.0
                nt_sh_anc = (snap["H_ab_yi"] if use_clean else snap["H_orig_yi"]) if snap else 0.0

                if mname == "M1_static_fix":
                    w = obs_w if has_m else 0.005
                    out_rows.append({"trade_date": d, "code": code, "dH_yi": D_f * w, "dF_yi": F_f * w, "H_yi": np.nan, "L_yi": np.nan, "U_yi": np.nan, "rev_yi": 0.0})
                    continue

                prior_w = float(r["base_nt_weight"])
                prev_min_s = float("inf")
                if has_m and snap:
                    rd = snap["report_date"]
                    age_days = max(0, (datetime.strptime(d, "%Y-%m-%d") - datetime.strptime(rd, "%Y-%m-%d")).days)
                    pts = code_date_rows[code]
                    anc_s: float | None = None
                    anc_c = 0.0
                    cur_s, cur_c = cum_abs_by_code[code].get(d, (float(r["S_yi"]) if _is_finite(r["S_yi"]) else 0.0, 0.0))
                    for pt in pts:
                        s_v = pt["S_yi"]
                        if not _is_finite(s_v):
                            continue
                        s_fv = float(s_v)
                        if pt["trade_date"] <= rd:
                            anc_s = s_fv
                            anc_c = cum_abs_by_code[code][pt["trade_date"]][1]
                        if rd <= pt["trade_date"] < d:
                            if s_fv < prev_min_s:
                                prev_min_s = s_fv
                        if pt["trade_date"] >= d:
                            break
                    if anc_s is None and pts:
                        first_s = next((pt for pt in pts if _is_finite(pt["S_yi"])), None)
                        if first_s:
                            anc_s = float(first_s["S_yi"])
                            anc_c = cum_abs_by_code[code][first_s["trade_date"]][1]
                    tr = max(max(0.0, cur_c - anc_c) / anc_s, abs(cur_s - anc_s) / anc_s) if (anc_s and anc_s > 0) else 0.0
                    freshness = _clamp(math.exp(-age_days / 240.0) * math.exp(-0.45 * min(tr, 4.0)), 0.25, 1.0)
                    shrink_target = 0.62 if r["huijin_core"] else min(prior_w, max(obs_w, 0.20))
                    eff_w = freshness * obs_w + (1.0 - freshness) * shrink_target
                    unc_extra = (1.0 - freshness) * 0.22
                else:
                    eff_w = prior_w
                    unc_extra = 0.16

                bm_f = bm_feat.get((r["bm_code"], d), {"pos_inc": 0.5, "ret": 0.0})
                idx_pos60 = bm_f["pos_inc"] * 100.0
                idx_pct = bm_f["ret"] * 100.0
                same_sync = g_sync_pos[r["group_id"]] if F_f > 0 else g_sync_neg[r["group_id"]]
                amt_r = float(r["amount_ratio"]) if _is_finite(r["amount_ratio"]) else 1.0
                boost = 0.0
                if same_sync >= 0.75:
                    boost += 0.14
                elif same_sync >= 0.50:
                    boost += 0.06
                if amt_r >= 1.35:
                    boost += 0.10
                elif amt_r < 0.85:
                    boost -= 0.14
                if F_f > 0:
                    if idx_pos60 <= 40.0 or idx_pct <= -0.5:
                        boost += 0.10
                    elif idx_pos60 >= 85.0:
                        boost -= 0.28
                    elif idx_pos60 >= 75.0:
                        boost -= 0.15
                else:
                    if idx_pos60 >= 75.0 or idx_pct >= 0.6:
                        boost += 0.12
                    elif idx_pos60 <= 40.0:
                        boost -= 0.15
                lo_f = _clamp(eff_w * (0.52 + boost * 0.75 - unc_extra), 0.0, 0.82)
                hi_f = _clamp(eff_w * (0.88 + boost * 0.75 + unc_extra * 0.55), max(lo_f + 0.08, min(0.08, eff_w)), 0.95)
                if F_f < 0 and has_m and nt_sh_anc > 0 and _is_finite(r["S_yi"]):
                    s_cur = float(r["S_yi"])
                    eff_cap = min(nt_sh_anc, prev_min_s)
                    if s_cur < eff_cap and abs(D_f) > 0:
                        forced_frac = _clamp(min(abs(D_f), eff_cap - s_cur) / abs(D_f), 0.0, 1.0)
                        lo_f = max(lo_f, _clamp(0.75 * forced_frac + 0.08, 0.0, 0.86))
                        hi_f = max(hi_f, _clamp(0.92 * forced_frac + 0.05, lo_f + 0.06, 0.96))
                mid_f = 0.5 * (lo_f + hi_f)
                out_rows.append({"trade_date": d, "code": code, "dH_yi": D_f * mid_f, "dF_yi": F_f * mid_f, "H_yi": np.nan, "L_yi": np.nan, "U_yi": np.nan, "rev_yi": 0.0})
        results_dfs[mname] = pd.DataFrame(out_rows)

    # --- Simulate Inventory Conservation Models (M2..V4_LOCKED & 9-Scenario Grid) ---
    for mname, spec in model_specs.items():
        if spec["kind"] != "inv":
            continue
        if model_filter is not None and mname not in model_filter:
            continue
        state: dict[str, dict[str, Any]] = {}
        ctl_cache: dict[tuple[str, str], tuple[float | None, int]] = {}
        out_rows = []

        for d in dates:
            day_rows = by_date[d]
            pit_info: dict[str, dict[str, Any]] = {}
            for r in day_rows:
                code = r["code"]
                ns = _latest_pit_snap(named_snaps.get(code, []), d)
                ss = _latest_pit_snap(struct_snaps.get(code, []), d)
                w_prior = ns["r_ab"] if (ns and ns["has_match_ab"]) else spec["w_zero"]
                if spec.get("cap_w_by_struct") and ss and (not ns or ss["report_date"] > ns["report_date"]):
                    if _isfin_pair(ss.get("direct_inst_yi"), ss.get("total_shares_yi")):
                        w_prior = min(w_prior, _clamp(float(ss["direct_inst_yi"]) / float(ss["total_shares_yi"]), 0.0, 1.0))
                pit_info[code] = {"ns": ns, "ss": ss, "w_prior": w_prior}

            by_idx: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in day_rows:
                if r["flow_status"] in ("ok", "split_adjusted") and _is_finite(r["S_prev_yi"]) and float(r["S_prev_yi"]) > 0 and _is_finite(r["D_yi"]):
                    by_idx[r["exact_index"]].append(r)

            for r in day_rows:
                code = r["code"]
                ex_idx = r["exact_index"]
                peers = []
                for pr in by_idx.get(ex_idx, []):
                    pc = pr["code"]
                    if pc == code:
                        continue
                    p_info = pit_info[pc]
                    p_hist = p_info["ns"]["r_ab"] if (p_info["ns"] and p_info["ns"]["has_match_ab"]) else 0.0
                    aum_p = float(pr["aum_prev_yi"]) if _is_finite(pr["aum_prev_yi"]) else 0.0
                    if p_hist <= 0.15 and aum_p >= 3.0:
                        sp_peer = float(pr["S_prev_yi"]) * float(pr["a_t"]) if pr["is_split"] else float(pr["S_prev_yi"])
                        denom = max(0.5, 1.0 - p_hist)
                        q_j = _clamp((float(pr["D_yi"]) / sp_peer) / denom, -0.10, 0.10)
                        peers.append(q_j)
                q_ctl = float(median(peers)) if peers else None
                ctl_cache[(d, code)] = (q_ctl, len(peers))

            for r in day_rows:
                code = r["code"]
                S_now_raw = r["S_yi"]
                if not _is_finite(S_now_raw) or float(S_now_raw) <= 0:
                    out_rows.append({"trade_date": d, "code": code, "dH_yi": 0.0, "dF_yi": 0.0, "H_yi": np.nan, "L_yi": np.nan, "U_yi": np.nan, "rev_yi": 0.0})
                    continue
                S_now = float(S_now_raw)

                info = pit_info[code]
                ns = info["ns"]
                ss = info["ss"]
                w_prior = info["w_prior"]

                st = state.get(code)
                rev_yi = 0.0

                if st is None:
                    if ns and ns["has_match_ab"] and ns["report_date"] <= d:
                        H0 = _clamp(ns["H_ab_yi"], 0.0, S_now)
                        L0, U0 = (H0, H0) if ns["report_date"] == d else (0.0, S_now)
                    else:
                        H0 = _clamp(w_prior * S_now, 0.0, S_now)
                        L0, U0 = 0.0, S_now
                    st = {
                        "H": H0,
                        "L": L0,
                        "U": U0,
                        "S_last": S_now,
                        "last_named_rd": ns["report_date"] if ns else "",
                        "last_struct_rd": ss["report_date"] if ss else "",
                        "H_hist": {d: (H0, L0, U0)},
                        "dates_seen": [d],
                    }
                    state[code] = st
                    out_rows.append({"trade_date": d, "code": code, "dH_yi": 0.0, "dF_yi": 0.0, "H_yi": H0, "L_yi": L0, "U_yi": U0, "rev_yi": 0.0})
                    continue

                a_t = float(r["a_t"])
                if r["is_split"] and a_t > 0:
                    st["H"] *= a_t
                    st["L"] *= a_t
                    st["U"] *= a_t
                    st["S_last"] *= a_t

                if spec["use_recon"]:
                    need_replay_rd = None
                    anchor_bounds: tuple[float, float] | None = None

                    if ns and ns["report_date"] > st["last_named_rd"]:
                        st["last_named_rd"] = ns["report_date"]
                        if ns["report_date"] >= st["dates_seen"][0]:
                            need_replay_rd = ns["report_date"]
                            if ns["has_match_ab"]:
                                anchor_bounds = (ns["H_ab_yi"], ns["H_ab_yi"])
                            elif ns["status"] == "COMPLETE_NO_MATCH" and _is_finite(ns["h10_yi"]):
                                anchor_bounds = (0.0, float(ns["h10_yi"]))

                    if ss and ss["report_date"] > st["last_struct_rd"]:
                        st["last_struct_rd"] = ss["report_date"]
                        if (not ns or ss["report_date"] > ns["report_date"]) and ss["report_date"] >= st["dates_seen"][0]:
                            cap_u = ss["direct_inst_yi"] if _is_finite(ss["direct_inst_yi"]) else ss["wide_inst_yi"]
                            if _is_finite(cap_u):
                                need_replay_rd = ss["report_date"]
                                anchor_bounds = (0.0, float(cap_u))

                    if need_replay_rd is not None and anchor_bounds is not None:
                        cand_dates = [dt for dt in st["dates_seen"] if dt <= need_replay_rd]
                        if cand_dates:
                            anc_d = cand_dates[-1]
                            H_old_anc, _, _ = st["H_hist"][anc_d]
                            S_anc = float(row_idx[(code, anc_d)]["S_yi"])
                            Lb = _clamp(anchor_bounds[0], 0.0, S_anc)
                            Ub = _clamp(anchor_bounds[1], Lb, S_anc)
                            H_rep = _clamp(H_old_anc, Lb, Ub)
                            L_rep = Lb
                            if ns and ns["report_date"] == need_replay_rd and ns["has_match_ab"]:
                                ss_same = next(
                                    (x for x in struct_snaps.get(code, []) if x["report_date"] == need_replay_rd and x["published_at"] <= d),
                                    None,
                                )
                                U_rep = _clamp(float(ss_same["wide_inst_yi"]), Lb, S_anc) if (ss_same and _is_finite(ss_same["wide_inst_yi"])) else S_anc
                            else:
                                U_rep = Ub

                            anc_idx = st["dates_seen"].index(anc_d)
                            for rep_d in st["dates_seen"][anc_idx + 1:]:
                                rr = row_idx[(code, rep_d)]
                                if rr["is_split"] and float(rr["a_t"]) > 0:
                                    H_rep *= float(rr["a_t"])
                                    L_rep *= float(rr["a_t"])
                                    U_rep *= float(rr["a_t"])
                                if _is_finite(rr["D_yi"]) and _is_finite(rr["S_prev_yi"]) and float(rr["S_prev_yi"]) > 0 and _is_finite(rr["S_yi"]):
                                    rr_s_prev_adj = float(rr["S_prev_yi"]) * float(rr["a_t"]) if rr["is_split"] else float(rr["S_prev_yi"])
                                    rr_s_now = float(rr["S_yi"])
                                    rr_d = float(rr["D_yi"])
                                    q_c, n_c = ctl_cache.get((rep_d, code), (None, 0))
                                    bf_r = bm_feat.get((rr["bm_code"], rep_d), {"pos_prev": 0.5, "ret": 0.0, "sigma20_prev": 0.012})
                                    z_r = bf_r["ret"] / bf_r["sigma20_prev"]
                                    dH_r = step_v4_dH(
                                        D=rr_d, S_prev=rr_s_prev_adj, S_now=rr_s_now, H_prev=H_rep,
                                        w_prior=w_prior, q_ctl=q_c, n_ctl=n_c,
                                        eff_E=rr["eff_E"], amt_est=int(rr["amount_est"]),
                                        pos_prev=bf_r["pos_prev"], z_ret=z_r, prem=rr["prem"], spec=spec,
                                    )
                                    H_rep = _clamp(H_rep + dH_r, 0.0, rr_s_now)
                                    L_rep = max(0.0, L_rep + min(0.0, rr_d))
                                    U_rep = min(rr_s_now, U_rep + max(0.0, rr_d))
                                elif _is_finite(rr["S_yi"]) and float(rr["S_yi"]) > 0:
                                    rr_s_now = float(rr["S_yi"])
                                    H_rep = _clamp(H_rep, 0.0, rr_s_now)
                                    L_rep = 0.0
                                    U_rep = rr_s_now
                            if r["is_split"] and a_t > 0:
                                H_rep *= a_t
                                L_rep *= a_t
                                U_rep *= a_t
                            rev_yi = H_rep - st["H"]
                            st["H"] = H_rep
                            st["L"] = L_rep
                            st["U"] = U_rep

                D_raw = r["D_yi"]
                S_prev_raw = r["S_prev_yi"]
                if not _is_finite(D_raw) or not _is_finite(S_prev_raw) or float(S_prev_raw) <= 0:
                    dH = 0.0
                    dF = 0.0
                    st["H"] = _clamp(st["H"], 0.0, S_now)
                    st["L"] = 0.0
                    st["U"] = S_now
                else:
                    D_f = float(D_raw)
                    S_prev_adj = float(S_prev_raw) * a_t if r["is_split"] else float(S_prev_raw)
                    q_c, n_c = ctl_cache.get((d, code), (None, 0))
                    bf = bm_feat.get((r["bm_code"], d), {"pos_prev": 0.5, "ret": 0.0, "sigma20_prev": 0.012})
                    z_r = bf["ret"] / bf["sigma20_prev"]
                    dH = step_v4_dH(
                        D=D_f, S_prev=S_prev_adj, S_now=S_now, H_prev=st["H"],
                        w_prior=w_prior, q_ctl=q_c, n_ctl=n_c,
                        eff_E=r["eff_E"], amt_est=int(r["amount_est"]),
                        pos_prev=bf["pos_prev"], z_ret=z_r, prem=r["prem"], spec=spec,
                    )
                    st["H"] = _clamp(st["H"] + dH, 0.0, S_now)
                    st["L"] = max(0.0, st["L"] + min(0.0, D_f))
                    st["U"] = min(S_now, st["U"] + max(0.0, D_f))
                    dF = dH * float(r["nav"])

                st["S_last"] = S_now
                st["H_hist"][d] = (st["H"], st["L"], st["U"])
                st["dates_seen"].append(d)
                out_rows.append({
                    "trade_date": d,
                    "code": code,
                    "dH_yi": dH,
                    "dF_yi": dF,
                    "H_yi": st["H"],
                    "L_yi": st["L"],
                    "U_yi": st["U"],
                    "rev_yi": rev_yi,
                })
        results_dfs[mname] = pd.DataFrame(out_rows)

    return results_dfs


def _isfin_pair(a: Any, b: Any) -> bool:
    return _is_finite(a) and _is_finite(b) and float(b) > 0


# ==============================================================================
# EXPERIMENT 3: RIGOROUS TWO-SIDED NAMED VALIDATION (8 PERIODS) + 2026H1 CAPS
# ==============================================================================
def evaluate_models(data: dict[str, Any], results: dict[str, pd.DataFrame]) -> dict[str, Any]:
    panel = data["panel_df"]
    named_snaps = data["named_snaps"]
    struct_snaps = data["struct_snaps"]
    huijin_core = data["huijin_core"]

    # Build lookup of split factor products between two dates for each code
    # If a split occurred between r0 and r1, H_true_r0 must be scaled by prod(a_t) to compare in r1 shares!
    split_events: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for sp in data["splits_log"]:
        split_events[sp["code"]].append((sp["trade_date"], sp["a_t"]))

    def _split_mult(code: str, d0: str, d1: str) -> float:
        m = 1.0
        for sd, a in split_events.get(code, []):
            if d0 < sd <= d1:
                m *= a
        return m

    # Build 8 real named-to-named transitions: (2021-12-31->2022-06-30) ... (2025-06-30->2025-12-31)
    periods = [
        ("2021-12-31", "2022-06-30"),
        ("2022-06-30", "2022-12-31"),
        ("2022-12-31", "2023-06-30"),
        ("2023-06-30", "2023-12-31"),
        ("2023-12-31", "2024-06-30"),
        ("2024-06-30", "2024-12-31"),
        ("2024-12-31", "2025-06-30"),
        ("2025-06-30", "2025-12-31"),
    ]

    # Map (code, rd) -> snap
    snap_map: dict[tuple[str, str], dict[str, Any]] = {}
    for code, lst in named_snaps.items():
        for s in lst:
            snap_map[(code, s["report_date"])] = s

    # Map (code, d0, d1) -> split-adjusted r1-equivalent average NAV & S_end
    # Note: dH_true is in post-split (r1) share units; 1 share at r1 equals 1/split_mult(t, r1) shares at day t,
    # whose RMB value at day t is nav_t / split_mult(t, r1).
    nav_avg_map: dict[tuple[str, str, str], float] = {}
    s_end_map: dict[tuple[str, str], float] = {}
    for code, grp in panel.groupby("code"):
        for r0, r1 in periods + [("2025-12-31", "2026-06-30")]:
            sub = grp[(grp["trade_date"] > r0) & (grp["trade_date"] <= r1)]
            if len(sub) > 0:
                adj_navs = [
                    float(nv) / _split_mult(code, td, r1)
                    for td, nv in zip(sub["trade_date"], sub["nav"])
                    if _is_finite(nv) and float(nv) > 0
                ]
                nav_avg_map[(code, r0, r1)] = float(np.mean(adj_navs)) if adj_navs else 1.0
                s_end_map[(code, r1)] = float(sub["S_yi"].dropna().iloc[-1]) if sub["S_yi"].notna().any() else 0.0

    # Also build 2026-06-30 structure caps (consistent wide incl. feeder vs direct excl. feeder)
    cap_2026h1: dict[str, dict[str, float]] = {}
    for code, lst in struct_snaps.items():
        s26 = next((x for x in lst if x["report_date"] == "2026-06-30"), None)
        s_ex = s_end_map.get((code, "2026-06-30"), 0.0)
        if s26:
            cap_2026h1[code] = {
                "wide_U": min(s_ex, s26["wide_inst_yi"]) if _is_finite(s26["wide_inst_yi"]) else s_ex,
                "direct_U": min(s_ex, s26["direct_inst_yi"]) if _is_finite(s26["direct_inst_yi"]) else s_ex,
                "S1": s_ex,
            }

    # Pre-index S_yi by (trade_date, code) for physical invariant checking
    s_panel = panel[panel["trade_date"] >= "2021-10-08"][["trade_date", "code", "S_yi"]].copy()

    model_summary = []
    period_breakdown: dict[str, list[dict[str, Any]]] = {}
    invariant_audit: dict[str, int] = {}

    grid_aux_names = {scenario_model_name(mb, ms) for mb, ms in SCENARIO_GRID_9 if not (mb == 1.0 and ms == 1.0)}

    for mname, mdf in results.items():
        # Check physical conservation invariant 0 <= L <= H <= U <= S on ALL inventory models (including all 9 scenarios!)
        if mdf["H_yi"].notna().any():
            inv_chk = mdf.merge(s_panel, on=["trade_date", "code"], how="left")
            valid_i = inv_chk[inv_chk["H_yi"].notna() & inv_chk["S_yi"].notna()]
            tol = 1e-6
            bad_inv = (
                (valid_i["L_yi"] < -tol)
                | (valid_i["H_yi"] < valid_i["L_yi"] - tol)
                | (valid_i["U_yi"] < valid_i["H_yi"] - tol)
                | (valid_i["U_yi"] > valid_i["S_yi"] + tol)
            )
            invariant_audit[mname] = int(bad_inv.sum())

        if mname in grid_aux_names:
            continue

        etf_period_errs = []
        per_period_agg = []

        for r0, r1 in periods:
            sub_m = mdf[(mdf["trade_date"] > r0) & (mdf["trade_date"] <= r1)]
            tot_true_yi = 0.0
            tot_pred_yi = 0.0
            tot_true_held_yi = 0.0
            tot_pred_held_yi = 0.0
            n_etf = 0

            for code, grp in sub_m.groupby("code"):
                s0 = snap_map.get((code, r0))
                s1 = snap_map.get((code, r1))
                if not s0 or not s1:
                    continue
                n_etf += 1
                sm = _split_mult(code, r0, r1)
                H0_adj = s0["H_ab_yi"] * sm
                H1_true = s1["H_ab_yi"]
                dH_true = H1_true - H0_adj

                dH_pred = 0.0
                dF_pred = 0.0
                for d_row, dh_v, df_v in zip(grp["trade_date"], grp["dH_yi"], grp["dF_yi"]):
                    m_after = _split_mult(code, d_row, r1)
                    dH_pred += float(dh_v) * m_after
                    dF_pred += float(df_v)

                nav_avg = nav_avg_map.get((code, r0, r1), 1.0)
                dF_true = dH_true * nav_avg
                tot_true_yi += dF_true
                tot_pred_yi += dF_pred
                already_held = s0["has_match_ab"] and s0["r_ab"] >= 0.05
                if already_held:
                    tot_true_held_yi += dF_true
                    tot_pred_held_yi += dF_pred

                etf_period_errs.append({
                    "period": f"{r0}->{r1}",
                    "code": code,
                    "huijin_core": code in huijin_core,
                    "already_held": already_held,
                    "zero_both": (not s0["has_match_ab"]) and (not s1["has_match_ab"]),
                    "dH_true": dH_true,
                    "dH_pred": dH_pred,
                    "err_H": dH_pred - dH_true,
                    "dF_true": dF_true,
                    "dF_pred": dF_pred,
                    "err_F": dF_pred - dF_true,
                    "S_end": s_end_map.get((code, r1), 1.0),
                })

            per_period_agg.append({
                "period": f"{r0}->{r1}",
                "n_etf": n_etf,
                "true_F_yi": round(tot_true_yi, 1),
                "pred_F_yi": round(tot_pred_yi, 1),
                "err_F_yi": round(tot_pred_yi - tot_true_yi, 1),
                "true_held_F_yi": round(tot_true_held_yi, 1),
                "pred_held_F_yi": round(tot_pred_held_yi, 1),
                "err_held_F_yi": round(tot_pred_held_yi - tot_true_held_yi, 1),
            })

        edf = pd.DataFrame(etf_period_errs)
        held = edf[edf["already_held"]]
        zb = edf[edf["zero_both"]]
        active = edf[edf["dH_true"].abs() >= 1.0]
        active_held = held[held["dH_true"].abs() >= 1.0]

        is_abs_errs = [abs(p["err_held_F_yi"]) for p in per_period_agg if p["period"].split("->")[1][:4] <= "2024"]
        oos_abs_errs = [abs(p["err_held_F_yi"]) for p in per_period_agg if p["period"].split("->")[1][:4] == "2025"]

        # 2025-12-31 real-time state lower-bound audit (before 2025-12-31 report is published in 2026-03-31!)
        # Guards against "cheating" the 2026H1 upper bound via systematic sell-side bias.
        lb25_viol = np.nan
        lb25_cnt = 0
        if mdf["H_yi"].notna().any():
            st25 = mdf[mdf["trade_date"] == "2025-12-31"].set_index("code")["H_yi"]
            lb25_viol = 0.0
            for c in huijin_core:
                s25 = snap_map.get((c, "2025-12-31"))
                if s25 and c in st25.index and _is_finite(st25[c]):
                    lv = max(0.0, s25["H_ab_yi"] - float(st25[c]))
                    lb25_viol += lv
                    if lv > 0.05:
                        lb25_cnt += 1

        # 2026H1 Upper-bound audit (frozen daily flows added to 2025-12-31 named H0)
        sub_26h1 = mdf[(mdf["trade_date"] > "2025-12-31") & (mdf["trade_date"] <= "2026-06-30")]
        v_core_wide = 0.0
        v_core_direct = 0.0
        n_core_wide = 0
        n_core_direct = 0
        h1_2026_F = float(sub_26h1["dF_yi"].sum())
        for code, grp in sub_26h1.groupby("code"):
            s0 = snap_map.get((code, "2025-12-31"))
            if not s0 or code not in cap_2026h1:
                continue
            H_imp = s0["H_ab_yi"] + float(grp["dH_yi"].sum())
            uw = cap_2026h1[code]["wide_U"]
            ud = cap_2026h1[code]["direct_U"]
            vw = max(0.0, H_imp - uw)
            vd = max(0.0, H_imp - ud)
            if code in huijin_core:
                v_core_wide += vw
                v_core_direct += vd
                if vw > 0.05:
                    n_core_wide += 1
                if vd > 0.05:
                    n_core_direct += 1

        a500_codes = {"563360", "159352", "159361", "159338", "512050"}
        a500_25 = mdf[(mdf["code"].isin(a500_codes)) & (mdf["trade_date"].between("2025-11-01", "2025-12-31"))]["dF_yi"].sum()
        k588_1127 = mdf[(mdf["code"] == "588000") & (mdf["trade_date"] == "2026-11-27")]["dF_yi"].sum()
        k588_5y_abs = mdf[mdf["code"] == "588000"]["dF_yi"].abs().sum()
        q3_2026_F = mdf[(mdf["trade_date"] >= "2026-07-01") & (mdf["trade_date"] <= "2026-09-30")]["dF_yi"].sum()
        q4_2026_F = mdf[mdf["trade_date"] >= "2026-10-01"]["dF_yi"].sum()

        model_summary.append({
            "model": mname,
            "held_MAE_F_yi": round(float(held["err_F"].abs().mean()), 2),
            "held_MAE_H_yi": round(float(held["err_H"].abs().mean()), 2),
            "held_Bias_F_yi": round(float(held["err_F"].mean()), 2),
            "held_DirAcc_pct": round(float((np.sign(active_held["dH_pred"]) == np.sign(active_held["dH_true"])).mean() * 100), 1),
            "all_MAE_F_yi": round(float(edf["err_F"].abs().mean()), 2),
            "all_DirAcc_pct": round(float((np.sign(active["dH_pred"]) == np.sign(active["dH_true"])).mean() * 100), 1),
            "IS_22_24_HeldAbsErr_yi": round(float(np.mean(is_abs_errs)), 1),
            "OOS_25_HeldAbsErr_yi": round(float(np.mean(oos_abs_errs)), 1),
            "LB25_CoreViol_yi": round(float(lb25_viol), 2) if _is_finite(lb25_viol) else None,
            "LB25_CoreCnt": lb25_cnt if _is_finite(lb25_viol) else None,
            "zero_both_AbsSum_yi": round(float(zb["dF_pred"].abs().sum()), 1),
            "H1_26_CoreWideViol_yi": round(v_core_wide, 2),
            "H1_26_CoreWideCnt": n_core_wide,
            "H1_26_CoreDirectViol_yi": round(v_core_direct, 2),
            "H1_26_CoreDirectCnt": n_core_direct,
            "H1_26_F_yi": round(h1_2026_F, 1),
            "Q3_26_F_yi": round(float(q3_2026_F), 1),
            "Q4_26_F_yi": round(float(q4_2026_F), 1),
            "A500_25NovDec_yi": round(float(a500_25), 1),
            "588000_1127_yi": round(float(k588_1127), 2),
            "588000_5y_Abs_yi": round(float(k588_5y_abs), 1),
            "inv_violations": invariant_audit.get(mname, 0),
        })
        period_breakdown[mname] = per_period_agg

    return {
        "model_summary": model_summary,
        "period_breakdown": period_breakdown,
        "invariant_audit": invariant_audit,
    }


# ==============================================================================
# EXPERIMENT 4: UNIFIED v4.0 STATE MACHINE (TRUE 9-SCENARIO JOINT ENVELOPE)
# ==============================================================================
def run_state_machine_audit(data: dict[str, Any], results: dict[str, pd.DataFrame], target_model: str = "V4_LOCKED") -> dict[str, Any]:
    panel = data["panel_df"]
    mdf = results[target_model]

    # Build TRUE 9-scenario joint grid daily series: (m_buy, m_sell) in {0.5, 1.0, 2.0}^2
    scen_series: dict[str, pd.Series] = {}
    for mb, ms in SCENARIO_GRID_9:
        sname = scenario_model_name(mb, ms)
        if sname in results:
            scen_series[sname] = results[sname].groupby("trade_date")["dF_yi"].sum()
    if len(scen_series) != 9:
        raise RuntimeError(f"Expected 9 joint scenarios for {target_model}, got {len(scen_series)}")
    scen_df = pd.DataFrame(scen_series).sort_index()

    day_pool = panel[panel["trade_date"] >= "2021-10-08"].groupby("trade_date").agg(
        pool_F=("F_yi", "sum"),
        aum_prev=("aum_prev_yi", "sum"),
    )
    day_core = panel[(panel["trade_date"] >= "2021-10-08") & panel["huijin_core"]].groupby("trade_date").agg(
        core_F=("F_yi", "sum"),
        core_aum_prev=("aum_prev_yi", "sum"),
    )
    day_nt = scen_df["V4_LOCKED"].rename("nt_F")
    day_lo9 = scen_df.min(axis=1).rename("nt_lo9")
    day_hi9 = scen_df.max(axis=1).rename("nt_hi9")

    # Compare TRUE 9-scenario envelope against naive 2-scenario diagonal (0.5,0.5)/(2.0,2.0) for audit transparency
    diag_df = scen_df[["V4_LOCKED_b05_s05", "V4_LOCKED", "V4_LOCKED_b20_s20"]]
    w9 = day_hi9 - day_lo9
    w2 = diag_df.max(axis=1) - diag_df.min(axis=1)
    envelope_stats = {
        "n_days": int(len(scen_df)),
        "cross_zero_days_9scen": int(((day_lo9 < 0) & (day_hi9 > 0)).sum()),
        "cross_zero_days_2scen_diag": int(((diag_df.min(axis=1) < 0) & (diag_df.max(axis=1) > 0)).sum()),
        "median_width_9scen_yi": round(float(w9.median()), 2),
        "mean_width_9scen_yi": round(float(w9.mean()), 2),
        "median_width_2scen_diag_yi": round(float(w2.median()), 2),
        "max_width_gain_yi": round(float((w9 - w2).max()), 2),
        "max_width_gain_date": str((w9 - w2).idxmax()),
    }

    # Group-level net NT flows for rotation detection
    g_map = panel[["code", "group_id"]].drop_duplicates().set_index("code")["group_id"].to_dict()
    mdf_g = mdf.copy()
    mdf_g["group_id"] = mdf_g["code"].map(g_map)
    grp_daily = mdf_g.groupby(["trade_date", "group_id"])["dF_yi"].sum().unstack(fill_value=0.0)

    df = pd.concat([day_pool, day_core, day_nt, day_lo9, day_hi9], axis=1).sort_index()
    df["gross_in_nt"] = grp_daily.clip(lower=0.0).sum(axis=1)
    df["gross_out_nt"] = (-grp_daily.clip(upper=0.0)).sum(axis=1)

    b_results = {}
    famous_dates = [
        "2023-10-23", "2023-10-24",
        "2024-01-16", "2024-01-18", "2024-01-22", "2024-02-05", "2024-02-06",
        "2024-07-19", "2024-09-24", "2024-09-30", "2024-10-08",
        "2025-04-07", "2025-04-08",
        "2025-11-28", "2025-12-19",
        "2026-01-15", "2026-01-16", "2026-04-20",
        "2026-07-31", "2026-11-20", "2026-11-27",
    ]
    famous_snapshots = []

    for b_s in (0.004, 0.005, 0.006, 0.007):
        b_m = 0.40 * b_s
        hist_r: list[float] = []
        rolling5_F: list[float] = []
        buy_streak = 0
        sell_streak = 0
        verdicts = []
        for d, row in df.iterrows():
            A = float(row["aum_prev"]) if _is_finite(row["aum_prev"]) and float(row["aum_prev"]) > 500 else 0.0
            F = float(row["nt_F"])
            F_min = float(row["nt_lo9"])
            F_max = float(row["nt_hi9"])
            if A <= 0:
                buy_streak = sell_streak = 0
                verdicts.append((d, "QUIET", 0.0, 0.0))
                continue
            n = len(hist_r)
            w = min(0.25, max(0.0, (n - 20) / 160.0))
            if n >= 20:
                r120 = np.array(hist_r[-120:])
                med = float(np.median(r120))
                mad = float(np.median(np.abs(r120 - med)))
                q_m = _clamp(med, 0.5 * b_m, 1.5 * b_m)
                q_s = _clamp(med + 2.0 * 1.4826 * mad, 0.5 * b_s, 1.5 * b_s)
            else:
                q_m, q_s = b_m, b_s
            T_m = max(12.0, A * ((1.0 - w) * b_m + w * q_m))
            T_s = max(30.0, A * max(1.85 * (T_m / A), (1.0 - w) * b_s + w * q_s))
            hist_r.append(abs(F) / A)

            # Exact §3.4 streak & 5-day cumulative tracking (consistent with non-cross-zero direction)
            rolling5_F.append(F)
            cum5 = sum(rolling5_F[-5:])
            if F >= 0.45 * T_m and F_min > 0:
                buy_streak += 1
                sell_streak = 0
            elif F <= -0.45 * T_m and F_max < 0:
                sell_streak += 1
                buy_streak = 0
            else:
                buy_streak = 0
                sell_streak = 0

            gin, gout = float(row["gross_in_nt"]), float(row["gross_out_nt"])
            rot_side = max(12.0, 0.65 * T_m)
            is_rot = (gin >= rot_side and gout >= rot_side and abs(F) <= 0.30 * (gin + gout) and abs(F) < T_s)
            if is_rot:
                v = "ROTATION"
            elif F >= T_s and F_min >= 0.65 * T_m:
                v = "STRONG_BUY"
            elif F <= -T_s and F_max <= -0.65 * T_m:
                v = "STRONG_SELL"
            elif (F >= T_m and F_min > 0) or (buy_streak >= 3 and cum5 >= 1.75 * T_s and F_min > 0):
                v = "MODERATE_BUY"
            elif (F <= -T_m and F_max < 0) or (sell_streak >= 3 and cum5 <= -1.75 * T_s and F_max < 0):
                v = "MODERATE_SELL"
            elif (F_min < 0 < F_max) and abs(F) >= T_m:
                v = "UNCERTAIN"
            else:
                v = "QUIET"
            verdicts.append((d, v, T_m, T_s))
            if b_s == 0.006 and d in famous_dates:
                famous_snapshots.append({
                    "date": d,
                    "pool_F": round(float(row["pool_F"]), 1),
                    "nt_F": round(F, 1),
                    "nt_range": f"[{F_min:+.1f}, {F_max:+.1f}]",
                    "T_m": round(T_m, 1),
                    "T_s": round(T_s, 1),
                    "verdict": v,
                })

        vdf = pd.DataFrame(verdicts, columns=["date", "verdict", "T_m", "T_s"])
        vdf["year"] = vdf["date"].str[:4]
        by_yr = {}
        for yr, g in vdf.groupby("year"):
            by_yr[yr] = {
                "SB": int((g["verdict"] == "STRONG_BUY").sum()),
                "SS": int((g["verdict"] == "STRONG_SELL").sum()),
                "MB": int((g["verdict"] == "MODERATE_BUY").sum()),
                "MS": int((g["verdict"] == "MODERATE_SELL").sum()),
                "ROT": int((g["verdict"] == "ROTATION").sum()),
                "UNC": int((g["verdict"] == "UNCERTAIN").sum()),
            }
        w249 = vdf[vdf["date"] >= "2025-11-19"]
        by_yr["249d_window"] = {
            "SB": int((w249["verdict"] == "STRONG_BUY").sum()),
            "SS": int((w249["verdict"] == "STRONG_SELL").sum()),
            "MB": int((w249["verdict"] == "MODERATE_BUY").sum()),
            "MS": int((w249["verdict"] == "MODERATE_SELL").sum()),
            "ROT": int((w249["verdict"] == "ROTATION").sum()),
            "UNC": int((w249["verdict"] == "UNCERTAIN").sum()),
        }
        b_results[f"bs_{b_s:.3f}"] = by_yr

    # 2026-11-27 8-group breakdown comparing M0, M4, M5_gpt, V4_LOCKED + TRUE 9-scenario group range
    d1127_pool = panel[panel["trade_date"] == "2026-11-27"].groupby("group_id")["F_yi"].sum()
    grp_1127 = []
    for gid in sorted(d1127_pool.index):
        row: dict[str, Any] = {"group_id": gid, "pool_F": round(float(d1127_pool[gid]), 1)}
        for mn in ("M0_v311", "M4_inv_recon", "M5_gpt", "V4_LOCKED", "V4_LOCKED_wcap"):
            sub = results[mn][results[mn]["trade_date"] == "2026-11-27"].copy()
            sub["group_id"] = sub["code"].map(g_map)
            row[mn] = round(float(sub[sub["group_id"] == gid]["dF_yi"].sum()), 1)
        g9_vals = []
        for mb, ms in SCENARIO_GRID_9:
            sname = scenario_model_name(mb, ms)
            sub = results[sname][results[sname]["trade_date"] == "2026-11-27"].copy()
            sub["group_id"] = sub["code"].map(g_map)
            g9_vals.append(float(sub[sub["group_id"] == gid]["dF_yi"].sum()))
        row["V4_lo9"] = round(min(g9_vals), 1)
        row["V4_hi9"] = round(max(g9_vals), 1)
        grp_1127.append(row)

    return {
        "envelope_stats": envelope_stats,
        "thresholds_by_year": b_results,
        "famous_dates_bs006": famous_snapshots,
        "group_2026_11_27": grp_1127,
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("Loading 5-year offline backtest DB...")
    data = load_data(BT_DB)
    print(f"Loaded {len(data['panel_df'])} ETF-days, detected {len(data['splits_log'])} split-adjusted events:")
    for sp in data["splits_log"]:
        print("  SPLIT:", sp)

    print("\n=== EXPERIMENT 1: SYMMETRIC PAIRED FEATURE DISCRIMINATION (LAMP 4 DECISION) ===")
    feat_res = run_feature_tests(data)
    print("-- High-Contrast Tier (pit_r >= 0.45 vs <= 0.15, symmetric unfiltered) --")
    print(pd.DataFrame(feat_res["paired_table"]).to_string(index=False))
    print("\n-- True 5-Year Full Span (pit_r >= 0.20 vs <= 0.10, symmetric unfiltered, all 6 regimes) --")
    print(pd.DataFrame(feat_res["paired_table_full_5y"]).to_string(index=False))
    print("\n-- E_core Percentiles by Period --")
    print(json.dumps(feat_res["e_core_percentiles"], ensure_ascii=False, indent=2))
    print("\nCase Comparison (2024 Feb ZZ1000 True NT Entry vs 2025 Nov-Dec A500 Retail Surge vs 2026Q4 588000):")
    print(json.dumps(feat_res["case_comparison"], ensure_ascii=False, indent=2))

    print("\n=== EXPERIMENT 2 & 3: 5-YEAR FULL MODEL ABLATION (8 REAL NAMED PERIODS + 2026H1 CAPS) ===")
    sim_res = simulate_models(data)
    eval_res = evaluate_models(data, sim_res)
    sum_df = pd.DataFrame(eval_res["model_summary"])
    print(sum_df.to_string(index=False))
    print("Physical conservation violations across all inventory paths:", eval_res["invariant_audit"])

    print("\n=== PERIOD-BY-PERIOD AGGREGATE RMB ERROR (亿元): M0_v311 vs M2 vs M4 vs M5_gpt vs V4_LOCKED ===")
    key_models = ["M0_v311", "M2_inv_base", "M4_inv_recon", "M5_gpt", "M5_eff_sym_pos", "V4_LOCKED_no_ctl", "V4_LOCKED"]
    pb_rows = []
    for i in range(8):
        p = eval_res["period_breakdown"]["M4_inv_recon"][i]["period"]
        row = {
            "period": p,
            "TRUE_ALL": eval_res["period_breakdown"]["M4_inv_recon"][i]["true_F_yi"],
            "TRUE_HELD": eval_res["period_breakdown"]["M4_inv_recon"][i]["true_held_F_yi"],
        }
        for km in key_models:
            row[km] = eval_res["period_breakdown"][km][i]["pred_F_yi"]
        pb_rows.append(row)
    print(pd.DataFrame(pb_rows).to_string(index=False))

    print("\n=== EXPERIMENT 4: UNIFIED v4.0 STATE MACHINE ACROSS 5 YEARS (TRUE 9-SCENARIO GRID) ===")
    sm_res = run_state_machine_audit(data, sim_res, target_model="V4_LOCKED")
    print("Envelope stats (9-scenario vs 2-scenario diagonal):", json.dumps(sm_res["envelope_stats"], ensure_ascii=False))
    print(json.dumps(sm_res["thresholds_by_year"], ensure_ascii=False, indent=2))
    print("\nFamous Historical Days (V4_LOCKED, TRUE 9-scenario, b_s=0.6%):")
    print(pd.DataFrame(sm_res["famous_dates_bs006"]).to_string(index=False))
    print("\n2026-11-27 8-Group Comparison:")
    print(pd.DataFrame(sm_res["group_2026_11_27"]).to_string(index=False))

    # Persist artifacts
    pd.DataFrame(feat_res["paired_table"]).to_csv(OUT_DIR / "paired_features_5y.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(feat_res["paired_table_full_5y"]).to_csv(OUT_DIR / "paired_features_full_5y.csv", index=False, encoding="utf-8-sig")
    sum_df.to_csv(OUT_DIR / "model_ablation_5y.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(pb_rows).to_csv(OUT_DIR / "period_breakdown_5y.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(sm_res["famous_dates_bs006"]).to_csv(OUT_DIR / "famous_dates_5y.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(sm_res["group_2026_11_27"]).to_csv(OUT_DIR / "group_2026_11_27.csv", index=False, encoding="utf-8-sig")
    with (OUT_DIR / "eval_summary_5y.json").open("w", encoding="utf-8") as f:
        json.dump(
            {
                "splits_log": data["splits_log"],
                "feature_tests": feat_res,
                "model_summary": eval_res["model_summary"],
                "period_breakdown": eval_res["period_breakdown"],
                "invariant_audit": eval_res["invariant_audit"],
                "state_machine": sm_res,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print(f"\nAll 5-year backtest artifacts saved to: {OUT_DIR}")


if __name__ == "__main__":
    main()
