"""v4.6.2 披露后联接+北向收紧下界、零 PDF 北向采集、Q2/Q3 季报维护提醒与冻结红线回归测试."""

from __future__ import annotations

import ast
import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from scripts.parse_quarterly_reports_pdf import (
    DEFAULT_FEEDER_TARGET_ETFS,
    _sync_feeder_events_to_prod_db,
    build_feeder_events_from_rows,
)
from src.config import DB_PATH, ROOT_DIR, get_etf_map
from src.db import Database
from src.fetchers.holdings_ann import load_policy_events_seed
from src.fetchers.northbound import (
    NorthboundBatch,
    NorthboundAgreementError,
    NorthboundDateMismatchError,
    _hkex_post_candidate_dates,
    build_northbound_aux_events,
    expected_latest_northbound_quarter,
    fetch_hkex_northbound_holdings,
    fetch_sse_northbound_holdings,
    northbound_published_date,
    parse_hkex_mutualmarket_html,
    parse_sse_northbound_page,
    reconcile_sh_northbound_sources,
)
from src.maintenance import (
    build_upcoming_maintenance_schedule,
    evaluate_maintenance_tasks,
)
from src.server import create_app
from src.sidecar_evidence import (
    BEIJING_TZ,
    compute_reduction_bound_post_review,
    get_sidecar_param_hash,
)
from src.sync_service import SyncService

HAS_PROD_DB = DB_PATH.exists()


def _mk_daily(code: str, d: str, shares: float = 40e8, nav: float = 4.0) -> dict:
    return {
        "code": code,
        "trade_date": d,
        "close": nav,
        "nav": nav,
        "total_shares": shares,
        "share_source": "sse" if code.startswith("5") else "szse",
        "split_factor": 1.0,
        "flow_status": "ok",
        "fhsp": "",
    }


# ---------------------------------------------------------------------------
# 1. Zero-PDF / Zero-lxml governance guard on src/
# ---------------------------------------------------------------------------


def test_src_strictly_zero_pdf_and_zero_lxml_imports() -> None:
    forbidden = {"pdfplumber", "fitz", "pypdf", "PyPDF2", "pdfminer", "lxml"}
    src_root = ROOT_DIR / "src"
    hits: list[tuple[str, str]] = []
    for py_file in src_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in forbidden:
                        hits.append((py_file.relative_to(ROOT_DIR).as_posix(), top))
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in forbidden:
                    hits.append((py_file.relative_to(ROOT_DIR).as_posix(), top))
    assert hits == [], f"Forbidden imports in src/: {hits}"


# ---------------------------------------------------------------------------
# 2. Northbound fetcher: SSE pagination, HKEX BS4 & date mismatch rejection, SH dedup, PIT
# ---------------------------------------------------------------------------


def test_sse_multipage_pagination_and_date_mismatch_rejection() -> None:
    pages = {
        "1": {
            "pageHelp": {"pageCount": 3, "pageNo": 1, "pageSize": 500},
            "result": [
                {"secCode": "510300", "tradeDate": "20260930", "totalHoldings": "252,405,022"},
                {"secCode": "510310", "tradeDate": "20260930", "totalHoldings": "55199028.00"},
            ],
        },
        "2": {
            "pageHelp": {"pageCount": 3, "pageNo": 2, "pageSize": 500},
            "result": [
                {"secCode": "510500", "tradeDate": "20260930", "totalHoldings": "25307515"},
            ],
        },
        "3": {
            "pageHelp": {"pageCount": 3, "pageNo": 3, "pageSize": 500},
            "result": [
                {"secCode": "588080", "tradeDate": "20260930", "totalHoldings": "102641154"},
            ],
        },
    }

    def _fake_req(method, url, *, params=None, **kwargs):
        resp = MagicMock()
        resp.json.return_value = pages[str(params["pageHelp.pageNo"])]
        return resp

    with patch("src.fetchers.northbound.request_with_fallback", side_effect=_fake_req) as m_req:
        got = fetch_sse_northbound_holdings("2026-09-30", codes={"510300", "510500", "588080"})
    assert m_req.call_count == 3
    assert got == {"510300": 252405022, "510500": 25307515, "588080": 102641154}

    # Any single mismatched tradeDate row MUST reject the batch
    bad_page = {
        "pageHelp": {"pageCount": 1},
        "result": [
            {"secCode": "510300", "tradeDate": "20260930", "totalHoldings": "100"},
            {"secCode": "510310", "tradeDate": "20260929", "totalHoldings": "200"},
        ],
    }
    with pytest.raises(NorthboundDateMismatchError):
        parse_sse_northbound_page(bad_page, "20260930")

    # Conflicting duplicate code MUST raise
    dup_bad = {
        "pageHelp": {"pageCount": 1},
        "result": [
            {"secCode": "510300", "tradeDate": "20260930", "totalHoldings": "100"},
            {"secCode": "510300", "tradeDate": "20260930", "totalHoldings": "200"},
        ],
    }
    with pytest.raises(NorthboundAgreementError):
        parse_sse_northbound_page(dup_bad, "20260930")


