"""v4.6.1 同步、维护、桌面、离线发布资源的独立回归用例。"""

from __future__ import annotations

import sys
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src import alert_dialog, autostart, release_check
from src.db import Database
from src.maintenance import build_upcoming_maintenance_schedule, evaluate_maintenance_tasks
from src.sync_runtime import SyncLease, benchmark_windows
from src.sync_service import BEIJING_TZ, SyncService
from src.trading_calendar import trading_days_between


@pytest.fixture
def service(tmp_path: Path) -> SyncService:
    return SyncService(Database(tmp_path / "sync.db"))


def test_background_reserves_lease_before_return_and_idle_follows_release(service: SyncService) -> None:
    entered, finish = threading.Event(), threading.Event()
    db = service.db

    def suspended(**kwargs):
        entered.set()
        finish.wait(5)

    with patch.object(service, "run_smart_sync", side_effect=suspended):
        try:
            assert service.run_in_background()
            assert entered.wait(2)
            assert not db.acquire_sync_lease("other")
            assert service.recompute_with_lock()["status"] == "busy"
            assert not service.wait_idle(0)
        finally:
            finish.set()
        assert service.wait_idle(2)
    assert db.acquire_sync_lease("other")
    db.release_sync_lease("other")


def test_heartbeat_stops_before_release(service: SyncService) -> None:
    pulse = threading.Event()
    lease = SyncLease(service.db, service._owner_id, ttl=3)
    real = service.db.renew_sync_lease

    def observe(*args, **kwargs):
        result = real(*args, **kwargs)
        pulse.set()
        return result

    with patch.object(service.db, "renew_sync_lease", side_effect=observe):
        assert lease.acquire()
        try:
            assert pulse.wait(3)
        finally:
            lease.close()
    assert not lease._thread.is_alive()
    assert not service.db.is_sync_lease_held_by_other("other")


def test_start_failure_unwinds_lease_and_slot(service: SyncService) -> None:
    with patch("threading.Thread.start", side_effect=RuntimeError("worker unavailable")):
        with pytest.raises(RuntimeError):
            service.run_in_background()
    assert service.wait_idle(0)
    assert not service.is_busy()
    assert not service.db.is_sync_lease_held_by_other("other")


@pytest.mark.parametrize("stolen", [False, True])
def test_late_network_reply_cannot_write_after_stop_or_lease_loss(service: SyncService, stolen: bool) -> None:
    db = service.db

    def interrupt(*args, **kwargs):
        if stolen:
            db.release_sync_lease(service._owner_id)
            assert db.acquire_sync_lease("other")
        else:
            service.request_stop()
        return [{"trade_date": "2026-12-16", "code": "000300", "name": "沪深300", "close": 4000}]

    with patch("src.sync_service.fetch_benchmark_daily", side_effect=interrupt) as fetch:
        assert service.run_in_background()
        assert service.wait_idle(5)
    assert fetch.call_count == 1
    assert not db.get_all_benchmarks("000300")
    assert db.get_recent_sync_runs(limit=1)[0]["status"] == "interrupted"
    if stolen:
        assert db.is_sync_lease_held_by_other(service._owner_id)
        db.release_sync_lease("other")
    else:
        assert not service.run_in_background()
        assert service.recompute_with_lock()["status"] == "busy"


def test_failure_audited_against_matured_trade_day(service: SyncService) -> None:
    # 12-19 周六。最后到期日为周五收盘，对应周四的信号。
    now = datetime(2026, 12, 19, 10, tzinfo=BEIJING_TZ)
    with (
        patch("src.sync_service._beijing_now", return_value=now),
        patch("src.sync_service.fetch_benchmark_daily", return_value=[]),
        patch.object(service, "_dispatch_health_alert"),
    ):
        assert service.run_smart_sync()["status"] == "error"
    row, = service.db.get_shadow_ledger_entries(module_name="ledger_sync")
    assert row["state"] == "ERROR"
    assert row["trade_date"] == "2026-12-17"
    assert row["earliest_next_close"] == "2026-12-18T15:00:00+08:00"
    assert row["recorded_at"] == "2026-12-19T10:00:00+08:00"


