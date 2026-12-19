"""v4.6.1 前瞻盲测完整性、独立交易日历、防篡改台账、修订审计与 P1 增强专项测试（覆盖全部 GPT audit/ 反例）."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from scripts.eval_direction_accuracy import (
    compute_manski_precision_bounds,
    compute_one_sided_95_precision_lb,
    deduplicate_event_clusters,
    evaluate_prospective_promotion_gates,
    is_verifiable_quiet_interval,
    summarize_prospective_ledger,
)
from src.analyzer import NationalTeamAnalyzer
from src.config import get_etf_map, load_watchlist
from src.db import Database
from src.fetchers.holdings_ann import classify_cyrjg_structure
from src.server import _apply_live_freeze_clock, create_app
from src.sidecar_evidence import (
    BEIJING_TZ,
    HS300_BREADTH_THRESHOLD,
    HS300_FLOORROB_BREADTH_THRESHOLD,
    HS300_FLOORROB_TOTAL_THRESHOLD,
    HS300_ROB_BREADTH_THRESHOLD,
    HS300_ROB_TOTAL_THRESHOLD,
    HS300_SIDECAR_CODES,
    HS300_TOTAL_THRESHOLD,
    build_frozen_shadow_ledger_entries,
    build_main_verdict_series,
    compute_hs300_floorrob_sidecar_series,
    compute_hs300_rob_sidecar_series,
    compute_hs300_sidecar_series,
    compute_reduction_bound_post_review,
    compute_reduction_lower_bound_series,
    get_sidecar_code_hash,
    get_sidecar_code_manifest,
)
from src.sync_service import SyncService
from src.trading_calendar import (
    is_trading_day,
    next_trading_day,
    on_or_before_trading_day,
    prev_trading_day,
    trading_days_between,
)

PROD_DB = Path(__file__).resolve().parent.parent / "data" / "gjdjk.db"
HAS_PROD_DB = PROD_DB.exists()


def _mk_bm(dates: list[str], vol: float = 1.0e10, *, first_seen_fn=None) -> list[dict]:
    out = []
    for i, d in enumerate(dates):
        row = {
            "code": "000300",
            "trade_date": d,
            "close": 4000.0 + i * 2.0,
            "pct_chg": 0.1,
            "volume": vol,
            "amount": vol,
            "volume_unit": "sina_shares",
            "data_source": "sina_json",
        }
        if first_seen_fn is not None:
            row["first_seen_at"] = first_seen_fn(d)
        out.append(row)
    return out


def _mk_etf(
    code: str,
    trade_date: str,
    total_shares: float,
    *,
    nav: float = 4.0,
    share_source: str = "sse",
    split_factor: float = 1.0,
    flow_status: str = "ok",
    share_delta: float = 0.0,
    shares_ts: str | None = None,
    nav_ts: str | None = None,
    first_seen_at: str | None = None,
    last_revised_at: str | None = None,
) -> dict:
    return {
        "code": code,
        "trade_date": trade_date,
        "close": nav,
        "pct_chg": 0.0,
        "volume": 1e8,
        "amount": 4e8,
        "nav": nav,
        "acc_nav": nav,
        "nav_pct_chg": 0.0,
        "total_shares": total_shares,
        "share_delta": share_delta,
        "share_source": share_source,
        "split_factor": split_factor,
        "flow_status": flow_status,
        "shares_first_seen_at": shares_ts,
        "nav_first_seen_at": nav_ts,
        "first_seen_at": first_seen_at,
        "last_revised_at": last_revised_at,
    }


def _mk_hr(
    code: str,
    report_date: str,
    published_at: str,
    hold_shares: float,
    *,
    entity_tier: str = "A_HUIJIN",
    holder_rank: int = 1,
    first_seen_at: str | None = None,
) -> dict:
    return {
        "code": code,
        "etf_name": code,
        "report_date": report_date,
        "published_at": published_at,
        "pub_date_source": "jjgg_exact",
        "holder_rank": holder_rank,
        "holder_name": "中央汇金投资有限责任公司" if entity_tier else "普通机构投资者",
        "entity_tier": entity_tier,
        "entity_label": "中央汇金投资" if entity_tier else "",
        "hold_shares": hold_shares,
        "hold_ratio": 50.0 if entity_tier else 5.0,
        "first_seen_at": first_seen_at,
    }


# ---------------------------------------------------------------------------
# P0-1: Deterministic A-share trading calendar & explicit asof gating
# ---------------------------------------------------------------------------


def test_p0_1_deterministic_calendar_and_explicit_asof_settles_1214_without_future_rows() -> None:
    assert is_trading_day("2026-12-14") is True
    assert is_trading_day("2026-12-15") is True
    assert is_trading_day("2026-12-12") is False  # Saturday
    assert is_trading_day("2026-10-01") is False  # National Day
    assert next_trading_day("2026-12-14") == "2026-12-15"
    assert prev_trading_day("2026-12-14") == "2026-12-11"
    assert next_trading_day("2026-09-30") == "2026-10-08"
    assert on_or_before_trading_day("2026-12-13") == "2026-12-11"
    assert "2025-09-12" in trading_days_between("2025-09-10", "2025-09-15")

    # Build 2026-12-11 and 2026-12-14 ONLY (no 2026-12-15 market row!) with strong buy on 12-14
    dates = ["2026-12-11", "2026-12-14"]
    vol = 1.0e10
    bm = _mk_bm(dates, vol=vol, first_seen_fn=lambda d: f"{d}T15:20:00+08:00")
    etfs = []
    for c in HS300_SIDECAR_CODES:
        src = "sse" if c.startswith("5") else "szse"
        etfs.append(_mk_etf(c, "2026-12-11", 1.0e10, nav=4.0, share_source=src, shares_ts="2026-12-11T20:00:00+08:00", nav_ts="2026-12-11T19:00:00+08:00"))
        etfs.append(_mk_etf(c, "2026-12-14", 1.05e10, nav=4.0, share_source=src, share_delta=5.0e8, shares_ts="2026-12-14T20:00:00+08:00", nav_ts="2026-12-14T19:00:00+08:00"))

    # Before T+1 15:00 -> WAIT/PREVIEW and NO leak into semiannual_large_buy_candidates!
    res_pre = compute_hs300_sidecar_series(
        etf_daily_rows=etfs,
        benchmark_000300_rows=bm,
        asof=datetime(2026, 12, 15, 14, 59, 59, tzinfo=BEIJING_TZ),
    )
    assert set(res_pre.keys()) == {"2026-12-11", "2026-12-14"}  # NEVER injects future dates like 2026-12-15!
    assert res_pre["2026-12-14"]["strict_replay_state"] == "WAIT"
    assert res_pre["2026-12-14"]["freeze_status"] == "PREVIEW"
    assert res_pre["2026-12-14"]["earliest_next_close"] == "2026-12-15T15:00:00+08:00"
    assert res_pre["2026-12-14"]["semiannual_large_buy_candidates"]["corroborated_buy_days"] == 0

    # At T+1 16:00 (still NO 2026-12-15 market row!) -> settles cleanly to CORROBORATED/ELIGIBLE!
    res_post = compute_hs300_sidecar_series(
        etf_daily_rows=etfs,
        benchmark_000300_rows=bm,
        asof=datetime(2026, 12, 15, 16, 0, 0, tzinfo=BEIJING_TZ),
    )
    assert set(res_post.keys()) == {"2026-12-11", "2026-12-14"}
    assert res_post["2026-12-14"]["strict_replay_state"] == "CORROBORATED"
    assert res_post["2026-12-14"]["freeze_status"] == "ELIGIBLE"
    assert res_post["2026-12-14"]["side"] == 1
    assert res_post["2026-12-14"]["semiannual_large_buy_candidates"]["corroborated_buy_days"] == 1


# ---------------------------------------------------------------------------
# P0-2 + P1-2: B1 empty share_source rejection, watch attribution, rob/floorrob
# ---------------------------------------------------------------------------


def test_p0_2_and_p1_2_b1_empty_share_source_watch_attribution_and_rob_parallel() -> None:
    # Verify frozen V thresholds are completely untouched
    assert HS300_BREADTH_THRESHOLD == 0.04805960187702434
    assert HS300_TOTAL_THRESHOLD == 0.43287107501885630
    assert HS300_ROB_BREADTH_THRESHOLD == pytest.approx(0.04406237, abs=1e-6)
    assert HS300_ROB_TOTAL_THRESHOLD == pytest.approx(0.46623420, abs=1e-6)
    assert HS300_FLOORROB_BREADTH_THRESHOLD == pytest.approx(0.04650753, abs=1e-6)
    assert HS300_FLOORROB_TOTAL_THRESHOLD == pytest.approx(0.42514129, abs=1e-6)

    dates = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    vol = 1.0e10
    bm = _mk_bm(dates, vol=vol)
    etfs = []
    # Day 12-09: empty share_source on 510300 -> MUST be INCOMPLETE!
    # Day 12-10: M_ONLY watch (only 510310 huge buy +5e9 yuan, other 3 flat) -> watch_reason='M_ONLY', top1_leg_share=1.0
    # Day 12-11: CORROBORATED buy + non-HS300 ETF 588000 with empty share_source must NOT enter candidates
    sh = {c: 1.0e10 for c in HS300_SIDECAR_CODES}
    for d in dates:
        for c in HS300_SIDECAR_CODES:
            src = "sse" if c.startswith("5") else "szse"
            sd = 0.0
            if d == "2026-12-09":
                sh[c] += 4.0e8
                sd = 4.0e8
                if c == "510300":
                    src = ""  # EMPTY share_source -> must reject!
            elif d == "2026-12-10":
                if c == "510310":
                    sh[c] += 1.2e9  # *4 = 4.8e9 > M*vol (4.33e9), breadth 3rd = 0 -> M_ONLY!
                    sd = 1.2e9
            elif d == "2026-12-11":
                sh[c] += 4.0e8  # each +1.6e9 -> third=1.6e9 > B, total=6.4e9 > M -> CORROBORATED!
                sd = 4.0e8
            etfs.append(_mk_etf(c, d, sh[c], nav=4.0, share_source=src, share_delta=sd))
        # Non-HS300 ETF with empty share_source on 12-11 vs valid sse on 510050
        etfs.append(_mk_etf("588000", d, 2.0e10, nav=1.0, share_source="" if d == "2026-12-11" else "sse", share_delta=3.0e9 if d == "2026-12-11" else 0.0))
        etfs.append(_mk_etf("510050", d, 2.0e10, nav=3.0, share_source="sse", share_delta=1.0e9 if d == "2026-12-11" else 0.0))

    asof = datetime(2026, 12, 14, 16, 0, tzinfo=BEIJING_TZ)
    res_v = compute_hs300_sidecar_series(etf_daily_rows=etfs, benchmark_000300_rows=bm, asof=asof)
    res_rob = compute_hs300_rob_sidecar_series(etf_daily_rows=etfs, benchmark_000300_rows=bm, asof=asof)
    res_frob = compute_hs300_floorrob_sidecar_series(etf_daily_rows=etfs, benchmark_000300_rows=bm, asof=asof)

    assert res_v["2026-12-09"]["strict_replay_state"] == "INCOMPLETE"
    assert "510300" in res_v["2026-12-09"]["missing_codes"]
    # 12-10 also uses prev_d=12-09 where 510300 had empty share_source -> INCOMPLETE (prev_src validated too!)
    assert res_v["2026-12-10"]["strict_replay_state"] == "INCOMPLETE"
    # Fix 12-09 510300 share_source so 12-10 M_ONLY & 12-11 CORROBORATED evaluate cleanly
    etfs_clean = [
        {**r, "share_source": "sse"} if (r["trade_date"] == "2026-12-09" and r["code"] == "510300") else r
        for r in etfs
    ]
    res_v2 = compute_hs300_sidecar_series(etf_daily_rows=etfs_clean, benchmark_000300_rows=bm, asof=asof)
    res_rob2 = compute_hs300_rob_sidecar_series(etf_daily_rows=etfs_clean, benchmark_000300_rows=bm, asof=asof)
    assert res_v2["2026-12-10"]["strict_replay_state"] == "WATCH"
    assert res_v2["2026-12-10"]["watch_reason"] == "M_ONLY"
    assert res_v2["2026-12-10"]["top1_leg_code"] == "510310"
    assert res_v2["2026-12-10"]["top1_leg_share"] == pytest.approx(1.0, abs=1e-4)

    # On 12-11 CORROBORATED buy: 510050 (sse) IS in candidates, 588000 (empty share_source) MUST NOT be!
    cands_11 = {x["code"] for x in res_v2["2026-12-11"]["semiannual_large_buy_candidates"]["top_candidates"]}
    assert "510050" in cands_11
    assert "588000" not in cands_11

    # rob & floorrob are parallel modules with distinct module_name & thresholds
    assert res_rob2["2026-12-11"]["module_name"] == "hs300_corroboration_rob"
    assert res_rob2["2026-12-11"]["strict_replay_state"] == "CORROBORATED"
    assert res_frob["2026-12-11"]["module_name"] == "hs300_corroboration_floorrob"
    assert res_frob["2026-12-11"]["strict_replay_state"] == "INSUFFICIENT_HISTORY"  # < 60 prior days


# ---------------------------------------------------------------------------
# P0-2 + P1-1: B2 & post_review shared fixes + database_guard parity on real DB
# ---------------------------------------------------------------------------


def test_p0_2_b2_and_post_review_shared_fixes_and_feeder_whitelist_gate() -> None:
    # Build a small 2-ETF meta with one feeder_verified=True and one feeder_verified=False
    meta = {
        "510300": {"listed_date": "2012-05-28", "feeder_verified": True, "name": "沪深300"},
        "510310": {"listed_date": "2013-03-25", "feeder_verified": False, "name": "易方达300"},
    }
    cal_days = trading_days_between("2025-12-31", "2026-09-02")
    etf_rows = []
    for d in cal_days:
        s300 = 100.0e8 if d == "2025-12-31" else 40.0e8
        s310 = 100.0e8 if d == "2025-12-31" else 50.0e8
        etf_rows.append(_mk_etf("510300", d, s300, nav=4.0, share_source="sse"))
        etf_rows.append(_mk_etf("510310", d, s310, nav=2.0, share_source="sse"))

    hr = [
        _mk_hr("510300", "2025-12-31", "2026-03-31", 80.0e8, holder_rank=1),
        _mk_hr("510310", "2025-12-31", "2026-03-31", 60.0e8, holder_rank=1),
    ]
    gmbd = [
        {"code": "510300", "report_date": "2026-06-30", "published_at": "2026-07-21", "end_shares_yi": 40.0},
        {"code": "510310", "report_date": "2026-06-30", "published_at": "2026-07-21", "end_shares_yi": 50.0},
    ]
    pub_events = [
        {"code": "510300", "event_date": "2026-06-30", "published_at": "2026-07-21", "payload": {"report_kind": "quarter"}},
        {"code": "510310", "event_date": "2026-06-30", "published_at": "2026-07-21", "payload": {"report_kind": "quarter"}},
    ]
    struct_rows = [
        {
            "code": "510300",
            "report_date": "2026-06-30",
            "published_at": "2026-08-31",
            "pub_date_source": "jjgg_exact",
            "reconciled_ok": 1,
            "total_shares_yi": 40.0,
            "indiv_pct": 10.0,
            "internal_pct": 20.0,
            "wide_inst_shares": 36.0e8,
        },
        {
            "code": "510310",
            "report_date": "2026-06-30",
            "published_at": "2026-08-31",
            "pub_date_source": "jjgg_exact",
            "reconciled_ok": 1,
            "total_shares_yi": 50.0,
            "indiv_pct": 10.0,
            "internal_pct": 20.0,
            "wide_inst_shares": 45.0e8,
        },
    ]

    # 1. Missing ETF 510310 -> BOTH B2 and post_review reject (no pool shrinkage!)
    only_300 = [r for r in etf_rows if r["code"] != "510310"]
    b2_miss = compute_reduction_lower_bound_series(etf_daily_rows=only_300, holdings_raw_rows=hr, etf_meta=meta)
    assert b2_miss["2026-06-30"]["strict_replay_state"] == "INCOMPLETE"
    assert b2_miss["2026-06-30"]["missing_codes"] == ["510310"]
    pr_miss = compute_reduction_bound_post_review(
        etf_daily_rows=only_300, holdings_raw_rows=hr, gross_flows_rows=gmbd, holder_structure_rows=struct_rows, report_pub_events=pub_events, etf_meta=meta
    )
    assert pr_miss == []

    # 2. Non-target 2026-06-30 row MUST NOT hijack 2026-09-01 into NO_ANCHOR!
    hr_hijack = hr + [_mk_hr("510300", "2026-06-30", "2026-08-29", 5.0e8, entity_tier="", holder_rank=1)]
    b2_hj = compute_reduction_lower_bound_series(etf_daily_rows=etf_rows, holdings_raw_rows=hr_hijack, etf_meta=meta)
    assert b2_hj["2026-09-01"]["strict_replay_state"] == "READY"
    assert b2_hj["2026-09-01"]["anchor_report_date"] == "2025-12-31"

    # 3. Feeder whitelist gate in post_review: 510300 uses database_guard, 510310 (feeder_verified=False) falls back to wide!
    pr_ok = compute_reduction_bound_post_review(
        etf_daily_rows=etf_rows, holdings_raw_rows=hr, gross_flows_rows=gmbd, holder_structure_rows=struct_rows, report_pub_events=pub_events, etf_meta=meta
    )
    assert len(pr_ok) == 1
    rv = pr_ok[0]
    assert rv["struct_direct_verified_etfs"] == 1
    assert rv["struct_direct_fallback_codes"] == ["510310"]
    assert rv["struct_direct_lb_yi"] > rv["struct_inst_lb_yi"]

    # 4. Drop anchor date 2025-12-31 -> independent calendar detects missing anchor -> NO_ANCHOR!
    b2_no_anc = compute_reduction_lower_bound_series(
        etf_daily_rows=[r for r in etf_rows if r["trade_date"] != "2025-12-31"],
        holdings_raw_rows=hr,
        etf_meta=meta,
    )
    assert b2_no_anc["2026-06-30"]["strict_replay_state"] == "NO_ANCHOR"


@pytest.mark.skipif(not HAS_PROD_DB, reason="Local data/gjdjk.db not present")
def test_p1_1_database_guard_13250_71_parity_on_real_gjdjk_db() -> None:
    """只读核验本地库 2026H1 披露后复核精确复现 GPT legacy 11,797.67 亿与 database_guard 13,250.71 亿（15 只 >= 20 亿）."""
    conn = sqlite3.connect(f"file:{PROD_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        read = lambda tbl: [dict(r) for r in conn.execute("SELECT * FROM " + tbl)]
        d = read("etf_daily")
        h = read("etf_holdings_raw")
        g = read("etf_gross_flows")
        s = read("etf_holder_structure")
        a = read("etf_aux_events")
        for r in a:
            r["payload"] = json.loads(r["payload_json"] or "{}")
    finally:
        conn.close()

    pr = compute_reduction_bound_post_review(
        etf_daily_rows=d,
        holdings_raw_rows=h,
        gross_flows_rows=g,
        holder_structure_rows=s,
        report_pub_events=a,
        etf_meta=get_etf_map(),
    )
    h1 = next(r for r in pr if r["quarter_end"] == "2026-06-30")
    assert h1["struct_inst_lb_yi"] == 11797.67
    assert h1["struct_direct_lb_yi"] == 13250.71
    assert h1["struct_direct_at_least_20yi"] == 15
    assert h1["struct_direct_verified_etfs"] == 31
    assert h1["struct_direct_fallback_codes"] == []


# ---------------------------------------------------------------------------
# P0-3: Cutover non-stamping, bogus BM cleanup, prior_snap_min removal,
#       revision audit, immutability triggers, & sync post-commit freeze
# ---------------------------------------------------------------------------


def test_p0_3_cutover_non_stamping_cleanup_triggers_revision_audit_and_sync_freeze(tmp_path: Path) -> None:
    # 1. Legacy v4.6.0 DB upgrade: 58-style rows tagged historical_replay, bogus 12-15T07:02:46..49 cleaned to NULL, triggers installed
    legacy_path = tmp_path / "legacy_v460.db"
    with sqlite3.connect(str(legacy_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE benchmark_daily (
                trade_date TEXT NOT NULL, code TEXT NOT NULL, name TEXT, close REAL, pct_chg REAL,
                amount REAL, volume REAL, volume_unit TEXT DEFAULT '', data_source TEXT DEFAULT '',
                first_seen_at TEXT, updated_at TEXT, PRIMARY KEY (trade_date, code)
            );
            INSERT INTO benchmark_daily VALUES
                ('2026-12-14', '000300', '沪深300', 4000.0, 0.1, 1e10, 1e10, 'sina_shares', 'sina_json', '2026-12-15T07:02:46+08:00', '2026-12-15 07:02:46'),
                ('2026-12-14', '000016', '上证50', 2600.0, 0.1, 5e9, 5e9, 'sina_shares', 'sina_json', '2026-12-15T07:02:49+08:00', '2026-12-15 07:02:49'),
                ('2026-12-15', '000300', '沪深300', 4010.0, 0.2, 1e10, 1e10, 'sina_shares', 'sina_json', '2026-12-15T15:20:00+08:00', '2026-12-15 15:20:00');
            CREATE TABLE shadow_evidence_ledger (
                trade_date TEXT NOT NULL, module_name TEXT NOT NULL, code_hash TEXT NOT NULL,
                param_hash TEXT NOT NULL, data_ready_at TEXT, earliest_next_close TEXT NOT NULL,
                recorded_at TEXT NOT NULL, state TEXT NOT NULL, side INTEGER, payload_json TEXT NOT NULL,
                PRIMARY KEY (trade_date, module_name, code_hash, param_hash)
            );
            INSERT INTO shadow_evidence_ledger VALUES
                ('2026-12-11', 'hs300_corroboration', 'oldhash', 'oldparam', NULL, '2026-12-14T15:00:00+08:00',
                 '2026-12-14T23:30:00+08:00', 'ABSTAIN', NULL, '{"timestamps_proven":false}');
            """
        )
        conn.commit()

    db = Database(legacy_path)
    with db.connect() as conn:
        bm_14_300 = conn.execute("SELECT first_seen_at FROM benchmark_daily WHERE trade_date='2026-12-14' AND code='000300'").fetchone()[0]
        bm_14_016 = conn.execute("SELECT first_seen_at FROM benchmark_daily WHERE trade_date='2026-12-14' AND code='000016'").fetchone()[0]
        bm_15_300 = conn.execute("SELECT first_seen_at FROM benchmark_daily WHERE trade_date='2026-12-15' AND code='000300'").fetchone()[0]
    assert bm_14_300 is None
    assert bm_14_016 is None
    assert bm_15_300 == "2026-12-15T15:20:00+08:00"

    # Existing ledger row preserved & tagged historical_replay
    ledger = db.get_shadow_ledger_entries()
    assert len(ledger) == 1
    assert ledger[0]["record_kind"] == "historical_replay"
    assert ledger[0]["timestamps_proven"] is False

    # Immutability triggers MUST block UPDATE and DELETE on shadow_evidence_ledger AND input_revision_log
    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute("UPDATE shadow_evidence_ledger SET state = 'CORROBORATED' WHERE trade_date = '2026-12-11'")
    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute("DELETE FROM shadow_evidence_ledger WHERE trade_date = '2026-12-11'")

    # 2. Cutover non-stamping: re-upserting pre-cutover 2026-12-14 on 2026-12-15 MUST keep first_seen_at = NULL!
    with patch("src.db._now_bj_iso", return_value="2026-12-15T18:00:00+08:00"):
        db.upsert_benchmark_rows([{"code": "000300", "trade_date": "2026-12-14", "close": 4000.0, "volume": 1e10, "amount": 1e10, "volume_unit": "sina_shares", "data_source": "sina_json"}])
        db.upsert_etf_daily_rows([_mk_etf("510300", "2026-12-14", 1.0e10, nav=4.0, share_source="sse")])
        db.upsert_gross_flows([{"code": "510300", "report_date": "2026-06-30", "published_at": "2026-07-21", "end_shares_yi": 100.0}])
        db.upsert_control_etf_daily([{"code": "515390", "trade_date": "2026-12-14", "total_shares": 1e9, "nav": 1.0}])
        db.upsert_aux_events([{"event_id": "ev:hist", "event_type": "REPORT_PUB", "code": "510300", "event_date": "2026-06-30", "published_at": "2026-08-31"}])
        db.upsert_announcements([{"ann_id": "ann:hist", "publish_date": "2025-04-08", "title": "历史公告"}])
    with db.connect() as conn:
        assert conn.execute("SELECT first_seen_at FROM benchmark_daily WHERE trade_date='2026-12-14' AND code='000300'").fetchone()[0] is None
        etf_14 = conn.execute("SELECT first_seen_at, shares_first_seen_at, nav_first_seen_at FROM etf_daily WHERE trade_date='2026-12-14' AND code='510300'").fetchone()
        assert tuple(etf_14) == (None, None, None)
        assert conn.execute("SELECT first_seen_at FROM etf_gross_flows WHERE code='510300'").fetchone()[0] is None
        assert conn.execute("SELECT first_seen_at FROM control_etf_daily WHERE code='515390'").fetchone()[0] is None
        assert conn.execute("SELECT first_seen_at FROM etf_aux_events WHERE event_id='ev:hist'").fetchone()[0] is None
        assert conn.execute("SELECT first_seen_at FROM announcements WHERE ann_id='ann:hist'").fetchone()[0] is None

    # 3. replace_holdings_raw_snapshots: NO prior_snap_min backdating for new rank!
    with patch("src.db._now_bj_iso", return_value="2026-12-15T10:00:00+08:00"):
        db.replace_holdings_raw_snapshots([_mk_hr("510300", "2026-12-31", "2027-03-30", 5e9, holder_rank=1)])
    with patch("src.db._now_bj_iso", return_value="2026-12-16T10:00:00+08:00"):
        db.replace_holdings_raw_snapshots([
            _mk_hr("510300", "2026-12-31", "2027-03-30", 5e9, holder_rank=1),
            _mk_hr("510300", "2026-12-31", "2027-03-30", 2e9, holder_rank=2),
        ])
    hr_rows = {r["holder_rank"]: r for r in db.get_all_holdings_raw()}
    assert hr_rows[1]["first_seen_at"] == "2026-12-15T10:00:00+08:00"
    assert hr_rows[2]["first_seen_at"] == "2026-12-16T10:00:00+08:00"  # NOT backdated to 12-15!

    # 4. Revision audit & immutability on input_revision_log (preventing revision time-travel!)
    with patch("src.db._now_bj_iso", return_value="2026-12-15T20:00:00+08:00"):
        db.upsert_etf_daily_rows([_mk_etf("510300", "2026-12-15", 1.0e10, nav=4.0, share_source="sse")])
    with patch("src.db._now_bj_iso", return_value="2026-12-17T17:00:00+08:00"):
        db.patch_etf_daily_rows([{"code": "510300", "trade_date": "2026-12-15", "total_shares": 1.01e10, "share_source": "sse"}])
    etf_15 = db.get_etf_daily_by_date("2026-12-15")[0]
    assert etf_15["shares_first_seen_at"] == "2026-12-15T20:00:00+08:00"  # original first_seen preserved!
    assert etf_15["last_revised_at"] == "2026-12-17T17:00:00+08:00"
    revs = db.get_input_revision_logs(table_name="etf_daily", record_key="2026-12-15:510300")
    assert len(revs) == 1
    assert revs[0]["field_name"] == "total_shares"
    assert revs[0]["observed_at"] == "2026-12-17T17:00:00+08:00"

    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute("UPDATE input_revision_log SET new_val = '0'")
    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute("DELETE FROM input_revision_log")


