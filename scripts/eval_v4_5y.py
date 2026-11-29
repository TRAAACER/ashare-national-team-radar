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

from src.analyzer import (
    V4_LAMP_WEIGHTS,
    _clamp,
    _is_finite,
    compute_effective_pit_anchor,
    compute_v4_nt_confidence,
    detect_split_factor as _prod_detect_split_factor,
    evaluate_v4_lamp5_counter_cyclical,
    init_cold_start_inventory,
    resolve_pit_snap,
    step_v4_dH,
    update_high_evidence_channel,
)
from src.config import DATA_DIR, get_control_etf_map, get_etf_map, get_group_map, load_watchlist
from src.direction_engine import (
    INDEX_STYLE_MAP,
    compute_untruncated_control_residual,
    detect_new_channel_candidates,
    evaluate_direction_layer,
    resolve_active_official_events,
)
from src.fetchers.holdings_ann import classify_entity, load_policy_events_seed

BT_DB = DATA_DIR / "backtest_5y.db"
OUT_DIR = DATA_DIR / "v4_backtest_out"

# 直接从 config/watchlist.yaml 单一真相源构造精确跟踪指数映射（消除研究/生产分叉 B10）
_GRP_MAP_SINGLE = get_group_map()
EXACT_INDEX_MAP: dict[str, str] = {
    code: str(m.get("exact_index") or _GRP_MAP_SINGLE.get(m.get("group", ""), {}).get("benchmark") or "000300")
    for code, m in get_etf_map().items()
}


def detect_split_factor(**kwargs: Any) -> tuple[bool, float]:
    """直接复用生产端 src.analyzer.detect_split_factor（兼容旧回测二元组接口）."""
    is_sp, a_t, _ = _prod_detect_split_factor(**kwargs)
    return is_sp, a_t


def classify_entity_clean(holder_name: str) -> tuple[str, str]:
    """直接复用生产端 src.fetchers.holdings_ann.classify_entity（消除研究/生产分叉 B10）."""
    tier, label, _ = classify_entity(holder_name)
    return tier, label


def _days_between(d1: str, d2: str) -> int:
    return abs((datetime.strptime(d2, "%Y-%m-%d") - datetime.strptime(d1, "%Y-%m-%d")).days)


def load_data(db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cfg = load_watchlist()
    etf_meta = get_etf_map()
    huijin_core = {c for c, e in etf_meta.items() if e.get("huijin_core")}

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

    # 6. Optional auxiliary offline tables (control_etf_daily, etf_quarterly_large_holders)
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "control_etf_daily" in tables:
        ctl_df = pd.read_sql_query("SELECT * FROM control_etf_daily ORDER BY code, trade_date", conn)
    else:
        ctl_df = pd.DataFrame()
    if "etf_quarterly_large_holders" in tables:
        qtr_df = pd.read_sql_query("SELECT * FROM etf_quarterly_large_holders ORDER BY code, report_date", conn)
    else:
        qtr_df = pd.DataFrame()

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
        "ctl_df": ctl_df,
        "qtr_df": qtr_df,
    }