def test_benchmark_fetch_window_expands_for_history_gap(service: SyncService) -> None:
    today = date(2026, 12, 14)
    days = trading_days_between(today - timedelta(days=230), today)[-100:]
    service.db.upsert_benchmark_rows([
        {"trade_date": td, "code": code, "name": code, "close": 4100, "volume": 1e10,
         "volume_unit": "sina_shares", "data_source": "sina_json"}
        for code in ("000300", "000905", "000016") for td in days
        if not (code == "000905" and td == days[20])
    ])
    args = dict(backfill_days=100, full_days=320)
    assert benchmark_windows(service.db, today, **args, force=True) == {}
    windows = benchmark_windows(service.db, today, **args, force=False)
    assert windows == {"000300": 45, "000905": 115, "000016": 45}


def test_maintenance_scope_dates_and_split_quality() -> None:
    now = date(2027, 2, 20)
    row = {"code": "510500", "trade_date": "2027-02-15", "split_factor": 0.481234, "flow_status": "split"}
    rows = [
        row, row, {**row, "trade_date": "2027-02-30"}, {**row, "trade_date": "2027-01-21"},
        {**row, "trade_date": "2027-02-12", "split_factor": float("inf")},
    ]
    for bad in [{"split_factor": -1}, {"published_at": "2027-02-21"}]:
        config = {"official_split_factors": [{**row, "published_at": "2027-02-11", **bad}]}
        tasks = evaluate_maintenance_tasks(
            now_bj=now, holidays_meta={}, watchlist_cfg=config, recent_split_rows=rows,
        )
        assert [task["cycle_id"] for task in tasks] == ["non_integer_split:510500:2027-02-15"]
    schedule = build_upcoming_maintenance_schedule(now_bj=date(2027, 4, 5), holidays_meta={})
    assert [item["next_date"] for item in schedule] == [
        "2027-07-25", "2027-09-01", "2027-10-30", "2027-12-20", "2028-04-01",
    ]
    midnight = datetime(2027, 3, 31, 16, tzinfo=timezone.utc)
    assert evaluate_maintenance_tasks(now_bj=midnight, holidays_meta={})[0]["cycle_id"].endswith("-annual")


def test_maintenance_retry_payload_is_per_channel(service: SyncService) -> None:
    now = datetime(2027, 4, 3, 10, tzinfo=BEIJING_TZ)
    annual = service.get_maintenance_status(now)["due_tasks"][0]
    split = {**annual, "cycle_id": "non_integer_split:510500:2027-04-01"}
    delivered = []

    def send(*args, **kwargs):
        channel, = kwargs["channels"]
        delivered.append((channel, kwargs["extra"]["maintenance_cycle_ids"]))
        return {channel: (True, "")}

    with (
        patch("src.sync_service.get_enabled_channels", return_value=["win_toast", "feishu"]),
        patch("src.sync_service.dispatch_notification", side_effect=send),
        patch.object(service, "get_maintenance_status", return_value={"due_tasks": [annual, split]}),
    ):
        assert service.db.claim_notification_channel(
            f"maint:{annual['cycle_id']}", "win_toast", "2027-04-02", "MAINTENANCE_REMINDER", "old", "old",
        )
        service.db.complete_notification_channel(
            f"maint:{annual['cycle_id']}", "win_toast", True, "", "2027-04-02", "MAINTENANCE_REMINDER",
        )
        service._dispatch_maintenance_reminders({}, now)
        assert service._dispatch_maintenance_reminders({}, now) == []
    assert delivered == [
        ("win_toast", [split["cycle_id"]]),
        ("feishu", [annual["cycle_id"], split["cycle_id"]]),
    ]


def test_failure_in_dispatch_can_retry_now(service: SyncService) -> None:
    now = datetime(2027, 4, 3, 10, tzinfo=BEIJING_TZ)
    with (
        patch("src.sync_service.get_enabled_channels", return_value=["win_toast"]),
        patch("src.sync_service.dispatch_notification", side_effect=[OSError("down"), {"win_toast": (True, "")}]),
    ):
        assert not service._dispatch_maintenance_reminders({}, now)
        assert service._dispatch_maintenance_reminders({}, now) == ["semiannual_review:2027-annual"]


