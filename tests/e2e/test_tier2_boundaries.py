"""Tier 2 E2E Tests: Boundary Values, Error Handling & Edge Cases across all 10 Feature Areas."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.alert_dialog import _render_alert_html
from src.analyzer import (
    NationalTeamAnalyzer,
    evaluate_v4_lamp5_counter_cyclical,
    init_cold_start_inventory,
)
from src.config import load_watchlist
from src.db import Database
from src.direction_engine import WaveRegimeTracker, evaluate_direction_layer
from tests.e2e.cdp_client import EdgeCDPClient
from tests.e2e.conftest import FULL_HISTORY_DB_PATH, _copy_sqlite_ro

RAW_ENUM_PATTERN = re.compile(
    r"\b("
    r"STRONG_BUY|MODERATE_BUY|STRONG_SELL|MODERATE_SELL|WAVE_PULLBACK|ISOLATED_FLOW|"
    r"HIGH_EVIDENCE_CORE|PRELIM_WATCH|SHARES_PARTIAL|STRUCT_ONLY|STRUCT_BOUND_INIT|"
    r"B_CANDIDATE|FEEDER_QUARTERLY"
    r")\b"
)


def _seed_minimal_verified_day(db: Database, dates: list[str], flow_per_etf_yi: float) -> None:
    cfg = load_watchlist()
    etfs = cfg["etfs"]
    bm_rows = []
    for d in dates:
        for bm in cfg["benchmarks"]:
            bm_rows.append(
                {
                    "trade_date": d,
                    "code": bm["code"],
                    "name": bm["name"],
                    "close": 3800.0,
                    "pct_chg": 0.0,
                    "amount": 1e11,
                }
            )
    db.upsert_benchmark_rows(bm_rows)

    etf_rows = []
    for idx, d in enumerate(dates):
        for e in etfs:
            base_sh = 100e8
            delta = (flow_per_etf_yi / 4.0) * 1e8 if idx == len(dates) - 1 else 0.0
            sh_now = base_sh + delta
            etf_rows.append(
                {
                    "trade_date": d,
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "close": 4.0,
                    "pct_chg": 0.0,
                    "amount": 25e8,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.0,
                    "total_shares": sh_now,
                    "share_delta": delta if idx > 0 else 0.0,
                    "net_flow_yi": (delta * 4.0 / 1e8) if idx > 0 else 0.0,
                }
            )
    db.upsert_etf_daily_rows(etf_rows)
    db.replace_holdings_raw_snapshots(
        [
            {
                "code": "510300",
                "etf_name": "华泰柏瑞沪深300ETF",
                "report_date": "2024-06-30",
                "holder_rank": 1,
                "holder_name": "中央汇金投资有限责任公司",
                "holder_type": "机构",
                "hold_shares": 80e8,
                "hold_ratio": 80.0,
                "entity_tier": "A_HUIJIN",
                "entity_label": "中央汇金投资",
                "published_at": "2024-08-31",
                "source": "test_seed",
            }
        ]
    )


def _step_tracker(
    tracker: WaveRegimeTracker,
    *,
    trade_date: str,
    data_stage: str,
    F_center_raw: float | None,
    F_min_raw: float | None,
    F_max_raw: float | None,
    T_m: float,
    T_s: float,
    r_ff_yi: float | None,
    verdict_code: str = "QUIET",
    core_rows: list[dict[str, Any]] | None = None,
    rolling_history: list[float | None] | None = None,
) -> dict[str, Any]:
    snap = tracker.snapshot_for_day(
        trade_date,
        F_center_raw=F_center_raw,
        T_m=T_m,
        T_s=T_s,
        F_min_raw=F_min_raw,
        F_max_raw=F_max_raw,
        r_ff_yi=r_ff_yi,
    )
    rff_info = (
        {
            "available": True,
            "r_ff_yi": r_ff_yi,
            "r_ff_pct": round(float(r_ff_yi) / 100.0, 2),
            "n_indices": 3,
            "whole_index_surge": False,
        }
        if (data_stage == "VERIFIED" and r_ff_yi is not None)
        else {"available": False, "r_ff_yi": None, "r_ff_pct": None, "n_indices": 0, "whole_index_surge": False}
    )
    norm_core_rows = [
        {"_F_yi": float(c.get("net_flow_yi", 0.0)), **c} if "_F_yi" not in c else c
        for c in (core_rows or [])
    ]
    inv_map = {
        c["code"]: {"_center_dF_raw": float(c.get("_F_yi", 0.0))}
        for c in norm_core_rows
    }
    dl = evaluate_direction_layer(
        trade_date=trade_date,
        data_stage=data_stage,
        verdict_code=verdict_code,
        F_center_raw=F_center_raw,
        F_min_raw=F_min_raw,
        F_max_raw=F_max_raw,
        T_m=T_m,
        T_s=T_s,
        core_rows=norm_core_rows,
        inv_map=inv_map,
        r_ff_info=rff_info,
        E_core=0.40,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=rolling_history or [F_center_raw],
        direct_cap_active=False,
        named_anchor_age_days=30,
        wave_context=snap,
    )
    tracker.commit_day(
        trade_date=trade_date,
        data_stage=data_stage,
        F_center_raw=F_center_raw,
        T_m=T_m,
        T_s=T_s,
        final_direction=dl["direction_code"],
        wave_regime=dl["wave_regime"],
        F_min_raw=F_min_raw,
        F_max_raw=F_max_raw,
        r_ff_yi=r_ff_yi,
        conflict_reasons=dl.get("conflict_reasons"),
        core_sync=dl.get("core_sync"),
    )
    return dl


# ==============================================================================
# F1: 方向判断与反向波段边界 (5 tests)
# ==============================================================================


def test_t2_f1_01_wave_tracker_single_day_warmup_bounds() -> None:
    tracker = WaveRegimeTracker()
    dl = _step_tracker(
        tracker,
        trade_date="2026-01-05",
        data_stage="VERIFIED",
        F_center_raw=50.0,
        F_min_raw=40.0,
        F_max_raw=60.0,
        T_m=40.0,
        T_s=100.0,
        r_ff_yi=20.0,
        verdict_code="MODERATE_BUY",
    )
    wr = dl["wave_regime"]
    assert wr["regime_code"] == "NEUTRAL"
    assert wr["window_5"]["status"] in ("WARMUP", "PARTIAL_WINDOW", "NEUTRAL")


def test_t2_f1_02_prelim_unverified_day_leaves_wave_uncommitted() -> None:
    tracker = WaveRegimeTracker()
    dl = _step_tracker(
        tracker,
        trade_date="2026-01-05",
        data_stage="MARKET_PRELIM",
        F_center_raw=None,
        F_min_raw=None,
        F_max_raw=None,
        T_m=40.0,
        T_s=100.0,
        r_ff_yi=None,
        verdict_code="MARKET_PRELIM",
    )
    wr = dl["wave_regime"]
    assert wr["regime_code"] == "NEUTRAL"
    assert tracker.active_wave_dir == 0


@pytest.mark.e2e_m1_gate
def test_t2_f1_03_opposite_sign_positive_flow_during_sell_wave_never_emits_sell() -> None:
    tracker = WaveRegimeTracker()
    sell_core = [
        {"code": f"51030{i}", "group_id": "HS300" if i < 3 else "ZZ1000", "net_flow_yi": -15.0, "eff_ratio": 0.45}
        for i in range(6)
    ]
    for d in ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]:
        _step_tracker(
            tracker,
            trade_date=d,
            data_stage="VERIFIED",
            F_center_raw=-80.0,
            F_min_raw=-95.0,
            F_max_raw=-65.0,
            T_m=40.0,
            T_s=100.0,
            r_ff_yi=-60.0,
            verdict_code="MODERATE_SELL",
            core_rows=sell_core,
        )
    # Day 6: mild positive inflow (+20亿 < T_m=40亿) while active_wave_dir == -1
    buy_core = [
        {"code": f"51030{i}", "group_id": "HS300" if i < 2 else "ZZ1000", "net_flow_yi": 5.0, "eff_ratio": 0.4}
        for i in range(4)
    ]
    dl = _step_tracker(
        tracker,
        trade_date="2026-01-12",
        data_stage="VERIFIED",
        F_center_raw=20.0,
        F_min_raw=10.0,
        F_max_raw=30.0,
        T_m=40.0,
        T_s=100.0,
        r_ff_yi=15.0,
        verdict_code="QUIET",
        core_rows=buy_core,
        rolling_history=[-80.0] * 5 + [20.0],
    )
    assert dl["direction_code"] not in ("STRONG_SELL", "MODERATE_SELL"), (
        f"Positive flow day inside SELL_WAVE emitted {dl['direction_code']}"
    )


def test_t2_f1_04_small_cross_zero_day_not_misclassified_as_conflict() -> None:
    dl = evaluate_direction_layer(
        trade_date="2026-01-12",
        data_stage="VERIFIED",
        verdict_code="QUIET",
        F_center_raw=0.5,
        F_min_raw=-3.0,
        F_max_raw=2.5,
        T_m=40.0,
        T_s=100.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": True, "r_ff_yi": 0.5, "r_ff_pct": 0.01, "n_indices": 2, "whole_index_surge": False},
        E_core=0.35,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[0.5],
        direct_cap_active=False,
        named_anchor_age_days=30,
    )
    assert dl["direction_code"] not in ("CONFLICT", "UNCERTAIN")


def test_t2_f1_05_uncertain_verdict_caps_confidence_and_conflicts() -> None:
    dl = evaluate_direction_layer(
        trade_date="2026-01-12",
        data_stage="VERIFIED",
        verdict_code="UNCERTAIN",
        F_center_raw=5.0,
        F_min_raw=-30.0,
        F_max_raw=40.0,
        T_m=40.0,
        T_s=100.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": True, "r_ff_yi": 5.0, "r_ff_pct": 0.05, "n_indices": 2, "whole_index_surge": False},
        E_core=0.35,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[5.0],
        direct_cap_active=False,
        named_anchor_age_days=30,
    )
    assert dl["direction_code"] == "UNCERTAIN"
    assert dl["evidence_tier"] == "CONFLICT"


# ==============================================================================
# F2: 对照池与超额残差边界 (5 tests)
# ==============================================================================


def test_t2_f2_01_missing_control_pool_graceful_fallback_no_crash(tmp_path: Path) -> None:
    db = Database(tmp_path / "no_ctl.db")
    _seed_minimal_verified_day(db, ["2025-01-06", "2025-01-07", "2025-01-08"], flow_per_etf_yi=1.0)
    n = NationalTeamAnalyzer(db).recompute_all()
    assert n == 3
    lg = db.get_daily_log("2025-01-08")
    assert lg is not None
    assert lg["data_stage"] == "VERIFIED"


def test_t2_f2_02_insurer_risk_control_etf_deprioritized_when_clean_peers_exist(tmp_path: Path) -> None:
    db = Database(tmp_path / "insurer_ctl.db")
    _seed_minimal_verified_day(db, ["2025-01-06", "2025-01-07", "2025-01-08"], flow_per_etf_yi=0.0)
    # Clean peer 159330 shows 0% flow, insurer_risk peer 159300 shows -8% redemption spike
    ctl_rows = []
    for idx, d in enumerate(["2025-01-06", "2025-01-07", "2025-01-08"]):
        ctl_rows.append(
            {
                "trade_date": d,
                "code": "159330",
                "name": "东财沪深300ETF",
                "exchange": "SZ",
                "group_id": "HS300",
                "exact_index": "000300",
                "nav": 4.0,
                "total_shares": 25e8,
            }
        )
        ctl_rows.append(
            {
                "trade_date": d,
                "code": "159300",
                "name": "富国沪深300ETF",
                "exchange": "SZ",
                "group_id": "HS300",
                "exact_index": "000300",
                "nav": 4.0,
                "total_shares": 25e8 if idx < 2 else 23e8,
            }
        )
    db.upsert_control_etf_daily(ctl_rows)
    NationalTeamAnalyzer(db).recompute_all()
    lg = db.get_daily_log("2025-01-08")
    assert lg is not None
    rff = (lg.get("meta") or {}).get("r_ff_yi")
    assert rff is not None and abs(float(rff)) < 10.0


@pytest.mark.e2e_m1_gate
def test_t2_f2_03_tiny_aum_control_etf_cannot_override_large_liquid_peer(tmp_path: Path) -> None:
    db = Database(tmp_path / "tiny_aum_ctl.db")
    cfg = load_watchlist()
    hs300_etfs = [e for e in cfg["etfs"] if e["exact_index"] == "000300"]
    dates = ["2025-01-06", "2025-01-07", "2025-01-08"]
    db.upsert_benchmark_rows(
        [{"trade_date": d, "code": "000300", "name": "沪深300", "close": 3800.0, "pct_chg": 0.0, "amount": 1e11} for d in dates]
    )
    etf_rows = []
    for idx, d in enumerate(dates):
        for e in hs300_etfs:
            # 30% named anchor => 70% free-float; -3% retail redemption = -2.1% total shares (true R_ff ~ 0)
            sh = 100e8 if idx < 2 else 97.9e8
            delta = 0.0 if idx < 2 else -2.1e8
            etf_rows.append(
                {
                    "trade_date": d,
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "close": 4.0,
                    "pct_chg": 0.0,
                    "amount": 25e8,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.0,
                    "total_shares": sh,
                    "share_delta": delta,
                    "net_flow_yi": delta * 4.0 / 1e8,
                }
            )
    db.upsert_etf_daily_rows(etf_rows)
    db.replace_holdings_raw_snapshots(
        [
            {
                "code": e["code"],
                "etf_name": e["name"],
                "report_date": "2024-06-30",
                "holder_rank": 1,
                "holder_name": "中央汇金投资有限责任公司",
                "holder_type": "机构",
                "hold_shares": 30e8,
                "hold_ratio": 30.0,
                "entity_tier": "A_HUIJIN",
                "entity_label": "中央汇金投资",
                "published_at": "2024-08-31",
                "source": "test_seed",
            }
            for e in hs300_etfs
        ]
    )

    # Large peer 159330 has 100亿 AUM and -3% flow; two tiny clean peers (2.0亿 AUM >= 1.5亿 floor) have 0% flow
    ctl_rows = []
    for idx, d in enumerate(dates):
        ctl_rows.append(
            {
                "trade_date": d,
                "code": "159330",
                "name": "东财沪深300ETF",
                "exchange": "SZ",
                "group_id": "HS300",
                "exact_index": "000300",
                "nav": 4.0,
                "total_shares": 25e8 if idx < 2 else 24.25e8,
            }
        )
        for tc in ("515390", "515310"):
            ctl_rows.append(
                {
                    "trade_date": d,
                    "code": tc,
                    "name": f"小微{tc}",
                    "exchange": "SH",
                    "group_id": "HS300",
                    "exact_index": "000300",
                    "nav": 1.0,
                    "total_shares": 2.0e8,
                }
            )
    db.upsert_control_etf_daily(ctl_rows)
    NationalTeamAnalyzer(db).recompute_all()
    lg = db.get_daily_log("2025-01-08")
    assert lg is not None
    rff = (lg.get("meta") or {}).get("r_ff_yi")
    assert rff is not None and abs(float(rff)) < 20.0, f"Tiny AUM peers overrode liquid peer: r_ff_yi={rff}"


def test_t2_f2_04_extreme_control_peer_flow_clamped_safely(tmp_path: Path) -> None:
    db = Database(tmp_path / "clamp_ctl.db")
    _seed_minimal_verified_day(db, ["2025-01-06", "2025-01-07", "2025-01-08"], flow_per_etf_yi=0.0)
    # Peer triples in 1 day (+200%), must be clamped to +/-10%
    ctl_rows = []
    for idx, d in enumerate(["2025-01-06", "2025-01-07", "2025-01-08"]):
        ctl_rows.append(
            {
                "trade_date": d,
                "code": "159330",
                "name": "东财沪深300ETF",
                "exchange": "SZ",
                "group_id": "HS300",
                "exact_index": "000300",
                "nav": 4.0,
                "total_shares": 10e8 if idx < 2 else 30e8,
            }
        )
    db.upsert_control_etf_daily(ctl_rows)
    NationalTeamAnalyzer(db).recompute_all()
    lg = db.get_daily_log("2025-01-08")
    assert lg is not None
    r_pct = (lg.get("meta") or {}).get("r_ff_pct")
    assert r_pct is not None and abs(float(r_pct)) <= 12.0


def test_t2_f2_05_sse_composite_and_soe_force_flow_scope_all(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    r = httpx.get(f"{base}/api/dashboard?benchmark=000001&flow_scope=GROUP", timeout=5.0)
    assert r.status_code == 200
    assert r.json()["flow_scope"] == "ALL"


# ==============================================================================
# F3: 冲突/狂热日库存隔离与回放边界 (5 tests)
# ==============================================================================


def test_t2_f3_01_conservation_bounds_on_split_adjusted_days(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    with db.connect() as conn:
        split_rows = conn.execute(
            """
            SELECT i.trade_date, i.code, i.h_low_yi, i.h_est_yi, i.h_high_yi, d.total_shares
            FROM etf_inventory_daily i
            JOIN etf_daily d ON d.trade_date = i.trade_date AND d.code = i.code
            WHERE d.flow_status IN ('split', 'split_adjusted')
            """
        ).fetchall()
    for r in split_rows:
        s_yi = float(r["total_shares"]) / 1e8
        assert 0.0 - 1e-4 <= r["h_low_yi"] <= r["h_est_yi"] + 1e-4 <= r["h_high_yi"] + 2e-4 <= s_yi + 1e-3


def test_t2_f3_02_missing_total_shares_skips_inventory_gracefully(tmp_path: Path) -> None:
    db = Database(tmp_path / "null_shares.db")
    _seed_minimal_verified_day(db, ["2025-01-06", "2025-01-07"], flow_per_etf_yi=0.0)
    with db.connect() as conn:
        conn.execute("UPDATE etf_daily SET total_shares = NULL, share_delta = NULL, net_flow_yi = NULL WHERE trade_date = '2025-01-07'")
    n = NationalTeamAnalyzer(db).recompute_all()
    assert n == 2
    lg = db.get_daily_log("2025-01-07")
    assert lg is not None
    assert lg["data_stage"] == "MARKET_PRELIM"


@pytest.mark.e2e_m1_gate
def test_t2_f3_03_frenzy_surge_day_does_not_halve_q_ctl_into_phantom_inventory(tmp_path: Path) -> None:
    """Synthetic 924-like retail surge day followed by normal unwind must not fabricate NT phantom sell."""
    db = Database(tmp_path / "surge_inv.db")
    cfg = load_watchlist()
    pre_dates = [f"2024-09-{d:02d}" for d in range(10, 20)]
    dates = pre_dates + ["2024-09-26", "2024-09-27", "2024-09-30", "2024-10-08", "2024-10-09", "2024-10-10"]
    bm_rows = []
    for i, d in enumerate(dates):
        close = 3200.0 + i * 20.0
        pct = 0.5
        if d == "2024-09-30":
            close = 4000.0
            pct = 8.0
        elif d == "2024-10-08":
            close = 4200.0
            pct = 5.0
        elif d in ("2024-10-09", "2024-10-10"):
            close = 4050.0
            pct = -3.0
        for bm in cfg["benchmarks"]:
            bm_rows.append({"trade_date": d, "code": bm["code"], "name": bm["name"], "close": close, "pct_chg": pct, "amount": 1e11})
    db.upsert_benchmark_rows(bm_rows)

    # Core ETFs surge +12% on 09-30 and +12% on 10-08 while control peers surge +30%, then retail unwinds -5%
    etf_rows = []
    ctl_rows = []
    mults = [1.0] * len(pre_dates) + [1.0, 1.0, 1.12, 1.2544, 1.19, 1.13]
    ctl_mults = [1.0] * len(pre_dates) + [1.0, 1.0, 1.30, 1.69, 1.60, 1.52]
    for idx, d in enumerate(dates):
        m = mults[idx]
        pm = mults[idx - 1] if idx > 0 else 1.0
        cm = ctl_mults[idx]
        is_surge = d in ("2024-09-30", "2024-10-08")
        for e in cfg["etfs"]:
            sh_now = 100e8 * m
            delta = 100e8 * (m - pm) if idx > 0 else 0.0
            etf_rows.append(
                {
                    "trade_date": d,
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "close": 4.0,
                    "pct_chg": 5.0 if is_surge else 0.0,
                    "amount": 500e8 if is_surge else 20e8,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.0,
                    "total_shares": sh_now,
                    "share_delta": delta,
                    "net_flow_yi": delta * 4.0 / 1e8,
                }
            )
        for c_e in cfg["control_etfs"]:
            if not c_e.get("insurer_risk"):
                ctl_rows.append(
                    {
                        "trade_date": d,
                        "code": c_e["code"],
                        "name": c_e["name"],
                        "exchange": c_e["exchange"],
                        "group_id": c_e["group"],
                        "exact_index": c_e["exact_index"],
                        "nav": 4.0,
                        "total_shares": 25e8 * cm,
                    }
                )
    db.upsert_etf_daily_rows(etf_rows)
    db.upsert_control_etf_daily(ctl_rows)
    db.replace_holdings_raw_snapshots(
        [
            {
                "code": e["code"],
                "etf_name": e["name"],
                "report_date": "2024-06-30",
                "holder_rank": 1,
                "holder_name": "中央汇金投资有限责任公司",
                "holder_type": "机构",
                "hold_shares": 40e8,
                "hold_ratio": 40.0,
                "entity_tier": "A_HUIJIN",
                "entity_label": "中央汇金投资",
                "published_at": "2024-08-31",
                "source": "test_seed",
            }
            for e in cfg["etfs"]
        ]
    )
    NationalTeamAnalyzer(db).recompute_all()

    inv_before = db.get_inventory_by_date("2024-09-27")
    inv_after = db.get_inventory_by_date("2024-10-08")
    h_before = sum(v["h_est_yi"] for v in inv_before.values())
    h_after = sum(v["h_est_yi"] for v in inv_after.values())
    assert (h_after - h_before) < 50.0, f"Phantom inventory gained during surge: {h_after - h_before:.1f}亿份"
    for d_unw in ("2024-10-09", "2024-10-10"):
        lg_unw = db.get_daily_log(d_unw)
        assert lg_unw is not None
        assert lg_unw["verdict_code"] not in ("STRONG_SELL", "MODERATE_SELL"), (
            f"Frenzy unwind {d_unw} emitted phantom {lg_unw['verdict_code']}"
        )


def test_t2_f3_04_cold_start_broken_anchor_caps_inventory_by_cyrjg() -> None:
    res = init_cold_start_inventory(
        S_start_yi=100.0,
        r_named=0.80,
        direct_inst_shares=35e8,
        wide_inst_shares=40e8,
        struct_total_shares_yi=100.0,
        inst_includes_internal=0,
        reconciled_ok=1,
        is_exact_named_date=False,
    )
    assert res["r_0"] <= 0.35 + 1e-6
    assert 0.0 <= res["L_0"] <= res["H_0"] <= res["U_0"] <= 100.0


def test_t2_f3_05_inventory_revision_tracked_separately_from_daily_flow(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    with db.connect() as conn:
        rev_rows = conn.execute(
            "SELECT * FROM etf_inventory_daily WHERE ABS(COALESCE(inventory_revision_yi, 0)) >= 0.1 LIMIT 10"
        ).fetchall()
    for r in rev_rows:
        assert r["nt_dF_yi"] is not None
        assert r["h_low_yi"] <= r["h_est_yi"] <= r["h_high_yi"]


# ==============================================================================
# F4: 波段防抖与证据门控边界 (5 tests)
# ==============================================================================


def test_t2_f4_01_sparse_gap_over_25_days_resets_wave_tracker() -> None:
    tracker = WaveRegimeTracker()
    buy_core = [
        {"code": f"51030{i}", "group_id": "HS300" if i < 3 else "ZZ1000", "net_flow_yi": 15.0, "eff_ratio": 0.45}
        for i in range(6)
    ]
    for d in ("2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07", "2025-01-08"):
        _step_tracker(
            tracker,
            trade_date=d,
            data_stage="VERIFIED",
            F_center_raw=80.0,
            F_min_raw=70.0,
            F_max_raw=90.0,
            T_m=40.0,
            T_s=100.0,
            r_ff_yi=60.0,
            verdict_code="MODERATE_BUY",
            core_rows=buy_core,
        )
    assert tracker.active_wave_dir == 1
    assert len(tracker.slot_history) == 5

    # Jump >25 calendar days forward
    snap = tracker.snapshot_for_day("2025-02-10", F_center_raw=0.0, T_m=40.0, T_s=100.0)
    assert tracker.regime_code == "NEUTRAL"
    assert len(tracker.slot_history) == 0
    assert snap["active_wave_dir_prev"] == 0


def test_t2_f4_02_non_etf_announcement_does_not_trigger_official_confirmed(tmp_path: Path) -> None:
    db = Database(tmp_path / "non_etf_ann.db")
    _seed_minimal_verified_day(db, ["2026-01-09", "2026-01-12"], flow_per_etf_yi=2.0)
    db.upsert_announcements(
        [
            {
                "ann_id": "non_etf_stock_only",
                "publish_date": "2026-01-12",
                "title": "某央企增持上市公司股票",
                "org_name": "某央企",
                "matched_keyword": "增持",
                "event_category": "主体股权事件",
                "source": "cninfo",
                "asset_scope": "个股",
                "action": "增持",
                "stage": "已执行",
                "target_indices": [],
                "is_executed_etf": False,
                "url": "",
            }
        ]
    )
    NationalTeamAnalyzer(db).recompute_all()
    lg = db.get_daily_log("2026-01-12")
    assert lg is not None
    assert (lg.get("meta") or {}).get("evidence_tier") != "OFFICIAL_CONFIRMED"


def test_t2_f4_03_partial_window_missing_days_never_borrows_older_dates() -> None:
    tracker = WaveRegimeTracker()
    buy_core = [
        {"code": f"51030{i}", "group_id": "HS300" if i < 3 else "ZZ1000", "net_flow_yi": 15.0, "eff_ratio": 0.45}
        for i in range(5)
    ]
    last_dl: dict[str, Any] = {}
    for d, st in [
        ("2026-01-05", "VERIFIED"),
        ("2026-01-06", "VERIFIED"),
        ("2026-01-07", "SHARES_PARTIAL"),
        ("2026-01-08", "VERIFIED"),
        ("2026-01-09", "VERIFIED"),
    ]:
        last_dl = _step_tracker(
            tracker,
            trade_date=d,
            data_stage=st,
            F_center_raw=90.0 if st == "VERIFIED" else None,
            F_min_raw=80.0 if st == "VERIFIED" else None,
            F_max_raw=100.0 if st == "VERIFIED" else None,
            T_m=40.0,
            T_s=100.0,
            r_ff_yi=70.0 if st == "VERIFIED" else None,
            verdict_code="MODERATE_BUY" if st == "VERIFIED" else "SHARES_PARTIAL",
            core_rows=buy_core if st == "VERIFIED" else [],
        )
    w5 = last_dl["wave_regime"]["window_5"]
    assert w5["valid_days"] == 4
    assert w5["status"] == "PARTIAL_WINDOW"


@pytest.mark.e2e_m1_gate
def test_t2_f4_04_single_day_impulse_without_followup_does_not_whipsaw_wave() -> None:
    tracker = WaveRegimeTracker()
    buy_core = [
        {"code": f"51030{i}", "group_id": "HS300" if i < 3 else "ZZ1000", "net_flow_yi": 15.0, "eff_ratio": 0.45}
        for i in range(6)
    ]
    days = [
        ("2026-01-05", 200.0, "STRONG_BUY"),
        ("2026-01-06", 10.0, "QUIET"),
        ("2026-01-07", 10.0, "QUIET"),
        ("2026-01-08", 10.0, "QUIET"),
        ("2026-01-09", 30.0, "QUIET"),
        ("2026-01-12", -10.0, "QUIET"),
        ("2026-01-13", -10.0, "QUIET"),
    ]
    transitions = []
    for d, flow, vc in days:
        dl = _step_tracker(
            tracker,
            trade_date=d,
            data_stage="VERIFIED",
            F_center_raw=flow,
            F_min_raw=flow * 0.9,
            F_max_raw=flow * 1.1,
            T_m=40.0,
            T_s=100.0,
            r_ff_yi=flow * 0.8,
            verdict_code=vc,
            core_rows=buy_core if flow > 0 else [],
        )
        wr = dl["wave_regime"]
        transitions.append((d, wr.get("wave_transition"), wr.get("regime_code")))
    entered_09 = transitions[4][2] == "BUY_WAVE"
    exited_within_2d = transitions[5][2] == "NEUTRAL" or transitions[6][2] == "NEUTRAL"
    assert not (entered_09 and exited_within_2d), f"Weak-tail spike caused immediate 2-day wave whipsaw: {transitions}"


@pytest.mark.e2e_m1_gate
def test_t2_f4_05_negative_rff_cum_blocks_high_evidence_core_buy() -> None:
    tracker = WaveRegimeTracker()
    buy_core = [
        {"code": f"51030{i}", "group_id": "HS300" if i < 2 else "ZZ1000", "net_flow_yi": 20.0, "eff_ratio": 0.45}
        for i in range(5)
    ]
    for d in ("2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"):
        _step_tracker(
            tracker,
            trade_date=d,
            data_stage="VERIFIED",
            F_center_raw=75.0,
            F_min_raw=65.0,
            F_max_raw=85.0,
            T_m=40.0,
            T_s=100.0,
            r_ff_yi=-10.0,
            verdict_code="MODERATE_BUY",
            core_rows=buy_core,
        )
    dl = _step_tracker(
        tracker,
        trade_date="2026-01-09",
        data_stage="VERIFIED",
        F_center_raw=75.0,
        F_min_raw=65.0,
        F_max_raw=85.0,
        T_m=40.0,
        T_s=100.0,
        r_ff_yi=5.0,
        verdict_code="MODERATE_BUY",
        core_rows=buy_core,
        rolling_history=[75.0] * 5,
    )
    assert dl["wave_regime"]["window_5"]["rff_cum_yi"] < 0
    assert dl["evidence_tier"] != "HIGH_EVIDENCE_CORE", (
        f"Negative rff_cum={dl['wave_regime']['window_5']['rff_cum_yi']} emitted {dl['evidence_tier']} ({dl['direction_code']})"
    )


# ==============================================================================
# F5: 数据源/公告与五维信号边界 (5 tests)
# ==============================================================================


def test_t2_f5_01_lamp5_boundary_pos60_thresholds() -> None:
    l_low = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=40.0, market_pct=0.0, F_hat_yi=20.0, T_m=15.0, data_stage="VERIFIED"
    )
    assert l_low["state"] == "buy"
    l_mid = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=41.0, market_pct=0.0, F_hat_yi=20.0, T_m=15.0, data_stage="VERIFIED"
    )
    assert l_mid["state"] == "neutral"
    l_high = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=75.0, market_pct=0.0, F_hat_yi=-20.0, T_m=15.0, data_stage="VERIFIED"
    )
    assert l_high["state"] == "sell"
    l_ext = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=85.0, market_pct=0.0, F_hat_yi=20.0, T_m=15.0, data_stage="VERIFIED"
    )
    assert l_ext["state"] == "neutral"


@pytest.mark.e2e_m1_gate
def test_t2_f5_02_lamp5_blocks_contradictory_high_low_labels() -> None:
    l_sell_low_pos = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=22.0, market_pct=0.85, F_hat_yi=-25.0, T_m=15.0, data_stage="VERIFIED"
    )
    assert "高位逢高降温" not in l_sell_low_pos["value_text"], l_sell_low_pos["value_text"]

    l_buy_high_pos = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=92.0, market_pct=-0.50, F_hat_yi=25.0, T_m=15.0, data_stage="VERIFIED"
    )
    assert "低位逆势托盘" not in l_buy_high_pos["value_text"], l_buy_high_pos["value_text"]


def test_t2_f5_03_market_prelim_unverified_gating_on_missing_shares(tmp_path: Path) -> None:
    db = Database(tmp_path / "prelim.db")
    _seed_minimal_verified_day(db, ["2025-01-06"], flow_per_etf_yi=0.0)
    with db.connect() as conn:
        conn.execute("UPDATE etf_daily SET total_shares = NULL, share_delta = NULL, net_flow_yi = NULL")
    NationalTeamAnalyzer(db).recompute_all()
    lg = db.get_daily_log("2025-01-06")
    assert lg is not None
    assert lg["data_stage"] == "MARKET_PRELIM"
    assert "待份额" in lg["verdict_label"]


@pytest.mark.e2e_full_history
def test_t2_f5_04_pit_and_halt_split_hygiene_full_history(tmp_path: Path) -> None:
    if not FULL_HISTORY_DB_PATH.exists():
        pytest.skip("Optional full history DB not present")
    copy_path = tmp_path / "ro_full.db"
    _copy_sqlite_ro(FULL_HISTORY_DB_PATH, copy_path)
    db = Database(copy_path)
    with db.connect() as conn:
        leaked_raw = conn.execute(
            """
            SELECT COUNT(*) FROM etf_holdings_raw
            WHERE (report_date LIKE '%-06-30' AND substr(published_at, 6, 2) = '07')
               OR (report_date LIKE '%-12-31' AND substr(published_at, 6, 2) = '01')
            """
        ).fetchone()[0]
        dirty_halt = conn.execute(
            """
            SELECT COUNT(*) FROM etf_aux_events
            WHERE event_type = 'HALT_SPLIT'
              AND (title LIKE '%估值调整%' OR title LIKE '%估值方法%' OR title LIKE '%停牌证券%' OR title LIKE '%停牌股票%')
            """
        ).fetchone()[0]
    assert leaked_raw == 0
    assert dirty_halt == 0


def test_t2_f5_05_out_of_pool_radar_strictly_truncated_by_as_of_date(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    d = httpx.get(f"{base}/api/dashboard?trade_date=2023-10-23", timeout=5.0).json()
    assert d["as_of_date"] == "2023-10-23"
    assert all(pt["trade_date"] <= "2023-10-23" for pt in d["trend"])
    assert all(a["publish_date"] <= "2023-10-23" for a in d["recent_announcements"])
    radar = d.get("out_of_pool_radar") or {}
    if radar.get("trade_date"):
        assert radar["trade_date"] <= "2023-10-23"


# ==============================================================================
# F6: 核心 API 边界与错误码矩阵 (6 tests)
# ==============================================================================


def test_t2_f6_01_empty_db_all_get_endpoints_return_200(e2e_empty_server: dict[str, Any]) -> None:
    base = e2e_empty_server["base_url"]
    for ep in (
        "/",
        "/api/status",
        "/api/dashboard",
        "/api/logs",
        "/api/holdings",
        "/api/announcements",
        "/api/settings",
        "/api/notifications",
        "/api/logs/export?fmt=csv",
        "/api/logs/export?fmt=markdown",
    ):
        r = httpx.get(f"{base}{ep}", timeout=5.0)
        assert r.status_code == 200, f"{ep} returned {r.status_code}"
    assert httpx.get(f"{base}/api/status", timeout=5.0).json()["total_logs"] == 0
    assert httpx.get(f"{base}/api/logs", timeout=5.0).json()["total"] == 0


def test_t2_f6_02_404_on_missing_log_detail_and_note(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    r1 = httpx.get(f"{base}/api/logs/1990-01-01", timeout=5.0)
    r2 = httpx.put(f"{base}/api/logs/1990-01-01/note", json={"user_note": "x"}, timeout=5.0)
    assert r1.status_code == 404
    assert r2.status_code == 404


def test_t2_f6_03_422_validation_matrix_settings_and_queries(e2e_mutating_server: dict[str, Any]) -> None:
    base = e2e_mutating_server["base_url"]
    bad_gets = [
        "/api/dashboard?days=4",
        "/api/dashboard?days=1301",
        "/api/logs?limit=0",
        "/api/logs?limit=1501",
        "/api/logs?offset=-1",
        "/api/announcements?limit=0",
        "/api/announcements?limit=201",
    ]
    for path in bad_gets:
        assert httpx.get(f"{base}{path}", timeout=5.0).status_code == 422, f"{path} did not 422"

    bad_settings = [
        {"scale_bs_pct": 0.20},
        {"scale_bs_pct": 1.20},
        {"alert_flow_yi": 5.0},
        {"backfill_days": 10},
        {"server_port": 80},
        {"auto_schedule_time": "25:99"},
        {"personal_wechat_provider": "qq"},
        {"feishu_webhook": "ftp://invalid.local/hook"},
        {"custom_webhook_url": "javascript:alert(1)"},
    ]
    for payload in bad_settings:
        r = httpx.put(f"{base}/api/settings", json=payload, timeout=5.0)
        assert r.status_code == 422, f"Settings {payload} returned {r.status_code}"

    r_bad_ch = httpx.post(f"{base}/api/settings/test-notify", json={"channel": "sms"}, timeout=5.0)
    assert r_bad_ch.status_code == 422


def test_t2_f6_04_409_conflict_lock_blocks_scale_mutation_allows_non_scale(e2e_mutating_server: dict[str, Any]) -> None:
    base = e2e_mutating_server["base_url"]
    db: Database = e2e_mutating_server["db"]
    assert db.acquire_sync_lease("other-worker", ttl_seconds=60)
    try:
        r_scale = httpx.put(f"{base}/api/settings", json={"scale_bs_pct": 0.70}, timeout=5.0)
        assert r_scale.status_code == 409
        assert db.get_settings()["scale_bs_pct"] == pytest.approx(0.65)

        r_non_scale = httpx.put(f"{base}/api/settings", json={"notify_daily_summary": True}, timeout=5.0)
        assert r_non_scale.status_code == 200
        assert r_non_scale.json()["settings"]["notify_daily_summary"] is True
    finally:
        db.release_sync_lease("other-worker")


def test_t2_f6_05_csv_formula_injection_sanitization_vs_negative_floats(e2e_mutating_server: dict[str, Any]) -> None:
    base = e2e_mutating_server["base_url"]
    r_note = httpx.put(
        f"{base}/api/logs/2024-10-08/note",
        json={"user_note": "=SUM(A1)", "user_tags": "+cmd|/C"},
        timeout=5.0,
    )
    assert r_note.status_code == 200

    r_csv = httpx.get(f"{base}/api/logs/export?fmt=csv&only_with_note=true", timeout=5.0)
    assert r_csv.status_code == 200
    assert r_csv.content.startswith(b"\xef\xbb\xbf")
    text = r_csv.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert len(rows) == 2
    assert len(rows[0]) == 21
    assert rows[1][-1] == "'=SUM(A1)"
    assert rows[1][-2] == "'+cmd|/C"
    # Numeric column (total_net_flow_yi or nt_est_mid_yi) must remain numeric without leading quote if negative
    for col_idx in (13, 14, 15, 16):
        val = rows[1][col_idx]
        if val:
            assert not val.startswith("'"), f"Numeric column {col_idx} was improperly quote-escaped: {val}"
            float(val)


def test_t2_f6_06_test_notify_400_missing_webhook_and_unknown_trade_date(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    r_tn = httpx.post(
        f"{base}/api/settings/test-notify",
        json={"channel": "feishu", "settings_override": {"feishu_webhook": ""}},
        timeout=5.0,
    )
    assert r_tn.status_code == 400
    assert r_tn.json()["ok"] is False

    r_dash_missing = httpx.get(f"{base}/api/dashboard?trade_date=1999-01-01", timeout=5.0)
    assert r_dash_missing.status_code == 200
    assert r_dash_missing.json()["latest"] is None

    r_bm_unk = httpx.get(f"{base}/api/dashboard?benchmark=999999", timeout=5.0)
    assert r_bm_unk.status_code == 200
    assert r_bm_unk.json()["benchmark_selected"]["code"] == "000300"


# ==============================================================================
# F7: 概览页边界交互 (5 tests, Browser)
# ==============================================================================


@pytest.mark.e2e_browser
def test_t2_f7_01_overview_historical_date_jump_updates_hero_and_cutoffs(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#overview-date-select option').length >= 35")
    e2e_browser.select("#overview-date-select", "2025-04-07")
    e2e_browser.wait_for("document.querySelector('#hero-date-tag').innerText.includes('2025-04-07')")
    assert "2025-04-07" in e2e_browser.text("#hero-date-tag")
    assert e2e_browser.eval("document.querySelector('#overview-date-select').value") == "2025-04-07"
    assert e2e_browser.text("#metric-nt-range") not in ("", "--")
    assert e2e_browser.text("#metric-pool-flow") not in ("", "--")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t2_f7_02_overview_000001_disables_group_scope_button(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.select("#trend-benchmark-select", "000001")
    e2e_browser.wait_for("document.querySelector('#btn-scope-group').disabled === true")
    assert e2e_browser.eval("document.querySelector('#btn-scope-all').classList.contains('active')") is True
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t2_f7_03_overview_empty_db_renders_initial_backfill_message(
    e2e_empty_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_empty_server["base_url"])
    e2e_browser.wait_for("document.querySelector('#hero-verdict-pill').innerText.includes('首次数据回填中')")
    assert e2e_browser.text("#nav-log-count") == "0"
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t2_f7_04_overview_radar_card_conditional_visibility(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    assert e2e_browser.is_visible("#out-of-pool-radar-card")
    # Jump back to 2023-10-23 (before any out-of-pool radar event in fixture)
    e2e_browser.select("#overview-date-select", "2023-10-23")
    e2e_browser.wait_for("document.querySelector('#hero-date-tag').innerText.includes('2023-10-23')")
    assert not e2e_browser.is_visible("#out-of-pool-radar-card")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t2_f7_05_overview_small_cross_zero_nt_interval_not_labeled_mixed(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    db: Database = e2e_mutating_server["db"]
    verified = [lg["trade_date"] for lg in db.get_daily_logs(limit=60) if lg["data_stage"] == "VERIFIED"]
    assert len(verified) >= 3
    d_narrow, d_mixed = verified[1], verified[2]
    with db.connect() as conn:
        conn.execute(
            "UPDATE daily_logs SET verdict_code='QUIET', nt_est_low_yi=-3.0, nt_est_mid_yi=NULL, nt_est_high_yi=2.0 WHERE trade_date=?",
            (d_narrow,),
        )
        conn.execute(
            "UPDATE daily_logs SET verdict_code='QUIET', nt_est_low_yi=-15.0, nt_est_mid_yi=NULL, nt_est_high_yi=12.0 WHERE trade_date=?",
            (d_mixed,),
        )

    e2e_browser.goto(e2e_mutating_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#overview-date-select option').length >= 35")

    e2e_browser.select("#overview-date-select", d_narrow)
    e2e_browser.wait_for(f"document.querySelector('#hero-date-tag').innerText.includes('{d_narrow}')")
    narrow_txt = e2e_browser.text("#metric-nt-range")
    assert "窄幅" in narrow_txt and "分歧" not in narrow_txt, f"Small cross-zero labeled mixed: {narrow_txt}"

    e2e_browser.select("#overview-date-select", d_mixed)
    e2e_browser.wait_for(f"document.querySelector('#hero-date-tag').innerText.includes('{d_mixed}')")
    mixed_txt = e2e_browser.text("#metric-nt-range")
    assert "分歧" in mixed_txt, f"Large cross-zero not labeled mixed: {mixed_txt}"
    e2e_browser.assert_no_errors()


# ==============================================================================
# F8: 日志/持仓/设置边界交互 (5 tests, Browser)
# ==============================================================================


@pytest.mark.e2e_browser
def test_t2_f8_01_journal_empty_search_renders_empty_state_and_recovers(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 30")

    e2e_browser.fill("#journal-keyword", "NONEXISTENT_XYZ_999")
    e2e_browser.wait_for("document.querySelector('#journal-list .empty-state') !== null")
    e2e_browser.fill("#journal-keyword", "")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 30")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t2_f8_02_journal_clear_note_deletes_note_badge(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_mutating_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 30")

    e2e_browser.click("#journal-list .journal-card[data-date='2025-04-07']")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    e2e_browser.fill("#drawer-note-input", "临时笔记")
    e2e_browser.click("#btn-save-note")
    e2e_browser.wait_for("document.querySelector('#journal-list .journal-card[data-date=\"2025-04-07\"] .j-note-preview') !== null")

    # Now clear note & tags
    e2e_browser.fill("#drawer-note-input", "")
    e2e_browser.fill("#drawer-tags-input", "")
    e2e_browser.click("#btn-save-note")
    e2e_browser.wait_for("document.querySelector('#journal-list .journal-card[data-date=\"2025-04-07\"] .j-note-preview') === null")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t2_f8_03_settings_auto_calibrate_toggle_controls_inputs(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")

    assert e2e_browser.eval("document.querySelector('#set-alert-flow').disabled") is True
    e2e_browser.click("#set-auto-calibrate")
    assert e2e_browser.eval("document.querySelector('#set-alert-flow').disabled") is False
    assert e2e_browser.eval("document.querySelector('#set-scale-bs-tabs .seg-btn').disabled") is True
    e2e_browser.click("#set-auto-calibrate")
    assert e2e_browser.eval("document.querySelector('#set-alert-flow').disabled") is True
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t2_f8_04_settings_409_and_400_surface_toast_without_crash(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    db: Database = e2e_mutating_server["db"]
    e2e_browser.goto(e2e_mutating_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")

    # 1. Test empty feishu webhook -> 400 error surfaced in toast
    e2e_browser.click("[data-test-channel='feishu']")
    e2e_browser.wait_for("!document.querySelector('#app-toast').classList.contains('hidden')")
    assert "失败" in e2e_browser.text("#app-toast")

    # 2. Hold sync lease -> change scale_bs_pct -> save -> 409 surfaced in toast
    assert db.acquire_sync_lease("other-worker", ttl_seconds=60)
    try:
        e2e_browser.click("#set-scale-bs-tabs .seg-btn[data-bs='0.70']")
        e2e_browser.click("#btn-save-settings")
        e2e_browser.wait_for("document.querySelector('#app-toast').innerText.includes('保存设置失败')")
        assert db.get_settings()["scale_bs_pct"] == pytest.approx(0.65)
    finally:
        db.release_sync_lease("other-worker")
    e2e_browser.assert_no_errors(ignore_http_statuses={400, 409})


@pytest.mark.e2e_browser
def test_t2_f8_05_holdings_empty_db_hides_candidate_and_feeder_cards(
    e2e_empty_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_empty_server["base_url"])
    e2e_browser.wait_for("document.querySelector('#hero-verdict-pill').innerText.includes('首次数据回填中')")
    e2e_browser.click(".nav-item[data-view='holdings']")
    e2e_browser.wait_for("document.querySelectorAll('#holdings-table-body tr').length === 31")
    assert not e2e_browser.is_visible("#candidate-holdings-card")
    assert not e2e_browser.is_visible("#feeder-quarterly-card")
    e2e_browser.assert_no_errors()


# ==============================================================================
# F9: 文案与 HTML 转义边界 (5 tests)
# ==============================================================================


def test_t2_f9_01_alert_html_xss_escaping_script_and_img_tags() -> None:
    html_doc = _render_alert_html(
        {
            "title": "<script>alert(1)</script>",
            "body": '<img src=x onerror="alert(2)">',
            "verdict_code": "CONFLICT",
            "verdict_label": "<b>冲突</b>",
            "trade_date": "2024-10-08",
            "group_blocks": [
                {
                    "group_name": "<svg onload=alert(3)>",
                    "net_flow_yi": 50.0,
                    "nt_est_low_yi": 10.0,
                    "nt_est_mid_yi": 20.0,
                    "nt_est_high_yi": 30.0,
                }
            ],
        }
    )
    assert "<script>alert(1)</script>" not in html_doc
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_doc
    assert "<img src=x" not in html_doc
    assert "<svg onload" not in html_doc
    assert "#D97706" in html_doc


def test_t2_f9_02_alert_html_missing_nt_fields_renders_pending_fallback() -> None:
    html_doc = _render_alert_html(
        {
            "title": "盘面初判提醒",
            "body": "等待份额披露",
            "verdict_code": "PRELIM_RESCUE",
            "verdict_label": "盘面疑似护盘 · 待份额",
            "trade_date": "2026-11-30",
            "total_net_flow_yi": 0.0,
            "nt_est_low_yi": None,
            "nt_est_mid_yi": None,
            "nt_est_high_yi": None,
            "confidence": None,
        }
    )
    assert "待份额披露" in html_doc


def test_t2_f9_03_csv_and_markdown_export_empty_filter_safe(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    r_csv = httpx.get(f"{base}/api/logs/export?fmt=csv&keyword=NO_SUCH_KEYWORD_999", timeout=5.0)
    assert r_csv.status_code == 200
    assert r_csv.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(r_csv.content.decode("utf-8-sig"))))
    assert len(rows) == 1
    assert len(rows[0]) == 21

    r_md = httpx.get(f"{base}/api/logs/export?fmt=markdown&keyword=NO_SUCH_KEYWORD_999", timeout=5.0)
    assert r_md.status_code == 200
    assert "> 导出条数：0 条" in r_md.text


@pytest.mark.e2e_m2_gate
def test_t2_f9_04_m2_copy_no_jargon_in_exported_csv_and_md(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    r_csv = httpx.get(f"{base}/api/logs/export?fmt=csv", timeout=5.0)
    header = r_csv.content.decode("utf-8-sig").splitlines()[0]
    assert "异常信号强度" not in header
    assert "信号强度" in header

    r_md = httpx.get(f"{base}/api/logs/export?fmt=markdown", timeout=5.0)
    assert "v4.3" not in r_md.text


@pytest.mark.e2e_m2_gate
@pytest.mark.e2e_browser
def test_t2_f9_05_m2_copy_drawer_and_alert_html_clean_chinese(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 10")
    e2e_browser.click("#journal-list .journal-card[data-date='2025-04-07']")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    drawer_txt = e2e_browser.text("#log-drawer")
    assert not RAW_ENUM_PATTERN.findall(drawer_txt)
    assert "绝不" not in drawer_txt and "永不" not in drawer_txt

    alert_html = _render_alert_html(
        {
            "title": "疑似国家队强力入场",
            "body": "沪深300等宽基放量净申购，汇金官方增持已确认。",
            "verdict_code": "STRONG_BUY",
            "verdict_label": "疑似国家队强力入场/护盘",
            "trade_date": "2025-04-07",
            "total_net_flow_yi": 650.0,
            "nt_est_low_yi": 400.0,
            "nt_est_mid_yi": 459.1,
            "nt_est_high_yi": 520.0,
            "confidence": 88.0,
            "group_blocks": [
                {
                    "group_name": "沪深300",
                    "net_flow_yi": 420.0,
                    "nt_est_low_yi": 300.0,
                    "nt_est_mid_yi": 340.0,
                    "nt_est_high_yi": 380.0,
                }
            ],
        }
    )
    alert_no_style = re.sub(r"<style[^>]*>.*?</style>", " ", alert_html, flags=re.S | re.I)
    alert_text = re.sub(r"<[^>]+>", " ", alert_no_style)
    assert "信号强度" in alert_text
    assert "异常信号强度" not in alert_text and "异动共振强度" not in alert_text
    assert not RAW_ENUM_PATTERN.findall(alert_text)
    for tok in ("①", "②", "③", "Layer 1", "Layer 2", "R_ff", "cyrjg", "gmbd", "K/C", "H_t [L ~ U]", "V4_LOCKED"):
        assert tok not in alert_text, f"Alert HTML leaked jargon token {tok}"
    assert "绝不" not in alert_text and "永不" not in alert_text


# ==============================================================================
# F10: 运维/路由/分页边界 (5 tests)
# ==============================================================================


def test_t2_f10_01_static_404_on_missing_file(e2e_readonly_server: dict[str, Any]) -> None:
    r = httpx.get(f"{e2e_readonly_server['base_url']}/static/does_not_exist_123.js", timeout=5.0)
    assert r.status_code == 404


def test_t2_f10_02_malformed_json_body_returns_422(e2e_mutating_server: dict[str, Any]) -> None:
    base = e2e_mutating_server["base_url"]
    r1 = httpx.post(
        f"{base}/api/sync",
        content=b"{malformed",
        headers={"Content-Type": "application/json"},
        timeout=5.0,
    )
    assert r1.status_code == 422
    r2 = httpx.put(
        f"{base}/api/logs/2025-04-07/note",
        content=b"{malformed",
        headers={"Content-Type": "application/json"},
        timeout=5.0,
    )
    assert r2.status_code == 422


def test_t2_f10_03_settings_extra_unknown_keys_ignored_cleanly(e2e_mutating_server: dict[str, Any]) -> None:
    base = e2e_mutating_server["base_url"]
    r = httpx.put(
        f"{base}/api/settings",
        json={"unknown_extra_field": 999, "notify_daily_summary": True},
        timeout=5.0,
    )
    assert r.status_code == 200
    assert r.json()["settings"]["notify_daily_summary"] is True


@pytest.mark.e2e_browser
@pytest.mark.e2e_full_history
def test_t2_f10_04_journal_load_more_pagination_full_history(
    e2e_full_history_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_full_history_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length === 100")
    assert e2e_browser.is_visible("#btn-journal-load-more")
    e2e_browser.click("#btn-journal-load-more")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length === 200")
    e2e_browser.assert_no_errors()


def test_t2_f10_05_unknown_verdict_filter_returns_empty_200(e2e_readonly_server: dict[str, Any]) -> None:
    r = httpx.get(f"{e2e_readonly_server['base_url']}/api/logs?verdict=UNKNOWN_XYZ", timeout=5.0)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 0
    assert body["items"] == []