def test_hkex_bs4_parser_date_mismatch_and_historical_post() -> None:
    def _mk_html(dt_str: str, rows: list[tuple[str, str, str, str]]) -> str:
        trs = "".join(
            f"<tr><td><div class='mobile-list-body'>{a}</div></td>"
            f"<td><div class='mobile-list-body'>{b}</div></td>"
            f"<td><div class='mobile-list-body'>{c}</div></td>"
            f"<td><div class='mobile-list-body'>{d}</div></td></tr>"
            for a, b, c, d in rows
        )
        return (
            f"<html><body>"
            f"<input type='hidden' name='__VIEWSTATE' value='VS123'/>"
            f"<input type='hidden' name='__VIEWSTATEGENERATOR' value='VG1'/>"
            f"<div>Shareholding Date: {dt_str}</div>"
            f"<table>{trs}</table></body></html>"
        )

    html_q3 = _mk_html("2026/09/30", [("31312", "CHINEXT ETF (A #159915)", "369,385,445", "1.78%")])
    html_q2 = _mk_html("2026/06/30", [("31312", "CHINEXT ETF (A #159915)", "330,980,536", "3.08%")])

    dt_ok, h_ok = parse_hkex_mutualmarket_html(html_q3, expected_quarter_end="2026-09-30", codes={"159915"})
    assert dt_ok == "2026-09-30"
    assert h_ok == {"159915": 369385445}

    # Wrong quarter MUST be strictly rejected
    with pytest.raises(NorthboundDateMismatchError):
        parse_hkex_mutualmarket_html(html_q3, expected_quarter_end="2026-06-30")

    # Missing date header MUST be strictly rejected
    with pytest.raises(NorthboundDateMismatchError):
        parse_hkex_mutualmarket_html("<html><body>No date here</body></html>", expected_quarter_end="2026-06-30")

    # Historical POST succeeds when candidate date yields matching Shareholding Date
    def _fake_hkex_req(session, method, url, *, data=None, timeout=20.0):
        resp = MagicMock()
        if method == "GET":
            resp.text = html_q3
        else:
            resp.text = html_q2 if (data or {}).get("txtShareholdingDate") == "2026/07/15" else html_q3
        return resp

    with patch("src.fetchers.northbound._hkex_session_request", side_effect=_fake_hkex_req):
        got_d, got_h = fetch_hkex_northbound_holdings("sz", expected_quarter_end="2026-06-30", codes={"159915"})
    assert got_d == "2026-06-30"
    assert got_h == {"159915": 330980536}

    # Historical POST strictly rejects if all candidate dates still return wrong Shareholding Date
    def _always_q3(session, method, url, *, data=None, timeout=20.0):
        resp = MagicMock()
        resp.text = html_q3
        return resp

    with patch("src.fetchers.northbound._hkex_session_request", side_effect=_always_q3):
        with pytest.raises(NorthboundDateMismatchError):
            fetch_hkex_northbound_holdings("sz", expected_quarter_end="2026-06-30", codes={"159915"})


def test_reconcile_sh_northbound_dedup_and_pit_cutover_stamping(tmp_path: Path) -> None:
    verified, conflicts = reconcile_sh_northbound_sources(
        sse_map={"510300": 1000, "510310": 2000, "510500": 3000},
        hkex_sh_map={"510300": 1000, "510310": 2500, "510330": 4000},
    )
    # 510300 agrees -> counted ONCE; 510310 conflicts -> excluded; 510500/510330 single-source preserved
    assert verified == {
        "510300": (1000, ["hkex_sh", "sse"]),
        "510500": (3000, ["sse"]),
        "510330": (4000, ["hkex_sh"]),
    }
    assert conflicts == [{"code": "510310", "sse_shares": 2000, "hkex_sh_shares": 2500}]

    # T+5 trading day published_at strictly > quarter_end
    assert northbound_published_date("2026-03-31") == "2026-04-10"
    assert northbound_published_date("2026-06-30") == "2026-07-08"
    assert northbound_published_date("2026-09-30") == "2026-10-14"
    assert northbound_published_date("2026-12-31") == "2027-01-08"

    # Historical (< 2026-12-15) keeps first_seen_at IS NULL; prospective (>= 2026-12-15) gets real timestamp
    db = Database(tmp_path / "nb_pit.db")
    ev_hist = build_northbound_aux_events("2026-09-30", {"510300": (1000, ["hkex_sh", "sse"])})
    ev_fut = build_northbound_aux_events("2026-12-31", {"510300": (1200, ["hkex_sh", "sse"])})
    with patch("src.db._now_bj_iso", return_value="2026-12-20T12:00:00+08:00"):
        db.upsert_aux_events(ev_hist + ev_fut)
    rows = {r["event_date"]: r for r in db.get_aux_events("NORTHBOUND_QUARTERLY", limit=10)}
    assert rows["2026-09-30"]["first_seen_at"] is None
    assert rows["2026-09-30"]["published_at"] == "2026-10-14"
    assert rows["2026-12-31"]["first_seen_at"] == "2026-12-20T12:00:00+08:00"
    assert rows["2026-12-31"]["published_at"] == "2027-01-08"


# ---------------------------------------------------------------------------
# 3. Offline 31-ETF direct feeder event builder checks
# ---------------------------------------------------------------------------


def test_feeder_pool_31_and_builder_conservation_ratio_gates() -> None:
    assert len(DEFAULT_FEEDER_TARGET_ETFS) == 31
    assert set(DEFAULT_FEEDER_TARGET_ETFS) == set(get_etf_map().keys())

    good_row = {
        "code": "510310",
        "report_date": "2026-09-30",
        "published_at": "2026-10-27",
        "seq": 1,
        "investor_type": "易方达沪深300ETF联接",
        "opening_shares": 4219993487.0,
        "purchase_shares": 2524838900.0,
        "redemption_shares": 1332353900.0,
        "closing_shares": 5412478487.0,
        "closing_ratio_pct": 44.98,
        "report_end_shares": 12033000000.0,  # 5412478487/12033000000*100 = 44.98029 -> diff 0.00029 <= 0.01
        "is_feeder": 1,
        "parse_status": "OK",
        "parse_method": "pdfplumber",
    }
    bad_ratio_row = {**good_row, "seq": 2, "closing_ratio_pct": 45.05}  # diff 0.07 > 0.01 -> MUST skip
    bad_cons_row = {**good_row, "seq": 3, "closing_shares": 5412479999.0}  # conservation diff > 10 -> MUST skip

    evs = build_feeder_events_from_rows([good_row, bad_ratio_row, bad_cons_row])
    assert len(evs) == 1
    ev = evs[0]
    assert ev["source"] == "target_etf_quarterly"
    assert ev["payload"]["closing_shares"] == 5412478487
    assert isinstance(ev["payload"]["closing_shares"], int)
    assert ev["payload"]["conservation_ok"] is True
    assert ev["payload"]["ratio_check_ok"] is True
    assert ev["payload"]["validation_eligible"] == 0