def test_payload_cleanup_and_path_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    monkeypatch.setattr(alert_dialog, "DATA_DIR", data)
    with patch("src.alert_dialog.subprocess.Popen", side_effect=OSError("spawn failed")):
        assert not alert_dialog.show_large_alert_dialog("title", "body")[0]
    assert not list(data.glob("alert_*.json"))
    other = tmp_path / "alert_abcdefgh.json"
    other.write_text('{"title":"t","body":"b","verdict_code":"code"}')
    with pytest.raises(ValueError):
        alert_dialog._consume_payload(str(other))
    assert other.exists()
    with patch("src.alert_dialog.subprocess.Popen") as proc:
        assert alert_dialog.show_large_alert_dialog("title", "body")[0]
    path = proc.call_args.args[0][-1]
    assert alert_dialog._consume_payload(path)["title"] == "title"
    assert not Path(path).exists()


@pytest.mark.parametrize("enabled", [False, True])
def test_scheduler_requires_explicit_success(enabled: bool) -> None:
    res = SimpleNamespace(returncode=0, stdout="NOT OK", stderr="")
    with (
        patch.object(sys, "platform", "win32"),
        patch.object(autostart, "_run_ps", return_value=res) as powershell,
        patch.object(autostart, "_remove_legacy_registry_run") as cleanup,
    ):
        assert not autostart.set_autostart(enabled)[0]
        cleanup.assert_not_called()
        assert "$ErrorActionPreference = 'Stop'" in powershell.call_args.args[0]


def test_self_test_checks_real_docs_web_and_hashes(tmp_path: Path) -> None:
    assert len(release_check.check_resources()) == 16
    with patch.object(release_check, "ROOT_DIR", tmp_path), pytest.raises(FileNotFoundError):
        release_check.check_resources()
    with (
        patch.object(release_check, "get_sidecar_code_manifest", return_value={"files": {}}),
        pytest.raises(ValueError),
    ):
        release_check.check_resources()


def test_empty_day_creates_gap_audits_only_after_deadline(service: SyncService) -> None:
    now = datetime(2026, 12, 16, 15, tzinfo=BEIJING_TZ)
    service._record_frozen_shadow_ledger(now=now - timedelta(seconds=1))
    assert not service.db.get_shadow_ledger_entries(record_kind="prospective_audit")
    service._record_frozen_shadow_ledger(now=now)
    rows = service.db.get_shadow_ledger_entries(record_kind="prospective_audit")
    assert len(rows) == 5
    assert all(r["trade_date"] == "2026-12-15" and r["state"] == "INCOMPLETE" for r in rows)


def test_future_benchmark_only_must_fail_without_persisting(service: SyncService) -> None:
    now = datetime(2026, 12, 15, 10, tzinfo=BEIJING_TZ)
    future = [{"code": "000300", "trade_date": "2026-12-16", "name": "沪深300", "close": 4000}]
    with (
        patch("src.sync_service._beijing_now", return_value=now),
        patch("src.sync_service.fetch_benchmark_daily", return_value=future),
        patch.object(service, "_dispatch_health_alert"),
    ):
        assert service.run_smart_sync()["status"] == "error"
    assert not service.db.get_all_benchmarks("000300")
    assert not service.db.get_shadow_ledger_entries(record_kind="prospective_audit")


def test_desktop_queues_boot_once_and_drains_on_close(service: SyncService) -> None:
    import app

    with (
        patch.object(sys, "argv", ["app.py"]),
        patch.object(app, "setup_logging"),
        patch.object(app, "ensure_ico_file"),
        patch.object(app, "Database", return_value=service.db),
        patch.object(app, "SyncService") as service_cls,
        patch.object(app, "create_app"),
        patch.object(app.uvicorn, "Config"),
        patch.object(app.uvicorn, "Server") as server_cls,
        patch.object(app, "_is_already_running", return_value=False),
        patch.object(app, "_wait_for_server", return_value=True),
        patch.object(app, "launch_desktop_window") as window,
    ):
        sync = service_cls.return_value
        sync.wait_idle.side_effect = [False, True]
        server = server_cls.return_value
        server.started = True
        app.main()
    window.assert_called_once_with("http://127.0.0.1:18688", owns_server=True)
    sync.run_in_background.assert_called_once_with(trigger="open")
    sync.request_stop.assert_called_once()
    assert sync.wait_idle.call_count == 2
    assert server.should_exit is True


