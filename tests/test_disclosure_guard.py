"""仅验证披露后边界与离线导入的审计约束，全程使用合成数据和临时库。"""
from __future__ import annotations

from datetime import datetime
import json

import pytest

from scripts.parse_quarterly_reports_pdf import (
    _parse_rows_from_pdf_tables,
    _sync_feeder_events_to_prod_db,
    build_feeder_events_from_rows,
)
from src.db import Database
from src.sidecar_evidence import compute_reduction_bound_post_review


CODE, Q, PUB = "510300", "2026-09-30", "2026-10-27"


def _post(feeder=(), hk=(), *, quarter=Q, pub=PUB, asof="2026-10-28T16:00:00"):
    days = ["2025-12-31", "2026-06-30", "2026-07-08", "2026-07-09", Q, "2026-10-15", PUB, "2026-10-28"]
    return compute_reduction_bound_post_review(
        etf_daily_rows=[
            dict(code=CODE, trade_date=d, close=4, nav=4, total_shares=40e8, share_source="sse",
                 split_factor=1, flow_status="ok", fhsp="") for d in days
        ],
        holdings_raw_rows=[dict(code=CODE, report_date=days[0], published_at="2026-03-31",
                                pub_date_source="jjgg_exact", entity_tier="A_HUIJIN",
                                holder_name="中央汇金投资有限责任公司", hold_shares=80e8)],
        gross_flows_rows=[dict(code=CODE, report_date=quarter, published_at=pub, end_shares_yi=40)],
        report_pub_events=[dict(code=CODE, event_date=quarter, published_at=pub, payload={"report_kind": "quarter"})],
        trading_calendar=days, etf_meta={CODE: {"listed_date": "2012-05-28", "feeder_verified": True}},
        holder_structure_rows=[], feeder_quarterly_rows=list(feeder), northbound_rows=list(hk),
        asof=datetime.fromisoformat(asof),
    )[0]


def _raw(**fields):
    return dict({
        "code": CODE, "report_date": Q, "published_at": PUB, "parse_status": "OK", "seq": 1,
        "investor_type": "联接A", "is_feeder": 1, "parse_method": "pdfplumber", "opening_shares": 10e8,
        "purchase_shares": 0, "redemption_shares": 0, "closing_shares": 10e8, "report_end_shares": 40e8,
        "closing_ratio_pct": 25,
    }, **fields)


def _event(**fields):
    return dict(build_feeder_events_from_rows([_raw()])[0], **fields)


def _hk(**fields):
    return dict({
        "event_id": "hk1", "code": CODE, "source": "sse_hkex_northbound", "event_date": Q,
        "event_type": "NORTHBOUND_QUARTERLY", "published_at": "2026-10-14",
        "payload": {"shares": 100, "sources": ["hkex_sh"], "source_agreement": True},
    }, **fields)


@pytest.mark.parametrize("payload", [
    {"closing_shares_yi": 10}, {"closing_shares": 10e8}, {"closing_shares": True, "conservation_ok": True},
    {"closing_shares": 10e8, "conservation_ok": 1}, {"closing_shares": 10e8, "conservation_ok": "false"},
    {"closing_shares": 10e8, "conservation_ok": True, "ratio_check_ok": False},
    {"closing_shares": 10e8, "conservation_ok": True, "report_date": "2026-03-31"},
    {"closing_shares": 10e8, "conservation_ok": True, "opening_shares": 0},
])
def test_only_verified_direct_shares_can_tighten(payload):
    assert _post([_event(payload=payload)])["direct_feeder_hk_lb_yi"] is None


def test_deduplicate_reissues_and_recheck_ratio_and_exact_supply():
    first, repeat = _event(), _event(event_id="new")
    assert _post([first, repeat])["direct_feeder_hk_lb_yi"] == 199.96
    for key, value in [("closing_ratio_pct", 26), ("opening_shares", 12e8)]:
        bad = {**first, "payload": {**first["payload"], key: value}}
        assert _post([bad])["direct_feeder_hk_lb_yi"] is None
    conflict = _event(payload={"closing_shares": 9e8, "conservation_ok": True})
    for pair in [[first, conflict], [conflict, first]]:
        assert _post(pair)["direct_feeder_hk_lb_yi"] is None
    # 比精确期末总份额多 1 份，仍在 0.01 亿展示余量内。
    excess = _hk(payload={"shares": 3000000001, "source_agreement": True})
    review = _post([first], [excess])
    assert review["direct_feeder_hk_anomalies"] == [CODE]
    assert review["direct_feeder_hk_lb_yi"] is None


@pytest.mark.parametrize("fields", [
    {"source": "other"}, {"payload": {"shares_yi": 1}}, {"payload": {"shares": 100}},
    {"payload": {"shares": 100, "source_agreement": True, "sources": ["hkex_sz"]}},
    {"payload": {"shares": 100, "source_agreement": True, "quarter_end": "2026-03-31"}},
    {"payload": {"shares": 100.5, "source_agreement": True}},
    {"first_seen_at": "2026-10-15"}, {"first_seen_at": "2026-10-14T10:00", "last_revised_at": "2026-10-14T09:59"},
    {"published_at": "2026-10-14bad"}, {"first_seen_at": "2026-10-13T10:00"},
])
def test_bad_nominee_evidence_is_not_deductible(fields):
    assert _post(hk=[_hk(**fields)])["northbound_covered_etfs"] == 0