# ---------------------------------------------------------------------------
# 4. Post-review accounting: cnotice exclusion, no cyrjg double-deduction, asof PIT, entity breakdown
# ---------------------------------------------------------------------------


def _base_post_review_args() -> dict:
    days = ["2025-12-31", "2026-06-30", "2026-09-30", "2026-10-14", "2026-10-15", "2026-10-27", "2026-10-28"]
    meta = {
        "510300": {"feeder_verified": True, "listed_date": "2012-05-28"},
        "159915": {"feeder_verified": True, "listed_date": "2011-12-09"},
    }
    daily = [_mk_daily("510300", d, 40e8, 4.0) for d in days] + [_mk_daily("159915", d, 30e8, 3.0) for d in days]
    hr = [
        {
            "code": "510300",
            "report_date": "2025-12-31",
            "published_at": "2026-03-31",
            "entity_tier": "A_HUIJIN",
            "entity_label": "中央汇金投资",
            "holder_name": "中央汇金投资有限责任公司",
            "pub_date_source": "jjgg_exact",
            "hold_shares": 50e8,
        },
        {
            "code": "510300",
            "report_date": "2025-12-31",
            "published_at": "2026-03-31",
            "entity_tier": "A_HUIJIN",
            "entity_label": "中央汇金资产",
            "holder_name": "中央汇金资产管理有限责任公司",
            "pub_date_source": "jjgg_exact",
            "hold_shares": 30e8,
        },
        {
            "code": "159915",
            "report_date": "2025-12-31",
            "published_at": "2026-03-31",
            "entity_tier": "B_POLICY",
            "entity_label": "国新系",
            "holder_name": "国新投资有限公司",
            "pub_date_source": "jjgg_exact",
            "hold_shares": 40e8,
        },
    ]
    gmbd = [
        {"code": "510300", "report_date": "2026-09-30", "published_at": "2026-10-27", "end_shares_yi": 40.0},
        {"code": "159915", "report_date": "2026-09-30", "published_at": "2026-10-27", "end_shares_yi": 30.0},
    ]
    pubs = [
        {"code": "510300", "event_date": "2026-09-30", "published_at": "2026-10-27", "payload": {"report_kind": "quarter"}},
        {"code": "159915", "event_date": "2026-09-30", "published_at": "2026-10-27", "payload": {"report_kind": "quarter"}},
    ]
    return {
        "etf_daily_rows": daily,
        "holdings_raw_rows": hr,
        "gross_flows_rows": gmbd,
        "holder_structure_rows": [],
        "report_pub_events": pubs,
        "etf_meta": meta,
        "trading_calendar": days,
        "asof": datetime(2026, 10, 28, 16, 0, tzinfo=BEIJING_TZ),
    }