def test_failed_cli_schedule_leaves_database_untouched() -> None:
    import app

    with (
        patch.object(sys, "argv", ["app.py", "--disable-schedule"]),
        patch.object(autostart, "set_autostart", return_value=(False, "denied")),
        patch.object(app, "Database") as db,
        pytest.raises(SystemExit) as exc,
    ):
        app.main()
    assert exc.value.code == 1
    db.assert_not_called()


def test_intraday_bars_do_not_poison_next_close_freeze(service: SyncService) -> None:
    from src.sidecar_evidence import HS300_SIDECAR_CODES

    service.cfg["benchmarks"] = [b for b in service.cfg["benchmarks"] if b["code"] == "000300"]
    db = service.db
    dates = ["2026-12-14", "2026-12-15", "2026-12-16"]
    # 模拟供应商一次性返回昨天、今天还未收盘的 bar 和错误的未来日。
    market = [
        {"code": code, "trade_date": day, "close": 4.0, "pct_chg": 0.0, "volume": 1e8,
         "amount": 4e8, "nav": 4.0, "total_shares": 5e10,
         "share_source": "szse" if code.startswith("1") else "sse"}
        for day in dates for code in HS300_SIDECAR_CODES
    ]

    def run(hour, minute):
        now = datetime(2026, 12, 15, hour, minute, tzinfo=BEIJING_TZ)
        benchmark = [
            {"code": "000300", "trade_date": day, "name": "沪深300", "close": 4000, "volume": 1e10,
             "volume_unit": "sina_shares", "data_source": "sina_json"}
            for day in dates
        ]
        with (
            patch("src.sync_service._beijing_now", return_value=now),
            patch("src.db._now_bj_iso", return_value=now.isoformat()),
            patch("src.sync_service.fetch_benchmark_daily", return_value=benchmark),
            patch("src.sync_service.fetch_all_etf_daily", return_value=market),
            patch("src.sync_service.fetch_all_etf_nav", return_value=[]),
            patch("src.sync_service.fetch_all_tail_metrics", return_value=[]),
            patch("src.sync_service.fetch_sse_shares_for_dates", return_value=[]),
            patch("src.sync_service.fetch_szse_shares_range", return_value=[]),
            patch("src.sync_service.fetch_szse_latest_snapshot", return_value=[]),
            patch.object(service, "_sync_holdings_if_needed"),
            patch.object(service, "_sync_announcements", return_value=[]),
            patch.object(service, "_retry_failed_announcement_outbox", return_value=0),
            patch.object(service.analyzer, "recompute_all", return_value=0),
        ):
            assert service.run_smart_sync(force=True)["status"] == "ok"

    for hour, minute in [(11, 16), (15, 14)]:
        run(hour, minute)
        assert [r["trade_date"] for r in db.get_all_benchmarks()] == dates[:1]
        assert {r["trade_date"] for r in db.get_all_etf_daily()} == {dates[0]}
    run(15, 15)
    assert [r["trade_date"] for r in db.get_all_benchmarks()] == dates[:2]
    assert db.get_all_benchmarks()[-1]["first_seen_at"] == "2026-12-15T15:15:00+08:00"
    assert {r["trade_date"] for r in db.get_all_etf_daily()} == set(dates[:2])
    for row in db.get_etf_daily_by_date("2026-12-15"):
        assert row["first_seen_at"] == "2026-12-15T15:15:00+08:00"
    service._record_frozen_shadow_ledger(now=datetime(2026, 12, 16, 15, 1, tzinfo=BEIJING_TZ))
    rows = db.get_shadow_ledger_entries(module_name="hs300_corroboration", start_date=dates[1])
    assert [(r["record_kind"], r["state"]) for r in rows] == [("prospective_frozen", "ABSTAIN")]