def test_p0_3_prospective_ledger_strict_timestamps_proven_no_recent_drop_and_manifest_hash() -> None:
    manifest = get_sidecar_code_manifest()
    assert len(manifest["code_hash"]) == 16
    assert get_sidecar_code_hash() == manifest["code_hash"]
    for req_file in (
        "src/sidecar_evidence.py",
        "src/analyzer.py",
        "src/direction_engine.py",
        "src/fetchers/market.py",
        "src/fetchers/holdings_ann.py",
        "src/trading_calendar.py",
        "config/watchlist.yaml",
        "config/a_share_holidays.yaml",
    ):
        assert req_file in manifest["files"]

    # Prospective series (>= 2026-12-15):
    # - 2026-12-15: proven on-time -> prospective_frozen (AND survives recent_days=1!)
    # - 2026-12-16: settled but timestamps_proven=False -> UNPROVEN_TIMESTAMP (prospective_audit, NEVER prospective_frozen!)
    # - 2026-12-17: INCOMPLETE -> prospective_audit
    # - 2026-12-18: proven late arrival (ready_at 16:30 > earliest 15:00) -> late_arrival
    hs_series = {
        "2026-12-15": {
            "trade_date": "2026-12-15",
            "strict_replay_state": "ABSTAIN",
            "side": None,
            "earliest_next_close": "2026-12-16T15:00:00+08:00",
            "data_ready_at": "2026-12-15T20:00:00+08:00",
            "timestamps_proven": True,
        },
        "2026-12-16": {
            "trade_date": "2026-12-16",
            "strict_replay_state": "CORROBORATED",
            "side": 1,
            "earliest_next_close": "2026-12-17T15:00:00+08:00",
            "data_ready_at": "2026-12-16T20:00:00+08:00",
            "timestamps_proven": False,
        },
        "2026-12-17": {
            "trade_date": "2026-12-17",
            "strict_replay_state": "INCOMPLETE",
            "side": None,
            "earliest_next_close": "2026-12-18T15:00:00+08:00",
            "data_ready_at": None,
            "timestamps_proven": False,
        },
        "2026-12-18": {
            "trade_date": "2026-12-18",
            "strict_replay_state": "WATCH",
            "side": 1,
            "earliest_next_close": "2026-12-21T15:00:00+08:00",
            "data_ready_at": "2026-12-21T16:30:00+08:00",
            "timestamps_proven": True,
        },
    }
    entries = build_frozen_shadow_ledger_entries(
        hs300_series=hs_series,
        reduction_series={},
        asof=datetime(2026, 12, 22, 16, 0, tzinfo=BEIJING_TZ),
        recent_days=1,  # MUST NOT silently drop 12-15..12-17 because all >= cutover 2026-12-15!
        provenance_cutover_date="2026-12-15",
    )
    by_d = {e["trade_date"]: e for e in entries}
    assert set(by_d.keys()) == {"2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"}
    assert by_d["2026-12-15"]["record_kind"] == "prospective_frozen"
    assert by_d["2026-12-15"]["timestamps_proven"] is True
    assert by_d["2026-12-16"]["record_kind"] == "prospective_audit"
    assert by_d["2026-12-16"]["state"] == "UNPROVEN_TIMESTAMP"
    assert by_d["2026-12-17"]["record_kind"] == "prospective_audit"
    assert by_d["2026-12-17"]["state"] == "INCOMPLETE"
    assert by_d["2026-12-18"]["record_kind"] == "late_arrival"
    assert by_d["2026-12-18"]["state"] == "WATCH"


