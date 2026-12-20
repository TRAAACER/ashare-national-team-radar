"""v4.6.0 GPT 审计落地方案专项单元测试（覆盖 A1–A8 + B1 沪深300副核 + B2 跨期减持下界 + 影子台账 + API 双层对照）."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from scripts.eval_direction_accuracy import (
    build_510310_2024q3_supplement,
    build_quarter_etf_labels,
    build_quarterly_identity_chain,
    load_quarterly_pred_dh,
)
from scripts.parse_quarterly_reports_pdf import check_conservation
from src.analyzer import NationalTeamAnalyzer
from src.config import load_watchlist
from src.db import Database
from src.direction_engine import (
    evaluate_direction_layer,
    infer_event_market_scope,
    match_official_events_scope_and_direction,
)
from src.fetchers.holdings_ann import load_policy_events_seed
from src.fetchers.market import fetch_benchmark_daily
from src.server import _apply_live_freeze_clock, create_app
from src.sidecar_evidence import (
    BEIJING_TZ,
    HS300_BREADTH_THRESHOLD,
    HS300_SIDECAR_CODES,
    HS300_TOTAL_THRESHOLD,
    build_frozen_shadow_ledger_entries,
    compute_hs300_sidecar_series,
    compute_reduction_lower_bound_series,
)
from src.sync_service import SyncService

BT_DB = Path(__file__).resolve().parent.parent / "data" / "backtest_5y.db"
HAS_5Y_DB = BT_DB.exists()


def _seed_benchmarks(db: Database, dates: list[str], volume: float = 2.0e10, volume_unit: str = "sina_shares") -> None:
    rows = []
    for i, d in enumerate(dates):
        close = 4000.0 + i * 5.0
        rows.append(
            {
                "code": "000300",
                "trade_date": d,
                "close": close,
                "pct_chg": 0.1 if i > 0 else 0.0,
                "amount": volume if volume_unit == "sina_shares" else None,
                "volume": volume,
                "volume_unit": volume_unit,
                "data_source": "sina_json" if volume_unit == "sina_shares" else "tencent_fqkline",
            }
        )
    db.upsert_benchmark_rows(rows)


def _etf_row(
    code: str,
    trade_date: str,
    total_shares: float,
    nav: float = 4.0,
    close: float | None = None,
    amount: float = 1e9,
    share_source: str = "sse",
) -> dict:
    cl = nav if close is None else close
    return {
        "code": code,
        "trade_date": trade_date,
        "close": cl,
        "pct_chg": 0.0,
        "volume": amount / cl if cl > 0 else 0.0,
        "amount": amount,
        "nav": nav,
        "acc_nav": nav,
        "nav_pct_chg": 0.0,
        "total_shares": total_shares,
        "share_source": share_source,
        "tail_amount": amount * 0.2,
        "tail_ratio": 0.2,
    }


def _raw_holding_item(
    code: str,
    report_date: str,
    published_at: str,
    hold_shares: float,
    entity_tier: str = "A_HUIJIN",
    holder_rank: int = 1,
) -> dict:
    return {
        "code": code,
        "etf_name": code,
        "report_date": report_date,
        "published_at": published_at,
        "pub_date_source": "jjgg_exact",
        "holder_rank": holder_rank,
        "holder_name": "中央汇金投资有限责任公司",
        "entity_tier": entity_tier,
        "entity_label": "中央汇金投资",
        "is_feeder": 0,
        "hold_shares": hold_shares,
        "hold_ratio": 50.0,
    }


# ---------------------------------------------------------------------------
# A1: watchlist listed_date + PIT expected_codes + PIT cold_start_broken_anchor
# ---------------------------------------------------------------------------


def test_a1_watchlist_listed_dates_and_pit_expected_codes(tmp_path: Path) -> None:
    cfg = load_watchlist()
    etfs = cfg["etfs"]
    assert len(etfs) == 31
    by_code = {e["code"]: e for e in etfs}
    for e in etfs:
        ld = str(e.get("listed_date") or "")
        assert len(ld) == 10 and ld[4] == "-" and ld[7] == "-", f"Missing listed_date on {e['code']}"

    assert by_code["159845"]["listed_date"] == "2021-03-31"
    assert by_code["159629"]["listed_date"] == "2022-08-03"
    assert by_code["560010"]["listed_date"] == "2022-08-04"
    assert by_code["159633"]["listed_date"] == "2022-08-04"
    assert by_code["560070"]["listed_date"] == "2023-06-06"
    assert by_code["560170"]["listed_date"] == "2023-07-06"
    assert by_code["563360"]["listed_date"] == "2024-10-15"
    assert by_code["512050"]["listed_date"] == "2024-11-15"
    assert by_code["159361"]["listed_date"] == "2024-11-19"

    # Build a 2022-06-29..2022-06-30 DB with ONLY pre-2022-06-30 listed ETFs (omitting 159629 / 560010 etc.)
    db = Database(tmp_path / "a1.db")
    dates = ["2022-06-29", "2022-06-30"]
    _seed_benchmarks(db, dates)
    listed_pre = [e for e in etfs if str(e["listed_date"]) <= "2022-06-30"]
    assert len(listed_pre) == 21
    daily_rows = []
    for e in listed_pre:
        src = "sse" if e["exchange"] == "SH" else "szse"
        for i, d in enumerate(dates):
            daily_rows.append(_etf_row(e["code"], d, 1.0e10 + i * 1e7, nav=3.0, share_source=src))
    db.upsert_etf_daily_rows(daily_rows)

    # Seed legacy etf_holdings fallback (which omits "is_std") for 9 core ETFs to verify no KeyError & PIT cold_start
    core_pre = [e["code"] for e in listed_pre if e.get("huijin_core")]
    assert len(core_pre) == 10  # 159629 and 560010 not yet listed
    db.upsert_holdings(
        [
            {
                "code": c,
                "etf_name": c,
                "report_date": "2021-12-31",
                "published_at": "2022-03-31",
                "holder_name": "中央汇金投资有限责任公司",
                "entity_label": "中央汇金投资",
                "entity_category": "汇金",
                "hold_shares": 2.0e9,
                "hold_ratio": 20.0,
                "est_value_yi": 60.0,
            }
            for c in core_pre[:9]
        ]
    )

    NationalTeamAnalyzer(db).recompute_all()
    lg = db.get_daily_log("2022-06-30")
    assert lg is not None
    assert lg["data_stage"] == "VERIFIED", f"Unlisted post-2022 ETFs must not degrade 2022-06-30: {lg['data_stage']}"
    meta = lg["meta"]
    assert meta["core_pool_size"] == 12
    assert meta["pit_named_a_core_count"] == 9
    assert meta["cold_start_broken_anchor"] is True

    # Negative control: delete already-listed core ETF 510300 on 2022-06-30 -> MUST degrade to SHARES_PARTIAL
    with sqlite3.connect(str(tmp_path / "a1.db")) as conn:
        conn.execute("DELETE FROM etf_daily WHERE code = '510300' AND trade_date = '2022-06-30'")
        conn.commit()
    NationalTeamAnalyzer(db).recompute_all()
    lg_miss = db.get_daily_log("2022-06-30")
    assert lg_miss is not None
    assert lg_miss["data_stage"] == "SHARES_PARTIAL"


# ---------------------------------------------------------------------------
# A2: benchmark_daily volume_unit / data_source tagging & overwrite guard
# ---------------------------------------------------------------------------


def test_a2_benchmark_unit_tagging_migration_and_overwrite_guard(tmp_path: Path) -> None:
    # 1a. sina_json path
    mock_sina = MagicMock()
    mock_sina.json.return_value = [
        {"day": "2026-12-09", "close": "3980.0", "volume": "14000000000"},
        {"day": "2026-12-10", "close": "4000.0", "volume": "15000000000"},
    ]
    with patch("src.fetchers.market.request_with_fallback", return_value=mock_sina):
        rows_sina = fetch_benchmark_daily("000300", "沪深300", "sh", days=10)
        assert len(rows_sina) == 2
        assert rows_sina[-1]["volume_unit"] == "sina_shares"
        assert rows_sina[-1]["data_source"] == "sina_json"
        assert rows_sina[-1]["volume"] == 1.5e10

    # 1b. ak_sina fallback: DataFrame WITHOUT 'amount' column (matches real ak.index_zh_daily_sina in .venv)
    ak_df = pd.DataFrame([
        {"date": "2026-12-09", "close": 3980.0, "volume": 14000000000},
        {"date": "2026-12-10", "close": 4000.0, "volume": 15000000000},
    ])
    fake_ak = MagicMock()
    fake_ak.index_zh_daily_sina.return_value = ak_df
    with (
        patch("src.fetchers.market.request_with_fallback", side_effect=RuntimeError("sina down")),
        patch.dict("sys.modules", {"akshare": fake_ak}),
    ):
        rows_ak = fetch_benchmark_daily("000300", "沪深300", "sh", days=10)
        assert len(rows_ak) == 2
        assert rows_ak[-1]["volume_unit"] == "ak_sina_shares"
        assert rows_ak[-1]["data_source"] == "ak_sina"
        assert rows_ak[-1]["volume"] == 1.5e10
        assert rows_ak[-1]["amount"] is None

    # 1c. tencent_fqkline fallback (sina fails -> ak fails -> tencent succeeds)
    mock_tc = MagicMock()
    mock_tc.json.return_value = {
        "data": {
            "sh000300": {
                "day": [
                    ["2026-12-09", "3970", "3980", "3990", "3960", "140000000"],
                    ["2026-12-10", "3990", "4000", "4010", "3980", "150000000"],
                ]
            }
        }
    }
    fake_ak_fail = MagicMock()
    fake_ak_fail.index_zh_daily_sina.side_effect = RuntimeError("ak down")

    def _side_effect(method: str, url: str, **kwargs):
        if "sina" in url:
            raise RuntimeError("sina down")
        return mock_tc

    with (
        patch("src.fetchers.market.request_with_fallback", side_effect=_side_effect),
        patch.dict("sys.modules", {"akshare": fake_ak_fail}),
    ):
        rows_tc = fetch_benchmark_daily("000300", "沪深300", "sh", days=10)
        assert len(rows_tc) == 2
        assert rows_tc[-1]["volume_unit"] == "tencent_raw"
        assert rows_tc[-1]["data_source"] == "tencent_fqkline"
        assert rows_tc[-1]["amount"] is None

    # 2. Pre-v4.6 legacy DB one-time 000300 migration backfill + overwrite guard
    legacy_path = tmp_path / "legacy_bm.db"
    with sqlite3.connect(str(legacy_path)) as conn:
        conn.execute(
            """
            CREATE TABLE benchmark_daily (
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT,
                close REAL,
                pct_chg REAL,
                amount REAL,
                updated_at TEXT,
                PRIMARY KEY (trade_date, code)
            )
            """
        )
        conn.execute("INSERT INTO benchmark_daily VALUES ('2026-12-10', '000300', '沪深300', 4000.0, 0.5, 22000000000.0, '2026-12-10 16:00:00')")
        conn.execute("INSERT INTO benchmark_daily VALUES ('2026-12-10', '000905', '中证500', 6000.0, 0.2, 11000000000.0, '2026-12-10 16:00:00')")
        conn.commit()

    db = Database(legacy_path)
    bm300 = db.get_all_benchmarks("000300")
    assert len(bm300) == 1
    assert bm300[0]["volume"] == 22000000000.0
    assert bm300[0]["volume_unit"] == "sina_shares"
    assert bm300[0]["data_source"] == "sina_json"

    # Attempt degraded tencent_raw overwrite -> MUST NOT corrupt verified sina_shares row!
    db.upsert_benchmark_rows(
        [
            {
                "code": "000300",
                "trade_date": "2026-12-10",
                "close": 4000.0,
                "pct_chg": 0.5,
                "amount": None,
                "volume": 220000000.0,
                "volume_unit": "tencent_raw",
                "data_source": "tencent_fqkline",
            }
        ]
    )
    bm300_after = db.get_all_benchmarks("000300")[0]
    assert bm300_after["volume"] == 22000000000.0
    assert bm300_after["volume_unit"] == "sina_shares"
    assert bm300_after["data_source"] == "sina_json"


# ---------------------------------------------------------------------------
# A3: 932039 collision cleanup, HK_THEME exclusion, SOE_THEME >=50% isolation
# ---------------------------------------------------------------------------


def test_a3_policy_seed_932039_hk_and_soe_scope_isolation(tmp_path: Path) -> None:
    seeds = {s["ann_id"]: s for s in load_policy_events_seed()}
    assert seeds["seed:2024-06-19:crhc_hk_soe_etf"]["target_indices"] == []

    # 932039 alone must NOT be classified as HK_THEME (A-share 560070 tracks 932039)
    scope_a = infer_event_market_scope(
        {"title": "国新投资增持中证国新央企科技引领ETF", "target_indices": ["932039"]}
    )
    assert scope_a != "HK_THEME"

    # HK_THEME NEVER enters matched even if target_indices contains an A-share index
    ev_hk = [
        {
            "ann_id": "test:hk",
            "publish_date": "2024-06-19",
            "entity": "国新投资",
            "title": "港股通央企红利ETF认购",
            "action": "增持",
            "asset_scope": "ETF",
            "market_scope": "HK_THEME",
            "target_indices": ["932039"],
            "is_executed_etf": True,
        }
    ]
    st_hk, matched_hk, scoped_hk, bg_hk = match_official_events_scope_and_direction(
        trade_date="2024-06-19",
        verdict_code="MODERATE_BUY",
        F_center_raw=25.0,
        T_m=15.0,
        active_official_events=ev_hk,
        index_flows={"932039": {"net_flow_yi": 20.0, "nt_mid_yi": 20.0}},
    )
    assert st_hk == "unrelated"
    assert matched_hk == []
    assert scoped_hk == []
    assert len(bg_hk) == 1

    # SOE_THEME < 50% of daily same-direction estimate -> scoped_matched (does NOT endorse full pool)
    ev_soe = [
        {
            "ann_id": "seed:2023-12-01:crhc_soe_etf",
            "publish_date": "2023-12-01",
            "entity": "国新投资",
            "title": "国新投资增持中证国新央企科技类指数基金",
            "action": "增持",
            "asset_scope": "ETF",
            "market_scope": "SOE_THEME",
            "target_indices": ["932039", "932038"],
            "is_executed_etf": True,
        }
    ]
    res_low = evaluate_direction_layer(
        trade_date="2023-12-01",
        data_stage="VERIFIED",
        verdict_code="ISOLATED_FLOW",
        F_center_raw=20.0,
        F_min_raw=10.0,
        F_max_raw=30.0,
        T_m=15.0,
        T_s=45.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": True, "r_ff_pct": 0.1, "r_ff_yi": 2.0, "n_indices": 2},
        E_core=0.1,
        active_official_events=ev_soe,
        new_channel_candidates=[],
        rolling_history=[20.0],
        direct_cap_active=False,
        named_anchor_age_days=90,
        index_flows={
            "000300": {"net_flow_yi": 18.0, "nt_mid_yi": 17.0},
            "932039": {"net_flow_yi": 3.0, "nt_mid_yi": 3.0},
        },
    )
    assert res_low["official_scope_status"] == "scoped_matched"
    assert res_low["evidence_tier"] != "OFFICIAL_CONFIRMED"
    assert len(res_low["official_events_scoped"]) == 1

    # SOE_THEME >= 50% of daily same-direction estimate -> matched (endorses full pool)
    st_hi, matched_hi, scoped_hi, _ = match_official_events_scope_and_direction(
        trade_date="2023-12-01",
        verdict_code="MODERATE_BUY",
        F_center_raw=20.0,
        T_m=15.0,
        active_official_events=ev_soe,
        index_flows={
            "000300": {"net_flow_yi": 6.0, "nt_mid_yi": 6.0},
            "932039": {"net_flow_yi": 14.0, "nt_mid_yi": 14.0},
        },
    )
    assert st_hi == "matched"
    assert len(matched_hi) == 1
    assert scoped_hi == []

    # Authoritative YAML seed overrides stale DB seed copy in _load_all_pit_announcements
    db = Database(tmp_path / "seed_override.db")
    db.upsert_announcements(
        [
            {
                **seeds["seed:2024-06-19:crhc_hk_soe_etf"],
                "target_indices": ["932039"],  # stale pre-v4.6 DB payload
            }
        ]
    )
    loaded = {e["ann_id"]: e for e in NationalTeamAnalyzer(db)._load_all_pit_announcements()}
    assert loaded["seed:2024-06-19:crhc_hk_soe_etf"]["target_indices"] == []


# ---------------------------------------------------------------------------
# A4: split detection before gap + PIT HALT_SPLIT gap_halt_resume exemption
# ---------------------------------------------------------------------------


def test_a4_split_before_gap_and_pit_halt_resume_exemption(tmp_path: Path) -> None:
    db = Database(tmp_path / "a4.db")
    cfg = load_watchlist()
    dates = ["2023-07-17", "2023-07-18", "2023-07-19"]
    _seed_benchmarks(db, dates)

    # Seed all pre-2023-07-19 listed ETFs
    listed = [e for e in cfg["etfs"] if str(e["listed_date"]) <= "2023-07-19"]
    rows = []
    for e in listed:
        c = e["code"]
        src = "sse" if e["exchange"] == "SH" else "szse"
        if c == "512100":
            # Case A: Split-halt resumption (2023-07-18 missing, 2023-07-19 resumes with 0.5 share consolidation -> NAV doubles)
            rows.append(_etf_row(c, "2023-07-17", 4.0e9, nav=1.0, share_source=src))
            rows.append(_etf_row(c, "2023-07-19", 2.0e9, nav=2.0, share_source=src))
        elif c == "159952":
            # Case B: Non-split 1-day halt resumption covered by PIT HALT_SPLIT published 2023-07-18
            rows.append(_etf_row(c, "2023-07-17", 5.0e9, nav=1.5, share_source=src))
            rows.append(_etf_row(c, "2023-07-19", 5.05e9, nav=1.5, share_source=src))
        else:
            for d in dates:
                rows.append(_etf_row(c, d, 5.0e9, nav=2.0, share_source=src))
    db.upsert_etf_daily_rows(rows)

    db.upsert_aux_events(
        [
            {
                "event_id": "halt:159952:2023-07-18",
                "event_type": "HALT_SPLIT",
                "code": "159952",
                "event_date": "2023-07-18",
                "published_at": "2023-07-18",
                "title": "广发创业板ETF关于2023年7月18日停牌的公告",
                "source": "cninfo",
                "payload": {},
            }
        ]
    )

    NationalTeamAnalyzer(db).recompute_all()
    daily_0719 = {r["code"]: r for r in db.get_etf_daily_by_date("2023-07-19")}
    # Case A: handled as split_adjusted (NOT gap)
    assert daily_0719["512100"]["flow_status"] == "split_adjusted"
    assert daily_0719["512100"]["split_factor"] == pytest.approx(0.5, rel=1e-6)
    # Case B: handled as gap_halt_resume, flow cleared, day remains VERIFIED (exempted from SZ share penalty)
    assert daily_0719["159952"]["flow_status"] == "gap_halt_resume"
    assert daily_0719["159952"]["share_delta"] is None
    assert daily_0719["159952"]["net_flow_yi"] is None
    lg_ok = db.get_daily_log("2023-07-19")
    assert lg_ok is not None and lg_ok["data_stage"] == "VERIFIED"

    # Case C: Lookahead HALT_SPLIT (published_at AFTER missed day 2023-07-18) must NOT exempt!
    with sqlite3.connect(str(tmp_path / "a4.db")) as conn:
        conn.execute("UPDATE etf_aux_events SET published_at = '2023-07-20' WHERE code = '159952'")
        conn.commit()
    NationalTeamAnalyzer(db).recompute_all()
    daily_0719_bad = {r["code"]: r for r in db.get_etf_daily_by_date("2023-07-19")}
    assert daily_0719_bad["159952"]["flow_status"] == "gap"
    assert daily_0719_bad["159952"]["net_flow_yi"] is None


# ---------------------------------------------------------------------------
# A5: official PIT split factor (8 decimals), split recurrence & PDF conservation
# ---------------------------------------------------------------------------


def test_a5_official_pit_split_factor_recurrence_and_conservation(tmp_path: Path) -> None:
    cfg = load_watchlist()
    osf = cfg.get("official_split_factors") or []
    hits = [x for x in osf if x["code"] == "510310" and x["trade_date"] == "2024-09-20"]
    assert len(hits) == 1
    assert hits[0]["split_factor"] == pytest.approx(0.49977589, abs=1e-9)
    assert hits[0]["published_at"] == "2024-09-13"

    # 1. Analyzer stores exact 8-decimal split_factor 0.49977589 on 510310 2024-09-20
    db = Database(tmp_path / "a5.db")
    dates = ["2024-09-19", "2024-09-20"]
    _seed_benchmarks(db, dates)
    db.upsert_etf_daily_rows(
        [
            _etf_row("510310", "2024-09-19", 1.15e11, nav=1.6400, share_source="sse"),
            _etf_row("510310", "2024-09-20", 5.887e10, nav=3.2815, share_source="sse"),
        ]
    )
    NationalTeamAnalyzer(db).recompute_all()
    r20 = db.get_etf_daily_by_date("2024-09-20")[0]
    assert r20["flow_status"] == "split_adjusted"
    assert r20["split_factor"] == 0.49977589

    # 2. Split recurrence V(t) = a(t)*V(t-1) + dH(t) in eval_direction_accuracy.load_quarterly_pred_dh
    # Day1 dH=+100 (pre-split), Day2 split a=0.5 & dH=+20 (post-split) -> V(end) = 0.5*100 + 20 = 70.0
    db_rec = Database(tmp_path / "a5_rec.db")
    with db_rec.connect() as conn:
        conn.execute(
            "INSERT INTO etf_daily (code, trade_date, split_factor) VALUES ('510310', '2024-09-19', 1.0), ('510310', '2024-09-20', 0.5)"
        )
        conn.execute(
            "INSERT INTO etf_inventory_daily (trade_date, code, nt_dH_yi, anchor_status) VALUES ('2024-09-19', '510310', 100.0, 'ANCHORED'), ('2024-09-20', '510310', 20.0, 'ANCHORED')"
        )
        conn.commit()
    q_pred = load_quarterly_pred_dh(db_rec)
    assert q_pred[("510310", "2024-09-30")] == pytest.approx(70.0, abs=1e-9)

    # 3. parse_quarterly_reports_pdf.check_conservation with explicit official_split_factor
    assert check_conservation(54735310974, 0, 0, 27355388757)[0] is False
    assert check_conservation(54735310974, 0, 0, 27355388757, official_split_factor=0.49977589)[0] is True
    assert check_conservation(596404800, 38636721201, 0, 19607770466, official_split_factor=0.49977589)[0] is True
    # Must still reject garbage even with official_split_factor
    assert check_conservation(54735310974, 0, 0, 27355399999, official_split_factor=0.49977589)[0] is False


# ---------------------------------------------------------------------------
# A6: quarterly identity chain 1-to-2 subset closure & classifications
# ---------------------------------------------------------------------------


def test_a6_quarterly_identity_chain_synthetic_and_backtest(tmp_path: Path) -> None:
    db_path = tmp_path / "a6.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE etf_holdings_raw (
                code TEXT, report_date TEXT, published_at TEXT, holder_rank INTEGER,
                holder_name TEXT, hold_shares REAL, hold_ratio REAL
            );
            CREATE TABLE etf_quarterly_large_holders (
                code TEXT, report_date TEXT, seq INTEGER, investor_type TEXT,
                published_at TEXT, opening_shares REAL, purchase_shares REAL,
                redemption_shares REAL, closing_shares REAL, closing_ratio_pct REAL,
                validation_eligible INTEGER DEFAULT 1, parse_status TEXT DEFAULT 'OK',
                is_feeder INTEGER DEFAULT 0
            );
            CREATE TABLE etf_daily (
                code TEXT, trade_date TEXT, split_factor REAL, flow_status TEXT DEFAULT 'ok'
            );
            """
        )
        # Named anchor at 2023-12-31 (published 2024-03-29): NT holds 3.0B shares (1.0B + 2.0B split across 2 Q1 rows)
        conn.execute(
            "INSERT INTO etf_holdings_raw VALUES ('510330','2023-12-31','2024-03-29',1,'中央汇金投资有限责任公司',3000000000,30.0)"
        )
        # Named anchor at 2024-06-30 (published 2024-08-30): NT holds 5.0B shares; non-NT insurer holds 4.0B shares
        conn.execute(
            "INSERT INTO etf_holdings_raw VALUES ('510330','2024-06-30','2024-08-30',1,'中央汇金投资有限责任公司',5000000000,40.0)"
        )
        conn.execute(
            "INSERT INTO etf_holdings_raw VALUES ('510330','2024-06-30','2024-08-30',2,'中国平安人寿保险股份有限公司',4000000000,20.0)"
        )
        # Q1 2024-03-31 (published 2024-04-19): two NT rows summing to 3.0B opening -> 5.0B closing
        conn.execute("INSERT INTO etf_quarterly_large_holders VALUES ('510330','2024-03-31',1,'机构','2024-04-19',1000000000,1400000000,0,2400000000,15.0,1,'OK',0)")
        conn.execute("INSERT INTO etf_quarterly_large_holders VALUES ('510330','2024-03-31',2,'机构','2024-04-19',2000000000,600000000,0,2600000000,15.0,1,'OK',0)")
        # Non-NT two rows whose closing sums to 4.0B (must NOT be labeled NT!)
        conn.execute("INSERT INTO etf_quarterly_large_holders VALUES ('510330','2024-06-30',2,'机构','2024-07-18',1500000000,0,0,1500000000,8.0,1,'OK',0)")
        conn.execute("INSERT INTO etf_quarterly_large_holders VALUES ('510330','2024-06-30',3,'机构','2024-07-18',2500000000,0,0,2500000000,12.0,1,'OK',0)")
        # Q2 2024-06-30 (published 2024-07-18): single merged NT row with BOTH buy & sell (5.0B + 0.2B - 0.2B = 5.0B)
        conn.execute("INSERT INTO etf_quarterly_large_holders VALUES ('510330','2024-06-30',1,'机构','2024-07-18',5000000000,200000000,200000000,5000000000,40.0,1,'OK',0)")
        # Q3 2024-09-30: SELL_ONLY row forward-bridged from Q2 closing 5.0B -> 4.5B
        conn.execute("INSERT INTO etf_quarterly_large_holders VALUES ('510330','2024-09-30',1,'机构','2024-10-25',5000000000,0,500000000,4500000000,35.0,1,'OK',0)")
        conn.commit()

    df = build_quarterly_identity_chain(db_path)
    q1 = df[(df["report_date"] == "2024-03-31") & (df["match_status"] == "NT_UNIQUE_MATCH")]
    assert len(q1) == 2
    assert set(q1["activity_class"]) == {"BUY_ONLY"}

    q2_nt = df[(df["report_date"] == "2024-06-30") & (df["seq"] == 1)].iloc[0]
    assert q2_nt["match_status"] == "NT_UNIQUE_MATCH"
    assert q2_nt["activity_class"] == "BOTH"
    # Forward 2->1 bridge from Q1 proves identity on 2024-07-18 (no extra lag)
    assert q2_nt["label_release"] == "2024-07-18"
    assert q2_nt["extra_lag_days"] == 0.0

    # Non-NT rows must NEVER become NT_UNIQUE_MATCH
    q2_other = df[(df["report_date"] == "2024-06-30") & (df["seq"].isin([2, 3]))]
    assert (q2_other["match_status"] != "NT_UNIQUE_MATCH").all()

    q3_nt = df[(df["report_date"] == "2024-09-30") & (df["seq"] == 1)].iloc[0]
    assert q3_nt["match_status"] == "NT_UNIQUE_MATCH"
    assert q3_nt["activity_class"] == "SELL_ONLY"

    ql = build_quarter_etf_labels(df)
    assert "available_after" in ql.columns and len(ql) == 3

    if HAS_5Y_DB:
        bt_chain = build_quarterly_identity_chain(BT_DB)
        nt_bt = bt_chain[bt_chain["match_status"] == "NT_UNIQUE_MATCH"]
        assert len(nt_bt) == 214
        c510330 = nt_bt[(nt_bt["code"] == "510330") & (nt_bt["report_date"].isin(["2024-03-31", "2024-06-30"]))]
        assert c510330["net_shares_yi"].sum() == pytest.approx(180.442, abs=0.01)
        c159845 = nt_bt[(nt_bt["code"] == "159845") & (nt_bt["report_date"] == "2025-09-30")]
        assert (c159845["activity_class"] == "BOTH").all()
        supp = build_510310_2024q3_supplement(BT_DB)
        assert supp["available"] is True
        assert supp["total_delta_end_units_yi"] == pytest.approx(193.097, abs=0.01)