def test_post_review_excludes_cnotice_dedup_and_no_cyrjg_double_deduction() -> None:
    args = _base_post_review_args()

    # 1. feeder_cnotice_dedup MUST NEVER be consumed (even if someone injected closing_shares)
    cnotice_only = [
        {
            "event_id": "feeder_cnotice:510300:2026-09-30:AN1",
            "event_type": "FEEDER_QUARTERLY",
            "code": "510300",
            "event_date": "2026-09-30",
            "published_at": "2026-10-27",
            "source": "feeder_cnotice_dedup",
            "payload": {"fund_investment_yi": 60.0, "closing_shares": 15e8},
        }
    ]
    rv_cn = compute_reduction_bound_post_review(**args, feeder_quarterly_rows=cnotice_only)[0]
    assert rv_cn["direct_feeder_covered_etfs"] == 0
    assert rv_cn["direct_feeder_hk_lb_yi"] is None

    # 2. Valid target_etf_quarterly + northbound (plus duplicate & conflict tests)
    feeders = cnotice_only + [
        {
            "event_id": "feeder_qtr:159915:2026-09-30:1",
            "event_type": "FEEDER_QUARTERLY",
            "code": "159915",
            "event_date": "2026-09-30",
            "published_at": "2026-10-27",
            "source": "target_etf_quarterly",
            "payload": {
                "closing_shares": 500000000,
                "closing_shares_yi": 5.0,
                "report_end_shares": 3000000000,
                "closing_ratio_pct": 16.67,
                "conservation_ok": True,
                "ratio_check_ok": True,
            },
        }
    ]
    northbound = [
        {
            "event_id": "nb_qtr:510300:2026-09-30",
            "event_type": "NORTHBOUND_QUARTERLY",
            "code": "510300",
            "event_date": "2026-09-30",
            "published_at": "2026-10-14",
            "source": "sse_hkex_northbound",
            "payload": {"shares": 200000000, "shares_yi": 2.0, "source_agreement": True},
        },
        # Duplicate identical row for 510300 -> must count HKSCC ONCE
        {
            "event_id": "nb_qtr:510300:2026-09-30:dup",
            "event_type": "NORTHBOUND_QUARTERLY",
            "code": "510300",
            "event_date": "2026-09-30",
            "published_at": "2026-10-14",
            "source": "sse_hkex_northbound",
            "payload": {"shares": 200000000, "shares_yi": 2.0, "source_agreement": True},
        },
    ]
    rv = compute_reduction_bound_post_review(**args, feeder_quarterly_rows=feeders, northbound_rows=northbound)[0]
    # Report baseline: 510300 (80 - 40.01)*4 = 159.96, 159915 (40 - 30.01)*3 = 29.97 -> 189.93
    assert rv["report_net_lb_yi"] == 189.93
    # Direct + HK: 510300 U = 40.01 - 2.0 = 38.01 -> (80 - 38.01)*4 = 167.96
    #              159915 U = 30.01 - 5.0 = 25.01 -> (40 - 25.01)*3 = 44.97
    #              Total = 212.93
    assert rv["direct_feeder_covered_etfs"] == 1
    assert rv["northbound_covered_etfs"] == 1
    assert rv["direct_feeder_hk_lb_yi"] == 212.93
    assert rv["direct_feeder_hk_breach"] == 2
    assert rv["direct_feeder_hk_at_least_20yi"] == 2
    assert rv["direct_feeder_hk_checked_at"] == "2026-10-28"

    # 3. With cyrjg present: struct_direct_lb_yi untouched, merged uses min(U_struct_direct, U_direct_hk)
    #    - 510300: indiv=0%, internal=0% -> U_struct_direct = 40.01 * 1.00 = 40.01, while U_direct_hk = 38.01 -> min = 38.01!
    #    - 159915: indiv=30%, internal=16.67% -> U_struct_direct = 30.01 * 0.5335 = 16.010335 < U_direct_hk = 25.01 -> min = 16.010335!
    #      Notice: NO double-deduction of feeder (5.0) on top of internal_pct, and NO subtracting HK on top of U_struct_direct!
    args["holder_structure_rows"] = [
        {
            "code": "510300",
            "report_date": "2026-09-30",
            "published_at": "2026-10-27",
            "pub_date_source": "jjgg_exact",
            "reconciled_ok": 1,
            "indiv_pct": 0.0,
            "internal_pct": 0.0,
            "total_shares_yi": 40.0,
            "wide_inst_shares": 40e8,
        },
        {
            "code": "159915",
            "report_date": "2026-09-30",
            "published_at": "2026-10-27",
            "pub_date_source": "jjgg_exact",
            "reconciled_ok": 1,
            "indiv_pct": 30.0,
            "internal_pct": 16.67,
            "total_shares_yi": 30.0,
            "wide_inst_shares": 21e8,
        },
    ]
    rv_plain = compute_reduction_bound_post_review(**args)[0]
    rv_both = compute_reduction_bound_post_review(**args, feeder_quarterly_rows=feeders, northbound_rows=northbound)[0]
    assert rv_both["struct_direct_lb_yi"] == rv_plain["struct_direct_lb_yi"]
    expected_merged = round((80.0 - 38.01) * 4.0 + (40.0 - 30.01 * (100.0 - 30.0 - 16.67 + 0.02) / 100.0) * 3.0, 2)
    assert rv_both["merged_conservative_lb_yi"] == expected_merged
    # Strictly >= max(struct_direct, direct_feeder_hk) and strictly less than naive double-deduction
    assert rv_both["merged_conservative_lb_yi"] > rv_both["struct_direct_lb_yi"]
    assert rv_both["merged_conservative_lb_yi"] > rv_both["direct_feeder_hk_lb_yi"]


def test_post_review_asof_pit_gating_and_non_additive_entity_breakdown() -> None:
    args = _base_post_review_args()
    feeders = [
        {
            "event_id": "feeder_qtr:159915:2026-09-30:1",
            "event_type": "FEEDER_QUARTERLY",
            "code": "159915",
            "event_date": "2026-09-30",
            "published_at": "2026-10-27",
            "first_seen_at": "2026-10-28T14:30:00+08:00",
            "source": "target_etf_quarterly",
            "payload": {
                "closing_shares": 500000000,
                "report_end_shares": 3000000000,
                "closing_ratio_pct": 16.67,
                "conservation_ok": True,
                "ratio_check_ok": True,
            },
        }
    ]
    northbound = [
        {
            "event_id": "nb_qtr:510300:2026-09-30",
            "event_type": "NORTHBOUND_QUARTERLY",
            "code": "510300",
            "event_date": "2026-09-30",
            "published_at": "2026-10-14",
            "last_revised_at": "2026-10-28T14:45:00+08:00",
            "source": "sse_hkex_northbound",
            "payload": {"shares": 200000000, "source_agreement": True},
        }
    ]
    # Before 14:30 -> neither feeder nor northbound visible
    args["asof"] = datetime(2026, 10, 28, 14, 0, tzinfo=BEIJING_TZ)
    rv_1400 = compute_reduction_bound_post_review(**args, feeder_quarterly_rows=feeders, northbound_rows=northbound)[0]
    assert rv_1400["direct_feeder_covered_etfs"] == 0
    assert rv_1400["northbound_covered_etfs"] == 0
    assert rv_1400["direct_feeder_hk_lb_yi"] is None

    # At 14:30 -> feeder visible, northbound still blocked by 14:45 revision
    args["asof"] = datetime(2026, 10, 28, 14, 30, tzinfo=BEIJING_TZ)
    rv_1430 = compute_reduction_bound_post_review(**args, feeder_quarterly_rows=feeders, northbound_rows=northbound)[0]
    assert rv_1430["direct_feeder_covered_etfs"] == 1
    assert rv_1430["northbound_covered_etfs"] == 0
    assert rv_1430["direct_feeder_hk_lb_yi"] == round(189.93 + 5.0 * 3.0, 2)

    # At 14:45 -> both visible + check non-additive entity_breakdown
    args["asof"] = datetime(2026, 10, 28, 14, 45, tzinfo=BEIJING_TZ)
    rv_1445 = compute_reduction_bound_post_review(**args, feeder_quarterly_rows=feeders, northbound_rows=northbound)[0]
    assert rv_1445["direct_feeder_hk_lb_yi"] == 212.93
    eb = rv_1445["entity_breakdown"]
    assert eb["non_additive"] is True
    assert eb["bound_basis"] == "direct_feeder_hk"
    by_holder = {h["holder_name"]: h for h in eb["by_holder"]}
    # Huijin Inv holds 50 on 510300 (U=38.01) and 0 on 159915 (U=25.01):
    # net = (50 - 38.01)*4 + (0 - 25.01)*3 = 47.96 - 75.03 = -27.07; positive_only = 47.96
    assert by_holder["中央汇金投资有限责任公司"]["net_lb_yi"] == -27.07
    assert by_holder["中央汇金投资有限责任公司"]["positive_only_lb_yi"] == 47.96
    assert by_holder["中央汇金投资有限责任公司"]["breach_count"] == 1
    # Sum of single-holder net_lb_yi MUST NOT equal total net_lb_yi (non-additive)
    assert sum(h["net_lb_yi"] for h in eb["by_holder"]) < rv_1445["direct_feeder_hk_lb_yi"]