def test_p0_3_b2_late_path_timestamp_blocks_early_freeze() -> None:
    meta = {"510300": {"listed_date": "2012-05-28"}}
    dates = ["2025-12-31", "2026-11-24", "2026-11-25", "2026-11-26"]
    etfs = [
        _mk_etf("510300", "2025-12-31", 100e8, nav=4.0, shares_ts="2025-12-31T20:00:00+08:00", nav_ts="2025-12-31T19:00:00+08:00"),
        # Path row on 11-24 arrived LATE on 12-16 17:00!
        _mk_etf("510300", "2026-11-24", 40e8, nav=4.0, shares_ts="2026-12-16T17:00:00+08:00", nav_ts="2026-11-24T19:00:00+08:00"),
        _mk_etf("510300", "2026-11-25", 40e8, nav=4.0, shares_ts="2026-11-25T20:00:00+08:00", nav_ts="2026-11-25T19:00:00+08:00"),
        _mk_etf("510300", "2026-11-26", 40e8, nav=4.0, shares_ts="2026-11-26T20:00:00+08:00", nav_ts="2026-11-26T19:00:00+08:00"),
    ]
    # Anchor first_seen_at is NULL!
    hr = [_mk_hr("510300", "2025-12-31", "2026-03-31", 80e8, first_seen_at=None)]
    rb = compute_reduction_lower_bound_series(
        etf_daily_rows=etfs,
        holdings_raw_rows=hr,
        etf_meta=meta,
        trading_calendar=dates,
        asof=datetime(2026, 12, 17, 15, 0, tzinfo=BEIJING_TZ),
    )
    assert rb["2026-11-25"]["data_ready_at"] == "2026-12-16T17:00:00+08:00"
    assert rb["2026-11-25"]["timestamps_proven"] is False
    # Freezing at 2026-11-26 15:00 MUST yield 0 entries (blocked by 12-16 late path arrival!)
    assert build_frozen_shadow_ledger_entries(
        hs300_series={},
        reduction_series=rb,
        asof=datetime(2026, 11, 26, 15, 0, tzinfo=BEIJING_TZ),
    ) == []