# ---------------------------------------------------------------------------
# A7: 2026H1 disclosure regime health & stop 3-day retry loop
# ---------------------------------------------------------------------------


def test_a7_2026h1_disclosure_regime_health_and_no_retry_loop(tmp_path: Path) -> None:
    db = Database(tmp_path / "a7.db")
    cfg = load_watchlist()
    core_codes = [e["code"] for e in cfg["etfs"] if e.get("huijin_core")]
    assert len(core_codes) == 12

    # Seed 2025-12-31 named raw top-10 + 2026-06-30 holder structure for all 12 core ETFs (0 raw for 2026-06-30)
    db.replace_holdings_raw_snapshots(
        [_raw_holding_item(c, "2025-12-31", "2026-03-31", 1.0e10) for c in core_codes]
    )
    db.upsert_holder_structure(
        [
            {
                "code": c,
                "report_date": "2026-06-30",
                "published_at": "2026-08-31",
                "pub_date_source": "jjgg_exact",
                "inst_ratio_pct": 85.0,
                "indiv_ratio_pct": 15.0,
                "feeder_ratio_pct": 0.0,
                "total_holders": 10000,
            }
            for c in core_codes
        ]
    )

    svc = SyncService(db)
    now_2026 = datetime(2026, 10, 15, 19, 0, 0, tzinfo=BEIJING_TZ)
    health = svc.evaluate_system_health(now=now_2026)
    issue_codes = {i["code"] for i in health["issues"]}
    assert "HOLDINGS_SOURCE_LAG" not in issue_codes
    assert "NAMED_TOP10_DISCLOSURE_REGIME" in issue_codes
    assert health["status"] == "ok"

    # _sync_holdings_if_needed should NOT enter 3-day retry loop (4 days since last check -> skip!)
    with patch("src.sync_service.fetch_northbound_quarterly_events", return_value=[]) as fetch_nb:
        ran, changed, _ = svc._sync_holdings_if_needed(
            now=now_2026,
            latest_market_date="2026-10-15",
            etfs=cfg["etfs"],
            entities_cfg=cfg.get("entities", []),
            settings={"holdings_last_check_at": "2026-10-11 18:00:00"},
            force=False,
        )
    fetch_nb.assert_called_once()
    assert ran is False
    assert changed is False

    # Negative control: delete 6 core ETFs from 2026-06-30 holder structure -> MUST raise HOLDINGS_SOURCE_LAG
    with sqlite3.connect(str(tmp_path / "a7.db")) as conn:
        conn.execute(
            "DELETE FROM etf_holder_structure WHERE report_date = '2026-06-30' AND code IN (?, ?, ?, ?, ?, ?)",
            tuple(core_codes[:6]),
        )
        conn.commit()
    health_bad = svc.evaluate_system_health(now=now_2026)
    assert "HOLDINGS_SOURCE_LAG" in {i["code"] for i in health_bad["issues"]}


