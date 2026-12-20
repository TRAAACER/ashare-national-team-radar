"""存储运行时、PIT、通知的故障注入。仅使用 pytest 临时目录与离线回执。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

from src import notifier
from src.db import Database
from src.sync_runtime import SyncInterrupted


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "数据 # 1%.db")


def test_snapshot_pins_before_first_business_read_and_is_read_only(db):
    old = db.get_settings()["scale_bs_pct"]
    with db.read_snapshot() as view:
        db.update_settings({"scale_bs_pct": 0.72})
        assert view.get_settings()["scale_bs_pct"] == old
        with view.read_snapshot() as nested, nested.connect() as c, view.connect() as other:
            assert c is other and c.in_transaction
            with pytest.raises(sqlite3.OperationalError):
                c.execute("DELETE FROM app_settings")
        with pytest.raises(sqlite3.OperationalError):
            view.update_settings({"scale_bs_pct": 0.30})
        assert view.get_settings()["scale_bs_pct"] == old
    with pytest.raises(sqlite3.ProgrammingError):
        view.get_settings()
    assert db.get_settings()["scale_bs_pct"] == 0.72


def test_lease_takeover_blocks_stale_writer_and_late_success(db):
    assert not db.acquire_sync_lease("bad", ttl_seconds=0)
    assert db.acquire_sync_lease("old")
    with db.guard_sync_writes("old"):
        run = db.start_sync_run("manual")
        with db.connect() as conn:
            conn.execute("UPDATE sync_leases SET expires_at='invalid'")
        assert not db.renew_sync_lease("old")
        assert db.acquire_sync_lease("new")
        with pytest.raises(SyncInterrupted):
            db.upsert_benchmark_rows([{"code": "000300", "trade_date": "2026-12-17", "close": 1}])
        with pytest.raises(SyncInterrupted):
            db.claim_notification_attempt("key", "wecom", "2026-12-17", "final", "t", "b")
        # 另一个线程的用户操作不绑定已过期的租约。
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(db.update_settings, {"notify_win_toast": False}).result(timeout=10)
        db.finish_sync_run(run, "success", "stale")
    assert not db.get_all_benchmarks()
    assert db.get_recent_sync_runs()[0]["status"] == "interrupted"
    assert db.get_settings()["notify_win_toast"] is False


def test_settings_follow_atomic_publication_and_rollback(db):
    assert db.acquire_sync_lease("a")
    peer = Database(db.db_path)
    old = db.get_settings()["scale_bs_pct"]
    changes = {"scale_bs_pct": 0.76}
    with pytest.raises(ValueError, match="publish"):
        with db.stage_settings(changes, "a"):
            assert db.get_settings()["scale_bs_pct"] == 0.76
            with db.read_snapshot() as view:
                assert view.get_settings()["scale_bs_pct"] == old
            assert peer.get_settings()["scale_bs_pct"] == old
            with patch.object(db, "_apply_derived_updates", side_effect=ValueError("publish")):
                db.publish_analysis_results([], [], lease_owner_id="a")
    assert db.get_settings()["scale_bs_pct"] == old
    with db.stage_settings(changes, "a"):
        peer.update_settings({"notify_win_toast": False})
        db.publish_analysis_results([], [], lease_owner_id="a")
        assert peer.get_settings()["scale_bs_pct"] == 0.76
    assert db.get_settings()["notify_win_toast"] is False
    with db.stage_settings({"scale_bs_pct": 0.61}, "a"):
        pass  # 空历史无需发布日志
    assert peer.get_settings()["scale_bs_pct"] == 0.61
    with pytest.raises(SyncInterrupted):
        with db.stage_settings(changes, "a"):
            db.release_sync_lease("a")
    assert peer.get_settings()["scale_bs_pct"] == 0.61


def test_pre_cutover_backfill_cannot_supply_its_own_timestamp(db):
    clock = "2026-12-17T16:00:00+08:00"
    row = {"trade_date": "2026-12-14", "code": "510300", "close": 1, "first_seen_at": clock}
    with patch("src.db._now_bj_iso", return_value=clock):
        db.upsert_benchmark_rows([{**row, "code": "000300"}])
        db.upsert_etf_daily_rows([row])
        db.patch_etf_daily_rows([{**row, "total_shares": 20, "nav": 1.0,
                                  "nav_first_seen_at": clock, "shares_first_seen_at": clock}])
        db.upsert_aux_events([{"event_id": "x", "event_type": "FEEDER_QUARTERLY", "event_date": "2026-09-30",
                               "published_at": "2026-12-17", "first_seen_at": clock}])
    assert db.get_all_benchmarks()[0]["first_seen_at"] is None
    assert db.get_aux_events("FEEDER_QUARTERLY")[0]["first_seen_at"] is None
    daily = db.get_all_etf_daily()[0]
    for stamp in ("first_seen_at", "nav_first_seen_at", "shares_first_seen_at"):
        assert daily[stamp] is None


def test_caller_transaction_commits_or_rolls_back_aux_and_audit_together(db):
    ev = {"event_id": "a", "event_type": "FEEDER_QUARTERLY", "event_date": "2026-09-30", "code": "A"}
    db.upsert_aux_events([ev])
    with pytest.raises(RuntimeError, match="abort"):
        with db.connect(immediate=True) as conn:
            db.upsert_aux_events([{**ev, "code": "B"}], connection=conn)
            assert conn.execute("SELECT count(*) FROM input_revision_log").fetchone()[0] == 1
            raise RuntimeError("abort")
    assert db.get_aux_events(ev["event_type"])[0]["code"] == "A"
    assert db.count_input_revision_logs() == 0
    with db.connect() as conn, pytest.raises(ValueError):
        db.upsert_aux_events([ev], connection=conn)
    peer = Database(db.db_path.parent / "peer.db")
    with peer.connect(immediate=True) as conn, pytest.raises(ValueError):
        db.upsert_aux_events([ev], connection=conn)
    with db.connect(immediate=True) as conn:
        db.upsert_aux_events([{**ev, "source": "fixed"}], connection=conn)
    assert db.get_input_revision_logs()[0]["field_name"] == "source"


def test_outbox_recovers_expired_claim_and_joins_channel_errors(db):
    args = ("2026-12-18", "ANNOUNCEMENT", "title", "body")
    key = ("id", "wecom")
    assert db.claim_notification_attempt(*key, *args) == 1
    assert not db.get_failed_outbox_entries(args[1], args[0])
    with db.connect() as conn:
        conn.execute("UPDATE notification_outbox SET claimed_at='2020-01-01 00:00:00'")
    assert db.get_failed_outbox_entries(args[1], args[0])[0]["channel"] == "wecom"
    assert db.claim_notification_attempt(*key, *args) == 2
    db.complete_notification_channel(*key, True, attempt=2)
    for channel in ("win_toast", "feishu"):
        assert db.claim_notification_attempt("id", channel, *args) == 1
        db.complete_notification_channel("id", channel, False, "error", attempt=1)
    history = db.get_recent_notifications(limit=1)
    assert len(history) == 1 and history[0]["trade_date"] == args[0]
    assert history[0]["channels"] == ["wecom"]
    assert [f["channel"] for f in history[0]["failed_channels"]] == ["feishu", "win_toast"]


def test_malformed_legacy_channel_does_not_block_startup(db):
    with db.connect() as conn:
        conn.execute("""INSERT INTO notifications_sent (dedup_key, channels_json) VALUES
                     ('id', '[{}, ["invalid"], "feishu"]')""")
    reopened = Database(db.db_path)
    assert reopened.is_channel_sent("id", "feishu")
    assert reopened.get_recent_notifications()[0]["channels"] == ["feishu"]


def test_dispatch_isolates_channels_and_limits_receipt_size():
    with patch.object(notifier, "send_single_channel",
                      side_effect=[(True, "ok"), ValueError("secret"), (True, "ok")]) as send:
        result = notifier.dispatch_notification({}, "t", "b", channels=["wecom", "feishu", "feishu", "win_toast"])
    assert send.call_count == 3 and result["wecom"][0] and result["win_toast"][0]
    assert not result["feishu"][0] and "secret" not in str(result)
    for content in (b'{"code":0,"StatusCode":3}', b'{"code":0}' + b" " * 65536):
        response = requests.Response()
        response.status_code = 200
        response._content = content
        response._content_consumed = True
        with patch.object(requests, "post", return_value=response), patch.object(response, "close") as close:
            assert not notifier._send_feishu("https://example.org", "", "t", "b")[0]
            close.assert_called_once()


def test_note_requires_log_and_export_matches_filters(db):
    day = "2026-12-18"
    assert db.update_user_note(day, "missing", "") is None
    with db.connect() as conn:
        assert not conn.execute("SELECT * FROM user_notes").fetchall()
        conn.execute("INSERT INTO daily_logs(trade_date, data_stage, meta_json) VALUES(?, 'FINAL', ?)",
                     (day, '{"ok":true}'))
    assert db.update_user_note(day, "sample", "a,b")["user_tags_list"] == ["a", "b"]
    with db.read_snapshot() as view:
        rows = list(view.iter_log_exports(only_with_note=True, keyword="sample"))
        assert len(rows) == 1 and rows[0]["meta"] == {"ok": True}
        assert rows[0]["trade_date"] == day and rows[0]["user_note"] == "sample"
        assert not list(view.iter_log_exports(start_date="2026-12-19"))


def test_lease_lost_before_commit_rolls_back_guarded_batch(db):
    assert db.acquire_sync_lease("old")
    old = db.get_settings()["scale_bs_pct"]
    with db.guard_sync_writes("old"), pytest.raises(SyncInterrupted):
        with db._write() as conn:
            db._save_settings(conn, {"scale_bs_pct": 0.37})
            conn.execute("UPDATE sync_leases SET expires_at='2020-01-01 00:00:00'")
    assert db.get_settings()["scale_bs_pct"] == old
    assert db.renew_sync_lease("old")