# ---------------------------------------------------------------------------
# P0-4 + P1-2: Unified API frozen view, candidate rollback, revision_diff,
#              main_verdict parallel freeze & /api/shadow-ledger
# ---------------------------------------------------------------------------


def test_p0_4_unified_api_clock_rollback_frozen_primary_view_and_shadow_ledger_endpoint(tmp_path: Path) -> None:
    db = Database(tmp_path / "api_unified.db")
    cfg = load_watchlist()
    # Seed pre-cutover baseline (2025-12-31, 2026-12-14) + prospective Day 1 (2026-12-15)
    pre_dates = ["2025-12-31", "2026-12-14"]
    with patch("src.db._now_bj_iso", return_value="2026-12-15T08:00:00+08:00"):
        db.upsert_benchmark_rows(_mk_bm(pre_dates, vol=1.0e10))
        pre_etfs = []
        for e in cfg["etfs"]:
            src = "sse" if e["exchange"] == "SH" else "szse"
            for d in pre_dates:
                pre_etfs.append(_mk_etf(e["code"], d, 5.0e10, nav=4.0, share_source=src))
        db.upsert_etf_daily_rows(pre_etfs)
        db.replace_holdings_raw_snapshots([_mk_hr(c, "2025-12-31", "2026-03-31", 2.0e10) for c in HS300_SIDECAR_CODES])
    # Register pre-cutover baseline snapshot before prospective trading starts
    snap = db.register_pre_cutover_baseline("2026-12-15")
    assert len(snap["sha256"]) == 64

    # Prospective 2026-12-15 arrives with real timestamps at 20:00 (big coordinated buy!)
    with patch("src.db._now_bj_iso", return_value="2026-12-15T20:00:00+08:00"):
        db.upsert_benchmark_rows(_mk_bm(["2026-12-15"], vol=1.0e10))
        d15_etfs = []
        for e in cfg["etfs"]:
            src = "sse" if e["exchange"] == "SH" else "szse"
            bump = 6.0e8 if e["code"] in HS300_SIDECAR_CODES else 0.0
            d15_etfs.append(_mk_etf(e["code"], "2026-12-15", 5.0e10 + bump, nav=4.0, share_source=src))
        db.upsert_etf_daily_rows(d15_etfs)

    svc = SyncService(db)
    svc.analyzer.recompute_all()
    # Freeze after T+1 close (2026-12-16 15:05) -> must freeze ALL 5 modules (main_verdict, B1 V, B1 rob, B1 floorrob, B2)!
    inserted = svc._record_frozen_shadow_ledger(now=datetime(2026, 12, 16, 15, 5, tzinfo=BEIJING_TZ))
    assert inserted >= 4

    ledger_rows = db.get_shadow_ledger_entries(start_date="2026-12-15", end_date="2026-12-15")
    mods_frozen = {r["module_name"]: r for r in ledger_rows}
    assert mods_frozen["hs300_corroboration"]["record_kind"] == "prospective_frozen"
    assert mods_frozen["hs300_corroboration"]["state"] == "CORROBORATED"
    assert mods_frozen["hs300_corroboration_rob"]["record_kind"] == "prospective_frozen"
    assert mods_frozen["main_verdict"]["record_kind"] == "prospective_frozen"
    assert mods_frozen["main_verdict"]["payload"]["etf_pool_count"] == 31
    assert "active_settings_snapshot" in mods_frozen["main_verdict"]["payload"]

    client = TestClient(create_app(db, svc))

    # 1. Unified as_of gating BEFORE 12-16 15:00 -> top-level, latest.meta, /api/logs, /api/logs/{date} ALL WAIT/PREVIEW & rolled back candidates!
    asof_pre = "2026-12-16T14:59:59+08:00"
    dash_pre = client.get("/api/dashboard", params={"trade_date": "2026-12-15", "as_of": asof_pre}).json()
    logs_pre = client.get("/api/logs", params={"start_date": "2026-12-15", "end_date": "2026-12-15", "as_of": asof_pre}).json()["items"][0]
    det_pre = client.get("/api/logs/2026-12-15", params={"as_of": asof_pre}).json()["log"]

    for obj in (
        dash_pre["sidecar_evidence"]["hs300_corroboration"],
        dash_pre["latest"]["meta"]["sidecar_evidence"]["hs300_corroboration"],
        logs_pre["meta"]["sidecar_evidence"]["hs300_corroboration"],
        det_pre["meta"]["sidecar_evidence"]["hs300_corroboration"],
    ):
        assert obj["strict_replay_state"] == "WAIT"
        assert obj["freeze_status"] == "PREVIEW"
        assert obj["semiannual_large_buy_candidates"]["corroborated_buy_days"] == 0  # rolled back!

    # 2. After freeze (12-16 15:06) -> ALL endpoints serve FROZEN CORROBORATED!
    asof_post = "2026-12-16T15:06:00+08:00"
    dash_post = client.get("/api/dashboard", params={"trade_date": "2026-12-15", "as_of": asof_post}).json()
    assert dash_post["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"] == "CORROBORATED"
    assert dash_post["sidecar_evidence"]["hs300_corroboration"]["freeze_status"] == "FROZEN"
    assert dash_post["sidecar_evidence"]["hs300_corroboration"]["frozen_at"] == "2026-12-16T15:05:00+08:00"
    assert dash_post["latest"]["meta"]["sidecar_evidence"]["hs300_corroboration"]["freeze_status"] == "FROZEN"

    # 3. Post-freeze vendor revision on 2026-12-17 flips recomputation from CORROBORATED -> ABSTAIN,
    #    yet API MUST STILL serve frozen CORROBORATED as primary view + attach revision_diff!
    with patch("src.db._now_bj_iso", return_value="2026-12-17T17:00:00+08:00"):
        db.patch_etf_daily_rows(
            [{"code": c, "trade_date": "2026-12-15", "total_shares": 5.0e10, "share_source": "sse" if c.startswith("5") else "szse"} for c in HS300_SIDECAR_CODES]
        )
    svc.analyzer.recompute_all()
    svc._record_frozen_shadow_ledger(now=datetime(2026, 12, 17, 17, 5, tzinfo=BEIJING_TZ))

    dash_rev = client.get("/api/dashboard", params={"trade_date": "2026-12-15", "as_of": "2026-12-17T18:00:00+08:00"}).json()
    hs_rev = dash_rev["sidecar_evidence"]["hs300_corroboration"]
    assert hs_rev["strict_replay_state"] == "CORROBORATED"  # Frozen official view preserved!
    assert hs_rev["freeze_status"] == "FROZEN"
    assert hs_rev["effective_gate_at"] == "2026-12-16T15:00:00+08:00"  # NOT overwritten by 12-17 revision!
    assert hs_rev["revision_diff"]["detected"] is True
    assert hs_rev["revision_diff"]["frozen_state"] == "CORROBORATED"
    assert hs_rev["revision_diff"]["recomputed_state"] == "ABSTAIN"

    # 3b. Querying strictly BETWEEN freeze (12-16 15:05) and revision (12-17 17:00) MUST serve FROZEN CORROBORATED
    #     with ZERO future revision_diff leak and NEVER regress to WAIT/PREVIEW!
    dash_mid = client.get("/api/dashboard", params={"trade_date": "2026-12-15", "as_of": "2026-12-16T16:00:00+08:00"}).json()
    hs_mid = dash_mid["sidecar_evidence"]["hs300_corroboration"]
    assert hs_mid["strict_replay_state"] == "CORROBORATED"
    assert hs_mid["freeze_status"] == "FROZEN"
    assert hs_mid["effective_gate_at"] == "2026-12-16T15:00:00+08:00"
    assert hs_mid.get("revision_diff") is None

    # 3c. Explicit as_of without trade_date MUST NOT return a future trade_date (2026-12-15) when as_of is 2026-12-14!
    dash_asof_14 = client.get("/api/dashboard", params={"as_of": "2026-12-14T22:00:00+08:00"}).json()
    assert dash_asof_14["as_of_date"] == "2026-12-14"

    # 4. Read-only /api/shadow-ledger endpoint exposes counts, revision_audit, input_revision_log,
    #    and ZERO bogus late_arrival rows on an already-prospective_frozen day!
    sl_resp = client.get("/api/shadow-ledger").json()
    assert sl_resp["provenance_cutover_date"] == "2026-12-15"
    assert sl_resp["revision_log_count"] >= 4
    assert sl_resp["counts_by_kind"].get("prospective_frozen", 0) >= 3
    assert sl_resp["counts_by_kind"].get("revision_audit", 0) >= 1
    assert sl_resp["counts_by_kind"].get("late_arrival", 0) == 0
    assert "src/sidecar_evidence.py" in sl_resp["code_manifest"]["files"]

    # 5. Future code_hash upgrade MUST NOT mint duplicate prospective_frozen / late_arrival rows for already-frozen 2026-12-15!
    before_frozen_cnt = sl_resp["counts_by_kind"].get("prospective_frozen", 0)
    with patch("src.sidecar_evidence.get_sidecar_code_hash", return_value="future_v462_hash"), patch(
        "src.sync_service.get_sidecar_code_hash", return_value="future_v462_hash"
    ):
        svc._record_frozen_shadow_ledger(now=datetime(2026, 12, 20, 18, 0, tzinfo=BEIJING_TZ))
    sl_after_upgrade = client.get("/api/shadow-ledger").json()
    assert sl_after_upgrade["counts_by_kind"].get("prospective_frozen", 0) == before_frozen_cnt
    assert sl_after_upgrade["counts_by_kind"].get("late_arrival", 0) == 0