# ---------------------------------------------------------------------------
# A8: immutable field-level first_seen_at & append-only causal shadow ledger
# ---------------------------------------------------------------------------


def test_a8_immutable_first_seen_timestamps_and_causal_shadow_ledger(tmp_path: Path) -> None:
    db = Database(tmp_path / "a8.db")

    # 1. etf_daily field-level immutable timestamps across upsert & patch
    with patch("src.db._now_bj_iso", return_value="2026-12-10T16:00:00+08:00"):
        db.upsert_etf_daily_rows(
            [
                {
                    "code": "510300",
                    "trade_date": "2026-12-10",
                    "close": 4.0,
                    "nav": None,
                    "total_shares": None,
                }
            ]
        )
    r0 = db.get_etf_daily_by_date("2026-12-10")[0]
    assert r0["first_seen_at"] == "2026-12-10T16:00:00+08:00"
    assert r0["shares_first_seen_at"] is None
    assert r0["nav_first_seen_at"] is None

    # NAV arrives at 20:00
    with patch("src.db._now_bj_iso", return_value="2026-12-10T20:00:00+08:00"):
        db.patch_etf_daily_rows([{"code": "510300", "trade_date": "2026-12-10", "nav": 4.01}])
    r1 = db.get_etf_daily_by_date("2026-12-10")[0]
    assert r1["first_seen_at"] == "2026-12-10T16:00:00+08:00"
    assert r1["nav_first_seen_at"] == "2026-12-10T20:00:00+08:00"
    assert r1["shares_first_seen_at"] is None

    # Shares arrive next morning at 09:05; subsequent re-upsert at 18:00 MUST NOT mutate any first_seen timestamp
    with patch("src.db._now_bj_iso", return_value="2026-12-11T09:05:00+08:00"):
        db.patch_etf_daily_rows([{"code": "510300", "trade_date": "2026-12-10", "total_shares": 1.0e11, "share_source": "sse"}])
    with patch("src.db._now_bj_iso", return_value="2026-12-11T18:00:00+08:00"):
        db.upsert_etf_daily_rows([_etf_row("510300", "2026-12-10", 1.0e11, nav=4.01)])
    r2 = db.get_etf_daily_by_date("2026-12-10")[0]
    assert r2["first_seen_at"] == "2026-12-10T16:00:00+08:00"
    assert r2["nav_first_seen_at"] == "2026-12-10T20:00:00+08:00"
    assert r2["shares_first_seen_at"] == "2026-12-11T09:05:00+08:00"

    # 2. replace_holdings_raw_snapshots preserves first_seen_at across DELETE + INSERT
    snap = [_raw_holding_item("510300", "2025-12-31", "2026-03-31", 5.0e10)]
    with patch("src.db._now_bj_iso", return_value="2026-03-31T21:00:00+08:00"):
        db.replace_holdings_raw_snapshots(snap)
    with patch("src.db._now_bj_iso", return_value="2026-12-14T21:00:00+08:00"):
        db.replace_holdings_raw_snapshots(snap)
    hr = db.get_all_holdings_raw()[0]
    assert hr["first_seen_at"] == "2026-03-31T21:00:00+08:00"

    # 3. Causal freeze gate in build_frozen_shadow_ledger_entries + append-only INSERT OR IGNORE
    fake_hs = {
        "2026-12-10": {
            "trade_date": "2026-12-10",
            "strict_replay_state": "CORROBORATED",
            "side": 1,
            "earliest_next_close": "2026-12-11T15:00:00+08:00",
            "data_ready_at": "2026-12-11T16:30:00+08:00",
        },
        "2026-12-09": {
            # Dirty timestamp < trade_date 15:00 -> MUST be rejected!
            "trade_date": "2026-12-09",
            "strict_replay_state": "ABSTAIN",
            "side": None,
            "earliest_next_close": "2026-12-10T15:00:00+08:00",
            "data_ready_at": "2026-12-09T11:00:00+08:00",
        },
    }
    # Before next_session 15:00 -> empty
    assert build_frozen_shadow_ledger_entries(
        hs300_series=fake_hs, reduction_series={}, asof=datetime(2026, 12, 11, 14, 59, 59, tzinfo=BEIJING_TZ)
    ) == []
    # After 15:00 but BEFORE data_ready_at (16:30) -> empty!
    assert build_frozen_shadow_ledger_entries(
        hs300_series=fake_hs, reduction_series={}, asof=datetime(2026, 12, 11, 16, 0, 0, tzinfo=BEIJING_TZ)
    ) == []
    # At/after max(15:00, 16:30) -> freezes ONLY 2026-12-10 (2026-12-09 rejected for dirty timestamp!)
    frozen = build_frozen_shadow_ledger_entries(
        hs300_series=fake_hs, reduction_series={}, asof=datetime(2026, 12, 11, 16, 30, 0, tzinfo=BEIJING_TZ)
    )
    assert len(frozen) == 1
    assert frozen[0]["trade_date"] == "2026-12-10"
    assert db.append_shadow_ledger_entries(frozen) == 1

    # Re-inserting mutated state for same key MUST be ignored (strictly append-only)
    mutated = [{**frozen[0], "state": "ABSTAIN", "side": None}]
    assert db.append_shadow_ledger_entries(mutated) == 0
    stored = db.get_shadow_ledger_entries(module_name="hs300_corroboration")
    assert len(stored) == 1
    assert stored[0]["state"] == "CORROBORATED"


