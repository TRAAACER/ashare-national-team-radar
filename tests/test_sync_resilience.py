"""集成验证季度证据、作业边界、无副作用健康轮询和通知通道。"""
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.db import Database
from src.fetchers import northbound as nb
from src.northbound_sync import merge_batch
from src.sync_service import BEIJING_TZ, SyncService
from src.sync_runtime import SyncInterrupted

Q = "2026-09-30"
NOW = datetime(2026, 12, 20, 12, tzinfo=BEIJING_TZ)
POOL = [{"code": "510300", "exchange": "SH"}, {"code": "159915", "exchange": "SZ"}]


@pytest.fixture
def svc(tmp_path):
    return SyncService(Database(tmp_path / "check.db"))


@pytest.mark.parametrize("value", ["1,2", "1,00,000", "１", "2.01", True, "42.", "9" * 20])
def test_bad_shares(value):
    with pytest.raises(ValueError):
        nb.build_northbound_aux_events(Q, {"510300": (value, ["sse"])})


@pytest.mark.parametrize("reason", ["wrong_page", "duplicate", "drift", "incomplete"])
def test_partial_or_reordered_pages_are_never_returned(reason):
    def page(i, code):
        return {"pageHelp": {"pageNo": i, "pageCount": 2, "total": 2},
                "result": [{"tradeDate": "20260930", "secCode": code, "totalHoldings": "10,000.00"}]}
    first, second = page(1, "510300"), page(2, "510310")
    if reason == "wrong_page":
        second["pageHelp"]["pageNo"] = 1
    elif reason == "duplicate":
        second["result"] = first["result"]
    elif reason == "drift":
        second["pageHelp"]["pageCount"] = 3
    else:
        first["pageHelp"]["total"] = second["pageHelp"]["total"] = 3
    with patch.object(nb, "request_with_fallback", side_effect=[MagicMock(json=lambda: first), MagicMock(json=lambda: second)]):
        with pytest.raises(ValueError):
            nb.fetch_sse_northbound_holdings(Q)


def test_certificate_failure_is_final_and_dates_cannot_be_mixed():
    session = MagicMock()
    session.request.side_effect = requests.exceptions.SSLError()
    session.proxies = {}
    with pytest.raises(requests.exceptions.SSLError):
        nb._hkex_session_request(session, "GET", nb.HKEX_MUTUALMARKET_URL)
    assert session.request.call_count == 1
    with pytest.raises(nb.NorthboundDateMismatchError):
        nb.parse_hkex_mutualmarket_html("Shareholding Date: 2026/06/30 Shareholding Date: 2026/09/30")
    with pytest.raises(ValueError):
        nb.northbound_published_date("2026-09-30x")


def test_no_surviving_pair_and_single_source_cannot_reactivate(svc):
    svc.db.upsert_aux_events(nb.build_northbound_aux_events(Q, {"510300": (10, ["sse"])}))
    with (patch.object(nb, "fetch_sse_northbound_holdings", return_value={"510300": 10}),
          patch.object(nb, "fetch_hkex_northbound_holdings", return_value=(Q, {"510300": 20}))):
        assert svc._sync_northbound_quarterly(POOL[:1], now=NOW) == 1
    rows = svc.db.get_aux_events("NORTHBOUND_QUARTERLY")
    assert rows[0]["first_seen_at"] is None
    assert rows[0]["payload"]["source_agreement"] is False
    single = nb.build_northbound_aux_events(Q, {"510300": (10, ["sse"])})
    assert merge_batch(rows, single, Q) == []
    verified = nb.build_northbound_aux_events(Q, {"510300": (10, ["sse", "hkex_sh"])})
    assert merge_batch(rows, verified, Q) == verified
    assert merge_batch(verified, single, Q) == []
    assert merge_batch(verified, [], Q) == []


def test_retry_after_cooldown_and_force_override(svc):
    half = nb.build_northbound_aux_events(Q, {"510300": (10, ["sse", "hkex_sh"])})
    both = nb.build_northbound_aux_events(Q, {"510300": (10, ["sse", "hkex_sh"]), "159915": (3, ["hkex_sz"])})
    with patch("src.sync_service.fetch_northbound_quarterly_events", side_effect=[half, both, both]) as fetch:
        run = svc._sync_northbound_quarterly
        assert run(POOL, now=NOW) == 1
        assert run(POOL, now=NOW + timedelta(hours=1)) == 0
        assert run(POOL, now=NOW + timedelta(hours=3)) == 1
        assert run(POOL, now=NOW + timedelta(days=1)) == 0
        assert run(POOL, now=NOW + timedelta(days=1), force=True) == 0
        assert fetch.call_count == 3


def test_lost_lease_stops_only_current_job_and_releases_slot(svc):
    assert svc._reserve_job("manual")
    old = svc._owner_id
    try:
        svc.db.release_sync_lease(old)
        with pytest.raises(SyncInterrupted):
            svc._checkpoint()
        assert svc._job_cancel.is_set()
        assert not svc._stop_requested.is_set()
    finally:
        svc._finish_job()
    assert svc.wait_idle(0)
    assert svc._reserve_job("manual")
    try:
        assert old != svc._owner_id and not svc._job_cancel.is_set()
    finally:
        svc._finish_job()


def test_stage_failure_does_not_persist_early_settings(svc):
    other = Database(svc.db.db_path)
    before = other.get_settings()
    observed = []
    def fail(**kw):
        observed.append(other.get_settings())
        raise ValueError("stop")
    with patch.object(svc.analyzer, "recompute_all", side_effect=fail):
        ret = svc.recompute_with_lock("2026-01-01", settings_patch={"scale_bs_pct": 150.1})
    assert observed == [before] and other.get_settings() == before
    assert ret["status"] == "error" and svc.wait_idle(0)


def test_no_full_content_hash_for_status(svc):
    with (patch.object(svc.db, "get_holdings_raw_signatures", side_effect=AssertionError),
          patch.object(svc.db, "get_holder_structure_signatures", side_effect=AssertionError)):
        s = svc.get_status()
        assert s["total_logs"] == 0 and s["latest_stage"] is None
        assert s["health"]["expected_report_date"]


def test_retry_limited_to_original_failed_channel(svc):
    row = {"dedup_key":"ann:x", "channel":"feishu", "trade_date":"2026-12-18", "title":"x", "body":"b"}
    with (patch.object(svc.db, "get_failed_outbox_entries", return_value=[row]),
          patch("src.sync_service.get_enabled_channels", return_value=["feishu", "win_toast"]),
          patch.object(svc, "_deliver_via_outbox", return_value=[]) as send):
        assert svc._retry_failed_announcement_outbox({}, NOW) == 0
        assert send.call_args.kwargs["channels"] == ["feishu"]