# ---------------------------------------------------------------------------
# P1-1 cyrjg 0 < internal_pct <= 0.2% edge fix + P1-3 protocol helpers
# ---------------------------------------------------------------------------


def test_p1_1_cyrjg_small_internal_pct_and_p1_3_prospective_protocol_helpers(tmp_path: Path) -> None:
    # 0 < internal_pct <= 0.2% edge cases
    inc_a, w_a, d_a = classify_cyrjg_structure(80.0, 20.0, 0.15, 100.0)
    assert inc_a == 1 and w_a == 80.0e8 and d_a == 79.85e8
    inc_b, w_b, d_b = classify_cyrjg_structure(79.85, 20.0, 0.15, 100.0)
    assert inc_b == 0 and w_b == 80.0e8 and d_b == 79.85e8
    inc_tie, w_tie, d_tie = classify_cyrjg_structure(80.0, 19.95, 0.10, 100.0)
    assert inc_tie == -1 and w_tie == 80.05e8 and d_tie == 80.0e8

    # Protocol doc exists
    proto_doc = Path(__file__).resolve().parent.parent / "docs" / "PROSPECTIVE_EVAL_PROTOCOL.md"
    assert proto_doc.is_file()
    txt = proto_doc.read_text(encoding="utf-8")
    assert "Manski" in txt and "0.05" in txt and "(-20" in txt

    # One-sided 95% exact lower bound 0.05^(1/n)
    assert compute_one_sided_95_precision_lb(0) is None
    assert compute_one_sided_95_precision_lb(10) == pytest.approx(0.741134, abs=1e-4)
    assert compute_one_sided_95_precision_lb(29) == pytest.approx(0.901862, abs=1e-4)

    # Manski bounds
    mb = compute_manski_precision_bounds(8, 2, 5)
    assert mb["N"] == 15
    assert mb["identified_precision"] == pytest.approx(0.8, abs=1e-6)
    assert mb["identification_coverage"] == pytest.approx(10 / 15, abs=1e-6)
    assert mb["manski_lower"] == pytest.approx(8 / 15, abs=1e-6)
    assert mb["manski_upper"] == pytest.approx(13 / 15, abs=1e-6)
    mb_zero = compute_manski_precision_bounds(0, 0, 0)
    assert mb_zero["identified_precision"] is None and mb_zero["manski_lower"] is None

    # Verifiable quiet interval strictly inside (-20, +20)
    assert is_verifiable_quiet_interval(-19.5, 18.2) is True
    assert is_verifiable_quiet_interval(-20.0, 10.0) is False
    assert is_verifiable_quiet_interval(-5.0, 20.0) is False
    assert is_verifiable_quiet_interval(None, 5.0) is False

    # Cluster deduplication
    clusters = deduplicate_event_clusters(
        [
            {"trade_date": "2026-12-15", "side": 1, "code": "510300", "anchor_report_date": "2025-12-31"},
            {"trade_date": "2026-12-16", "side": 1, "code": "510310", "anchor_report_date": "2025-12-31"},
            {"trade_date": "2027-01-10", "side": -1, "code": "510300", "anchor_report_date": "2025-12-31"},
        ]
    )
    assert len(clusters) == 2
    assert clusters[0]["event_count"] == 2

    # Promotion gates
    gate_pass = evaluate_prospective_promotion_gates(
        {
            "precision": 0.92,
            "paired_precision_diff_ci_low": 0.02,
            "recall_diff_ci_low": -0.02,
            "median_delay_delta_days": 0.5,
            "independent_clusters": 10,
            "manski_lower": 0.85,
        },
        {"precision": 0.85, "manski_upper": 0.80},
    )
    assert gate_pass["passed_all_gates"] is True
    assert gate_pass["milestone"] == "FULL_REPLACEMENT_REVIEW_READY"

    gate_reversed = evaluate_prospective_promotion_gates(
        {
            "precision": 0.92,
            "paired_precision_diff_ci_low": 0.02,
            "recall_diff_ci_low": -0.02,
            "median_delay_delta_days": 0.5,
            "independent_clusters": 10,
            "manski_lower": 0.70,  # Unknowns can reverse vs baseline upper 0.80!
        },
        {"precision": 0.85, "manski_upper": 0.80},
    )
    assert gate_reversed["passed_all_gates"] is False
    assert gate_reversed["checks"]["manski_no_reversal"] is False

    # Offline ledger summary helper on temp DB
    db_s = Database(tmp_path / "summary.db")
    s_out = summarize_prospective_ledger(db_s.db_path)
    assert s_out["cutover_date"] == "2026-12-15"
    assert s_out["total_rows"] == 0