# ---------------------------------------------------------------------------
# B1: HS300 4-manager dual-corroboration sidecar
# ---------------------------------------------------------------------------


def test_b1_hs300_sidecar_unit_gate_split_and_states() -> None:
    vol = 1.0e10  # sina_shares
    dates = ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30"]
    bm_rows = [
        {
            "code": "000300",
            "trade_date": d,
            "close": 4000.0,
            "volume": vol,
            "amount": vol,
            "volume_unit": "tencent_raw" if d == "2026-11-24" else "sina_shares",
            "data_source": "tencent_fqkline" if d == "2026-11-24" else "sina_json",
        }
        for d in dates
    ]

    sh = {c: 1.0e10 for c in HS300_SIDECAR_CODES}
    etf_rows = []
    for d in dates:
        for idx, c in enumerate(HS300_SIDECAR_CODES):
            sf = 1.0
            fstat = "ok"
            if d == "2026-11-25":
                if idx < 3:
                    sh[c] += 5.0e8  # * nav 4.0 = +2.0e9 yuan (> B*vol = 4.8e8)
                else:
                    sh[c] *= 0.5
                    sf = 0.5
                    fstat = "split_adjusted"
            elif d == "2026-11-26":
                if idx < 2:
                    sh[c] *= 0.5
                    sf = 0.5
                    fstat = "split_adjusted"
            elif d == "2026-11-27":
                if idx == 0:
                    sh[c] += 1.5e9  # * 4.0 = +6.0e9 yuan (> M*vol = 4.33e9)
            elif d == "2026-11-30":
                sh[c] += 1.0e7
            etf_rows.append(
                {
                    "code": c,
                    "trade_date": d,
                    "total_shares": sh[c],
                    "nav": 4.0,
                    "close": 4.0,
                    "split_factor": sf,
                    "flow_status": fstat,
                    "share_source": "sse" if c.startswith("5") else "szse",
                }
            )

    res = compute_hs300_sidecar_series(etf_daily_rows=etf_rows, benchmark_000300_rows=bm_rows)
    assert res["2026-11-24"]["strict_replay_state"] == "UNIT_NOT_VERIFIED"
    assert res["2026-11-25"]["strict_replay_state"] == "CORROBORATED"
    assert res["2026-11-25"]["side"] == 1
    assert res["2026-11-25"]["valid_legs"] == 3
    assert res["2026-11-25"]["third_ratio"] == pytest.approx(2.0e9 / vol / HS300_BREADTH_THRESHOLD, rel=1e-5)
    assert res["2026-11-25"]["total_ratio"] == pytest.approx(6.0e9 / vol / HS300_TOTAL_THRESHOLD, rel=1e-5)
    assert res["2026-11-25"]["diagnostic_vol_x_close"] is not None
    assert res["2026-11-26"]["strict_replay_state"] == "SPLIT"
    assert res["2026-11-27"]["strict_replay_state"] == "WATCH"
    assert res["2026-11-27"]["side"] == 1
    assert res["2026-11-30"]["strict_replay_state"] == "WAIT"
    assert res["2026-11-30"]["is_provisional"] is True
    assert res["2026-11-30"]["provisional_ready"] is True