def test_legacy_northbound_rows_wait_for_corrected_disclosure(monkeypatch):
    # 即使库内旧行提前一天，也必须等更正后的披露日过完，按下一交易日使用。
    monkeypatch.setattr("src.fetchers.northbound.northbound_published_date", lambda q: "2026-07-08")
    args = dict(quarter="2026-06-30", pub="2026-07-01",
                hk=[_hk(event_date="2026-06-30", published_at="2026-07-07")])
    assert _post(**args, asof="2026-07-08T16:00")["northbound_covered_etfs"] == 0
    assert _post(**args, asof="2026-07-09T16:00")["northbound_covered_etfs"] == 1


@pytest.mark.parametrize("bad", [
    {"purchase_shares": False}, {"closing_ratio_pct": float("nan")}, {"report_end_shares": float("inf")},
    {"closing_ratio_pct": None}, {"report_end_shares": None}, {"published_at": Q}, {"parse_method": "text"},
    {"investor_type": "机构"}, {"opening_shares": "1000000000"},
])
def test_invalid_pdf_evidence_cannot_be_promoted(bad):
    assert build_feeder_events_from_rows([_raw(**bad)]) == []


def test_pdf_blank_cell_not_zero():
    table = [["期初份额", "申购", "赎回"], ["联接基金", "1", "时间", "10000", "", "-", "10000", "25%"]]
    assert _parse_rows_from_pdf_tables([table])[0]["parse_status"] == "PARSE_FAILED"
    table[1][4] = "—"
    assert _parse_rows_from_pdf_tables([table])[0]["parse_status"] == "OK"


def test_explicit_complete_refresh_retires_old_sequence_and_keeps_revision(tmp_path):
    db = Database(tmp_path / "e.db")
    a, b = _event(), _event(event_id="second")
    db.upsert_aux_events([a, b])
    assert _sync_feeder_events_to_prod_db(db, [], reviewed={}) == (0, 0)
    assert _sync_feeder_events_to_prod_db(db, [a], reviewed={(CODE, Q): PUB}) == (1, 0)
    assert _sync_feeder_events_to_prod_db(db, [a], reviewed={(CODE, Q): PUB}) == (0, 0)
    with db.connect() as con:
        row = con.execute("SELECT * FROM etf_aux_events WHERE event_id='second'").fetchone()
    assert json.loads(row["payload_json"])["invalidated"] is True
    assert row["first_seen_at"] is None and row["last_revised_at"]
    assert len(db.get_input_revision_logs(limit=10)) == 1


def test_enrichment_and_new_rows_rollback_together(tmp_path, monkeypatch):
    db = Database(tmp_path / "atomic.db")
    a = _event()
    old = {k: v for k, v in a["payload"].items() if k.endswith("_yi")}
    old.update(investor_type="联接A", closing_ratio_pct=25, validation_eligible=0)
    db.upsert_aux_events([dict(a, payload=old)])

    def fail(items, *, connection):
        assert connection.in_transaction and len(items) == 1
        assert "closing_shares" in json.loads(connection.execute("SELECT payload_json FROM etf_aux_events").fetchone()[0])
        raise RuntimeError("test rollback")

    monkeypatch.setattr(db, "upsert_aux_events", fail)
    with pytest.raises(RuntimeError, match="test rollback"):
        _sync_feeder_events_to_prod_db(db, [a, _event(event_id="second")])
    with db.connect() as con:
        assert json.loads(con.execute("SELECT payload_json FROM etf_aux_events").fetchone()[0]) == old


def test_verified_split_uses_only_official_code_and_quarter():
    from src.disclosure_checks import direct_shares

    row = dict(opening_shares=54735310974, purchase_shares=0, redemption_shares=0,
               closing_shares=27355388757, report_end_shares=54710777514,
               closing_ratio_pct=50.0, conservation_ok=True, ratio_check_ok=True)
    assert direct_shares(row, "510310", "2024-09-30") == row["closing_shares"]
    assert direct_shares(row, "510300", "2024-09-30") is None
    assert direct_shares(row, "510310", "2024-06-30") is None


def test_supplement_never_invents_publication_date(monkeypatch):
    import scripts.parse_quarterly_reports_pdf as parser

    monkeypatch.setattr(parser, "_fetch_jjgg_quarter_notices", lambda *a, **kw: {Q: {"ID": "AN1"}})
    monkeypatch.setattr(parser, "_fetch_cnotice_page",
                        lambda *a: {"notice_content": "2 基金投资 1,000,000.00", "page_size": 1})
    assert parser.fetch_feeder_supplement_events(None, {CODE: ["460300"]}) == []


def test_pdf_page_footer_cannot_join_report_total():
    from scripts.parse_quarterly_reports_pdf import _report_total_from_page

    assert _report_total_from_page("本报告期期末基金份额总额 19,437,549,828\n13") == 19437549828
    assert _report_total_from_page("本报告期期末基金份额总额\n19,437,549,828.00\n13") == 19437549828
    assert _report_total_from_page("本报告期期末基金份额总额 19,437,549,82813") is None


def test_pdf_spurious_outer_columns_keep_contiguous_numeric_block():
    table = [["报告期内持有基金份额变化情况"],
             ["机构", "1", "2026年4月1日至2026年6月30日", "", "", "50,000,000.00", "-", "-",
              "50,000,000.00", "38.21", "", ""]]
    row = _parse_rows_from_pdf_tables([table])[0]
    assert row["parse_status"] == "OK" and row["is_feeder"] == 0
    assert row["opening_shares"] == row["closing_shares"] == 50_000_000
    assert row["closing_ratio_pct"] == 38.21