def test_p0_3_sync_post_commit_clock_avoids_self_lock_and_logs_errors(tmp_path: Path) -> None:
    """验证同步尾调用 _record_frozen_shadow_ledger 使用提交后新鲜 _beijing_now() 避免自锁，且异常时记入 ERROR 审计行而非静默吞错."""
    db = Database(tmp_path / "sync_self_lock.db")
    cfg = load_watchlist()
    # Pre-cutover baseline + prospective 2026-12-15
    with patch("src.db._now_bj_iso", return_value="2026-12-15T08:00:00+08:00"):
        db.upsert_benchmark_rows(_mk_bm(["2025-12-31", "2026-12-14"], vol=1.0e10))
        pre_etfs = []
        for e in cfg["etfs"]:
            src = "sse" if e["exchange"] == "SH" else "szse"
            for d in ("2025-12-31", "2026-12-14"):
                pre_etfs.append(_mk_etf(e["code"], d, 5.0e10, nav=4.0, share_source=src))
        db.upsert_etf_daily_rows(pre_etfs)
        db.replace_holdings_raw_snapshots([_mk_hr(c, "2025-12-31", "2026-03-31", 2.0e10) for c in HS300_SIDECAR_CODES])
    db.register_pre_cutover_baseline("2026-12-15")

    # Simulate sync starting at 2026-12-16 15:01:00, DB writes committing at 15:01:30,
    # and post-commit _record_frozen_shadow_ledger capturing fresh 15:01:35 (NOT stale 15:01:00!)
    start_now = datetime(2026, 12, 16, 15, 1, 0, tzinfo=BEIJING_TZ)
    commit_iso = "2026-12-16T15:01:30+08:00"
    post_commit_now = datetime(2026, 12, 16, 15, 1, 35, tzinfo=BEIJING_TZ)

    with patch("src.db._now_bj_iso", return_value=commit_iso):
        db.upsert_benchmark_rows(_mk_bm(["2026-12-15"], vol=1.0e10))
        d15_etfs = [
            _mk_etf(e["code"], "2026-12-15", 5.0e10, nav=4.0, share_source="sse" if e["exchange"] == "SH" else "szse")
            for e in cfg["etfs"]
        ]
        db.upsert_etf_daily_rows(d15_etfs)

    svc = SyncService(db)
    svc.analyzer.recompute_all()

    # Passing stale start_now (15:01:00 < data_ready_at 15:01:30) would self-lock (0 settled entries)!
    # Passing post_commit_now (or now=None calling fresh _beijing_now()) succeeds!
    with patch("src.sync_service._beijing_now", return_value=post_commit_now):
        inserted = svc._record_frozen_shadow_ledger(now=None)
    assert inserted >= 3
    rows_15 = {r["module_name"]: r for r in db.get_shadow_ledger_entries(start_date="2026-12-15", end_date="2026-12-15")}
    assert rows_15["hs300_corroboration"]["record_kind"] == "late_arrival"
    assert rows_15["hs300_corroboration"]["recorded_at"] == "2026-12-16T15:01:35+08:00"
    assert rows_15["hs300_corroboration"]["data_ready_at"] == "2026-12-16T15:01:30+08:00"
    assert start_now < post_commit_now

    # Error path MUST NOT swallow silently: records last_ledger_error and appends ERROR audit row
    with patch.object(db, "get_all_etf_daily", side_effect=RuntimeError("simulated ledger failure")):
        ret = svc._record_frozen_shadow_ledger(now=datetime(2026, 12, 18, 16, 0, tzinfo=BEIJING_TZ))
    assert ret == 0
    assert "simulated ledger failure" in str(svc.state.get("last_ledger_error") or "")
    err_rows = db.get_shadow_ledger_entries(module_name="ledger_sync", record_kind="prospective_audit")
    assert len(err_rows) == 1
    assert err_rows[0]["state"] == "ERROR"