# ---------------------------------------------------------------------------
# 5. Q2/Q3 maintenance reminders, policy seed, sync error isolation
# ---------------------------------------------------------------------------


def test_quarterly_feeder_pdf_q2_q3_maintenance_reminders_and_dedup(tmp_path: Path) -> None:
    hmeta = {"verified_years": [2025, 2026, 2027], "provisional_years": [2028]}

    # Q2 window: 07-25 ~ 08-15
    assert evaluate_maintenance_tasks(now_bj=datetime(2027, 7, 24, 22, 0, tzinfo=BEIJING_TZ), holidays_meta=hmeta) == []
    t_q2 = evaluate_maintenance_tasks(now_bj=datetime(2027, 7, 25, 22, 0, tzinfo=BEIJING_TZ), holidays_meta=hmeta)
    assert [t["cycle_id"] for t in t_q2] == ["quarterly_feeder_pdf:2027-Q2"]
    assert "任务 E" in t_q2[0]["agent_prompt"]
    t_q2_end = evaluate_maintenance_tasks(now_bj=datetime(2027, 8, 15, 22, 0, tzinfo=BEIJING_TZ), holidays_meta=hmeta)
    assert [t["cycle_id"] for t in t_q2_end] == ["quarterly_feeder_pdf:2027-Q2"]
    assert evaluate_maintenance_tasks(now_bj=datetime(2027, 8, 16, 22, 0, tzinfo=BEIJING_TZ), holidays_meta=hmeta) == []

    # Q3 window: 10-30 ~ 11-20
    assert evaluate_maintenance_tasks(now_bj=datetime(2027, 10, 29, 22, 0, tzinfo=BEIJING_TZ), holidays_meta=hmeta) == []
    t_q3 = evaluate_maintenance_tasks(now_bj=datetime(2027, 10, 30, 22, 0, tzinfo=BEIJING_TZ), holidays_meta=hmeta)
    assert [t["cycle_id"] for t in t_q3] == ["quarterly_feeder_pdf:2027-Q3"]
    assert evaluate_maintenance_tasks(now_bj=datetime(2027, 11, 21, 22, 0, tzinfo=BEIJING_TZ), holidays_meta=hmeta) == []

    # Upcoming schedule includes Q2 and Q3 nodes in chronological order
    up = build_upcoming_maintenance_schedule(now_bj=datetime(2027, 1, 10, 9, 0, tzinfo=BEIJING_TZ), holidays_meta=hmeta)
    up_ids = [u["cycle_id"] for u in up]
    assert "quarterly_feeder_pdf:2027-Q2" in up_ids
    assert "quarterly_feeder_pdf:2027-Q3" in up_ids

    # Outbox dedup: max 1 toast per quarter, and completion clears reminder
    db = Database(tmp_path / "q_maint.db")
    db.update_settings({"notify_win_toast": True, "notify_maintenance_reminders": True})
    svc = SyncService(db)
    sent: list[dict] = []

    def _fake_disp(settings, title, body, launch_url="", extra=None, channels=None):
        sent.append({"title": title, "body": body})
        return {ch: (True, "ok") for ch in (channels or [])}

    settings = db.get_settings()
    with patch("src.sync_service.dispatch_notification", side_effect=_fake_disp):
        r1 = svc._dispatch_maintenance_reminders(settings, datetime(2027, 7, 26, 22, 30, tzinfo=BEIJING_TZ))
        r2 = svc._dispatch_maintenance_reminders(settings, datetime(2027, 7, 27, 22, 30, tzinfo=BEIJING_TZ))
    assert r1 == ["quarterly_feeder_pdf:2027-Q2"]
    assert r2 == []
    assert len(sent) == 1

    svc.mark_maintenance_completed("quarterly_feeder_pdf:2027-Q2", note="done")
    assert svc.get_maintenance_status(now=datetime(2027, 7, 28, 10, 0, tzinfo=BEIJING_TZ))["due_count"] == 0


