"""只用临时库验证 HTTP 投影、定格、披露与本机边界。"""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api_freeze import _index_official_frozen_ledger
from src.db import Database
from src.server import _apply_live_freeze_clock, _csv_safe_text, create_app
from src.sidecar_evidence import BEIJING_TZ
from src.sync_service import SyncService


DAY = "2026-12-15"
NAME = "hs300_corroboration"


def _b1():
    return {
        "trade_date": DAY, "timestamps_proven": True, "earliest_next_close": "2026-12-16T15:00:00+08:00",
        "data_ready_at": "2026-12-16T09:00:00+08:00",
        "strict_replay_state": "CORROBORATED", "side": 1, "third_ratio": 1.23,
        "prior_semiannual_large_buy_candidates": {"period": "2026H2", "count": 3},
        "settled_semiannual_large_buy_candidates": {"period": "2026H2", "count": 4},
        "semiannual_large_buy_candidates": {"period": "2026H2", "count": 4},
    }


@pytest.fixture
def api(tmp_path):
    db = Database(tmp_path / "web.db")
    meta = {"sidecar_evidence": {NAME: _b1()}, "wave_regime": {"regime_code": "BUY_WAVE"}}
    with db.connect() as conn:
        conn.executemany(
            "INSERT INTO daily_logs(trade_date, data_stage, total_net_flow_yi, meta_json) VALUES (?, 'VERIFIED', ?, ?)",
            [("2026-12-14", 5, "{}"), (DAY, 9, json.dumps(meta)), ("2026-12-16", 30, "{}")],
        )
    with TestClient(create_app(db, SyncService(db))) as client:
        yield db, client


def test_no_nested_candidate_or_unseen_inputs_in_preview():
    current = {NAME + suffix: _b1() for suffix in ("", "_rob", "_floorrob")}
    before = _apply_live_freeze_clock(current, datetime(2026, 12, 16, 8, 59, tzinfo=BEIJING_TZ))
    for name in current:
        assert before[name]["strict_replay_state"] == "WAIT"
        assert before[name]["provisional_ready"] is False
        assert before[name]["provisional_side"] is None
        assert "third_ratio" not in before[name]
        assert "buy_candidates" not in json.dumps(before[name])
    preview = _apply_live_freeze_clock(current, datetime(2026, 12, 16, 9, tzinfo=BEIJING_TZ))
    for name in current:
        assert preview[name]["semiannual_large_buy_candidates"]["count"] == 3
        assert "settled_semiannual_large_buy_candidates" not in preview[name]
        assert current[name]["settled_semiannual_large_buy_candidates"]["count"] == 4
    current[NAME]["last_revised_at"] = "2026-12-17T09:00:00+08:00"
    after = _apply_live_freeze_clock(current, datetime(2026, 12, 16, 16, tzinfo=BEIJING_TZ))
    assert after[NAME]["side"] is None and "third_ratio" not in after[NAME]
    assert after[NAME + "_rob"]["semiannual_large_buy_candidates"]["count"] == 4


def test_ledger_bad_timestamp_and_historical_metrics_never_override_original():
    now = datetime(2026, 12, 16, 18, tzinfo=BEIJING_TZ)
    entry = {
        "trade_date": DAY, "module_name": NAME, "record_kind": "historical_replay",
        "state": "CORROBORATED", "side": 1, "payload": {**_b1(), "third_ratio": 9.99},
        "recorded_at": "2026-12-16T15:10:00+08:00",
    }
    ledger = _index_official_frozen_ledger([
        {**entry, "recorded_at": "bad", "record_kind": "prospective_frozen"},
        {**entry, "recorded_at": "2026-12-16T15:20:00+08:00"}, entry,
    ], as_of_bj=now)
    assert ledger[(DAY, NAME)] is entry
    out = _apply_live_freeze_clock({NAME: _b1()}, now, frozen_ledger_by_key=ledger)[NAME]
    assert out["third_ratio"] == 9.99
    assert out["revision_diff"]["metric_diffs"]["third_ratio"]["recomputed"] == 1.23