# ---------------------------------------------------------------------------
# B2: reduction lower bound + FastAPI /api/dashboard & /api/holdings dual-layer UX
# ---------------------------------------------------------------------------


def test_b2_reduction_bound_rotation_split_and_api_dual_layer(tmp_path: Path) -> None:
    # 1. Pure B2 unit check: shared 2025-12-31 anchor auto-held in 2026H2, intra-pool rotation, split h_i=0
    etf_rows = [
        {"code": "510300", "trade_date": "2025-12-31", "total_shares": 100.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510310", "trade_date": "2025-12-31", "total_shares": 100.0e8, "nav": 2.0, "close": 2.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        # On 2026-06-30: 510300 shrinks to 40亿 (< 80亿 named anchor -> breach!), 510310 stays 100亿 (h=10亿 -> negative term -90亿*2 = -180亿!)
        {"code": "510300", "trade_date": "2026-06-30", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510310", "trade_date": "2026-06-30", "total_shares": 100.0e8, "nav": 2.0, "close": 2.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        # On 2026-07-01: 510300 has a split -> h_i forced to 0 while U_i stays full (no fake breach!)
        {"code": "510300", "trade_date": "2026-07-01", "total_shares": 20.0e8, "nav": 8.0, "close": 8.0, "split_factor": 0.5, "flow_status": "split_adjusted", "share_source": "sse"},
        {"code": "510310", "trade_date": "2026-07-01", "total_shares": 100.0e8, "nav": 2.0, "close": 2.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        # Next session 2026-07-02 so 2026-07-01 settles
        {"code": "510300", "trade_date": "2026-07-02", "total_shares": 20.0e8, "nav": 8.0, "close": 8.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510310", "trade_date": "2026-07-02", "total_shares": 100.0e8, "nav": 2.0, "close": 2.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
    ]
    holdings_raw = [
        _raw_holding_item("510300", "2025-12-31", "2026-03-31", 80.0e8),
        _raw_holding_item("510310", "2025-12-31", "2026-03-31", 10.0e8),
    ]
    rb = compute_reduction_lower_bound_series(
        etf_daily_rows=etf_rows,
        holdings_raw_rows=holdings_raw,
        etf_meta={"510300": {"listed_date": "2012-05-28"}, "510310": {"listed_date": "2013-03-25"}},
        trading_calendar=["2025-12-31", "2026-06-30", "2026-07-01", "2026-07-02"],
    )
    r_0630 = rb["2026-06-30"]
    assert r_0630["strict_replay_state"] == "READY"
    assert r_0630["anchor_report_date"] == "2025-12-31"
    assert r_0630["breach_count_10"] == 1
    # 510300 breach = (80 - 40.04)*4 = +159.84亿; 510310 negative term = (10 - 100.1)*2 = -180.2亿 -> pool sum < 0 (rotation allowed!)
    assert r_0630["net_lb_10_yi"] < 0.0
    assert r_0630["pool_reduction_confirmed_10"] is False

    # Split day 2026-07-01: 510300 has h_eff=0 -> breach_count_10 drops to 0 (no false split breach!)
    r_0701 = rb["2026-07-01"]
    assert r_0701["strict_replay_state"] == "READY"
    assert r_0701["breach_count_10"] == 0

    # Last day 2026-07-02 -> WAIT + provisional_ready
    assert rb["2026-07-02"]["strict_replay_state"] == "WAIT"
    assert rb["2026-07-02"]["is_provisional"] is True

    # 2. Live intraday freeze clock helper: downgrades T-day when available_date == today and now < 15:00
    settled_obj = {
        "hs300_corroboration": {
            "trade_date": "2026-12-14",
            "available_date": "2026-12-15",
            "earliest_next_close": "2026-12-15T15:00:00+08:00",
            "strict_replay_state": "ABSTAIN",
            "side": None,
            "is_provisional": False,
        },
        "reduction_lower_bound": {
            "trade_date": "2026-12-14",
            "available_date": "2026-12-15",
            "earliest_next_close": "2026-12-15T15:00:00+08:00",
            "strict_replay_state": "READY",
            "side": 0,
            "is_provisional": False,
        },
    }
    intraday = _apply_live_freeze_clock(settled_obj, datetime(2026, 12, 15, 11, 30, 0, tzinfo=BEIJING_TZ))
    assert intraday["hs300_corroboration"]["strict_replay_state"] == "WAIT"
    assert intraday["hs300_corroboration"]["is_provisional"] is True
    assert intraday["reduction_lower_bound"]["strict_replay_state"] == "WAIT"
    assert intraday["reduction_lower_bound"]["is_provisional"] is True

    after_close = _apply_live_freeze_clock(settled_obj, datetime(2026, 12, 15, 15, 0, 1, tzinfo=BEIJING_TZ))
    assert after_close["hs300_corroboration"]["strict_replay_state"] == "ABSTAIN"
    assert after_close["hs300_corroboration"]["is_provisional"] is False

    # 3. Full FastAPI /api/dashboard & /api/holdings integration check (zero lookahead on latest_ready_sidecar)
    db = Database(tmp_path / "b2_api.db")
    cfg = load_watchlist()
    dates = ["2025-12-31", "2026-03-31", "2026-04-01", "2026-04-02"]
    _seed_benchmarks(db, dates, volume=1.0e10, volume_unit="sina_shares")
    api_rows = []
    for e in cfg["etfs"]:
        c = e["code"]
        src = "sse" if e["exchange"] == "SH" else "szse"
        for i, d in enumerate(dates):
            api_rows.append(_etf_row(c, d, 5.0e10 + i * 2e7, nav=4.0, share_source=src))
    db.upsert_etf_daily_rows(api_rows)
    db.replace_holdings_raw_snapshots(
        [_raw_holding_item(c, "2025-12-31", "2026-03-31", 2.0e10) for c in HS300_SIDECAR_CODES]
    )
    NationalTeamAnalyzer(db).recompute_all()
    client = TestClient(create_app(db, SyncService(db)))

    d_last = client.get("/api/dashboard?days=10&as_of=2026-04-02T20:00:00%2B08:00").json()
    assert d_last["as_of_date"] == "2026-04-02"
    assert d_last["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"] == "WAIT"
    assert d_last["sidecar_evidence"]["hs300_corroboration"]["is_provisional"] is True
    assert d_last["latest_ready_sidecar"]["trade_date"] == "2026-04-01"
    assert d_last["latest_ready_sidecar"]["hs300_corroboration"]["trade_date"] == "2026-04-01"
    # After next trading day close (2026-04-03 15:01), 2026-04-02 settles without needing a 2026-04-03 market row
    d_last_settled = client.get("/api/dashboard?days=10&as_of=2026-04-03T15:01:00%2B08:00").json()
    assert d_last_settled["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"] != "WAIT"
    assert d_last_settled["sidecar_evidence"]["hs300_corroboration"]["is_provisional"] is False

    # Zero lookahead when viewing historical date 2026-04-01
    d_hist = client.get("/api/dashboard?days=10&trade_date=2026-04-01").json()
    assert d_hist["latest_ready_sidecar"]["trade_date"] <= "2026-04-01"

    h_resp = client.get("/api/holdings").json()
    assert "reduction_bound_review" in h_resp
    assert "disclosure_regime_note" in h_resp


def test_sidecar_zero_feedback_and_adversarial_edge_cases(tmp_path: Path) -> None:
    """严格证明副核对 Layer 1/2 主库存与告警零回灌，并覆盖 B1 CONFLICT / szse_snapshot 拒收 / B2 20%压力确认 / holder_structure 首次到达不可变."""
    cfg = load_watchlist()
    dates = ["2025-12-31", "2026-03-31", "2026-04-01", "2026-04-02"]

    def _run_with_bm_unit(name: str, bm_unit: str) -> tuple[dict, list[dict]]:
        db = Database(tmp_path / f"{name}.db")
        _seed_benchmarks(db, dates, volume=1.0e10, volume_unit=bm_unit)
        rows = []
        for e in cfg["etfs"]:
            c = e["code"]
            src = "sse" if e["exchange"] == "SH" else "szse"
            for i, d in enumerate(dates):
                bump = 6.0e8 if (d == "2026-04-01" and c in HS300_SIDECAR_CODES) else 0.0
                rows.append(_etf_row(c, d, 5.0e10 + i * 1e7 + bump, nav=4.0, share_source=src))
        db.upsert_etf_daily_rows(rows)
        db.replace_holdings_raw_snapshots(
            [_raw_holding_item(c, "2025-12-31", "2026-03-31", 2.0e10) for c in HS300_SIDECAR_CODES]
        )
        NationalTeamAnalyzer(db).recompute_all()
        lg = db.get_daily_log("2026-04-01")
        with db.connect() as conn:
            inv = [
                dict(r)
                for r in conn.execute(
                    "SELECT code, h_est_yi, nt_dH_yi, nt_dF_yi FROM etf_inventory_daily WHERE trade_date='2026-04-01' ORDER BY code"
                ).fetchall()
            ]
        return lg, inv

    lg_sina, inv_sina = _run_with_bm_unit("zf_sina", "sina_shares")
    lg_tc, inv_tc = _run_with_bm_unit("zf_tc", "tencent_raw")
    # Sidecar state genuinely differs (CORROBORATED vs UNIT_NOT_VERIFIED), yet Layer 1 & Layer 2 are BIT-FOR-BIT identical!
    assert lg_sina["meta"]["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"] == "CORROBORATED"
    assert lg_tc["meta"]["sidecar_evidence"]["hs300_corroboration"]["strict_replay_state"] == "UNIT_NOT_VERIFIED"
    assert lg_sina["verdict_code"] == lg_tc["verdict_code"]
    assert lg_sina["nt_est_mid_yi"] == lg_tc["nt_est_mid_yi"]
    assert lg_sina["meta"]["evidence_tier"] == lg_tc["meta"]["evidence_tier"]
    assert lg_sina["meta"]["wave_regime"] == lg_tc["meta"]["wave_regime"]
    assert inv_sina == inv_tc

    # B1 CONFLICT (3 legs buy >= B*vol while 1 mega leg sells so total <= -M*vol) + szse_snapshot rejection
    vol = 1.0e10
    bm_c = [
        {"code": "000300", "trade_date": d, "close": 4000.0, "volume": vol, "amount": vol, "volume_unit": "sina_shares"}
        for d in ("2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27")
    ]
    etf_c = []
    base = {c: 1.0e11 for c in HS300_SIDECAR_CODES}
    for d in ("2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"):
        for idx, c in enumerate(HS300_SIDECAR_CODES):
            src = "sse" if c.startswith("5") else "szse"
            if d == "2026-11-25":
                if idx < 3:
                    base[c] += 2.0e8  # *4 = +8e8 > B*vol (4.8e8)
                else:
                    base[c] -= 2.0e9  # *4 = -8e9 -> total = -5.6e9 < -M*vol (-4.33e9) -> CONFLICT!
            elif d == "2026-11-26" and c == "159919":
                src = "szse_snapshot"
            etf_c.append(
                {
                    "code": c,
                    "trade_date": d,
                    "total_shares": base[c],
                    "nav": 4.0,
                    "close": 4.0,
                    "split_factor": 1.0,
                    "flow_status": "ok",
                    "share_source": src,
                }
            )
    b1_c = compute_hs300_sidecar_series(etf_daily_rows=etf_c, benchmark_000300_rows=bm_c)
    assert b1_c["2026-11-25"]["strict_replay_state"] == "CONFLICT"
    assert b1_c["2026-11-25"]["side"] is None
    assert b1_c["2026-11-26"]["strict_replay_state"] == "INCOMPLETE"

    # B2 20% stress confirmation + szse_snapshot rejection + gap h_i=0
    etf_b2 = [
        {"code": "510300", "trade_date": "2025-12-31", "total_shares": 100.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510300", "trade_date": "2026-06-30", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510300", "trade_date": "2026-07-01", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "szse_snapshot"},
        {"code": "510300", "trade_date": "2026-07-02", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "gap", "share_source": "sse"},
        {"code": "510300", "trade_date": "2026-07-03", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
    ]
    hr_b2 = [_raw_holding_item("510300", "2025-12-31", "2026-03-31", 80.0e8)]
    b2_res = compute_reduction_lower_bound_series(
        etf_daily_rows=etf_b2,
        holdings_raw_rows=hr_b2,
        etf_meta={"510300": {"listed_date": "2012-05-28"}},
        trading_calendar=["2025-12-31", "2026-06-30", "2026-07-01", "2026-07-02", "2026-07-03"],
    )
    assert b2_res["2026-06-30"]["pool_reduction_confirmed_10"] is True
    assert b2_res["2026-06-30"]["pool_reduction_confirmed_20"] is True
    assert b2_res["2026-06-30"]["net_lb_10_yi"] > b2_res["2026-06-30"]["net_lb_20_yi"] > 0.0
    assert b2_res["2026-07-01"]["strict_replay_state"] == "INCOMPLETE"
    # After gap on 2026-07-02, bad_cum > anchor bad_cum -> h_i forced to 0 -> NO_ANCHOR (never fake breach)
    assert b2_res["2026-07-02"]["strict_replay_state"] == "NO_ANCHOR"

    # A8 upsert_holder_structure immutable first_seen_at
    db_hs = Database(tmp_path / "hs_ts.db")
    hs_item = {
        "code": "510300",
        "report_date": "2026-06-30",
        "published_at": "2026-08-31",
        "pub_date_source": "jjgg_exact",
        "inst_ratio_pct": 85.0,
        "indiv_ratio_pct": 15.0,
        "feeder_ratio_pct": 0.0,
        "total_holders": 10000,
    }
    with patch("src.db._now_bj_iso", return_value="2026-08-31T20:00:00+08:00"):
        db_hs.upsert_holder_structure([hs_item])
    with patch("src.db._now_bj_iso", return_value="2026-12-14T20:00:00+08:00"):
        db_hs.upsert_holder_structure([hs_item])
    with db_hs.connect() as conn:
        fs = conn.execute("SELECT first_seen_at FROM etf_holder_structure WHERE code='510300'").fetchone()[0]
    assert fs == "2026-08-31T20:00:00+08:00"


def test_v460_audit_review_regression_fixes(tmp_path: Path) -> None:
    """回归测试：覆盖复核发现的 B2 幽灵行污染、锚点/前日时间戳污染、跨日实盘时钟、breach 截断、benchmark 升级时间戳及 PDF 拆合表解析."""
    from scripts.parse_quarterly_reports_pdf import _parse_rows_from_pdf_tables

    # 1. B2 锚点 first_seen_at 不得污染无日频时间戳的回填日（避免误触发 dirty-timestamp 拒冻结）
    etf_rows_ts = [
        {"code": "510300", "trade_date": "2025-12-31", "total_shares": 100.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510300", "trade_date": "2026-12-10", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510300", "trade_date": "2026-12-11", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
    ]
    hr_with_fs = [
        {**_raw_holding_item("510300", "2025-12-31", "2026-03-31", 80.0e8), "first_seen_at": "2026-03-31T21:00:00+08:00"}
    ]
    rb_ts = compute_reduction_lower_bound_series(
        etf_daily_rows=etf_rows_ts,
        holdings_raw_rows=hr_with_fs,
        etf_meta={"510300": {"listed_date": "2012-05-28"}},
        trading_calendar=["2025-12-31", "2026-12-10", "2026-12-11"],
    )
    assert rb_ts["2026-12-10"]["data_ready_at"] is None
    assert rb_ts["2026-12-10"]["timestamps_proven"] is False
    frozen_b2 = build_frozen_shadow_ledger_entries(
        hs300_series={},
        reduction_series=rb_ts,
        asof=datetime(2026, 12, 11, 15, 0, 1, tzinfo=BEIJING_TZ),
    )
    assert len(frozen_b2) == 1 and frozen_b2[0]["trade_date"] == "2026-12-10"

    # 2. B1 前日 shares_first_seen_at 不得在当日无时间戳时伪造当日 data_ready_at，且非交易所 share_source 必须拒收
    vol = 1.0e10
    bm_b1 = [
        {"code": "000300", "trade_date": d, "close": 4000.0, "volume": vol, "amount": vol, "volume_unit": "sina_shares"}
        for d in ("2026-12-09", "2026-12-10", "2026-12-11")
    ]
    etf_b1 = []
    for d in ("2026-12-09", "2026-12-10", "2026-12-11"):
        for c in HS300_SIDECAR_CODES:
            etf_b1.append(
                {
                    "code": c,
                    "trade_date": d,
                    "total_shares": 1.0e10,
                    "nav": 4.0,
                    "close": 4.0,
                    "split_factor": 1.0,
                    "flow_status": "ok",
                    "share_source": "eastmoney" if (d == "2026-12-11" and c == "159919") else ("sse" if c.startswith("5") else "szse"),
                    "shares_first_seen_at": "2026-12-10T09:05:00+08:00" if d == "2026-12-09" else None,
                }
            )
    hs_b1 = compute_hs300_sidecar_series(etf_daily_rows=etf_b1, benchmark_000300_rows=bm_b1)
    assert hs_b1["2026-12-10"]["strict_replay_state"] == "ABSTAIN"
    assert hs_b1["2026-12-10"]["data_ready_at"] is None
    assert hs_b1["2026-12-11"]["strict_replay_state"] == "INCOMPLETE"

    # 3. B2 周末/停牌无有效收盘价幽灵行（close=None）不得破坏全池锚点路径
    etf_ghost = [
        {"code": "510300", "trade_date": "2025-12-31", "total_shares": 100.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510310", "trade_date": "2025-12-31", "total_shares": 100.0e8, "nav": 2.0, "close": 2.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510300", "trade_date": "2026-06-27", "total_shares": None, "nav": 4.0, "close": None, "split_factor": 1.0, "flow_status": "missing_shares", "share_source": None},
        {"code": "510300", "trade_date": "2026-06-30", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510310", "trade_date": "2026-06-30", "total_shares": 100.0e8, "nav": 2.0, "close": 2.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510300", "trade_date": "2026-07-01", "total_shares": 40.0e8, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
        {"code": "510310", "trade_date": "2026-07-01", "total_shares": 100.0e8, "nav": 2.0, "close": 2.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"},
    ]
    hr_ghost = [
        _raw_holding_item("510300", "2025-12-31", "2026-03-31", 80.0e8),
        _raw_holding_item("510310", "2025-12-31", "2026-03-31", 10.0e8),
    ]
    rb_ghost = compute_reduction_lower_bound_series(
        etf_daily_rows=etf_ghost,
        holdings_raw_rows=hr_ghost,
        etf_meta={"510300": {"listed_date": "2012-05-28"}, "510310": {"listed_date": "2013-03-25"}},
        trading_calendar=["2025-12-31", "2026-06-30", "2026-07-01"],
    )
    assert "2026-06-27" not in rb_ghost
    assert rb_ghost["2026-06-30"]["strict_replay_state"] == "READY"
    assert rb_ghost["2026-06-30"]["breach_count_10"] == 1

    # 4. B2 breach_etfs_10 不得截断为 12 只（15 只越界时必须完整返回 15 条明细）
    etf_15 = []
    hr_15 = []
    for idx in range(15):
        code_i = f"5100{idx:02d}"
        hr_15.append(_raw_holding_item(code_i, "2025-12-31", "2026-03-31", 80.0e8))
        for d, s_val in (("2025-12-31", 100.0e8), ("2026-06-30", 40.0e8), ("2026-07-01", 40.0e8)):
            etf_15.append({"code": code_i, "trade_date": d, "total_shares": s_val, "nav": 4.0, "close": 4.0, "split_factor": 1.0, "flow_status": "ok", "share_source": "sse"})
    rb_15 = compute_reduction_lower_bound_series(
        etf_daily_rows=etf_15,
        holdings_raw_rows=hr_15,
        etf_meta={f"5100{idx:02d}": {"listed_date": "2020-01-01"} for idx in range(15)},
        trading_calendar=["2025-12-31", "2026-06-30", "2026-07-01"],
    )
    assert rb_15["2026-06-30"]["breach_count_10"] == 15
    assert len(rb_15["2026-06-30"]["breach_etfs_10"]) == 15

    # 5. _apply_live_freeze_clock 覆盖 available_date > today_str 场景并保留 provisional_state/side
    future_sc = {
        "hs300_corroboration": {
            "trade_date": "2026-12-14",
            "available_date": "2026-12-16",
            "earliest_next_close": "2026-12-16T15:00:00+08:00",
            "strict_replay_state": "CORROBORATED",
            "side": 1,
            "is_provisional": False,
        },
        "reduction_lower_bound": {
            "trade_date": "2026-12-14",
            "available_date": "2026-12-15",
            "earliest_next_close": "2026-12-15T15:00:00+08:00",
            "data_ready_at": "2026-12-15T16:30:00+08:00",
            "strict_replay_state": "READY",
            "side": -1,
            "is_provisional": False,
        },
    }
    adj_sc = _apply_live_freeze_clock(future_sc, datetime(2026, 12, 15, 16, 0, 0, tzinfo=BEIJING_TZ))
    assert adj_sc["hs300_corroboration"]["strict_replay_state"] == "WAIT"
    assert adj_sc["hs300_corroboration"]["provisional_state"] == "CORROBORATED"
    assert adj_sc["hs300_corroboration"]["provisional_side"] == 1
    # data_ready_at (16:30) > now (16:00) -> 同样维持 WAIT 预览
    assert adj_sc["reduction_lower_bound"]["strict_replay_state"] == "WAIT"
    assert adj_sc["reduction_lower_bound"]["provisional_state"] == "READY"

    # 6. benchmark_daily 从 tencent_raw 升级为 sina_shares 时更新 first_seen_at，升格后保持不可变
    db_bm = Database(tmp_path / "bm_upgrade.db")
    with patch("src.db._now_bj_iso", return_value="2026-12-15T16:00:00+08:00"):
        db_bm.upsert_benchmark_rows([
            {"code": "000300", "trade_date": "2026-12-15", "close": 4000.0, "volume": 1.5e8, "amount": None, "volume_unit": "tencent_raw", "data_source": "tencent_fqkline"}
        ])
    with patch("src.db._now_bj_iso", return_value="2026-12-16T17:00:00+08:00"):
        db_bm.upsert_benchmark_rows([
            {"code": "000300", "trade_date": "2026-12-15", "close": 4000.0, "volume": 1.5e10, "amount": 1.5e10, "volume_unit": "sina_shares", "data_source": "sina_json"}
        ])
    with patch("src.db._now_bj_iso", return_value="2026-12-17T17:00:00+08:00"):
        db_bm.upsert_benchmark_rows([
            {"code": "000300", "trade_date": "2026-12-15", "close": 4000.0, "volume": 1.5e10, "amount": 1.5e10, "volume_unit": "sina_shares", "data_source": "sina_json"}
        ])
    bm_u = db_bm.get_all_benchmarks("000300")[0]
    assert bm_u["volume_unit"] == "sina_shares"
    assert bm_u["first_seen_at"] == "2026-12-16T17:00:00+08:00"

    # 7. parse_quarterly_reports_pdf PDF 表格解析路径接入 official_split_factor 后可通过 510310 2024Q3 两条记录
    tbl_510310 = [[
        ["投资者类别", "序号", "持有基金份额比例达到或者超过20%的时间区间", "期初份额", "申购份额", "赎回份额", "持有份额", "份额占比"],
        ["机构", "1", "20240701-20240930", "54,735,310,974.00", "0.00", "0.00", "27,355,388,757.00", "43.75%"],
        ["机构", "2", "20240805-20240930", "596,404,800.00", "38,636,721,201.00", "0.00", "19,607,770,466.00", "31.36%"],
    ]]
    assert [r["parse_status"] for r in _parse_rows_from_pdf_tables(tbl_510310)] == ["PARSE_FAILED", "PARSE_FAILED"]
    parsed_ok = _parse_rows_from_pdf_tables(tbl_510310, official_split_factor=0.49977589)
    assert [r["parse_status"] for r in parsed_ok] == ["OK", "OK"]