@pytest.mark.skipif(not HAS_PROD_DB, reason="Local data/gjdjk.db not present")
def test_p0_4_real_db_1125_clock_rollback_13_to_12_and_1214_settle_at_1215_1600(tmp_path: Path) -> None:
    """在本地库只读副本上复现 GPT ui_audit/ledger_audit：11-25 在 11-26 14:59:59 回滚候选 13->12 且各接口一致；12-14 在 12-15 16:00 不再卡 WAIT."""
    from contextlib import closing

    tmp_db = tmp_path / "gjdjk_copy.db"
    # 使用只读 SQLite 在线备份复制临时副本（WAL 安全且绝不触碰 data/gjdjk.db），
    # 并裁剪到 2026-12-14 收盘快照边界（移除 >= 2026-12-15 未来行及事后修订时间戳），
    # 防止实盘库随日常同步增长后破坏该时间边界回归用例。
    with (
        closing(sqlite3.connect(f"{PROD_DB.resolve().as_uri()}?mode=ro", uri=True)) as src_conn,
        closing(sqlite3.connect(str(tmp_db))) as dst_conn,
    ):
        src_conn.backup(dst_conn)
        for tbl in ("etf_daily", "benchmark_daily", "control_etf_daily", "daily_logs", "etf_inventory_daily", "user_notes"):
            dst_conn.execute(f"DELETE FROM {tbl} WHERE trade_date > '2026-12-14'")
        dst_conn.execute(
            "UPDATE etf_daily SET first_seen_at = NULL, shares_first_seen_at = NULL, "
            "nav_first_seen_at = NULL, last_revised_at = NULL"
        )
        dst_conn.execute("UPDATE benchmark_daily SET first_seen_at = NULL, last_revised_at = NULL")
        dst_conn.execute("UPDATE control_etf_daily SET first_seen_at = NULL, last_revised_at = NULL")
        dst_conn.execute(
            "DELETE FROM etf_aux_events WHERE COALESCE(NULLIF(published_at, ''), event_date) > '2026-12-14'"
        )
        dst_conn.execute("UPDATE etf_aux_events SET first_seen_at = NULL, last_revised_at = NULL")
        dst_conn.execute(
            "DELETE FROM announcements WHERE COALESCE(NULLIF(publish_date, ''), substr(created_at, 1, 10)) > '2026-12-14'"
        )
        dst_conn.execute("UPDATE announcements SET first_seen_at = NULL, last_revised_at = NULL")
        for tbl in ("etf_holdings", "etf_holdings_raw", "etf_gross_flows", "etf_holder_structure"):
            dst_conn.execute(
                f"DELETE FROM {tbl} WHERE COALESCE(NULLIF(published_at, ''), report_date) > '2026-12-14'"
            )
            cols = {r[1] for r in dst_conn.execute(f"PRAGMA table_info({tbl})")}
            sets = [f"{c} = NULL" for c in ("first_seen_at", "last_revised_at") if c in cols]
            if sets:
                dst_conn.execute(f"UPDATE {tbl} SET {', '.join(sets)}")
        dst_conn.commit()

    db = Database(tmp_db)
    svc = SyncService(db)
    svc.analyzer.recompute_all()
    client = TestClient(create_app(db, svc))

    # 1. 2026-11-25 at 2026-11-26 14:59:59 -> ALL endpoints WAIT/PREVIEW & corroborated_buy_days == 12!
    t = "2026-11-25"
    pre = "2026-11-26T14:59:59+08:00"
    d_pre = client.get("/api/dashboard", params={"trade_date": t, "as_of": pre}).json()
    l_pre = client.get("/api/logs", params={"start_date": t, "end_date": t, "as_of": pre}).json()["items"][0]
    det_pre = client.get(f"/api/logs/{t}", params={"as_of": pre}).json()["log"]

    for hs_obj in (
        d_pre["sidecar_evidence"]["hs300_corroboration"],
        d_pre["latest"]["meta"]["sidecar_evidence"]["hs300_corroboration"],
        l_pre["meta"]["sidecar_evidence"]["hs300_corroboration"],
        det_pre["meta"]["sidecar_evidence"]["hs300_corroboration"],
    ):
        assert hs_obj["strict_replay_state"] == "WAIT"
        assert hs_obj["freeze_status"] == "PREVIEW"
        assert hs_obj["semiannual_large_buy_candidates"]["corroborated_buy_days"] == 12

    # At 2026-11-26 15:00:00 -> ALL settle to CORROBORATED & corroborated_buy_days == 13!
    post = "2026-11-26T15:00:00+08:00"
    d_post = client.get("/api/dashboard", params={"trade_date": t, "as_of": post}).json()
    assert d_post["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"] == "CORROBORATED"
    assert d_post["sidecar_evidence"]["hs300_corroboration"]["semiannual_large_buy_candidates"]["corroborated_buy_days"] == 13

    # 2. 2026-12-14 at 2026-12-15 16:00:00 (no 12-15 market row!) -> settles cleanly (NOT WAIT)!
    d_1214_post = client.get("/api/dashboard", params={"as_of": "2026-12-15T16:00:00+08:00"}).json()
    assert d_1214_post["as_of_date"] == "2026-12-14"
    assert d_1214_post["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"] != "WAIT"
    assert d_1214_post["sidecar_evidence"]["reduction_lower_bound"]["strict_replay_state"] == "READY"
    assert d_1214_post["latest"]["meta"]["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"] == (
        d_1214_post["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"]
    )


# ---------------------------------------------------------------------------
# Adversarial Regression Tests (same-batch upsert keys, prev_d provenance,
# intraday post_review gating, future annual anchor, holiday trading-day gap,
# stale WAIT without false revision_diff, corrupted-live fallback to FROZEN)
# ---------------------------------------------------------------------------


def test_adversarial_same_batch_duplicate_keys_preserve_timestamps_and_log_revisions(tmp_path: Path) -> None:
    db = Database(tmp_path / "dup_batch.db")

    # 1. upsert_etf_daily_rows duplicate (trade_date, code) in one batch MUST NOT wipe shares_first_seen_at!
    with patch("src.db._now_bj_iso", return_value="2026-12-18T16:00:00+08:00"):
        db.upsert_etf_daily_rows(
            [
                {"code": "510300", "trade_date": "2026-12-18", "close": 4.0, "total_shares": 5.0e10, "share_source": "sse"},
                {"code": "510300", "trade_date": "2026-12-18", "close": 4.05, "nav": 4.01},
            ]
        )
    with db.connect() as conn:
        row = dict(
            conn.execute(
                "SELECT close, nav, total_shares, first_seen_at, shares_first_seen_at, nav_first_seen_at, last_revised_at "
                "FROM etf_daily WHERE code='510300' AND trade_date='2026-12-18'"
            ).fetchone()
        )
    assert row["close"] == 4.05
    assert row["nav"] == 4.01
    assert row["total_shares"] == 5.0e10
    assert row["first_seen_at"] == "2026-12-18T16:00:00+08:00"
    assert row["shares_first_seen_at"] == "2026-12-18T16:00:00+08:00"
    assert row["nav_first_seen_at"] == "2026-12-18T16:00:00+08:00"
    assert row["last_revised_at"] == "2026-12-18T16:00:00+08:00"

    # 2. upsert_benchmark_rows duplicate key in one batch logs revision & keeps first_seen_at
    with patch("src.db._now_bj_iso", return_value="2026-12-18T16:05:00+08:00"):
        db.upsert_benchmark_rows(
            [
                {"code": "000300", "trade_date": "2026-12-18", "close": 4000.0, "volume": 1e10, "amount": 1e10, "volume_unit": "sina_shares", "data_source": "sina_json"},
                {"code": "000300", "trade_date": "2026-12-18", "close": 4005.0, "volume": 1.1e10, "amount": 1.1e10, "volume_unit": "sina_shares", "data_source": "sina_json"},
            ]
        )
    bm_revs = db.get_input_revision_logs(table_name="benchmark_daily", record_key="2026-12-18:000300")
    assert {r["field_name"] for r in bm_revs} == {"close", "volume"}

    # 3. upsert_control_etf_daily + patch_control_etf_nav revision audit
    with patch("src.db._now_bj_iso", return_value="2026-12-18T16:10:00+08:00"):
        db.upsert_control_etf_daily(
            [
                {"code": "515390", "trade_date": "2026-12-18", "total_shares": 1e9, "nav": 1.0, "share_source": "sse"},
            ]
        )
    with patch("src.db._now_bj_iso", return_value="2026-12-18T17:10:00+08:00"):
        db.patch_control_etf_nav([{"code": "515390", "trade_date": "2026-12-18", "nav": 1.02}])
    ctl_revs = db.get_input_revision_logs(table_name="control_etf_daily", record_key="2026-12-18:515390")
    assert len(ctl_revs) == 1 and ctl_revs[0]["field_name"] == "nav"