def test_as_of_empty_future_dates_and_compact_projection(api):
    _, client = api
    old = client.get("/api/dashboard", params={"as_of": "2025-01-01"}).json()
    assert old["latest"] is None and old["available_dates"] == old["trend"] == []
    assert old["window_stats"]["d1250"]["days"] == 0
    params = {"as_of": "2026-12-16T14:59:59+08:00"}
    dash = client.get("/api/dashboard", params=params).json()
    assert dash["available_dates"] == [DAY, "2026-12-14"]
    assert dash["window_stats"]["d1250"]["net_flow_yi"] == 14
    assert client.get("/api/dashboard", params={**params, "trade_date": "2026-12-16"}).json()["latest"] is None
    assert client.get("/api/logs/2026-12-16", params=params).status_code == 404
    full = client.get("/api/logs", params={**params, "end_date": "2027-01-01"}).json()
    assert full["total"] == 2 and full["items"][0]["trade_date"] == DAY
    assert "settled_semiannual" not in json.dumps(full)
    assert "2026-12-16" not in client.get("/api/logs/export", params=params).text
    compact = client.get("/api/logs", params={**params, "compact": True}).json()
    assert compact["total"] == 2
    assert compact["items"][0]["meta"] == {"wave_regime": {"regime_code": "BUY_WAVE"}}


def test_note_uses_same_gate_and_unknown_date_does_not_persist(api):
    db, client = api
    with patch("src.server._resolve_as_of_bj", return_value=datetime(2026, 12, 16, 12, tzinfo=BEIJING_TZ)):
        resp = client.put(f"/api/logs/{DAY}/note", json={"user_note": "<img>![img](url)"})
    assert resp.json()["log"]["meta"]["sidecar_evidence"][NAME]["strict_replay_state"] == "WAIT"
    assert "settled_semiannual" not in resp.text
    assert "<img>" not in client.get("/api/logs/export").text
    assert client.put("/api/logs/2026-01-01/note", json={"user_note": "x"}).status_code == 404
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 1


def test_settings_mask_retain_clear_and_no_validation_echo(api):
    db, client = api
    original = {"feishu_webhook": "https://example.invalid/secret-token", "feishu_secret": "secret-value"}
    r = client.put("/api/settings", json=original)
    assert r.status_code == 200 and "secret-token" not in r.text and "secret-value" not in r.text
    settings = client.get("/api/settings")
    assert settings.headers["cache-control"] == "no-store"
    masked = {k: settings.json()[k] for k in original}
    assert set(masked.values()) == {"********"}
    assert client.put("/api/settings", json=masked).status_code == 200
    assert db.get_settings()["feishu_webhook"] == original["feishu_webhook"]
    with patch("src.server.send_test_channel", return_value=(True, "ok")) as send:
        client.post("/api/settings/test-notify", json={"channel": "feishu", "settings_override": masked})
        assert send.call_args.args[1]["feishu_secret"] == original["feishu_secret"]
    r = client.put("/api/settings", json={"feishu_webhook": "bad-secret-token"})
    assert r.status_code == 422 and "secret-token" not in r.text
    assert client.put("/api/settings", json={"feishu_secret": ""}).status_code == 200
    assert db.get_settings()["feishu_secret"] == ""


def test_local_origin_and_validation(api):
    _, client = api
    assert client.get("/api/settings", headers={"host": "example.invalid"}).status_code == 403
    assert client.put("/api/settings", json={}, headers={"origin": "https://example.invalid"}).status_code == 403
    assert client.put("/api/settings", json={}, headers={"origin": "http://testserver"}).status_code == 200
    assert client.get("/api/logs", params={"offset": 2**64}).status_code == 422
    assert client.get("/api/logs", params={"as_of": "9999-12-31T23:30:00-08:00"}).status_code == 400
    assert client.post("/api/maintenance/complete", json={"cycle_id": "   "}).status_code in (400, 422)
    for text in (" \t=2+2", "\n+1", "\ufeff -3", "  @x"):
        assert _csv_safe_text(text).startswith("'")