def test_metric_only_revision_chain_is_idempotent(service: SyncService) -> None:
    now = datetime(2026, 12, 16, 15, tzinfo=BEIJING_TZ)
    original = {
        "trade_date": "2026-12-15", "module_name": "reduction_lower_bound",
        "code_hash": "code", "param_hash": "model", "record_kind": "prospective_frozen",
        "timestamps_proven": True, "data_ready_at": now.isoformat(), "earliest_next_close": now.isoformat(),
        "recorded_at": now.isoformat(), "state": "READY", "side": -1, "payload": {"net_lb_10_yi": 1},
    }
    service.db.append_shadow_ledger_entries([original])
    for n, value in enumerate([100, 100, 99, 99]):
        entry = {**original, "payload": {"has_input_revision": True, "net_lb_10_yi": value}}
        with patch("src.sync_service.build_frozen_shadow_ledger_entries", return_value=[entry]):
            service._record_frozen_shadow_ledger(now=now + timedelta(hours=n + 1))
    revisions = service.db.get_shadow_ledger_entries(record_kind="revision_audit")
    assert sorted(r["payload"]["net_lb_10_yi"] for r in revisions) == [99, 100]
    assert len({r["param_hash"] for r in revisions}) == 2
    for row in revisions:
        assert row["payload"]["model_param_hash"] == "model"
        assert row["payload"]["revision_diff"]["metric_diffs"]["net_lb_10_yi"]["frozen"] == 1
    frozen, = service.db.get_shadow_ledger_entries(record_kind="prospective_frozen")
    assert frozen["param_hash"] == "model"
    assert frozen["payload"]["net_lb_10_yi"] == 1


def test_main_amount_only_revision_retains_original(service: SyncService):
    now = datetime(2026, 12, 16, 15, tzinfo=BEIJING_TZ)
    original = {
        "trade_date": "2026-12-15", "module_name": "main_verdict", "code_hash": "c", "param_hash": "p",
        "record_kind": "prospective_frozen", "data_ready_at": now.isoformat(),
        "earliest_next_close": now.isoformat(), "recorded_at": now.isoformat(),
        "state": "STRONG_BUY", "side": 1, "timestamps_proven": True, "payload": {"nt_est_mid_yi": 40},
    }
    service.db.append_shadow_ledger_entries([original])
    entry = {**original, "payload": {"nt_est_mid_yi": 51, "has_input_revision": True}}
    with patch("src.sync_service.build_frozen_shadow_ledger_entries", return_value=[entry]):
        service._record_frozen_shadow_ledger(now=now + timedelta(hours=1))
    revision, = service.db.get_shadow_ledger_entries(record_kind="revision_audit")
    assert revision["payload"]["revision_diff"]["metric_diffs"]["nt_est_mid_yi"] == {"frozen": 40, "recomputed": 51}
    frozen, = service.db.get_shadow_ledger_entries(record_kind="prospective_frozen")
    assert frozen["payload"]["nt_est_mid_yi"] == 40


def test_disable_autostart_handles_object_not_found_and_preserves_real_errors() -> None:
    import uuid

    ok_res = SimpleNamespace(returncode=0, stdout="OK\n", stderr="")
    with (
        patch.object(sys, "platform", "win32"),
        patch.object(autostart, "_run_ps", return_value=ok_res) as powershell,
        patch.object(autostart, "_remove_legacy_registry_run") as cleanup,
    ):
        ok, _ = autostart.set_autostart(False)
        assert ok is True
        cleanup.assert_called_once()
        script = powershell.call_args.args[0]
        assert "$ErrorActionPreference = 'Stop'" in script
        assert "ObjectNotFound" in script
        assert "CmdletizationQuery_NotFound,*" in script
        assert "Unregister-ScheduledTask -Confirm:$false -ErrorAction Stop" in script

    err_res = SimpleNamespace(returncode=1, stdout="", stderr="Access is denied")
    with (
        patch.object(sys, "platform", "win32"),
        patch.object(autostart, "_run_ps", return_value=err_res),
        patch.object(autostart, "_remove_legacy_registry_run") as cleanup,
    ):
        ok, msg = autostart.set_autostart(False)
        assert ok is False
        assert "Access is denied" in msg
        cleanup.assert_not_called()

    # Win11 实机只读验证：对不存在的随机任务名调用 set_autostart(False) 必须幂等成功，
    # 且若 Get-ScheduledTask 自身缺失（CommandNotFoundException，其 Category 亦为 ObjectNotFound）必须显式失败而非静默吞错。
    if sys.platform == "win32":
        missing_task = f"GJDJK_NonExistent_UnitTest_{uuid.uuid4().hex[:8]}"
        with (
            patch.object(autostart, "TASK_NAME", missing_task),
            patch.object(autostart, "_remove_legacy_registry_run") as cleanup,
        ):
            ok, msg = autostart.set_autostart(False)
            assert ok is True, msg
            cleanup.assert_called_once()

        # 用同一套 catch 过滤逻辑模拟 cmdlet 缺失，确认不会被误判为任务不存在而返回 OK
        real_run_ps = autostart._run_ps

        def replace_cmdlet(script: str, timeout: float = 15.0):
            broken = script.replace("Get-ScheduledTask", "NonExistent-GJDJK-Cmdlet")
            return real_run_ps(broken, timeout=timeout)

        with (
            patch.object(autostart, "TASK_NAME", missing_task),
            patch.object(autostart, "_run_ps", side_effect=replace_cmdlet),
            patch.object(autostart, "_remove_legacy_registry_run") as cleanup,
        ):
            ok, msg = autostart.set_autostart(False)
            assert ok is False
            assert "NonExistent-GJDJK-Cmdlet" in msg
            cleanup.assert_not_called()