def test_policy_seed_has_20250408_cct_etf_and_sync_northbound_isolated(tmp_path: Path) -> None:
    seeds = {s["ann_id"]: s for s in load_policy_events_seed()}
    assert "seed:2025-04-08:cct_etf" in seeds
    cct = seeds["seed:2025-04-08:cct_etf"]
    assert cct["publish_date"] == "2025-04-08"
    assert cct["is_executed_etf"] is True
    assert cct["market_scope"] == "A_BROAD"
    assert cct["matched_keyword"] == "中国诚通"
    assert cct["org_name"] == "中国诚通控股集团有限公司"
    assert "article_2025052219311119059.html" in cct["url"]

    # Northbound failure MUST NOT crash SyncService
    db = Database(tmp_path / "nb_iso.db")
    svc = SyncService(db)
    with patch("src.sync_service.fetch_northbound_quarterly_events", side_effect=RuntimeError("HKEX down")):
        n = svc._sync_northbound_quarterly(svc.cfg["etfs"], now=datetime(2026, 12, 20, 12, 0, tzinfo=BEIJING_TZ))
    assert n == 0


# ---------------------------------------------------------------------------
# 6. Live prod DB parity & 5 frozen prospective ledger modules param_hash guard
# ---------------------------------------------------------------------------


def test_frozen_five_modules_param_hashes_unchanged() -> None:
    assert get_sidecar_param_hash("main_verdict") == "fcd1fa0b43ec4e7e"
    assert get_sidecar_param_hash("hs300_corroboration") == "9875b9e9db958e59"
    assert get_sidecar_param_hash("hs300_corroboration_rob") == "66424bc30ad8d7ca"
    assert get_sidecar_param_hash("hs300_corroboration_floorrob") == "fc7b469e113a5a43"
    assert get_sidecar_param_hash("reduction_lower_bound") == "dc5b39bfd391b6ee"