def test_holdings_explicit_asof_excludes_future_and_unknown_tiers(api):
    db, client = api
    prior = {
        "code": "510300", "report_date": "2025-12-31", "published_at": "2026-03-31",
        "entity_tier": "A_HUIJIN", "entity_label": "汇金", "holder_name": "旧锚",
        "hold_shares": 2e8, "hold_ratio": 4, "holder_rank": 1,
    }
    rows = [
        prior, {**prior, "holder_rank": 2},
        {**prior, "holder_rank": 3, "entity_tier": "OTHER", "entity_label": "匿名"},
        {**prior, "report_date": "2026-06-30", "published_at": "2026-12-15"},
    ]
    with patch.object(db, "get_all_holdings_raw", return_value=rows), patch.object(
        db, "get_all_holder_structure", return_value=[{**prior, "first_seen_at": "2026-12-17T20:00:00+08:00"}]
    ):
        response = client.get("/api/holdings", params={"as_of": "2026-12-15"})
        data = response.json()
    assert data["available_periods"] == ["2025-12-31"]
    assert data["latest_struct_report_date"] is None
    assert data["weight_overrides"] == {"510300": 0.08}
    assert len(data["by_entity"]) == data["by_entity"][0]["etf_count"] == 1
    with patch("src.api_holdings.compute_reduction_bound_post_review", side_effect=ValueError("bad row")):
        failure = client.get("/api/holdings").json()
        assert failure["reduction_bound_review_error"] and failure["reduction_bound_review"] == []


def test_prospective_unproven_and_absent_live_data():
    now = datetime(2026, 12, 16, 18, tzinfo=BEIJING_TZ)
    current = {NAME: {**_b1(), "timestamps_proven": False}}
    result = _apply_live_freeze_clock(current, now, cutover_date=DAY)[NAME]
    assert result["freeze_status"] == "INCOMPLETE"
    assert result["strict_replay_state"] == "UNPROVEN_TIMESTAMP"
    ledger = {(DAY, NAME): {
        **_b1(), "state": "CORROBORATED", "record_kind": "prospective_frozen",
        "payload": _b1(), "recorded_at": "2026-12-16T15:10:00+08:00",
    }}
    result = _apply_live_freeze_clock(None, now, cutover_date=DAY, trade_date=DAY, frozen_ledger_by_key=ledger)[NAME]
    assert result["freeze_status"] == "FROZEN"
    assert result["third_ratio"] == 1.23


def test_audit_asof_clips_entries_counts_revisions_and_baseline(api):
    db, client = api
    day1, day2 = "2026-12-15T16:00:00+08:00", "2026-12-16T16:00:00+08:00"
    entries = [
        {"module_name": NAME, "trade_date": DAY, "record_kind": "revision_audit", "recorded_at": stamp}
        for stamp in (day2, day1)
    ]
    with (
        patch.object(db, "get_shadow_ledger_entries", return_value=entries),
        patch.object(db, "get_input_revision_logs", return_value=[{"observed_at": t} for t in (day2, day1)]),
        patch.object(db, "get_pre_cutover_baseline", return_value={"registered_at": day2}),
    ):
        audit = client.get("/api/shadow-ledger", params={"as_of": day1, "limit": 1}).json()
    assert audit["ledger_total"] == audit["revision_log_count"] == 1
    assert audit["items"] == [entries[1]]
    assert audit["recent_revisions"] == [{"observed_at": day1}]
    assert audit["baseline_snapshot"] is None