def test_request_stop_halts_lease_heartbeat_and_rejects_renew(service: SyncService) -> None:
    from src.sync_runtime import SyncInterrupted

    entered, release_worker = threading.Event(), threading.Event()
    renew_calls = 0
    real_renew = service.db.renew_sync_lease

    def count_renew(*args, **kwargs):
        nonlocal renew_calls
        renew_calls += 1
        return real_renew(*args, **kwargs)

    def blocked_sync(**kwargs):
        entered.set()
        release_worker.wait(5)

    def short_lease(db, owner_id, ttl=900, stop_event=None):
        return SyncLease(db, owner_id, ttl=1, stop_event=stop_event)

    with (
        patch("src.sync_service.SyncLease", side_effect=short_lease),
        patch.object(service.db, "renew_sync_lease", side_effect=count_renew),
        patch.object(service, "run_smart_sync", side_effect=blocked_sync),
    ):
        try:
            assert service.run_in_background()
            assert entered.wait(2)
            lease = service._lease
            assert lease is not None
            assert lease._thread.is_alive()

            service.request_stop()
            lease._thread.join(timeout=1.0)
            assert not lease._thread.is_alive()
            calls_at_stop = renew_calls
            with pytest.raises(SyncInterrupted):
                lease.check()
            assert renew_calls == calls_at_stop
        finally:
            release_worker.set()
            assert service.wait_idle(2)


def test_desktop_shutdown_drain_is_bounded_and_releases_lease_on_timeout(service: SyncService) -> None:
    import app

    with (
        patch.object(sys, "argv", ["app.py"]),
        patch.object(app, "SHUTDOWN_DRAIN_TIMEOUT_SEC", 0.05),
        patch.object(app, "setup_logging"),
        patch.object(app, "ensure_ico_file"),
        patch.object(app, "Database", return_value=service.db),
        patch.object(app, "SyncService") as service_cls,
        patch.object(app, "create_app"),
        patch.object(app.uvicorn, "Config"),
        patch.object(app.uvicorn, "Server") as server_cls,
        patch.object(app, "_is_already_running", return_value=False),
        patch.object(app, "_wait_for_server", return_value=True),
        patch.object(app, "launch_desktop_window"),
    ):
        sync = service_cls.return_value
        sync.wait_idle.return_value = False
        server = server_cls.return_value
        server.started = True
        app.main()

    sync.request_stop.assert_called_once()
    sync.release_lease_on_shutdown_timeout.assert_called_once()
    assert server.should_exit is True
    assert app._SHUTDOWN_TIMED_OUT is True

    # 真实 SyncService 在超时兜底释放后，其他实例必须可立即抢占同步租约
    entered, finish = threading.Event(), threading.Event()

    def stuck(**kwargs):
        entered.set()
        finish.wait(5)

    with patch.object(service, "run_smart_sync", side_effect=stuck):
        try:
            assert service.run_in_background()
            assert entered.wait(2)
            assert not service.db.acquire_sync_lease("other")
            service.request_stop()
            service.release_lease_on_shutdown_timeout()
            assert service.db.acquire_sync_lease("other")
            service.db.release_sync_lease("other")
        finally:
            finish.set()
            assert service.wait_idle(2)