@pytest.mark.skipif(not HAS_PROD_DB, reason="Local data/gjdjk.db not present")
def test_live_gjdjk_db_direct_feeder_hk_tightening_and_api_holdings(tmp_path: Path) -> None:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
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

    fdr = [r for r in a if r["event_type"] == "FEEDER_QUARTERLY"]
    nb = [r for r in a if r["event_type"] == "NORTHBOUND_QUARTERLY"]
    assert nb, "Expected NORTHBOUND_QUARTERLY backfilled into local data/gjdjk.db"

    # Historical pre-cutover rows MUST keep first_seen_at IS NULL
    for r in fdr + nb:
        if str(r.get("published_at") or "")[:10] < "2026-12-15":
            assert r.get("first_seen_at") is None, f"Historical row stamped: {r['event_id']}"

    pr = compute_reduction_bound_post_review(
        etf_daily_rows=d,
        holdings_raw_rows=h,
        gross_flows_rows=g,
        holder_structure_rows=s,
        report_pub_events=a,
        feeder_quarterly_rows=fdr,
        northbound_rows=nb,
        etf_meta=get_etf_map(),
    )
    q3 = next(r for r in pr if r["quarter_end"] == "2026-09-30")
    q2 = next(r for r in pr if r["quarter_end"] == "2026-06-30")

    assert q3["report_net_lb_yi"] == 7155.85
    assert q3["direct_feeder_hk_lb_yi"] == 8331.45
    assert q3["direct_feeder_covered_etfs"] == 19
    assert q3["northbound_covered_etfs"] == 29
    assert q3["direct_feeder_hk_breach"] == 15
    assert q3["direct_feeder_hk_at_least_20yi"] == 13
    assert q3["entity_breakdown"]["non_additive"] is True

    assert q2["report_net_lb_yi"] == 10167.81
    assert q2["direct_feeder_hk_lb_yi"] == 11387.67
    assert q2["direct_feeder_covered_etfs"] == 18
    assert q2["northbound_covered_etfs"] == 29
    assert q2["struct_direct_lb_yi"] == 13250.71
    assert q2["merged_conservative_lb_yi"] >= q2["struct_direct_lb_yi"]

    # /api/holdings endpoint returns the new fields cleanly (isolated temp copy, never lock/write live DB_PATH)
    tmp_db = tmp_path / "gjdjk_copy.db"
    src_conn = sqlite3.connect(f"file:{DB_PATH.resolve().as_posix()}?mode=ro", uri=True, timeout=30.0)
    dst_conn = sqlite3.connect(str(tmp_db), timeout=30.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    db = Database(tmp_db)
    client = TestClient(create_app(db, SyncService(db)))
    resp = client.get("/api/holdings")
    assert resp.status_code == 200
    body = resp.json()
    api_q3 = next(r for r in body["reduction_bound_review"] if r["quarter_end"] == "2026-09-30")
    assert api_q3["direct_feeder_hk_lb_yi"] == 8331.45
    assert api_q3["entity_breakdown"]["non_additive"] is True


# ---------------------------------------------------------------------------
# 7. Adversarial fail-closed, partial-sync recovery, TZ/T+5, and revision-audit regressions
# ---------------------------------------------------------------------------


def test_post_review_fail_closed_on_impossible_deduction_negative_shares_and_struct_only_merge() -> None:
    args = _base_post_review_args()

    # 1. Impossible physical contradiction: F_direct (30) + HK (15) > S_report + 0.01 (40.01)
    #    MUST fail closed (reject deduction, fall back to u_rep, record anomaly; NEVER clamp U to 0!)
    impossible_f = [
        {
            "event_id": "f_imp",
            "event_type": "FEEDER_QUARTERLY",
            "code": "510300",
            "event_date": "2026-09-30",
            "published_at": "2026-10-27",
            "source": "target_etf_quarterly",
            "payload": {
                "closing_shares": 3000000000,
                "report_end_shares": 4000000000,
                "closing_ratio_pct": 75.0,
                "conservation_ok": True,
                "ratio_check_ok": True,
            },
        }
    ]
    impossible_nb = [
        {
            "event_id": "nb_imp",
            "event_type": "NORTHBOUND_QUARTERLY",
            "code": "510300",
            "event_date": "2026-09-30",
            "published_at": "2026-10-14",
            "source": "sse_hkex_northbound",
            "payload": {"shares": 1500000000, "source_agreement": True},
        }
    ]
    rv_imp = compute_reduction_bound_post_review(
        **args, feeder_quarterly_rows=impossible_f, northbound_rows=impossible_nb
    )[0]
    assert rv_imp["direct_feeder_hk_anomalies"] == ["510300"]
    assert rv_imp["direct_feeder_covered_etfs"] == 0
    assert rv_imp["northbound_covered_etfs"] == 0
    assert rv_imp["direct_feeder_hk_lb_yi"] is None

    # 2. Corrupted negative exact shares MUST NOT silently fall back to rounded *_yi
    neg_f = [
        {
            "event_id": "f_neg",
            "event_type": "FEEDER_QUARTERLY",
            "code": "510300",
            "event_date": "2026-09-30",
            "published_at": "2026-10-27",
            "source": "target_etf_quarterly",
            "payload": {"closing_shares": -100, "closing_shares_yi": 5.0, "conservation_ok": True},
        }
    ]
    neg_nb = [
        {
            "event_id": "nb_neg",
            "event_type": "NORTHBOUND_QUARTERLY",
            "code": "510300",
            "event_date": "2026-09-30",
            "published_at": "2026-10-14",
            "source": "sse_hkex_northbound",
            "payload": {"shares": -100, "shares_yi": 2.0, "source_agreement": True},
        }
    ]
    rv_neg = compute_reduction_bound_post_review(**args, feeder_quarterly_rows=neg_f, northbound_rows=neg_nb)[0]
    assert rv_neg["direct_feeder_covered_etfs"] == 0
    assert rv_neg["northbound_covered_etfs"] == 0
    assert rv_neg["direct_feeder_hk_lb_yi"] is None

    # 3. When has_all_struct=True and has_dhk=False, merged_conservative_* MUST equal struct_direct_*
    args_st = _base_post_review_args()
    args_st["holder_structure_rows"] = [
        {
            "code": "510300", "report_date": "2026-09-30", "published_at": "2026-10-27",
            "pub_date_source": "jjgg_exact", "reconciled_ok": 1,
            "indiv_pct": 0.0, "internal_pct": 0.0, "total_shares_yi": 40.05, "wide_inst_shares": 40.05e8,
        },
        {
            "code": "159915", "report_date": "2026-09-30", "published_at": "2026-10-27",
            "pub_date_source": "jjgg_exact", "reconciled_ok": 1,
            "indiv_pct": 0.0, "internal_pct": 0.0, "total_shares_yi": 30.05, "wide_inst_shares": 30.05e8,
        },
    ]
    rv_st = compute_reduction_bound_post_review(**args_st)[0]
    assert rv_st["entity_breakdown"]["bound_basis"] == "struct_direct"
    assert rv_st["merged_conservative_lb_yi"] == rv_st["struct_direct_lb_yi"]
    assert rv_st["merged_conservative_breach"] == rv_st["struct_direct_breach"]
    assert rv_st["merged_conservative_checked_at"] == rv_st["struct_checked_at"]


def test_northbound_tz_t5_candidates_empty_page_and_partial_sync_recovery(tmp_path: Path) -> None:
    # 1. UTC datetime crossing midnight into Beijing Connect day 5, July 1 was closed in HK
    assert expected_latest_northbound_quarter(datetime(2026, 7, 7, 15, 59, tzinfo=timezone.utc)) == "2026-03-31"
    assert expected_latest_northbound_quarter(datetime(2026, 7, 7, 16, 0, tzinfo=timezone.utc)) == "2026-06-30"

    # 2. Candidate dates on T+6 (2026-07-09) include 2026/07/09 & 2026/07/08 instead of only quarter_end
    cands = _hkex_post_candidate_dates("2026-06-30", today=date(2026, 7, 9))
    assert "2026/07/08" in cands and "2026/07/09" in cands and "2026/07/07" not in cands
    assert cands.index("2026/07/08") < cands.index("2026/06/30")

    # 3. SSE multi-page response with empty middle page MUST raise (never silently drop a page)
    trunc_pages = {
        "1": {"pageHelp": {"pageCount": 2}, "result": [{"secCode": "510300", "tradeDate": "20260930", "totalHoldings": "100"}]},
        "2": {"pageHelp": {"pageCount": 2}, "result": []},
    }
    with patch(
        "src.fetchers.northbound.request_with_fallback",
        side_effect=lambda m, u, params=None, **kw: MagicMock(json=lambda: trunc_pages[str(params["pageHelp.pageNo"])]),
    ):
        with pytest.raises(ValueError):
            fetch_sse_northbound_holdings("2026-09-30")

    # 4. Partial-exchange sync recovery & stale single-source conflict invalidation
    db = Database(tmp_path / "nb_partial.db")
    svc = SyncService(db)
    # Seed SSE-only SH rows (no SZ, no hkex_sh cross-check)
    db.upsert_aux_events([
        {
            "event_id": "nb_qtr:510300:2026-09-30", "event_type": "NORTHBOUND_QUARTERLY", "code": "510300",
            "event_date": "2026-09-30", "published_at": "2026-10-14", "title": "t", "source": "sse_hkex_northbound",
            "payload": {"shares": 1000, "sources": ["sse"], "source_agreement": True},
        },
        {
            "event_id": "nb_qtr:510310:2026-09-30", "event_type": "NORTHBOUND_QUARTERLY", "code": "510310",
            "event_date": "2026-09-30", "published_at": "2026-10-14", "title": "t", "source": "sse_hkex_northbound",
            "payload": {"shares": 2000, "sources": ["sse"], "source_agreement": True},
        },
    ])
    # Next sync: dual-source SH verifies 510300, conflicts on 510310 (omitted), and fetches SZ 159915
    recovered_events = build_northbound_aux_events(
        "2026-09-30",
        {"510300": (1000, ["hkex_sh", "sse"]), "159915": (3000, ["hkex_sz"])},
    )
    # Explicit conflicts can no longer be inferred from a missing row.
    recovered_events = NorthboundBatch(recovered_events, [
        {"code": "510310", "sse_shares": 2000, "hkex_sh_shares": 2500},
    ])
    with patch("src.sync_service.fetch_northbound_quarterly_events", return_value=recovered_events) as m_nb:
        n1 = svc._sync_northbound_quarterly(svc.cfg["etfs"], now=datetime(2026, 12, 20, 12, 0, tzinfo=BEIJING_TZ))
        # Partial coverage retries after backoff, not at every click
        n2 = svc._sync_northbound_quarterly(svc.cfg["etfs"], now=datetime(2026, 12, 20, 13, 0, tzinfo=BEIJING_TZ))
    assert m_nb.call_count == 1
    assert n1 == 3  # 510300 + 159915 + invalidated 510310
    assert n2 == 0
    stored = {r["code"]: r for r in db.get_aux_events("NORTHBOUND_QUARTERLY", since_date="2026-09-30", until_date="2026-09-30", limit=20)}
    assert stored["510300"]["payload"]["sources"] == ["hkex_sh", "sse"]
    assert stored["159915"]["payload"]["shares"] == 3000
    assert stored["510310"]["payload"]["source_agreement"] is False


def test_feeder_builder_strict_conservation_dup_seq_and_revision_audit(tmp_path: Path) -> None:
    # 1. Missing opening/purchase/redemption MUST be rejected (never stamped conservation_ok=True)
    evs_none = build_feeder_events_from_rows([
        {
            "code": "510310", "report_date": "2026-09-30", "published_at": "2026-10-27", "seq": 1,
            "investor_type": "联接", "opening_shares": None, "purchase_shares": None, "redemption_shares": None,
            "closing_shares": 500000000.0, "closing_ratio_pct": 25.0, "is_feeder": 1, "parse_status": "OK",
        }
    ])
    assert evs_none == []

    # 2. Two distinct >=20% feeder rows sharing seq=1 MUST get distinct event_ids (no silent overwrite)
    evs_dup = build_feeder_events_from_rows([
        {
            "code": "510310", "report_date": "2026-09-30", "published_at": "2026-10-27", "seq": 1,
            "investor_type": "联接A", "opening_shares": 1e8, "purchase_shares": 0.0, "redemption_shares": 0.0,
            "closing_shares": 1e8, "report_end_shares": 5e8, "closing_ratio_pct": 20.0,
            "is_feeder": 1, "parse_status": "OK", "parse_method": "pdfplumber",
        },
        {
            "code": "510310", "report_date": "2026-09-30", "published_at": "2026-10-27", "seq": 1,
            "investor_type": "联接B", "opening_shares": 2e8, "purchase_shares": 0.0, "redemption_shares": 0.0,
            "closing_shares": 2e8, "report_end_shares": 8e8, "closing_ratio_pct": 25.0,
            "is_feeder": 1, "parse_status": "OK", "parse_method": "pdfplumber",
        },
    ])
    assert [e["event_id"] for e in evs_dup] == [
        "feeder_qtr:510310:2026-09-30:1",
        "feeder_qtr:510310:2026-09-30:1:2",
    ]

    # 3. _sync_feeder_events_to_prod_db: additive schema enrichment vs real value revision within same 4-dec yi
    db = Database(tmp_path / "f_audit.db")
    legacy = {
        "event_id": "feeder_qtr:510310:2026-09-30:1", "event_type": "FEEDER_QUARTERLY", "code": "510310",
        "event_date": "2026-09-30", "published_at": "2026-10-27", "title": "t", "source": "target_etf_quarterly",
        "payload": {"closing_shares_yi": 54.1248, "closing_ratio_pct": 44.98},
    }
    db.upsert_aux_events([legacy])
    enriched = {
        **legacy,
        "payload": {
            "closing_shares": 5412478487, "closing_shares_yi": 54.1248, "closing_ratio_pct": 44.98,
            "conservation_ok": True, "ratio_check_ok": True,
        },
    }
    n_up1, n_enr1 = _sync_feeder_events_to_prod_db(db, [enriched])
    assert (n_up1, n_enr1) == (0, 1)
    assert db.get_input_revision_logs(limit=10) == []

    # Now mutate closing_shares by +1,512 shares (same 4-dec closing_shares_yi=54.1248): MUST route via upsert & log revision!
    revised = {
        **enriched,
        "payload": {**enriched["payload"], "closing_shares": 5412479999},
    }
    n_up2, n_enr2 = _sync_feeder_events_to_prod_db(db, [revised])
    assert (n_up2, n_enr2) == (1, 0)
    revs = db.get_input_revision_logs(limit=10)
    assert len(revs) == 1 and revs[0]["field_name"] == "payload_json"