def test_frozen_main_verdict_is_independent_from_current_recomputation(api):
    db, client = api
    with db.connect() as conn:
        conn.execute(
            """UPDATE daily_logs SET verdict_code='STRONG_BUY', verdict_label='重算买入',
               nt_est_low_yi=6, nt_est_mid_yi=7, nt_est_high_yi=8, auto_summary='重算摘要'
               WHERE trade_date=?""", (DAY,),
        )
    recorded = "2026-12-16T15:10:00+08:00"
    entry = {
        "trade_date": DAY, "module_name": "main_verdict", "state": "STRONG_SELL",
        "record_kind": "prospective_frozen", "recorded_at": recorded,
        "earliest_next_close": "2026-12-16T15:00:00+08:00",
        "data_ready_at": "2026-12-16T09:00:00+08:00", "timestamps_proven": True,
        "payload": {
            "trade_date": DAY, "verdict_code": "STRONG_SELL", "verdict_label": "原定格卖出",
            "nt_est_low_yi": -8, "nt_est_mid_yi": -7, "nt_est_high_yi": -6,
        },
    }
    with patch.object(db, "get_shadow_ledger_entries", return_value=[entry]):
        before = client.get(f"/api/logs/{DAY}", params={"as_of": "2026-12-16T15:09:59+08:00"}).json()["log"]
        assert before["frozen_main_verdict"] is None and before["main_verdict_differs"] is None
        params = {"as_of": recorded}
        dash = client.get("/api/dashboard", params={**params, "trade_date": DAY}).json()
        detail = client.get(f"/api/logs/{DAY}", params=params).json()["log"]
        assert dash["frozen_main_verdict"] == detail["frozen_main_verdict"]
        assert dash["main_verdict_differs"] is True
        assert detail["auto_summary"] == "重算摘要"
        views = [dash["latest"], detail]
        for compact in (True, False):
            page = client.get("/api/logs", params={**params, "end_date": DAY, "compact": compact}).json()
            views.append(page["items"][0])
        for row in views:
            assert row["main_verdict_source"] == "CURRENT_RECOMPUTATION"
            assert row["verdict_code"] == "STRONG_BUY" and row["nt_est_mid_yi"] == 7
            assert row["main_verdict_differs"] is True and "verdict_code" in row["main_verdict_changed_fields"]
            frozen = row["frozen_main_verdict"]
            assert frozen["verdict_code"] == "STRONG_SELL" and frozen["nt_est_mid_yi"] == -7
            assert frozen["recorded_at"] == recorded and "auto_summary" not in frozen


def test_provisional_cross_year_calendar_does_not_mark_ready(api):
    db, client = api
    day = "2026-12-31"
    row = {
        **_b1(), "trade_date": day, "strict_replay_state": "WATCH",
        "data_ready_at": "2026-12-31T18:00:00+08:00", "earliest_next_close": "2027-01-04T15:00:00+08:00",
    }
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO daily_logs(trade_date, data_stage, meta_json) VALUES (?, 'VERIFIED', ?)",
            (day, json.dumps({"sidecar_evidence": {NAME: row}})),
        )
    now = datetime(2027, 1, 4, 16, 0, tzinfo=BEIJING_TZ)
    dates = (frozenset({"2026-01-01", "2027-01-01"}), {"verified_years": [2026], "provisional_years": [2027]})
    with patch("src.api_freeze.load_holiday_calendar", return_value=dates):
        result = client.get("/api/dashboard", params={"as_of": now.isoformat()}).json()
        mod = result["sidecar_evidence"][NAME]
        assert mod["strict_replay_state"] == "UNPROVEN_TIMESTAMP"
        assert mod["freeze_status"] == "INCOMPLETE" and mod["unverified_calendar_years"] == [2027]
        assert result["latest_ready_sidecar"][NAME]["trade_date"] != day
        ledger = {(day, NAME): {
            **row, "state": "WATCH", "record_kind": "prospective_frozen",
            "recorded_at": "2027-01-04T15:06:00+08:00", "payload": row,
        }}
        frozen = _apply_live_freeze_clock({NAME: row}, now, frozen_ledger_by_key=ledger)
        assert frozen[NAME]["freeze_status"] == "FROZEN"