_latest_pit_snap = resolve_pit_snap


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
                    is_complete_no_match_replay = False

                    if ns and ns["report_date"] > st["last_named_rd"]:
                        st["last_named_rd"] = ns["report_date"]
                        if ns["report_date"] >= st["dates_seen"][0]:
                            need_replay_rd = ns["report_date"]
                            if ns["has_match_ab"]:
                                anchor_bounds = (ns["H_ab_yi"], ns["H_ab_yi"])
                            elif ns["status"] == "COMPLETE_NO_MATCH" and _is_finite(ns["h10_yi"]):
                                anchor_bounds = (0.0, float(ns["h10_yi"]))
                                is_complete_no_match_replay = True

                    if ss and ss["report_date"] > st["last_struct_rd"]:
                        st["last_struct_rd"] = ss["report_date"]
                        if (not ns or ss["report_date"] > ns["report_date"]) and ss["report_date"] >= st["dates_seen"][0]:
                            cap_u = ss["direct_inst_yi"] if _is_finite(ss["direct_inst_yi"]) else ss["wide_inst_yi"]
                            if _is_finite(cap_u):
                                need_replay_rd = ss["report_date"]
                                anchor_bounds = (0.0, float(cap_u))
                                is_complete_no_match_replay = False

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
                            ss_same = next(
                                (x for x in struct_snaps.get(code, []) if x["report_date"] == need_replay_rd and x["published_at"] <= d),
                                None,
                            )
                            if is_complete_no_match_replay and ns and _is_finite(ns.get("h10_yi")):
                                u_cap_list = [S_anc, 2.5 * float(ns["h10_yi"])]
                                if ss_same and _is_finite(ss_same.get("wide_inst_yi")):
                                    u_cap_list.append(float(ss_same["wide_inst_yi"]))
                                U_rep = _clamp(min(u_cap_list), H_rep, S_anc)
                            elif ns and ns["report_date"] == need_replay_rd and ns["has_match_ab"]:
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
    five_slice_audit: dict[str, list[dict[str, Any]]] = {}
    unconditional_eval: dict[str, dict[str, Any]] = {}
    counterexample_audit: dict[str, dict[str, Any]] = {}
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

                # 全部 203 区间的严格互斥 5 切片分类（零遗漏）
                has0 = bool(s0["has_match_ab"])
                has1 = bool(s1["has_match_ab"])
                r0_v = float(s0["r_ab"])
                if has0 and not has1:
                    slice_name = "exit"
                elif (not has0) and has1:
                    slice_name = "first_entry_h0_0"
                elif (not has0) and (not has1):
                    slice_name = "zero_both"
                elif r0_v >= 0.05:
                    slice_name = "held_ge5_continuing"
                else:
                    slice_name = "low_base_lt5_continuing"

                etf_period_errs.append({
                    "period": f"{r0}->{r1}",
                    "code": code,
                    "huijin_core": code in huijin_core,
                    "already_held": already_held,
                    "zero_both": (not has0) and (not has1),
                    "slice": slice_name,
                    "r0_ab": r0_v,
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

        # A3 主指标：全部 203 区间的 5 切片份额 MAE（亿份为主，金额标 proxy）+ 全样本无条件买卖精确率与覆盖率
        slice_order = [
            ("held_ge5_continuing", "持续持仓>=5%(连续)"),
            ("low_base_lt5_continuing", "低基数0<r0<5%(连续)"),
            ("first_entry_h0_0", "首次出现h0=0"),
            ("exit", "退出"),
            ("zero_both", "两端无实名"),
        ]
        slice_rows = []
        for sk, slbl in slice_order:
            sub_s = edf[edf["slice"] == sk]
            act_s = sub_s[sub_s["dH_true"].abs() >= 1.0]
            slice_rows.append({
                "slice": sk,
                "label": slbl,
                "n": int(len(sub_s)),
                "MAE_H_yi": round(float(sub_s["err_H"].abs().mean()), 2) if len(sub_s) else None,
                "Bias_H_yi": round(float(sub_s["err_H"].mean()), 2) if len(sub_s) else None,
                "SumAbsPred_H_yi": round(float(sub_s["dH_pred"].abs().sum()), 2) if len(sub_s) else 0.0,
                "SumTrue_H_yi": round(float(sub_s["dH_true"].sum()), 2) if len(sub_s) else 0.0,
                "SumPred_H_yi": round(float(sub_s["dH_pred"].sum()), 2) if len(sub_s) else 0.0,
                "proxy_MAE_F_yi": round(float(sub_s["err_F"].abs().mean()), 2) if len(sub_s) else None,
                "DirAcc_active_pct": round(float((np.sign(act_s["dH_pred"]) == np.sign(act_s["dH_true"])).mean() * 100), 1) if len(act_s) else None,
            })
        five_slice_audit[mname] = slice_rows

        # 全样本无条件买卖精确率与覆盖率（在全部 203 区间上，阈值 ±1.0 亿份，不限于已持仓/活跃子集）
        thr_h = 1.0
        pred_buy = edf["dH_pred"] >= thr_h
        pred_sell = edf["dH_pred"] <= -thr_h
        true_buy = edf["dH_true"] >= thr_h
        true_sell = edf["dH_true"] <= -thr_h
        tp_buy = int((pred_buy & true_buy).sum())
        tp_sell = int((pred_sell & true_sell).sum())
        n_pb = int(pred_buy.sum())
        n_ps = int(pred_sell.sum())
        n_tb = int(true_buy.sum())
        n_ts = int(true_sell.sum())
        unconditional_eval[mname] = {
            "total_periods": int(len(edf)),
            "all_MAE_H_yi": round(float(edf["err_H"].abs().mean()), 2),
            "held_ge5_all_n": int(len(held)),
            "held_ge5_all_MAE_H_yi": round(float(held["err_H"].abs().mean()), 2),
            "buy_precision_pct": round(tp_buy / n_pb * 100.0, 1) if n_pb > 0 else None,
            "buy_recall_pct": round(tp_buy / n_tb * 100.0, 1) if n_tb > 0 else None,
            "buy_pred_cnt": n_pb,
            "buy_true_cnt": n_tb,
            "sell_precision_pct": round(tp_sell / n_ps * 100.0, 1) if n_ps > 0 else None,
            "sell_recall_pct": round(tp_sell / n_ts * 100.0, 1) if n_ts > 0 else None,
            "sell_pred_cnt": n_ps,
            "sell_true_cnt": n_ts,
            "overall_signal_coverage_pct": round((n_pb + n_ps) / max(1, len(edf)) * 100.0, 1),
        }

        # 固定反例清单（2022H2 510300/510500、2023-10-23、2024-02-06、2024-09-30/10-08、2025-04-07/08）
        def _period_ce(per_str: str, code_str: str) -> dict[str, Any]:
            r_ce = edf[(edf["period"] == per_str) & (edf["code"] == code_str)]
            if len(r_ce) == 0:
                return {"dH_true_yi": None, "dH_pred_yi": None, "proxy_dF_pred_yi": None}
            row0 = r_ce.iloc[0]
            return {
                "dH_true_yi": round(float(row0["dH_true"]), 2),
                "dH_pred_yi": round(float(row0["dH_pred"]), 2),
                "proxy_dF_pred_yi": round(float(row0["dF_pred"]), 1),
            }

        def _day_ce(td_str: str) -> float:
            return round(float(mdf[mdf["trade_date"] == td_str]["dF_yi"].sum()), 1)

        counterexample_audit[mname] = {
            "2022H2_510300": _period_ce("2022-06-30->2022-12-31", "510300"),
            "2022H2_510500": _period_ce("2022-06-30->2022-12-31", "510500"),
            "2023-10-23_dF_yi": _day_ce("2023-10-23"),
            "2024-02-06_dF_yi": _day_ce("2024-02-06"),
            "2024-09-30_dF_yi": _day_ce("2024-09-30"),
            "2024-10-08_dF_yi": _day_ce("2024-10-08"),
            "2025-04-07_dF_yi": _day_ce("2025-04-07"),
            "2025-04-08_dF_yi": _day_ce("2025-04-08"),
        }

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

        # 2026H1 Upper-bound audit（补全拆合份换算 _split_mult，防止未来拆合份污染上界校验！）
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
            sm_26 = _split_mult(code, "2025-12-31", "2026-06-30")
            dh_26_adj = sum(
                float(dh_v) * _split_mult(code, d_row, "2026-06-30")
                for d_row, dh_v in zip(grp["trade_date"], grp["dH_yi"])
            )
            H_imp = s0["H_ab_yi"] * sm_26 + dh_26_adj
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
            "all_MAE_H_yi": round(float(edf["err_H"].abs().mean()), 2),
            "held_MAE_H_yi": round(float(held["err_H"].abs().mean()), 2),
            "held_MAE_F_yi": round(float(held["err_F"].abs().mean()), 2),
            "held_Bias_F_yi": round(float(held["err_F"].mean()), 2),
            "held_DirAcc_pct": round(float((np.sign(active_held["dH_pred"]) == np.sign(active_held["dH_true"])).mean() * 100), 1),
            "all_MAE_F_yi": round(float(edf["err_F"].abs().mean()), 2),
            "all_DirAcc_pct": round(float((np.sign(active["dH_pred"]) == np.sign(active["dH_true"])).mean() * 100), 1),
            "buy_Prec_pct": unconditional_eval[mname]["buy_precision_pct"],
            "buy_Rec_pct": unconditional_eval[mname]["buy_recall_pct"],
            "sell_Prec_pct": unconditional_eval[mname]["sell_precision_pct"],
            "sell_Rec_pct": unconditional_eval[mname]["sell_recall_pct"],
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
        "five_slice_audit": five_slice_audit,
        "unconditional_eval": unconditional_eval,
        "counterexample_audit": counterexample_audit,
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


def run_v41_layer2_ablation(
    data: dict[str, Any],
    sim_res: dict[str, pd.DataFrame],
) -> dict[str, Any]:
    """
    评估 v4.1 Layer 2 方向引擎 + 精选宽基对照池 + <5% 三阶段新通道旁路 + 官方主体事件种子（全 5 年严格 PIT）：
      - 对比接入精选对照池前后同指数对照覆盖率与未截断 R_ff 冲突识别（2024-09-30 / 10-08 等反例）；
      - 对比 <5% 新通道三阶段旁路对 h0=0(13) / 0<r0<5%(7) 漏估改善 vs 2022H2 / 588000 / A500 零误报；
      - 输出固定反例清单上的 Layer 2 证据徽章、R_ff、E_core 否决阀、新通道候选与官方事件激活结果。
    """
    panel = data["panel_df"]
    bm_feat = data["bm_feat"]
    named_snaps = data["named_snaps"]
    struct_snaps = data["struct_snaps"]
    etf_meta = data["etf_meta"]
    huijin_core = data["huijin_core"]
    ctl_df = data.get("ctl_df")
    policy_events = load_policy_events_seed()
    for ev in policy_events:
        if isinstance(ev.get("target_indices_json"), str):
            try:
                ev["target_indices"] = json.loads(ev["target_indices_json"])
            except Exception:
                ev["target_indices"] = []

    # 加载精选对照池日频流率（复用与 analyzer.py 完全一致的拆合份与规模过滤逻辑，Layer 2 不做 ±10% 截断）
    ctl_meta_map = get_control_etf_map(data["cfg"])
    ctl_q_map: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    if ctl_df is not None and len(ctl_df) > 0:
        for code, grp in ctl_df.groupby("code"):
            grp = grp.sort_values("trade_date")
            prev = None
            for _, row in grp.iterrows():
                if prev is not None and _is_finite(prev["total_shares"]) and _is_finite(row["total_shares"]):
                    p_sh = float(prev["total_shares"])
                    sh = float(row["total_shares"])
                    if p_sh > 0 and sh > 0 and _days_between(str(prev["trade_date"]), str(row["trade_date"])) <= 12:
                        p_nav = float(prev["nav"]) if _is_finite(prev.get("nav")) and float(prev["nav"]) > 0 else 1.0
                        aum_p = (p_sh / 1e8) * p_nav
                        is_sp, a_t, sp_st = _prod_detect_split_factor(
                            p_nav=prev.get("nav"),
                            nav=row.get("nav"),
                            nav_pct=(float(row["nav_pct_chg"]) / 100.0 if _is_finite(row.get("nav_pct_chg")) else None),
                            p_sh=p_sh,
                            sh=sh,
                            p_cl=prev.get("nav"),
                            cl=row.get("nav"),
                            fhsp="",
                        )
                        sp_adj = p_sh * a_t if is_sp else p_sh
                        if sp_st in ("ok", "split_adjusted") and sp_adj > 0 and aum_p >= 1.5:
                            q_j = _clamp((sh - sp_adj) / sp_adj, -0.50, 0.50)
                            ins_r = bool(
                                int(row["insurer_risk"])
                                if ("insurer_risk" in row and pd.notna(row["insurer_risk"]))
                                else ctl_meta_map.get(str(code), {}).get("insurer_risk", False)
                            )
                            ctl_q_map[(row["trade_date"], str(row["exact_index"]))].append(
                                {
                                    "code": str(code),
                                    "q_j": q_j,
                                    "insurer_risk": ins_r,
                                }
                            )
                prev = row

    mdf_wcap = sim_res["V4_LOCKED_wcap"]
    scen_series = {
        scenario_model_name(mb, ms): sim_res[scenario_model_name(mb, ms)].groupby("trade_date")["dF_yi"].sum()
        for mb, ms in SCENARIO_GRID_9
        if scenario_model_name(mb, ms) in sim_res
    }
    scen_df = pd.DataFrame(scen_series).sort_index()
    lo9_s = scen_df.min(axis=1)
    hi9_s = scen_df.max(axis=1)

    wcap_by_date: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for rec in mdf_wcap.to_dict("records"):
        wcap_by_date[rec["trade_date"]][rec["code"]] = rec

    dates_sorted = sorted(panel[panel["trade_date"] >= "2021-10-08"]["trade_date"].unique())
    date_to_idx = {d: i for i, d in enumerate(dates_sorted)}
    by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in panel[panel["trade_date"] >= "2021-10-08"].to_dict("records"):
        rec["_D_yi"] = rec["D_yi"]
        rec["_F_yi"] = rec["F_yi"]
        rec["_S_prev_yi"] = rec["S_prev_yi"]
        rec["_S_yi"] = rec["S_yi"]
        rec["_a_t"] = rec["a_t"]
        rec["_is_split"] = rec["is_split"]
        rec["_nav_eff"] = rec["nav"]
        rec["_amt_est"] = int(rec["amount_est"])
        rec["_exact_index"] = rec["exact_index"]
        by_date[rec["trade_date"]].append(rec)

    # 5 年逐日执行 Layer 2 引擎 + 统计对照覆盖与新通道表现
    hist_r: list[float] = []
    rolling_F: list[float | None] = []
    rolling_core_F: list[float | None] = []
    ctl_cov_before = 0
    ctl_cov_after = 0
    ctl_multi_before = 0
    ctl_multi_after = 0
    total_etf_days_hi = 0
    nc_days_total = 0
    nc_by_period_code: dict[tuple[str, str], float] = defaultdict(float)
    nc_a500_25_yi = 0.0
    nc_588000_yi = 0.0
    nc_2022h2_yi = 0.0
    tier_counts: dict[str, int] = defaultdict(int)
    ce_dates_target = {
        "2023-10-23", "2024-02-05", "2024-02-06", "2024-09-24", "2024-09-30",
        "2024-10-08", "2025-04-07", "2025-04-08", "2025-11-28", "2026-11-27",
    }
    ce_day_reports: list[dict[str, Any]] = []

    periods_8 = [
        ("2021-12-31", "2022-06-30"), ("2022-06-30", "2022-12-31"),
        ("2022-12-31", "2023-06-30"), ("2023-06-30", "2023-12-31"),
        ("2023-12-31", "2024-06-30"), ("2024-06-30", "2024-12-31"),
        ("2024-12-31", "2025-06-30"), ("2025-06-30", "2025-12-31"),
    ]

    def _find_period(td: str) -> str | None:
        for r0, r1 in periods_8:
            if r0 < td <= r1:
                return f"{r0}->{r1}"
        return None

    for d in dates_sorted:
        day_rows = by_date[d]
        pit_info: dict[str, dict[str, Any]] = {}
        for r in day_rows:
            code = r["code"]
            ns = resolve_pit_snap(named_snaps.get(code, []), d)
            ss = resolve_pit_snap(struct_snaps.get(code, []), d)
            pit_info[code] = compute_effective_pit_anchor(
                ns=ns, ss=ss, trade_date=d, w_zero=0.005, cap_w_by_struct=True
            )

        # 构建当日对照池（同步剔除当日低锚多发行人突发异动标的，与 src/analyzer.py 完全一致）
        by_idx: dict[str, list[dict[str, Any]]] = defaultdict(list)
        low_anchor_shock_issuers: dict[str, set[str]] = defaultdict(set)
        low_anchor_shock_codes: dict[str, set[str]] = defaultdict(set)
        for r in day_rows:
            if r["flow_status"] in ("ok", "split_adjusted") and _is_finite(r["S_prev_yi"]) and float(r["S_prev_yi"]) > 0 and _is_finite(r["D_yi"]):
                by_idx[r["exact_index"]].append(r)
                pi = pit_info[r["code"]]
                if pi["w_prior"] < 0.05 and float(r["D_yi"]) > 0:
                    sp_a = float(r["S_prev_yi"]) * float(r["a_t"]) if r["is_split"] else float(r["S_prev_yi"])
                    if sp_a > 0 and (float(r["D_yi"]) / sp_a) >= 0.02 and (r.get("F_yi") or 0.0) >= 2.0:
                        iss = etf_meta.get(r["code"], {}).get("issuer") or r["code"][:2]
                        low_anchor_shock_issuers[r["exact_index"]].add(iss)
                        low_anchor_shock_codes[r["exact_index"]].add(r["code"])

        excluded_nc_controls: set[str] = set()
        for ex_idx_nc, iss_set in low_anchor_shock_issuers.items():
            if len(iss_set) >= 2:
                excluded_nc_controls.update(low_anchor_shock_codes[ex_idx_nc])

        q_by_idx: dict[str, tuple[float | None, int, bool]] = {}
        style_q: dict[str, list[float]] = defaultdict(list)
        all_idx = set(by_idx.keys()) | {ex for (td_c, ex) in ctl_q_map.keys() if td_c == d}
        for ex in all_idx:
            main_peers = []
            for pr in by_idx.get(ex, []):
                if pr["code"] in excluded_nc_controls:
                    continue
                p_info = pit_info[pr["code"]]
                p_h = p_info["r_ab"] if p_info["has_match_ab"] else 0.0
                aum_p = float(pr["aum_prev_yi"]) if _is_finite(pr["aum_prev_yi"]) else 0.0
                if p_h <= 0.15 and aum_p >= 3.0:
                    sp_p = float(pr["S_prev_yi"]) * float(pr["a_t"]) if pr["is_split"] else float(pr["S_prev_yi"])
                    if sp_p > 0:
                        main_peers.append(_clamp((float(pr["D_yi"]) / sp_p) / max(0.5, 1.0 - p_h), -0.50, 0.50))
            clean_ctl = [x["q_j"] for x in ctl_q_map.get((d, ex), []) if not x["insurer_risk"]]
            risky_ctl = [x["q_j"] for x in ctl_q_map.get((d, ex), []) if x["insurer_risk"]]
            clean_all = main_peers + clean_ctl
            use_all = clean_all if clean_all else risky_ctl
            q_val = float(median(use_all)) if use_all else None
            hi_rel = [
                float(pr["D_yi"]) / (float(pr["S_prev_yi"]) * float(pr["a_t"]) if pr["is_split"] else float(pr["S_prev_yi"]))
                for pr in by_idx.get(ex, [])
                if pit_info[pr["code"]]["w_prior"] >= 0.20
                and (float(pr["S_prev_yi"]) * float(pr["a_t"]) if pr["is_split"] else float(pr["S_prev_yi"])) > 0
            ]
            whole_surge = bool(
                q_val is not None and hi_rel and abs(q_val) >= 0.025
                and (q_val * float(median(hi_rel))) > 0 and abs(float(median(hi_rel))) >= 0.025
            )
            q_by_idx[ex] = (q_val, len(use_all), whole_surge)
            if clean_all:
                style_q[INDEX_STYLE_MAP.get(ex, "broad")].extend(clean_all)

            for pr in by_idx.get(ex, []):
                if pit_info[pr["code"]]["w_prior"] >= 0.20:
                    total_etf_days_hi += 1
                    if len(main_peers) > 0:
                        ctl_cov_before += 1
                    if len(main_peers) >= 2:
                        ctl_multi_before += 1
                    if q_val is not None:
                        ctl_cov_after += 1
                    if len(clean_all) >= 2:
                        ctl_multi_after += 1

        style_base = {k: float(median(v)) if v else None for k, v in style_q.items()}

        # 构建 inv_map & 日标尺（严格使用前日滞后库存 H_{t-1} = H_t - dH_t，与生产 src/analyzer.py 一致）
        wmap = wcap_by_date.get(d, {})
        inv_map = {}
        for r in day_rows:
            c = r["code"]
            wr = wmap.get(c, {})
            s_prev = float(r["S_prev_yi"]) if _is_finite(r["S_prev_yi"]) else 0.0
            sp_adj = s_prev * float(r["a_t"]) if (r["is_split"] and s_prev > 0) else s_prev
            h_est = float(wr.get("H_yi") or 0.0) if _is_finite(wr.get("H_yi")) else 0.0
            dh_v = float(wr.get("dH_yi") or 0.0) if _is_finite(wr.get("dH_yi")) else 0.0
            h_prev = max(0.0, h_est - dh_v)
            inv_map[c] = {
                "w_prior": pit_info[c]["w_prior"],
                "_p_prev_for_ctl": _clamp(h_prev / sp_adj, 0.0, 1.0) if sp_adj > 0 else pit_info[c]["w_prior"],
                "_center_dF_raw": float(wr.get("dF_yi") or 0.0),
            }

        A = sum(float(r["aum_prev_yi"]) for r in day_rows if _is_finite(r["aum_prev_yi"]) and float(r["aum_prev_yi"]) > 0)
        F_c = sum(v["_center_dF_raw"] for v in inv_map.values())
        F_lo = float(lo9_s.get(d, F_c))
        F_hi = float(hi9_s.get(d, F_c))
        b_s = 0.0065
        b_m = 0.40 * b_s
        n_h = len(hist_r)
        w_ad = min(0.25, max(0.0, (n_h - 20) / 160.0))
        if n_h >= 20 and A > 500:
            r120 = np.array(hist_r[-120:])
            med_r = float(np.median(r120))
            mad_r = float(np.median(np.abs(r120 - med_r)))
            q_m = _clamp(med_r, 0.5 * b_m, 1.5 * b_m)
            q_s = _clamp(med_r + 2.0 * 1.4826 * mad_r, 0.5 * b_s, 1.5 * b_s)
        else:
            q_m, q_s = b_m, b_s
        T_m = max(12.0, A * ((1.0 - w_ad) * b_m + w_ad * q_m)) if A > 500 else 18.0
        T_s = max(30.0, A * max(1.85 * (T_m / max(A, 1.0)), (1.0 - w_ad) * b_s + w_ad * q_s)) if A > 500 else 45.0
        if A > 500:
            hist_r.append(abs(F_c) / A)

        core_rows = [r for r in day_rows if r["code"] in huijin_core]
        core_F = sum(inv_map[r["code"]]["_center_dF_raw"] for r in core_rows)
        core_sync_buy = sum(1 for r in core_rows if inv_map[r["code"]]["_center_dF_raw"] >= 1.0 or (r.get("_F_yi") or 0.0) >= 2.0)
        rolling_F.append(F_c)
        rolling_core_F.append(core_F)
        core_cum5 = sum(x for x in rolling_core_F[-5:] if x is not None)

        # 计算当日核心真实效率 E_core（仅作 <0.15 散户混战底线否决阀）
        real_core = [r for r in core_rows if int(r["amount_est"]) == 0 and _is_finite(r["amount"]) and float(r["amount"]) > 0 and _is_finite(r["F_yi"])]
        E_core = (
            sum(abs(float(r["F_yi"])) * 1e8 for r in real_core) / sum(float(r["amount"]) for r in real_core)
            if real_core
            else None
        )

        # Layer 1 verdict
        if F_c >= T_s and F_lo >= 0.65 * T_m:
            v_code = "STRONG_BUY"
        elif F_c <= -T_s and F_hi <= -0.65 * T_m:
            v_code = "STRONG_SELL"
        elif F_c >= T_m and F_lo > 0:
            v_code = "MODERATE_BUY"
        elif F_c <= -T_m and F_hi < 0:
            v_code = "MODERATE_SELL"
        elif (F_lo < 0 < F_hi) and abs(F_c) >= T_m:
            v_code = "UNCERTAIN"
        else:
            v_code = "QUIET"

        active_off = resolve_active_official_events(d, dates_sorted, date_to_idx, policy_events, window_trading_days=5)
        r_ff = compute_untruncated_control_residual(
            day_rows=day_rows, inv_map=inv_map, q_by_idx=q_by_idx, style_base_by_style=style_base
        )
        hs300_bf_d = bm_feat.get(("000300", d), {"pos_prev": 0.5, "ret": 0.0})
        hs_pos60 = round(hs300_bf_d["pos_prev"] * 100.0, 1)
        hs_pct = float(hs300_bf_d.get("ret", 0.0)) * 100.0
        clean_q_map = {k: v[0] for k, v in q_by_idx.items()}
        nc_cands = detect_new_channel_candidates(
            day_rows=day_rows,
            pit_info=pit_info,
            etf_map=etf_meta,
            active_official_events=active_off,
            core_F_yi=core_F,
            core_cum5_yi=core_cum5,
            core_sync_buy=core_sync_buy,
            T_s=T_s,
            hs300_pos60_prev=hs_pos60,
            clean_q_by_idx=clean_q_map,
        )
        direct_cap = any(pit_info[r["code"]]["anchor_status"] == "STRUCT_ONLY" for r in day_rows)
        named_ages = [pit_info[r["code"]]["named_age_days"] for r in day_rows if pit_info[r["code"]]["named_age_days"] is not None]
        named_age_avg = round(sum(named_ages) / len(named_ages)) if named_ages else None

        dl = evaluate_direction_layer(
            trade_date=d,
            data_stage="VERIFIED",
            verdict_code=v_code,
            F_center_raw=F_c,
            F_min_raw=F_lo,
            F_max_raw=F_hi,
            T_m=T_m,
            T_s=T_s,
            core_rows=core_rows,
            inv_map=inv_map,
            r_ff_info=r_ff,
            E_core=E_core,
            active_official_events=active_off,
            new_channel_candidates=nc_cands,
            rolling_history=rolling_F,
            direct_cap_active=direct_cap,
            named_anchor_age_days=named_age_avg,
            hs300_pos60_prev=hs_pos60,
            hs300_pct=hs_pct,
        )
        tier_counts[dl["evidence_tier"]] += 1

        if nc_cands:
            nc_days_total += 1
            per_k = _find_period(d)
            for nc in nc_cands:
                per_code_share = nc["est_new_channel_yi"] / max(1, len(nc["codes"]))
                for c_hit in nc["codes"]:
                    if per_k:
                        nc_by_period_code[(per_k, c_hit)] += per_code_share
                    if c_hit == "588000":
                        nc_588000_yi += per_code_share
                    if c_hit in {"563360", "159352", "159361", "159338", "512050"} and "2025-11-01" <= d <= "2025-12-31":
                        nc_a500_25_yi += per_code_share
                    if "2022-07-01" <= d <= "2022-12-31":
                        nc_2022h2_yi += per_code_share

        if d in ce_dates_target:
            ce_day_reports.append(
                {
                    "date": d,
                    "pool_F_yi": round(sum(float(r["F_yi"]) for r in day_rows if _is_finite(r["F_yi"])), 1),
                    "nt_F_yi": round(F_c, 1),
                    "L1_verdict": v_code,
                    "L2_evidence_tier": dl["evidence_tier"],
                    "L2_direction": dl["direction_code"],
                    "r_ff_pct": r_ff.get("r_ff_pct"),
                    "E_core_pct": round(E_core * 100.0, 1) if E_core is not None else None,
                    "official_cnt": len(active_off),
                    "nc_est_yi": dl["new_channel_est_yi"],
                    "conflicts": dl["conflict_reasons"],
                }
            )

    # 汇总新通道候选在 <5% 真实首次/低基数区间 vs 零实名反例上的命中统计
    snap_map = {(c, s["report_date"]): s for c, lst in named_snaps.items() for s in lst}
    nc_hit_true_entry_yi = 0.0
    nc_hit_low_base_yi = 0.0
    nc_hit_zero_both_yi = 0.0
    for (per_k, c_hit), val_yi in nc_by_period_code.items():
        r0, r1 = per_k.split("->")
        s0, s1 = snap_map.get((c_hit, r0)), snap_map.get((c_hit, r1))
        if not s0 or not s1:
            continue
        if (not s0["has_match_ab"]) and s1["has_match_ab"]:
            nc_hit_true_entry_yi += val_yi
        elif s0["has_match_ab"] and s1["has_match_ab"] and s0["r_ab"] < 0.05:
            nc_hit_low_base_yi += val_yi
        elif (not s0["has_match_ab"]) and (not s1["has_match_ab"]):
            nc_hit_zero_both_yi += val_yi

    return {
        "control_pool_rows": int(len(ctl_df)) if ctl_df is not None else 0,
        "ctl_coverage_before_pct": round(ctl_cov_before / max(1, total_etf_days_hi) * 100.0, 1),
        "ctl_coverage_after_pct": round(ctl_cov_after / max(1, total_etf_days_hi) * 100.0, 1),
        "ctl_multi_peer_before_pct": round(ctl_multi_before / max(1, total_etf_days_hi) * 100.0, 1),
        "ctl_multi_peer_after_pct": round(ctl_multi_after / max(1, total_etf_days_hi) * 100.0, 1),
        "evidence_tier_days": dict(tier_counts),
        "new_channel_summary": {
            "triggered_days": nc_days_total,
            "captured_first_entry_h0_0_yi": round(nc_hit_true_entry_yi, 1),
            "captured_low_base_lt5_yi": round(nc_hit_low_base_yi, 1),
            "fp_zero_both_yi": round(nc_hit_zero_both_yi, 1),
            "fp_2022H2_yi": round(nc_2022h2_yi, 1),
            "fp_A500_25NovDec_yi": round(nc_a500_25_yi, 1),
            "fp_588000_5y_yi": round(nc_588000_yi, 1),
        },
        "counterexample_days": ce_day_reports,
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

    print("\n=== MANDATORY 5-SLICE AUDIT (ALL 203 ETF-PERIODS, PRIMARY=SHARE MAE 亿份, RMB=PROXY) ===")
    for km in ("M0_v311", "M4_inv_recon", "V4_LOCKED", "V4_LOCKED_wcap"):
        print(f"-- {km} --")
        print(pd.DataFrame(eval_res["five_slice_audit"][km]).to_string(index=False))
        print("   Unconditional eval:", json.dumps(eval_res["unconditional_eval"][km], ensure_ascii=False))
        print("   Counterexamples:", json.dumps(eval_res["counterexample_audit"][km], ensure_ascii=False))

    print("\n=== PERIOD-BY-PERIOD AGGREGATE PROXY-RMB ERROR (亿元): M0_v311 vs M2 vs M4 vs M5_gpt vs V4_LOCKED vs V4_LOCKED_wcap ===")
    key_models = ["M0_v311", "M2_inv_base", "M4_inv_recon", "M5_gpt", "M5_eff_sym_pos", "V4_LOCKED_no_ctl", "V4_LOCKED", "V4_LOCKED_wcap"]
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

    print("\n=== EXPERIMENT 5: v4.1 LAYER 2 DIRECTION ENGINE + CONTROL POOL + <5% NEW CHANNEL ABLATION ===")
    v41_res = run_v41_layer2_ablation(data, sim_res)
    print("Control coverage before vs after curated pool:", f"{v41_res['ctl_coverage_before_pct']}% -> {v41_res['ctl_coverage_after_pct']}%")
    print("Evidence tier distribution:", json.dumps(v41_res["evidence_tier_days"], ensure_ascii=False))
    print("New channel <5% summary:", json.dumps(v41_res["new_channel_summary"], ensure_ascii=False))
    print(pd.DataFrame(v41_res["counterexample_days"]).to_string(index=False))

    # Persist artifacts
    pd.DataFrame(feat_res["paired_table"]).to_csv(OUT_DIR / "paired_features_5y.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(feat_res["paired_table_full_5y"]).to_csv(OUT_DIR / "paired_features_full_5y.csv", index=False, encoding="utf-8-sig")
    sum_df.to_csv(OUT_DIR / "model_ablation_5y.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(pb_rows).to_csv(OUT_DIR / "period_breakdown_5y.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(sm_res["famous_dates_bs006"]).to_csv(OUT_DIR / "famous_dates_5y.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(sm_res["group_2026_11_27"]).to_csv(OUT_DIR / "group_2026_11_27.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(eval_res["five_slice_audit"]["V4_LOCKED_wcap"]).to_csv(OUT_DIR / "five_slice_v41.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(v41_res["counterexample_days"]).to_csv(OUT_DIR / "v41_counterexample_days.csv", index=False, encoding="utf-8-sig")
    with (OUT_DIR / "eval_summary_5y.json").open("w", encoding="utf-8") as f:
        json.dump(
            {
                "splits_log": data["splits_log"],
                "feature_tests": feat_res,
                "model_summary": eval_res["model_summary"],
                "period_breakdown": eval_res["period_breakdown"],
                "five_slice_audit": eval_res["five_slice_audit"],
                "unconditional_eval": eval_res["unconditional_eval"],
                "counterexample_audit": eval_res["counterexample_audit"],
                "invariant_audit": eval_res["invariant_audit"],
                "state_machine": sm_res,
                "v41_layer2_ablation": v41_res,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print(f"\nAll 5-year backtest artifacts saved to: {OUT_DIR}")


if __name__ == "__main__":
    main()