def test_adversarial_main_verdict_prev_day_provenance_intraday_post_review_future_anchor_and_holiday_cluster() -> None:
    meta = {"510300": {"listed_date": "2012-05-28", "feeder_verified": True, "name": "沪深300"}}

    # 1. build_main_verdict_series MUST check prev_d shares_first_seen_at & last_revised_at!
    logs_mv = [
        {"trade_date": "2026-12-15", "data_stage": "VERIFIED", "verdict_code": "QUIET", "verdict_label": "平静", "meta": {}},
        {"trade_date": "2026-12-16", "data_stage": "VERIFIED", "verdict_code": "STRONG_BUY", "verdict_label": "强买", "meta": {}},
    ]
    etfs_mv = [
        _mk_etf("510300", "2026-12-14", 100e8, nav=4.0, shares_ts=None, nav_ts=None),
        _mk_etf("510300", "2026-12-15", 100e8, nav=4.0, shares_ts=None, nav_ts="2026-12-15T19:00:00+08:00", last_revised_at="2026-12-18T10:00:00+08:00"),
        _mk_etf("510300", "2026-12-16", 105e8, nav=4.0, shares_ts="2026-12-16T20:00:00+08:00", nav_ts="2026-12-16T19:00:00+08:00"),
    ]
    mv_res = build_main_verdict_series(
        daily_logs=logs_mv,
        etf_daily_rows=etfs_mv,
        etf_meta=meta,
        asof=datetime(2026, 12, 17, 16, 0, tzinfo=BEIJING_TZ),
        provenance_cutover_date="2026-12-15",
        pre_cutover_baseline_registered=True,
    )
    assert mv_res["2026-12-16"]["timestamps_proven"] is False
    assert mv_res["2026-12-16"]["data_ready_at"] == "2026-12-18T10:00:00+08:00"
    assert mv_res["2026-12-16"]["has_input_revision"] is True

    # Day 1 (2026-12-15) with valid 12-15 timestamps + baseline registered -> timestamps_proven=True!
    etfs_mv_day1 = [
        _mk_etf("510300", "2026-12-14", 100e8, nav=4.0, shares_ts=None, nav_ts=None),
        _mk_etf("510300", "2026-12-15", 105e8, nav=4.0, shares_ts="2026-12-15T20:00:00+08:00", nav_ts="2026-12-15T19:00:00+08:00"),
    ]
    mv_d1_with_bl = build_main_verdict_series(
        daily_logs=[logs_mv[0]],
        etf_daily_rows=etfs_mv_day1,
        etf_meta=meta,
        asof=datetime(2026, 12, 16, 16, 0, tzinfo=BEIJING_TZ),
        provenance_cutover_date="2026-12-15",
        pre_cutover_baseline_registered=True,
    )
    mv_d1_no_bl = build_main_verdict_series(
        daily_logs=[logs_mv[0]],
        etf_daily_rows=etfs_mv_day1,
        etf_meta=meta,
        asof=datetime(2026, 12, 16, 16, 0, tzinfo=BEIJING_TZ),
        provenance_cutover_date="2026-12-15",
        pre_cutover_baseline_registered=False,
    )
    assert mv_d1_with_bl["2026-12-15"]["timestamps_proven"] is True
    assert mv_d1_no_bl["2026-12-15"]["timestamps_proven"] is False

    # 2. compute_reduction_bound_post_review MUST NOT leak intraday first_seen_at before arrival!
    cal_days = trading_days_between("2025-12-31", "2026-09-02")
    etf_rows = [_mk_etf("510300", d, 100e8 if d == "2025-12-31" else 40e8, nav=4.0) for d in cal_days]
    hr = [_mk_hr("510300", "2025-12-31", "2026-03-31", 80e8)]
    gmbd = [{"code": "510300", "report_date": "2026-06-30", "published_at": "2026-07-21", "end_shares_yi": 40.0}]
    pub_ev = [{"code": "510300", "event_date": "2026-06-30", "published_at": "2026-07-21", "payload": {"report_kind": "quarter"}}]
    struct_rows = [
        {
            "code": "510300",
            "report_date": "2026-06-30",
            "published_at": "2026-08-31",
            "pub_date_source": "jjgg_exact",
            "reconciled_ok": 1,
            "total_shares_yi": 40.0,
            "indiv_pct": 10.0,
            "internal_pct": 20.0,
            "wide_inst_shares": 36.0e8,
            "first_seen_at": "2026-09-01T14:00:00+08:00",
        }
    ]
    pr_before = compute_reduction_bound_post_review(
        etf_daily_rows=etf_rows, holdings_raw_rows=hr, gross_flows_rows=gmbd, holder_structure_rows=struct_rows,
        report_pub_events=pub_ev, etf_meta=meta, asof=datetime(2026, 9, 1, 10, 0, tzinfo=BEIJING_TZ),
    )
    pr_after = compute_reduction_bound_post_review(
        etf_daily_rows=etf_rows, holdings_raw_rows=hr, gross_flows_rows=gmbd, holder_structure_rows=struct_rows,
        report_pub_events=pub_ev, etf_meta=meta, asof=datetime(2026, 9, 1, 14, 1, tzinfo=BEIJING_TZ),
    )
    assert pr_before[0]["struct_inst_lb_yi"] is None
    assert pr_after[0]["struct_inst_lb_yi"] is not None

    # 3. Future 2026-12-31 annual report (published 2027-03-31 >= cutover) with NULL first_seen_at blocks prospective_frozen!
    t27_days = trading_days_between("2026-12-31", "2027-04-02")
    etfs_27 = [
        _mk_etf("510300", d, 100e8 if d == "2026-12-31" else 40e8, nav=4.0, shares_ts=f"{d}T20:00:00+08:00", nav_ts=f"{d}T19:00:00+08:00")
        for d in t27_days
    ]
    hr_27 = [_mk_hr("510300", "2026-12-31", "2027-03-31", 80e8, first_seen_at=None)]
    rb_27 = compute_reduction_lower_bound_series(
        etf_daily_rows=etfs_27, holdings_raw_rows=hr_27, etf_meta=meta,
        asof=datetime(2027, 4, 2, 16, 0, tzinfo=BEIJING_TZ),
        provenance_cutover_date="2026-12-15", pre_cutover_baseline_registered=True,
    )
    assert rb_27["2027-04-01"]["anchor_report_date"] == "2026-12-31"
    assert rb_27["2027-04-01"]["timestamps_proven"] is False
    ent_27 = [
        e for e in build_frozen_shadow_ledger_entries(
            hs300_series={}, reduction_series=rb_27, asof=datetime(2027, 4, 2, 16, 0, tzinfo=BEIJING_TZ), provenance_cutover_date="2026-12-15"
        )
        if e["trade_date"] == "2027-04-01"
    ]
    assert len(ent_27) == 1
    assert ent_27[0]["record_kind"] == "prospective_audit"
    assert ent_27[0]["state"] == "UNPROVEN_TIMESTAMP"

    # 4. deduplicate_event_clusters uses exact A-share trading days (National Day 09-30 -> 10-08 is 1 trading day!)
    cl_holiday = deduplicate_event_clusters(
        [
            {"trade_date": "2026-09-30", "side": 1, "code": "510300"},
            {"trade_date": "2026-10-08", "side": 1, "code": "510310"},
        ],
        gap_days=5,
    )
    assert len(cl_holiday) == 1
    assert cl_holiday[0]["event_count"] == 2


def test_adversarial_stale_wait_and_corrupted_live_preserve_frozen_view() -> None:
    """验证 skip 分支冻结后旧 WAIT 日志不误报 revision_diff，且实盘行损坏为 INCOMPLETE 时仍沿用不可变 FROZEN 视图."""
    fe = {
        "trade_date": "2026-12-15",
        "module_name": "hs300_corroboration",
        "record_kind": "prospective_frozen",
        "earliest_next_close": "2026-12-16T15:00:00+08:00",
        "data_ready_at": "2026-12-15T20:00:00+08:00",
        "recorded_at": "2026-12-16T15:05:00+08:00",
        "state": "CORROBORATED",
        "side": 1,
        "payload": {
            "trade_date": "2026-12-15",
            "strict_replay_state": "CORROBORATED",
            "side": 1,
            "third_ratio": 1.2,
            "total_ratio": 1.5,
            "earliest_next_close": "2026-12-16T15:00:00+08:00",
            "data_ready_at": "2026-12-15T20:00:00+08:00",
        },
    }
    ledger_map = {("2026-12-15", "hs300_corroboration"): fe}
    now_after = datetime(2026, 12, 16, 15, 10, tzinfo=BEIJING_TZ)

    # 1. Stale WAIT from last night's daily_logs -> NO false revision_diff!
    stale_wait = {
        "hs300_corroboration": {
            "trade_date": "2026-12-15",
            "strict_replay_state": "WAIT",
            "provisional_ready": True,
            "provisional_state": "CORROBORATED",
            "provisional_side": 1,
            "third_ratio": 1.2,
            "total_ratio": 1.5,
            "earliest_next_close": "2026-12-16T15:00:00+08:00",
            "data_ready_at": "2026-12-15T20:00:00+08:00",
        }
    }
    out_stale = _apply_live_freeze_clock(stale_wait, now_after, frozen_ledger_by_key=ledger_map)
    assert out_stale["hs300_corroboration"]["freeze_status"] == "FROZEN"
    assert out_stale["hs300_corroboration"]["strict_replay_state"] == "CORROBORATED"
    assert out_stale["hs300_corroboration"].get("revision_diff") is None

    # 2. Live DB row later corrupted to INCOMPLETE -> STILL serves FROZEN CORROBORATED + revision_diff!
    corrupted_live = {
        "hs300_corroboration": {
            "trade_date": "2026-12-15",
            "strict_replay_state": "INCOMPLETE",
            "provisional_ready": False,
            "earliest_next_close": "2026-12-16T15:00:00+08:00",
        }
    }
    out_corr = _apply_live_freeze_clock(corrupted_live, now_after, frozen_ledger_by_key=ledger_map)
    assert out_corr["hs300_corroboration"]["freeze_status"] == "FROZEN"
    assert out_corr["hs300_corroboration"]["strict_replay_state"] == "CORROBORATED"
    assert out_corr["hs300_corroboration"]["revision_diff"]["recomputed_state"] == "INCOMPLETE"


