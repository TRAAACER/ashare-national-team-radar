"""Tier 1 E2E Tests: Core Feature Baseline across all 10 Feature Areas (F1-F10)."""

from __future__ import annotations

import csv
import io
import re
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.alert_dialog import _render_alert_html
from src.analyzer import NationalTeamAnalyzer, compute_v4_nt_confidence
from src.config import ROOT_DIR, load_watchlist
from src.db import Database
from src.direction_engine import WaveRegimeTracker, evaluate_direction_layer
from tests.e2e.cdp_client import EdgeCDPClient, find_node_executable

RAW_ENUM_PATTERN = re.compile(
    r"\b("
    r"STRONG_BUY|MODERATE_BUY|STRONG_SELL|MODERATE_SELL|WAVE_PULLBACK|ISOLATED_FLOW|"
    r"HIGH_EVIDENCE_CORE|PRELIM_WATCH|SHARES_PARTIAL|STRUCT_ONLY|STRUCT_BOUND_INIT|"
    r"B_CANDIDATE|FEEDER_QUARTERLY"
    r")\b"
)

JARGON_TOKENS = (
    "①",
    "②",
    "③",
    "Layer 1",
    "Layer 2",
    "V4_LOCKED",
    "R_ff",
    "cyrjg",
    "gmbd",
    "K/C",
    "K_c/C",
    "H_t [L ~ U]",
    "np-cnotice",
    "m_buy",
    "m_sell",
)


def _extract_pos60(value_text: str) -> float | None:
    m = re.search(r"60日分位\s*(\d+(?:\.\d+)?)%", value_text or "")
    return float(m.group(1)) if m else None


# ==============================================================================
# F1: 方向判断与反向波段一致性 (5 tests)
# ==============================================================================