@pytest.mark.parametrize("windowed_no_stderr", [False, True])
def test_self_test_failure_writes_out_file_and_exits_with_code_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], windowed_no_stderr: bool
) -> None:
    import app

    out_file = tmp_path / "nested" / "selftest.txt"
    with (
        patch.object(sys, "argv", ["app.py", "--self-test", "--self-test-out", str(out_file)]),
        patch("src.release_check.run_self_test", side_effect=RuntimeError("missing resource boom")),
    ):
        if windowed_no_stderr:
            with patch.object(sys, "stderr", None), pytest.raises(SystemExit) as exc:
                app.main()
        else:
            with pytest.raises(SystemExit) as exc:
                app.main()
    assert exc.value.code == 1
    content = out_file.read_text(encoding="utf-8")
    assert content.startswith("SELF_TEST_FAILED: RuntimeError: missing resource boom")
    if not windowed_no_stderr:
        assert "SELF_TEST_FAILED" in capsys.readouterr().err


def test_self_test_catches_top_level_import_failure_in_main_entrypoint(tmp_path: Path) -> None:
    import subprocess

    out_file = tmp_path / "top_import_fail.txt"
    root_dir = Path(__file__).resolve().parent.parent
    probe = (
        "import runpy, sys\n"
        f"sys.path.insert(0, {str(root_dir)!r})\n"
        "sys.modules['uvicorn'] = None\n"
        "sys.stderr = None\n"
        "sys.stdout = None\n"
        f"sys.argv = ['app.py', '--self-test', '--self-test-out', {str(out_file)!r}]\n"
        f"runpy.run_path({str(root_dir / 'app.py')!r}, run_name='__main__')\n"
    )
    res = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=15)
    assert res.returncode == 1
    content = out_file.read_text(encoding="utf-8")
    assert content.startswith("SELF_TEST_FAILED: ModuleNotFoundError:")


@pytest.mark.parametrize("crash_window", [False, True])
def test_stalled_fetch_pool_exits_bounded_on_close_and_crash(tmp_path: Path, crash_window: bool) -> None:
    import socket
    import subprocess

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    db_path = tmp_path / "stalled.db"
    root_dir = Path(__file__).resolve().parent.parent
    wrapper = f"""
import sys, threading
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, {str(root_dir)!r})
import app
from src.db import Database
from src.fetchers.http_client import FetchPool

db_path = Path({str(db_path)!r})
db = Database(db_path)
db.update_settings({{"server_port": {free_port}}})
started = threading.Event()
forever = threading.Event()

def stalled_benchmark(*args, **kwargs):
    with FetchPool(max_workers=1) as pool:
        def block():
            started.set()
            forever.wait(60)
        pool.submit(block).result()
    return []

def fake_window(*args, **kwargs):
    assert started.wait(8), "sync worker did not start"
    if {crash_window!r}:
        raise RuntimeError("desktop window crashed")

with (
    patch.object(sys, "argv", ["app.py"]),
    patch.object(app, "SHUTDOWN_DRAIN_TIMEOUT_SEC", 0.25),
    patch.object(app, "DATA_DIR", db_path.parent),
    patch.object(app, "setup_logging"),
    patch.object(app, "ensure_ico_file"),
    patch.object(app, "Database", return_value=db),
    patch.object(app, "launch_desktop_window", side_effect=fake_window),
    patch("src.sync_service.fetch_benchmark_daily", side_effect=stalled_benchmark),
):
    app._run_entrypoint()
"""
    res = subprocess.run([sys.executable, "-c", wrapper], capture_output=True, text=True, timeout=15)
    assert res.returncode == (1 if crash_window else 0), res.stderr
    db = Database(db_path)
    assert not db.is_sync_lease_held_by_other("next-instance")
    assert db.acquire_sync_lease("next-instance")
    db.release_sync_lease("next-instance")
    if crash_window:
        crash_log = tmp_path / "logs" / "crash.log"
        assert crash_log.is_file()
        assert "desktop window crashed" in crash_log.read_text(encoding="utf-8")