def test_t1_f1_01_verdict_and_tri_speed_schema_present(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    logs = db.get_daily_logs(limit=200)
    verified = [lg for lg in logs if lg["data_stage"] == "VERIFIED"]
    assert len(verified) >= 30
    for lg in verified:
        assert lg.get("verdict_code")
        assert lg.get("verdict_label")
        meta = lg.get("meta") or {}
        wr = meta.get("wave_regime") or {}
        assert wr.get("regime_code") in ("BUY_WAVE", "SELL_WAVE", "NEUTRAL")
        assert isinstance(wr.get("window_5"), dict)
        assert isinstance(wr.get("window_10"), dict)
        assert isinstance(wr.get("daily_event"), dict)


@pytest.mark.e2e_m1_gate
def test_t1_f1_02_directional_verdicts_match_flow_sign_on_fixture(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    logs = [lg for lg in db.get_daily_logs(limit=500) if lg["data_stage"] == "VERIFIED"]
    for lg in logs:
        tot = lg.get("total_net_flow_yi")
        low = lg.get("nt_est_low_yi")
        mid = lg.get("nt_est_mid_yi")
        high = lg.get("nt_est_high_yi")
        rff = (lg.get("meta") or {}).get("r_ff_yi")
        vc = lg.get("verdict_code")
        if None in (tot, low, mid, high, rff):
            continue
        if tot < -10.0 and mid < -5.0 and high < 0.0 and rff < -5.0:
            assert vc not in ("STRONG_BUY", "MODERATE_BUY"), f"{lg['trade_date']} negative day emitted {vc}"
        if tot > 10.0 and mid > 5.0 and low > 0.0 and rff > 5.0:
            assert vc not in ("STRONG_SELL", "MODERATE_SELL"), f"{lg['trade_date']} positive day emitted {vc}"

    # Also verify opposite-sign weak negative day inside an active BUY_WAVE cannot emit BUY
    tracker = WaveRegimeTracker()
    buy_core = [
        {"code": f"51030{i}", "group_id": "HS300" if i < 3 else "ZZ1000", "_F_yi": 20.0, "eff_ratio": 0.45}
        for i in range(6)
    ]
    inv_buy = {c["code"]: {"_center_dF_raw": 20.0} for c in buy_core}
    for d in ("2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"):
        sn = tracker.snapshot_for_day(
            d, F_center_raw=80.0, T_m=40.0, T_s=100.0, F_min_raw=70.0, F_max_raw=90.0, r_ff_yi=60.0
        )
        dl = evaluate_direction_layer(
            trade_date=d,
            data_stage="VERIFIED",
            verdict_code="MODERATE_BUY",
            F_center_raw=80.0,
            F_min_raw=70.0,
            F_max_raw=90.0,
            T_m=40.0,
            T_s=100.0,
            core_rows=buy_core,
            inv_map=inv_buy,
            r_ff_info={"available": True, "r_ff_yi": 60.0, "r_ff_pct": 0.5, "n_indices": 3, "whole_index_surge": False},
            E_core=0.40,
            active_official_events=[],
            new_channel_candidates=[],
            rolling_history=[80.0],
            direct_cap_active=False,
            named_anchor_age_days=30,
            wave_context=sn,
        )
        tracker.commit_day(
            trade_date=d,
            data_stage="VERIFIED",
            F_center_raw=80.0,
            T_m=40.0,
            T_s=100.0,
            final_direction=dl["direction_code"],
            wave_regime=dl["wave_regime"],
            F_min_raw=70.0,
            F_max_raw=90.0,
            r_ff_yi=60.0,
            core_sync=dl.get("core_sync"),
        )
    sell_core = [
        {"code": f"51030{i}", "group_id": "HS300" if i < 2 else "ZZ1000", "_F_yi": -5.0, "eff_ratio": 0.40}
        for i in range(4)
    ]
    inv_sell = {c["code"]: {"_center_dF_raw": -5.0} for c in sell_core}
    sn6 = tracker.snapshot_for_day(
        "2026-01-12", F_center_raw=-20.0, T_m=40.0, T_s=100.0, F_min_raw=-30.0, F_max_raw=-10.0, r_ff_yi=-15.0
    )
    dl6 = evaluate_direction_layer(
        trade_date="2026-01-12",
        data_stage="VERIFIED",
        verdict_code="QUIET",
        F_center_raw=-20.0,
        F_min_raw=-30.0,
        F_max_raw=-10.0,
        T_m=40.0,
        T_s=100.0,
        core_rows=sell_core,
        inv_map=inv_sell,
        r_ff_info={"available": True, "r_ff_yi": -15.0, "r_ff_pct": -0.1, "n_indices": 3, "whole_index_surge": False},
        E_core=0.40,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[80.0] * 5 + [-20.0],
        direct_cap_active=False,
        named_anchor_age_days=30,
        wave_context=sn6,
    )
    assert dl6["direction_code"] not in ("STRONG_BUY", "MODERATE_BUY"), (
        f"Negative flow day inside BUY_WAVE emitted {dl6['direction_code']}"
    )


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t1_f1_03_opposite_sign_days_no_false_buy_full_history(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    db: Database = e2e_full_history_recomputed_server["db"]
    for d in ("2026-11-10", "2026-11-11"):
        lg = db.get_daily_log(d)
        assert lg is not None
        assert lg["verdict_code"] not in ("STRONG_BUY", "MODERATE_BUY"), f"{d} emitted {lg['verdict_code']}"
    for d in ("2024-11-15", "2023-02-09"):
        lg = db.get_daily_log(d)
        assert lg is not None
        assert lg["verdict_code"] not in ("STRONG_SELL", "MODERATE_SELL"), f"{d} emitted {lg['verdict_code']}"


def test_t1_f1_04_neutral_and_uncertain_confidence_caps(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    logs = db.get_daily_logs(limit=200)
    for lg in logs:
        vc = lg.get("verdict_code")
        conf = float(lg.get("nt_confidence") or 0.0)
        if vc == "UNCERTAIN":
            assert conf <= 49.0
        elif vc in ("QUIET", "ISOLATED_FLOW"):
            assert conf <= 45.0


def test_t1_f1_05_tri_speed_windows_preserve_5d_10d_1d_isolation(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    lg = db.get_daily_log("2025-04-08")
    assert lg is not None
    wr = (lg.get("meta") or {}).get("wave_regime") or {}
    w5 = wr.get("window_5") or {}
    w10 = wr.get("window_10") or {}
    de = wr.get("daily_event") or {}
    assert 1 <= int(w5.get("valid_days") or 0) <= 5
    assert 1 <= int(w10.get("valid_days") or 0) <= 10
    assert "multiple_ts" in de


# ==============================================================================
# F2: 对照池与超额残差抗稀释 (5 tests)
# ==============================================================================


def test_t1_f2_01_control_pool_and_rff_populated(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    stats = db.get_control_pool_coverage_stats()
    assert stats["control_rows"] > 100
    assert stats["control_days"] >= 35
    lg = db.get_daily_log("2025-04-07")
    assert lg is not None
    meta = lg.get("meta") or {}
    assert meta.get("r_ff_yi") is not None
    assert meta.get("r_ff_pct") is not None


@pytest.mark.e2e_m1_gate
def test_t1_f2_02_zombie_zero_flow_peers_do_not_dilute_q_ctl(tmp_path: Path) -> None:
    """Synthetic opaque-box check: 1 large liquid control ETF (-5% redemption) + 2 tiny zombie 0%-flow ETFs."""
    db_path = tmp_path / "zombie_ctl.db"
    db = Database(db_path)
    cfg = load_watchlist()
    hs300_etfs = [e for e in cfg["etfs"] if e["exact_index"] == "000300"]

    dates = [f"2025-01-{i:02d}" for i in range(6, 11)]
    bm_rows = [
        {"trade_date": d, "code": "000300", "name": "沪深300", "close": 3800.0, "pct_chg": 0.0, "amount": 1e11}
        for d in dates
    ]
    db.upsert_benchmark_rows(bm_rows)

    etf_rows = []
    for idx, d in enumerate(dates):
        for e in hs300_etfs:
            # 30% named anchor => 70% free-float; -5% retail redemption = -3.5% total shares (true R_ff ~ 0)
            sh = 100e8 if idx < 4 else 96.5e8
            delta = 0.0 if idx < 4 else -3.5e8
            etf_rows.append(
                {
                    "trade_date": d,
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "close": 4.0,
                    "pct_chg": 0.0,
                    "amount": 20e8,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.0,
                    "total_shares": sh,
                    "share_delta": delta,
                    "net_flow_yi": delta * 4.0 / 1e8,
                }
            )
    db.upsert_etf_daily_rows(etf_rows)

    # Control pool: 1 active liquid peer (100亿 AUM, -5% flow) + 2 tiny clean zombie peers (2.0亿 AUM >= 1.5亿 floor, 0% flow)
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
                "total_shares": 25e8 if idx < 4 else 23.75e8,  # 100亿 -> 95亿 (-5%)
            }
        )
        for zc in ("515390", "515310"):
            ctl_rows.append(
                {
                    "trade_date": d,
                    "code": zc,
                    "name": f"僵尸{zc}",
                    "exchange": "SH",
                    "group_id": "HS300",
                    "exact_index": "000300",
                    "nav": 1.0,
                    "total_shares": 2.0e8,  # 2.0亿 AUM zombie (< 5亿 threshold, >= 1.5亿 admission floor)
                }
            )
    db.upsert_control_etf_daily(ctl_rows)
    # Seed 30% named anchors across all HS300 main-pool ETFs so none act as unweighted control peers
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
    NationalTeamAnalyzer(db).recompute_all()

    lg = db.get_daily_log(dates[-1])
    assert lg is not None
    r_ff_yi = (lg.get("meta") or {}).get("r_ff_yi")
    # If zombies diluted q_ctl to 0, r_ff_yi would be -70亿; with liquidity weighting, R_ff stays near 0
    assert r_ff_yi is not None and abs(float(r_ff_yi)) < 25.0, f"Zombie peers diluted R_ff to {r_ff_yi}"


def test_t1_f2_03_rff_available_on_major_fixture_days(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    for d in ("2024-02-06", "2024-09-30", "2024-10-08", "2025-04-07", "2025-04-08"):
        lg = db.get_daily_log(d)
        assert lg is not None
        assert (lg.get("meta") or {}).get("r_ff_yi") is not None


def test_t1_f2_04_rff_sign_matches_rescue_vs_frenzy(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    lg_rescue = db.get_daily_log("2025-04-07")
    lg_frenzy = db.get_daily_log("2024-10-08")
    assert lg_rescue is not None and lg_frenzy is not None
    assert float((lg_rescue.get("meta") or {})["r_ff_yi"]) > 100.0
    assert float((lg_frenzy.get("meta") or {})["r_ff_yi"]) < -50.0


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t1_f2_05_zero_nt_quarter_non_dilution_2022h2_2023q1(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    """Anti-overfitting empirical invariants for F2 control-pool weighting (ALGORITHM_AUDIT_REPORT.md §2.2, §3.3, §4):
    - 2022-12: 2022-12-23 had +83.8亿 broad inflows with 0% flow across 000300 controls (preserved true STRONG_BUY);
      all other days in 12-20..31 stay non-strong, 12-28 stays QUIET, and zero false SELL signals appear.
    - 2023-02: w_zz=0.35 mitigates 02-07 zombie dilution (R_ff magnitude cut ~72%: -45.0 -> -12.6亿), F1 eliminates
      opposite-sign SELL mislabels on 02-09/02-16/02-28, and <=4 genuine broad-outflow STRONG_SELL days remain.
    - 2024-08-05: w_zz=0.35 upper-bound guard prevents 510360's +16.4% outlier spike from hijacking R_ff.
    """
    db: Database = e2e_full_history_recomputed_server["db"]
    w1 = db.get_daily_logs(start_date="2022-12-20", end_date="2022-12-31", limit=20)
    w2 = db.get_daily_logs(start_date="2023-02-01", end_date="2023-02-28", limit=30)

    # 1. 2022-12-20..31: zero false SELL signals; only documented broad-inflow 2022-12-23 may be strong; 12-28 QUIET
    assert w1, "2022-12-20..31 logs missing"
    assert not any(x["verdict_code"] in ("STRONG_SELL", "MODERATE_SELL") for x in w1), (
        f"2022-12 false SELL signals: {[(x['trade_date'], x['verdict_code']) for x in w1 if 'SELL' in x['verdict_code']]}"
    )
    strong_w1 = [x for x in w1 if x["verdict_code"] in ("STRONG_BUY", "STRONG_SELL")]
    assert {x["trade_date"] for x in strong_w1} <= {"2022-12-23"}, (
        f"2022-12 unexpected strong signals outside 2022-12-23: {[x['trade_date'] for x in strong_w1]}"
    )
    lg_dec23 = db.get_daily_log("2022-12-23")
    assert lg_dec23 is not None and lg_dec23["verdict_code"] == "STRONG_BUY"
    assert float(lg_dec23["total_net_flow_yi"]) > 50.0
    assert float((lg_dec23.get("meta") or {}).get("r_ff_yi") or 0.0) > 30.0
    lg_dec28 = db.get_daily_log("2022-12-28")
    assert lg_dec28 is not None and lg_dec28["verdict_code"] == "QUIET"

    # 2. 2023-02-01..28: zombie-dilution mitigation on 02-07 + zero opposite-sign SELL on positive days + bounded STRONG_SELL
    assert w2, "2023-02 logs missing"
    lg_feb07 = db.get_daily_log("2023-02-07")
    assert lg_feb07 is not None
    feb07_meta = lg_feb07.get("meta") or {}
    assert -20.0 <= float(feb07_meta["r_ff_yi"]) < 0.0, f"2023-02-07 r_ff_yi={feb07_meta.get('r_ff_yi')}"
    assert abs(float(feb07_meta["r_ff_pct"])) <= 0.80, f"2023-02-07 r_ff_pct={feb07_meta.get('r_ff_pct')}"
    assert abs(float(lg_feb07["nt_est_mid_yi"])) < 40.0, f"2023-02-07 mid={lg_feb07.get('nt_est_mid_yi')}"
    for d_pos in ("2023-02-09", "2023-02-16", "2023-02-28"):
        lg_p = db.get_daily_log(d_pos)
        assert lg_p is not None and lg_p["verdict_code"] not in ("STRONG_SELL", "MODERATE_SELL"), (
            f"{d_pos} opposite-sign SELL mislabel: {lg_p['verdict_code']}"
        )
    strong_w2 = [x for x in w2 if x["verdict_code"] == "STRONG_SELL"]
    assert len(strong_w2) <= 4, f"2023-02 excessive STRONG_SELL cascade: {[x['trade_date'] for x in strong_w2]}"
    for x in strong_w2:
        rff_x = float((x.get("meta") or {}).get("r_ff_yi") or 0.0)
        assert float(x["total_net_flow_yi"]) < -50.0, f"{x['trade_date']} weak total flow {x['total_net_flow_yi']}"
        assert float(x["nt_est_mid_yi"]) < -20.0, f"{x['trade_date']} weak nt_mid {x['nt_est_mid_yi']}"
        assert rff_x < -10.0, f"{x['trade_date']} weak r_ff {rff_x}"

    # 3. 2024-08-05 upper-bound outlier guard (w_zz=0.35 keeps 3 quiet peers above 1 outlier peer)
    lg_aug05 = db.get_daily_log("2024-08-05")
    assert lg_aug05 is not None
    assert lg_aug05["verdict_code"] == "STRONG_BUY"
    assert float(lg_aug05["nt_est_mid_yi"]) > 50.0
    assert float((lg_aug05.get("meta") or {})["r_ff_yi"]) > 50.0


# ==============================================================================
# F3: 冲突/狂热日库存隔离与回放 (5 tests)
# ==============================================================================


def test_t1_f3_01_inventory_conservation_all_fixture_rows(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    with db.connect() as conn:
        bad = conn.execute(
            """
            SELECT COUNT(*) FROM etf_inventory_daily i
            JOIN etf_daily d ON d.trade_date = i.trade_date AND d.code = i.code
            WHERE d.total_shares IS NOT NULL AND d.total_shares > 0
              AND (
                  i.h_low_yi < -1e-4
                  OR i.h_est_yi < i.h_low_yi - 1e-4
                  OR i.h_high_yi < i.h_est_yi - 1e-4
                  OR i.h_high_yi > d.total_shares / 1e8 + 1e-3
              )
            """
        ).fetchone()[0]
    assert bad == 0


def test_t1_f3_02_frenzy_days_emit_conflict_and_neutral_regime(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    for d in ("2024-09-30", "2024-10-08"):
        lg = db.get_daily_log(d)
        assert lg is not None
        meta = lg.get("meta") or {}
        assert lg["verdict_code"] == "CONFLICT"
        assert meta.get("evidence_tier") == "CONFLICT"
        assert (meta.get("decision") or {}).get("alert_kind") == "conflict"
        assert (meta.get("wave_regime") or {}).get("regime_code") == "NEUTRAL"


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t1_f3_03_924_conflict_days_do_not_inflate_h_est_into_2024q4_sells(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    db: Database = e2e_full_history_recomputed_server["db"]
    q4_logs = db.get_daily_logs(start_date="2024-10-17", end_date="2024-11-04", limit=30)
    assert len(q4_logs) >= 10
    strong_sells = [x for x in q4_logs if x["verdict_code"] == "STRONG_SELL"]
    assert len(strong_sells) <= 1, f"2024Q4 phantom STRONG_SELL cascade: {[x['trade_date'] for x in strong_sells]}"


def test_t1_f3_04_9_scenario_monotonic_ordering_on_verified_logs(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    logs = [lg for lg in db.get_daily_logs(limit=200) if lg["data_stage"] == "VERIFIED"]
    assert logs
    for lg in logs:
        low = lg.get("nt_est_low_yi")
        mid = lg.get("nt_est_mid_yi")
        high = lg.get("nt_est_high_yi")
        assert low is not None and mid is not None and high is not None
        assert low - 1e-4 <= mid <= high + 1e-4, f"{lg['trade_date']}: {low}, {mid}, {high}"


def test_t1_f3_05_inventory_records_exist_for_verified_days(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    inv = db.get_inventory_by_date("2025-04-07")
    assert len(inv) >= 25
    assert "510300" in inv
    assert inv["510300"]["h_est_yi"] >= 0


# ==============================================================================
# F4: 波段防抖与证据门控 (5 tests)
# ==============================================================================


def test_t1_f4_01_official_confirmed_rescue_days_preserved(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    for d in ("2023-10-23", "2024-02-06", "2025-04-07", "2025-04-08"):
        lg = db.get_daily_log(d)
        assert lg is not None
        meta = lg.get("meta") or {}
        assert meta.get("evidence_tier") == "OFFICIAL_CONFIRMED"
        assert len(meta.get("official_events_active") or []) >= 1
        if d != "2023-10-23":
            assert lg["verdict_code"] in ("STRONG_BUY", "MODERATE_BUY")


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t1_f4_02_negative_rff_cum_blocks_high_evidence_core_buy(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    db: Database = e2e_full_history_recomputed_server["db"]
    logs = db.get_daily_logs(start_date="2023-12-22", end_date="2024-01-05", limit=30)
    for lg in logs:
        meta = lg.get("meta") or {}
        w5 = (meta.get("wave_regime") or {}).get("window_5") or {}
        rff_cum = w5.get("rff_cum_yi")
        if rff_cum is not None and float(rff_cum) < 0 and lg["verdict_code"] in ("STRONG_BUY", "MODERATE_BUY"):
            assert meta.get("evidence_tier") != "HIGH_EVIDENCE_CORE", (
                f"{lg['trade_date']} has rff_cum={rff_cum} < 0 yet HIGH_EVIDENCE_CORE"
            )


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t1_f4_03_single_day_spikes_do_not_whipsaw_wave_enter(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    """Anti-overfitting empirical invariants for F4 wave-entry debouncing (ALGORITHM_AUDIT_REPORT.md §2.4, §4.6):
    - Single-day / t-4 slide-out / weak-tail phantom WAVE_ENTER spikes (2026-06-08, 2026-08-25, 2022-01-25,
      2022-03-23, 2024-11-14) must be blocked non-vacuously with wave_transition=='NONE' and regime_code=='NEUTRAL'.
    - 2026-11-13 is a genuine 2-day -185.6亿 selloff (11-12..-13) followed by an exogenous +307.9亿 V-reversal
      on 11-16..17 (not suppressed by hindsight raising weekly_wave_mult > 2.5), cleanly transitioning through
      WAVE_COOLING_WATCH (11-16) -> FLASH_EXTREME WAVE_EXIT_COOLING (11-17) -> BUY_WAVE WAVE_ENTER (11-18).
    - Globally across >=1,000 VERIFIED days, at most 1 wave episode has length <=2 (solely SELL:2026-11-13),
      and across <=2025-12-31 zero WAVE_ENTER events exit via WAVE_EXIT_COOLING within 2 trading days.
    """
    db: Database = e2e_full_history_recomputed_server["db"]

    # 1. Non-vacuous blocking of single-day / t-4 / weak-tail phantom WAVE_ENTER dates
    lg_0608 = db.get_daily_log("2026-06-08")
    assert lg_0608 is not None
    wr_0608 = (lg_0608.get("meta") or {}).get("wave_regime") or {}
    assert lg_0608["verdict_code"] == "ISOLATED_FLOW"
    assert wr_0608.get("wave_transition") == "NONE"
    assert wr_0608.get("regime_code") == "NEUTRAL"

    lg_0825 = db.get_daily_log("2026-08-25")
    assert lg_0825 is not None
    wr_0825 = (lg_0825.get("meta") or {}).get("wave_regime") or {}
    assert lg_0825["verdict_code"] not in ("STRONG_BUY", "MODERATE_BUY")
    assert wr_0825.get("wave_transition") == "NONE"
    assert wr_0825.get("regime_code") == "NEUTRAL"
    assert wr_0825.get("episode_id") is None

    for d_weak in ("2022-01-25", "2022-03-23", "2024-11-14"):
        lg_w = db.get_daily_log(d_weak)
        assert lg_w is not None
        wr_w = (lg_w.get("meta") or {}).get("wave_regime") or {}
        assert lg_w["verdict_code"] == "QUIET", f"{d_weak} emitted {lg_w['verdict_code']}"
        assert wr_w.get("wave_transition") == "NONE", f"{d_weak} wave_transition={wr_w.get('wave_transition')}"
        assert wr_w.get("regime_code") == "NEUTRAL", f"{d_weak} regime_code={wr_w.get('regime_code')}"

    # 2. 2026-11-13 genuine 2-day selloff + exogenous V-reversal tri-speed invariants
    for d_sell in ("2026-11-12", "2026-11-13"):
        lg_s = db.get_daily_log(d_sell)
        assert lg_s is not None
        meta_s = lg_s.get("meta") or {}
        assert float(lg_s["nt_est_mid_yi"]) <= -50.0, f"{d_sell} mid={lg_s.get('nt_est_mid_yi')}"
        assert float(meta_s["r_ff_yi"]) <= -40.0, f"{d_sell} r_ff={meta_s.get('r_ff_yi')}"
        if d_sell == "2026-11-13":
            w5_13 = ((meta_s.get("wave_regime") or {}).get("window_5") or {})
            assert float(w5_13["rff_cum_yi"]) <= -100.0

    lg_1116 = db.get_daily_log("2026-11-16")
    assert lg_1116 is not None
    wr_1116 = (lg_1116.get("meta") or {}).get("wave_regime") or {}
    assert lg_1116["verdict_code"] == "WAVE_PULLBACK"
    assert wr_1116.get("wave_transition") == "WAVE_COOLING_WATCH"
    assert wr_1116.get("regime_code") == "SELL_WAVE"

    lg_1117 = db.get_daily_log("2026-11-17")
    assert lg_1117 is not None
    wr_1117 = (lg_1117.get("meta") or {}).get("wave_regime") or {}
    assert lg_1117["verdict_code"] == "STRONG_BUY"
    assert (wr_1117.get("daily_event") or {}).get("kind") == "EXTREME_BUY"
    assert wr_1117.get("wave_transition") == "WAVE_EXIT_COOLING"
    assert wr_1117.get("regime_code") == "NEUTRAL"

    lg_1118 = db.get_daily_log("2026-11-18")
    assert lg_1118 is not None
    wr_1118 = (lg_1118.get("meta") or {}).get("wave_regime") or {}
    assert lg_1118["verdict_code"] == "STRONG_BUY"
    assert wr_1118.get("wave_transition") == "WAVE_ENTER"
    assert wr_1118.get("regime_code") == "BUY_WAVE"

    # 3. Global & <=2025 wave-episode persistence invariants
    verified_asc = sorted(
        (lg for lg in db.get_daily_logs(limit=2000) if lg.get("data_stage") == "VERIFIED"),
        key=lambda x: x["trade_date"],
    )
    assert len(verified_asc) >= 1000
    ep_days: dict[str, list[str]] = {}
    for lg in verified_asc:
        ep_id = ((lg.get("meta") or {}).get("wave_regime") or {}).get("episode_id")
        if ep_id:
            ep_days.setdefault(str(ep_id), []).append(lg["trade_date"])
    short_eps = {ep: days for ep, days in ep_days.items() if len(days) <= 2}
    assert len(short_eps) <= 1, f"Unexpected <=2d wave episodes: {short_eps}"
    assert set(short_eps.keys()) <= {"SELL:2026-11-13"}, f"Unexpected short episode IDs: {short_eps}"

    pre_2026 = [x for x in verified_asc if x["trade_date"] <= "2025-12-31"]
    for idx, lg in enumerate(pre_2026):
        wr = (lg.get("meta") or {}).get("wave_regime") or {}
        if wr.get("wave_transition") == "WAVE_ENTER":
            for nxt_lg in pre_2026[idx + 1 : idx + 3]:
                nxt_wr = (nxt_lg.get("meta") or {}).get("wave_regime") or {}
                assert nxt_wr.get("wave_transition") != "WAVE_EXIT_COOLING", (
                    f"{lg['trade_date']} triggered <=2d cooling whipsaw on {nxt_lg['trade_date']}"
                )


def test_t1_f4_04_struct_aged_anchor_uses_anchor_aged_tier(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    lg = db.get_daily_log("2026-08-31")
    assert lg is not None
    meta = lg.get("meta") or {}
    assert meta.get("evidence_tier") == "ANCHOR_AGED"
    assert meta["named_anchor_age_days"] > meta["struct_anchor_age_days"] + 100


def test_t1_f4_05_dashboard_exposes_active_official_events_on_rescue_date(e2e_readonly_server: dict[str, Any]) -> None:
    r = httpx.get(f"{e2e_readonly_server['base_url']}/api/dashboard?trade_date=2025-04-07", timeout=5.0)
    assert r.status_code == 200
    data = r.json()
    events = data.get("active_official_events") or []
    assert len(events) >= 1
    assert any("汇金" in (ev.get("entity") or "") or "汇金" in (ev.get("title") or "") for ev in events)


# ==============================================================================
# F5: 数据源/公告与五维信号 (5 tests)
# ==============================================================================


def test_t1_f5_01_five_lamps_structure_and_exact_ids(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    expected_ids = [
        "nt_flow_signal",
        "inventory_evidence",
        "control_residual",
        "primary_efficiency",
        "counter_cyclical_context",
    ]
    logs = [lg for lg in db.get_daily_logs(limit=100) if lg["data_stage"] == "VERIFIED"]
    assert logs
    for lg in logs:
        lamps = lg.get("lamps") or []
        assert [l["id"] for l in lamps] == expected_ids
        for l in lamps:
            assert l["state"] in ("buy", "sell", "neutral", "na")


@pytest.mark.e2e_m1_gate
def test_t1_f5_02_lamp5_pos60_label_consistency_fixture(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    logs = [lg for lg in db.get_daily_logs(limit=200) if lg["data_stage"] == "VERIFIED"]
    for lg in logs:
        l5 = next((l for l in (lg.get("lamps") or []) if l["id"] == "counter_cyclical_context"), None)
        assert l5 is not None
        vt = l5.get("value_text") or ""
        pos = _extract_pos60(vt)
        if pos is not None and "高位逢高降温" in vt:
            assert pos >= 50.0, f"{lg['trade_date']} contradiction: {vt}"
        if pos is not None and "低位逆势托盘" in vt:
            assert pos <= 60.0, f"{lg['trade_date']} contradiction: {vt}"


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t1_f5_03_lamp5_pos60_consistency_full_history(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    db: Database = e2e_full_history_recomputed_server["db"]
    logs = [lg for lg in db.get_daily_logs(limit=1500) if lg["data_stage"] == "VERIFIED"]
    assert len(logs) >= 1000
    for lg in logs:
        l5 = next((l for l in (lg.get("lamps") or []) if l["id"] == "counter_cyclical_context"), None)
        assert l5 is not None
        vt = l5.get("value_text") or ""
        pos = _extract_pos60(vt)
        if pos is not None and "高位逢高降温" in vt:
            assert pos >= 50.0, f"{lg['trade_date']} contradiction: {vt}"
        if pos is not None and "低位逆势托盘" in vt:
            assert pos <= 60.0, f"{lg['trade_date']} contradiction: {vt}"


def test_t1_f5_04_tail_badge_has_zero_weight_in_nt_confidence(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    lg = db.get_daily_log("2025-04-07")
    assert lg is not None
    score_1 = compute_v4_nt_confidence(
        lamps=lg["lamps"],
        F_hat_yi=lg["nt_est_mid_yi"],
        verdict_code=lg["verdict_code"],
        data_stage=lg["data_stage"],
    )
    assert abs(score_1 - float(lg["nt_confidence"])) <= 2.5
    # Verify tail_badge is isolated in meta, not an extra lamp
    assert len(lg["lamps"]) == 5


def test_t1_f5_05_pit_leakage_and_halt_split_cleanliness(e2e_readonly_server: dict[str, Any]) -> None:
    db: Database = e2e_readonly_server["db"]
    with db.connect() as conn:
        leaked_raw = conn.execute(
            """
            SELECT COUNT(*) FROM etf_holdings_raw
            WHERE (report_date LIKE '%-06-30' AND substr(published_at, 6, 2) = '07')
               OR (report_date LIKE '%-12-31' AND substr(published_at, 6, 2) = '01')
            """
        ).fetchone()[0]
        leaked_cyrjg = conn.execute(
            """
            SELECT COUNT(*) FROM etf_holder_structure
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
    assert leaked_cyrjg == 0
    assert dirty_halt == 0


# ==============================================================================
# F6: 核心 API 端点契约 (6 tests)
# ==============================================================================


def test_t1_f6_01_root_html_and_status_contract(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    r_root = httpx.get(f"{base}/", timeout=5.0)
    assert r_root.status_code == 200
    assert 'lang="zh-CN"' in r_root.text
    assert "/static/app.js" in r_root.text

    r_st = httpx.get(f"{base}/api/status", timeout=5.0)
    assert r_st.status_code == 200
    st = r_st.json()
    assert st["app_id"] == "GJDJK"
    assert st["total_logs"] >= 35
    assert st["health"]["status"] in ("ok", "warning", "error")
    assert st["autostart_info"]["enabled"] is False


def test_t1_f6_02_dashboard_contract_and_payload_shapes(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    r = httpx.get(f"{base}/api/dashboard?days=60", timeout=5.0)
    assert r.status_code == 200
    d = r.json()
    assert d["latest"] is not None
    assert len(d["groups_meta"]) == 8
    assert len(d["etf_details"]) == 31
    assert set(d["window_stats"].keys()) == {"d5", "d20", "d60", "d250", "d1250"}
    assert len(d["trend"]) >= 35
    assert "out_of_pool_radar" in d
    assert all(b["code"] != "000010" for b in d["benchmarks_meta"])


def test_t1_f6_03_logs_pagination_and_verdict_filters(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    r_p1 = httpx.get(f"{base}/api/logs?limit=10&offset=0", timeout=5.0).json()
    assert len(r_p1["items"]) == 10
    assert r_p1["has_more"] is True
    assert r_p1["total"] >= 35

    for v in ("BUY", "SELL", "CONFLICT", "ROTATION"):
        rv = httpx.get(f"{base}/api/logs?verdict={v}&limit=50", timeout=5.0)
        assert rv.status_code == 200
        body = rv.json()
        if v == "BUY":
            assert all(it["verdict_code"] in ("STRONG_BUY", "MODERATE_BUY", "PRELIM_RESCUE") for it in body["items"])
        elif v == "SELL":
            assert all(it["verdict_code"] in ("STRONG_SELL", "MODERATE_SELL", "PRELIM_SELL") for it in body["items"])
        elif v == "CONFLICT":
            assert all(it["verdict_code"] == "CONFLICT" for it in body["items"])


def test_t1_f6_04_log_detail_and_note_roundtrip(e2e_mutating_server: dict[str, Any]) -> None:
    base = e2e_mutating_server["base_url"]
    r_det = httpx.get(f"{base}/api/logs/2025-04-07", timeout=5.0)
    assert r_det.status_code == 200
    det = r_det.json()
    assert det["log"]["trade_date"] == "2025-04-07"
    assert len(det["etf_details"]) == 31

    r_put = httpx.put(
        f"{base}/api/logs/2025-04-07/note",
        json={"user_note": "护盘测试备注", "user_tags": "跟买,关键底部"},
        timeout=5.0,
    )
    assert r_put.status_code == 200
    assert r_put.json()["log"]["user_note"] == "护盘测试备注"

    r_only = httpx.get(f"{base}/api/logs?only_with_note=true", timeout=5.0).json()
    assert any(it["trade_date"] == "2025-04-07" for it in r_only["items"])


def test_t1_f6_05_holdings_and_announcements_contracts(e2e_readonly_server: dict[str, Any]) -> None:
    base = e2e_readonly_server["base_url"]
    h = httpx.get(f"{base}/api/holdings", timeout=5.0).json()
    assert h["named_anchor_report_date"] is not None
    assert h["struct_anchor_report_date"] is not None
    assert len(h["dual_anchor_etfs"]) == 31
    assert h["gross_flows_summary"]["covered_etfs"] >= 20
    assert len(h["feeder_quarterly"]) >= 5
    # B_CANDIDATE must NOT be included in total_nt_value_yi
    ts = h["by_tier_summary"]
    assert abs(h["total_nt_value_yi"] - (ts["A_HUIJIN"] + ts["B_POLICY"])) <= 0.1

    a = httpx.get(f"{base}/api/announcements?limit=20", timeout=5.0).json()
    assert a["total"] >= 1
    assert len(a["items"]) >= 1


def test_t1_f6_06_settings_test_notify_and_notifications_contracts(e2e_mutating_server: dict[str, Any]) -> None:
    base = e2e_mutating_server["base_url"]
    mocks = e2e_mutating_server["mocks"]
    r_get = httpx.get(f"{base}/api/settings", timeout=5.0)
    assert r_get.status_code == 200
    assert "current_scale" in r_get.json()

    r_put = httpx.put(f"{base}/api/settings", json={"notify_daily_summary": True}, timeout=5.0)
    assert r_put.status_code == 200
    assert r_put.json()["settings"]["notify_daily_summary"] is True

    r_tn1 = httpx.post(f"{base}/api/settings/test-notify", json={"channel": "win_toast"}, timeout=5.0)
    assert r_tn1.status_code == 200
    assert len(mocks["win_toasts"]) == 1

    r_tn2 = httpx.post(
        f"{base}/api/settings/test-notify",
        json={"channel": "feishu", "settings_override": {"feishu_webhook": "https://example.invalid/hook"}},
        timeout=5.0,
    )
    assert r_tn2.status_code == 200
    assert len(mocks["webhook_posts"]) == 1

    r_nh = httpx.get(f"{base}/api/notifications", timeout=5.0)
    assert r_nh.status_code == 200
    assert "items" in r_nh.json()


# ==============================================================================
# F7: 概览页核心结论与精简 (5 tests, Browser)
# ==============================================================================


@pytest.mark.e2e_browser
def test_t1_f7_01_overview_core_conclusions_rendered_live(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for(
        "document.querySelectorAll('#etf-table-body tr').length === 31 && "
        "document.querySelector('#chart-trend canvas') !== null"
    )
    assert e2e_browser.is_visible("#hero-verdict-pill")
    assert e2e_browser.text("#hero-verdict-pill") not in ("", "加载中...")
    assert e2e_browser.is_visible("#hero-trispeed-bar")
    for cell in ("#ts-cell-5d", "#ts-cell-10d", "#ts-cell-1d"):
        assert e2e_browser.is_visible(cell)
    assert e2e_browser.text("#metric-pool-flow") not in ("", "--")
    assert e2e_browser.text("#metric-nt-range") not in ("", "--")
    assert e2e_browser.text("#hero-score-num").isdigit()
    assert e2e_browser.eval("document.querySelectorAll('#group-blocks-grid .gblock').length") == 8
    assert e2e_browser.eval("document.querySelectorAll('#lamps-grid .lamp-card').length") == 5
    assert e2e_browser.eval("document.querySelector('#chart-trend canvas').clientWidth") > 200
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t1_f7_02_overview_group_block_click_switches_trend_chart(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#group-blocks-grid .gblock').length === 8")
    e2e_browser.click("#group-blocks-grid .gblock[data-bm='000852']")
    e2e_browser.wait_for(
        "document.querySelector('#trend-benchmark-select').value === '000852' && "
        "document.querySelector('#trend-chart-title').innerText.includes('中证1000')"
    )
    assert "中证1000" in e2e_browser.text("#trend-chart-title")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t1_f7_03_overview_trend_controls_metric_scope_range_cum(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelector('#chart-trend canvas') !== null")

    e2e_browser.click("#trend-metric-tabs .seg-btn[data-metric='POOL']")
    assert "全池净申赎" in e2e_browser.text("#trend-chart-title")
    e2e_browser.click("#trend-scope-tabs .seg-btn[data-scope='ALL']")
    e2e_browser.wait_for("document.querySelector('#trend-chart-title').innerText.includes('全宽基')")
    e2e_browser.click("#trend-range-tabs .seg-btn[data-days='30']")
    e2e_browser.click("#toggle-cum-line")
    assert e2e_browser.eval("document.querySelector('#chart-trend canvas').clientWidth") > 200
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t1_f7_04_overview_etf_table_group_pills_filter(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click("#etf-group-pills .pill[data-gid='HS300']")
    cnt_hs = e2e_browser.eval("document.querySelectorAll('#etf-table-body tr').length")
    assert 1 <= cnt_hs < 31
    e2e_browser.click("#etf-group-pills .pill[data-gid='ALL']")
    assert e2e_browser.eval("document.querySelectorAll('#etf-table-body tr').length") == 31
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_m2_gate
@pytest.mark.e2e_browser
def test_t1_f7_05_overview_decluttered_no_duplicate_hero_or_group_chart(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    for sel in ("#hero-direction-strip", "#hero-whipsaw-callout", "#chart-groups"):
        assert not e2e_browser.is_visible(sel), f"Deprecated redundant element still visible: {sel}"
    hero_txt = e2e_browser.text("#hero-card")
    summary_txt = e2e_browser.text("#hero-summary")
    if len(summary_txt) > 20:
        assert hero_txt.count(summary_txt[:24]) == 1, "Hero duplicates summary text verbatim"


# ==============================================================================
# F8: 日志/持仓/设置/弹窗交互 (5 tests, Browser)
# ==============================================================================


@pytest.mark.e2e_browser
def test_t1_f8_01_journal_view_filter_and_drawer_open_close(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 30")

    e2e_browser.click("#journal-verdict-pills .pill[data-verdict='BUY']")
    e2e_browser.wait_for("document.querySelector('#journal-summary-bar').innerText.includes('筛选命中')")
    e2e_browser.click("#journal-list .journal-card")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    assert e2e_browser.is_visible("#log-drawer")
    assert e2e_browser.eval("document.querySelectorAll('#drawer-lamps .drawer-lamp-row').length") == 5
    assert e2e_browser.eval("document.querySelectorAll('#drawer-etf-body tr').length") == 31
    e2e_browser.click("#btn-close-drawer")
    assert not e2e_browser.is_visible("#log-drawer")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t1_f8_02_journal_drawer_quick_tags_and_note_save_persist(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_mutating_server["base_url"]
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 30")

    e2e_browser.click("#journal-list .journal-card[data-date='2025-04-07']")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    e2e_browser.click("#drawer-quick-tags .qtag[data-tag='护盘有效']")
    e2e_browser.fill("#drawer-note-input", "Browser E2E 复盘笔记")
    e2e_browser.click("#btn-save-note")
    e2e_browser.wait_for("document.querySelector('#journal-list .journal-card[data-date=\"2025-04-07\"] .j-note-preview') !== null")

    # Reload page and verify persistence
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelector('#journal-list .journal-card[data-date=\"2025-04-07\"] .j-note-preview') !== null")
    assert "Browser E2E 复盘笔记" in e2e_browser.text("#journal-list .journal-card[data-date='2025-04-07']")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t1_f8_03_holdings_view_dual_clocks_entities_chart_and_table(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='holdings']")
    e2e_browser.wait_for(
        "document.querySelectorAll('#holdings-table-body tr').length === 31 && "
        "document.querySelector('#chart-entities canvas') !== null"
    )
    assert e2e_browser.text("#h-report-date") not in ("", "--", "待同步")
    assert e2e_browser.text("#h-struct-date") not in ("", "--", "待同步")
    assert e2e_browser.text("#h-total-val") not in ("", "--")
    assert e2e_browser.eval("document.querySelectorAll('#ann-list .ann-item').length") >= 1
    # M2-safe: expand feeder-quarterly if it uses <details> or toggle button
    e2e_browser.eval(
        """(() => {
            const card = document.querySelector('#feeder-quarterly-card');
            if (!card) return;
            card.querySelectorAll('details').forEach(d => { d.open = true; });
            const tog = card.querySelector('[data-toggle-feeder], .collapse-toggle, summary');
            if (tog && document.querySelector('#feeder-quarterly-body')?.offsetParent === null) tog.click();
        })()"""
    )
    assert e2e_browser.eval("document.querySelectorAll('#feeder-quarterly-body tr').length") >= 5
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t1_f8_04_settings_view_loads_and_saves_form(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_mutating_server["base_url"]
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")

    was_checked = bool(e2e_browser.eval("document.querySelector('#set-daily-summary').checked"))
    e2e_browser.click("#set-daily-summary")
    e2e_browser.click("#btn-save-settings")
    e2e_browser.wait_for("!document.querySelector('#app-toast').classList.contains('hidden')")
    assert "设置已保存" in e2e_browser.text("#app-toast")

    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")
    assert bool(e2e_browser.eval("document.querySelector('#set-daily-summary').checked")) is (not was_checked)
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t1_f8_05_methodology_modal_open_and_close(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click("#btn-open-methodology")
    assert e2e_browser.is_visible("#method-modal")
    assert len(e2e_browser.text("#method-modal")) > 40
    e2e_browser.click("#btn-close-method")
    assert not e2e_browser.is_visible("#method-modal")
    e2e_browser.assert_no_errors()


# ==============================================================================
# F9: 文案自然化与零黑话规范 (5 tests, M2 Gate + Browser)
# ==============================================================================


def _collect_all_views_text(e2e_browser: EdgeCDPClient, base_url: str) -> dict[str, str]:
    e2e_browser.goto(base_url)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    texts: dict[str, str] = {}
    texts["sidebar"] = e2e_browser.text(".sidebar")
    texts["overview"] = e2e_browser.text("#view-overview")

    e2e_browser.click("#btn-open-methodology")
    texts["modal"] = e2e_browser.text("#method-modal")
    e2e_browser.click("#btn-close-method")

    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 10")
    texts["journal"] = e2e_browser.text("#view-journal")
    e2e_browser.click("#journal-list .journal-card")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    texts["drawer"] = e2e_browser.text("#log-drawer")
    e2e_browser.click("#btn-close-drawer")

    e2e_browser.click(".nav-item[data-view='holdings']")
    e2e_browser.wait_for("document.querySelectorAll('#holdings-table-body tr').length === 31")
    texts["holdings"] = e2e_browser.text("#view-holdings")

    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")
    texts["settings"] = e2e_browser.text("#view-settings")
    return texts


@pytest.mark.e2e_m2_gate
@pytest.mark.e2e_browser
def test_t1_f9_01_zero_raw_enum_leak_across_all_views(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    texts = _collect_all_views_text(e2e_browser, e2e_readonly_server["base_url"])
    for area, txt in texts.items():
        found = RAW_ENUM_PATTERN.findall(txt)
        assert not found, f"Raw enum code leaked in {area}: {found}"


@pytest.mark.e2e_m2_gate
@pytest.mark.e2e_browser
def test_t1_f9_02_zero_internal_spec_jargon_on_primary_ui(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    texts = _collect_all_views_text(e2e_browser, e2e_readonly_server["base_url"])
    for area, txt in texts.items():
        leaked = [tok for tok in JARGON_TOKENS if tok in txt]
        assert not leaked, f"Internal spec jargon leaked in {area}: {leaked}"


@pytest.mark.e2e_m2_gate
@pytest.mark.e2e_browser
def test_t1_f9_03_unified_signal_strength_and_no_stale_v43(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    texts = _collect_all_views_text(e2e_browser, e2e_readonly_server["base_url"])
    for area, txt in texts.items():
        assert "异动共振强度" not in txt, f"Old term '异动共振强度' in {area}"
        assert "异常信号强度" not in txt, f"Old term '异常信号强度' in {area}"
        assert "v4.3" not in txt, f"Stale version 'v4.3' in {area}"
    assert "信号强度" in texts["overview"]
    st = httpx.get(f"{e2e_readonly_server['base_url']}/api/status", timeout=5.0).json()
    assert "v4.3" not in str(st.get("engine_revision") or "")


@pytest.mark.e2e_m2_gate
@pytest.mark.e2e_browser
def test_t1_f9_04_practical_chinese_zero_robotic_never_disclaimers(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    texts = _collect_all_views_text(e2e_browser, e2e_readonly_server["base_url"])
    for area, txt in texts.items():
        assert "绝不" not in txt, f"Robotic disclaimer '绝不' found in {area}"
        assert "永不" not in txt, f"Robotic disclaimer '永不' found in {area}"


@pytest.mark.e2e_m2_gate
@pytest.mark.e2e_browser
def test_t1_f9_05_etf_table_header_fixed_from_direction_to_index(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    headers = e2e_browser.eval(
        "Array.from(document.querySelectorAll('#view-overview .data-table thead th')).map(th => th.innerText.trim())"
    )
    assert "方向" not in headers, f"Misleading ETF table header '方向' still present: {headers}"
    assert any(h in ("所属指数", "类别", "宽基类别") for h in headers), f"Missing index/category header: {headers}"


# ==============================================================================
# F10: 前端构建与运行时无报错 (5 tests)
# ==============================================================================


def test_t1_f10_01_node_check_web_app_js_syntax() -> None:
    node_exe = find_node_executable()
    app_js = ROOT_DIR / "web" / "app.js"
    proc = subprocess.run([node_exe, "--check", str(app_js)], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, f"node --check web/app.js failed: {proc.stderr}"


@pytest.mark.e2e_browser
def test_t1_f10_02_web_assets_self_contained_and_echarts_loaded(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_readonly_server["base_url"]
    for asset in ("/static/styles.css", "/static/app.js", "/static/vendor/echarts.min.js"):
        r = httpx.get(f"{base}{asset}", timeout=5.0)
        assert r.status_code == 200
        assert len(r.content) > 100
    e2e_browser.goto(base)
    e2e_browser.wait_for("typeof window.echarts === 'object'")
    assert e2e_browser.eval("typeof window.echarts.init") == "function"
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t1_f10_03_browser_all_views_zero_runtime_and_http_errors(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    _collect_all_views_text(e2e_browser, e2e_readonly_server["base_url"])
    e2e_browser.assert_no_errors()


def test_t1_f10_04_alert_dialog_html_renders_clean_valid_document() -> None:
    html_doc = _render_alert_html(
        {
            "title": "沪深300放量护盘测试",
            "body": "第一行摘要\n第二行详情",
            "verdict_code": "STRONG_BUY",
            "verdict_label": "疑似国家队强力护盘",
            "trade_date": "2025-04-07",
            "total_net_flow_yi": 512.3,
            "nt_est_low_yi": 410.0,
            "nt_est_mid_yi": 459.1,
            "nt_est_high_yi": 492.0,
            "confidence": 92,
            "group_blocks": [
                {
                    "group_name": "沪深300",
                    "net_flow_yi": 310.0,
                    "nt_est_low_yi": 260.0,
                    "nt_est_mid_yi": 285.0,
                    "nt_est_high_yi": 300.0,
                }
            ],
        }
    )
    assert "<!DOCTYPE html>" in html_doc
    assert "#DC2626" in html_doc
    assert "信号强度 92" in html_doc
    assert "沪深300" in html_doc
    assert "打开完整看板" in html_doc


def test_t1_f10_05_post_sync_endpoint_completes_cleanly_mocked(e2e_mutating_server: dict[str, Any]) -> None:
    import time

    base = e2e_mutating_server["base_url"]
    r = httpx.post(f"{base}/api/sync", json={"force": False}, timeout=5.0)
    assert r.status_code == 200
    assert r.json()["started"] is True
    deadline = time.monotonic() + 8.0
    st: dict[str, Any] = {}
    while time.monotonic() < deadline:
        st = httpx.get(f"{base}/api/status", timeout=5.0).json()
        runs = st.get("recent_runs") or []
        if not st["is_running"] and runs and runs[0]["status"] == "ok":
            break
        time.sleep(0.05)
    assert st["is_running"] is False
    assert st["last_error"] is None
    assert st["recent_runs"][0]["status"] == "ok"
