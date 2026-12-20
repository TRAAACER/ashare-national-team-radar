"""桌面层真实回环、跨进程锁、并发 JS 桥及任务计划边界，不触碰用户库。"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

from src import alert_dialog, autostart, icon_gen, window
from src.desktop_runtime import LOOPBACK, Owner, bind_listener, desktop_instance


def test_instance_metadata_and_crash_release(tmp_path):
    # 模拟上次崩溃，旧 PID 不能阻止启动。
    (tmp_path / "desktop.lock").write_bytes(b' {"pid":1,"port":18688,"server_only":false}')
    with desktop_instance(tmp_path) as first:
        assert first.owned and first.read_owner() is None
        first.publish(20688, False)
        child = (
            "from src.desktop_runtime import desktop_instance; from pathlib import Path; import sys; "
            "guard=desktop_instance(Path(sys.argv[1])); owner=guard.__enter__(); "
            "assert not owner.owned; assert owner.read_owner().port==20688"
        )
        subprocess.run([sys.executable, "-c", child, str(tmp_path)],
                       cwd=Path(__file__).resolve().parents[1], timeout=15, check=True)
        with desktop_instance(tmp_path) as second:
            assert not second.owned and second.read_owner() == Owner(os.getpid(), 20688, False)
            with pytest.raises(RuntimeError):
                second.publish(20689, True)
    with desktop_instance(tmp_path) as next_instance:
        assert next_instance.owned and next_instance.read_owner() is None


def test_foreign_listener_never_receives_startup_probe(tmp_path):
    import app

    with socket.socket() as foreign, desktop_instance(tmp_path) as lease:
        foreign.bind((LOOPBACK, 0))
        foreign.listen(2)
        foreign.settimeout(0.1)
        preferred = foreign.getsockname()[1]
        with pytest.raises(OSError):
            bind_listener(preferred, allow_fallback=False)
        db = MagicMock()
        db.get_settings.return_value = {"server_port": preferred}
        service = MagicMock()
        service.get_status.return_value = {"is_running": False}
        service.wait_idle.return_value = True
        from fastapi import FastAPI
        api = FastAPI()

        @api.get("/api/status")
        def probe(brief: bool = False):
            return {"app_id": "GJDJK" if brief else "unknown", "server_pid": os.getpid()}

        with patch.object(app, "create_app", return_value=api), patch.object(app, "launch_desktop_window") as opened:
            app._run_desktop(lease, db, service, server_only=False)
        new_port = lease.read_owner().port
        assert new_port != preferred
        opened.assert_called_once_with(f"http://{LOOPBACK}:{new_port}", owns_server=True)
        service.run_in_background.assert_called_once_with(trigger="open")
        service.request_stop.assert_called_once()
        db.update_settings.assert_not_called()
        with pytest.raises(socket.timeout):
            foreign.accept()


def test_desktop_pid_matters():
    import app
    response = MagicMock(status_code=200)
    response.json.return_value = {"app_id": "GJDJK", "server_pid": 123}
    with patch.object(app.requests.Session, "get", return_value=response):
        assert not app._is_already_running(18688, expected_pid=456)
        assert app._is_already_running(18688, expected_pid=123)


def test_unrelated_window_target_rejected_before_gui():
    for url in ("https://example.org/", "http://127.0.0.1:18688@host",
                "http://127.0.0.1:9", "http://127.0.0.1:65536"):
        with pytest.raises(ValueError):
            window.launch_desktop_window(url)


def test_disposable_edge_profile_isolated_from_existing_process(tmp_path, monkeypatch):
    monkeypatch.setattr(window, "DATA_DIR", tmp_path)
    used = []

    def launch(cmd, **kwargs):
        profile = Path(next(x.split("=", 1)[1] for x in cmd if x.startswith("--user-data-dir=")))
        assert profile.is_dir() and profile.parent == tmp_path
        assert kwargs["check"]
        used.append(profile)

    with patch.object(window, "_find_edge_exe", return_value="edge"), patch.object(window.subprocess, "run", launch):
        for _ in range(2):
            window._browser_fallback("http://127.0.0.1:18688", owns_server=True)
    assert used[0] != used[1] and not any(p.exists() for p in used)


def test_alert_concurrent_actions_only_launch_once():
    actions = alert_dialog._AlertActions()
    win = MagicMock()
    actions._bind(win)
    started, resume = threading.Event(), threading.Event()

    def launch():
        started.set()
        assert resume.wait(3)

    with patch.object(alert_dialog, "_open_dashboard_process", side_effect=launch) as proc:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(actions.open_dashboard)
            try:
                assert started.wait(3)
                assert not actions.dismiss()
                assert not actions.open_dashboard()
            finally:
                resume.set()
            assert first.result(3)
        assert not actions.open_dashboard()
        proc.assert_called_once()
        win.destroy.assert_called_once()


def test_alert_spawn_failure_can_retry_without_second_launch_on_destroy_error():
    actions = alert_dialog._AlertActions()
    win = MagicMock()
    actions._bind(win)
    with patch.object(alert_dialog, "_open_dashboard_process", side_effect=[OSError("busy"), None]) as proc:
        win.destroy.side_effect = [OSError("not ready"), None]
        assert not actions.open_dashboard()
        assert not actions.open_dashboard()
        assert actions.open_dashboard()
        assert proc.call_count == 2


def test_payload_bounded_and_no_hardlink(tmp_path, monkeypatch):
    monkeypatch.setattr(alert_dialog, "DATA_DIR", tmp_path)
    with patch.object(alert_dialog.subprocess, "Popen") as proc:
        assert not alert_dialog.show_large_alert_dialog("title", "x" * alert_dialog._MAX_PAYLOAD)[0]
        assert not alert_dialog.show_large_alert_dialog("title", "b", confidence=float("nan"))[0]
        proc.assert_not_called()
    original = tmp_path / "real.json"
    original.write_text('{"title":"a","body":"b","verdict_code":"test"}')
    linked = tmp_path / "alert_01234567.json"
    os.link(original, linked)
    with pytest.raises(ValueError):
        alert_dialog._consume_payload(str(linked))
    assert original.is_file() and linked.is_file()


def test_schedule_command_preserves_quotes_unicode_and_special_characters(monkeypatch, tmp_path):
    path = tmp_path / "中 文 & ! O'Neil ($PSHOME)"
    monkeypatch.setattr(autostart, "ROOT_DIR", path)
    with (
        patch.object(autostart.sys, "platform", "win32"),
        patch.object(autostart, "_remove_legacy_registry_run"),
        patch.object(autostart.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "OK", "")) as run,
    ):
        assert not autostart.set_autostart(True, "23:99")[0]
        run.assert_not_called()
        assert autostart.set_autostart(True, "21:08")[0]
        cmd = run.call_args.args[0]
        assert cmd[-2] == "-EncodedCommand"
        script = base64.b64decode(cmd[-1]).decode("utf-16le")
        assert "O''Neil ($PSHOME)" in script
        assert '-Argument \'"' in script and 'app.py" --scheduled-check' in script
        assert "-At '21:08'" in script
        assert run.call_args.kwargs["timeout"] <= 15
        assert not run.call_args.kwargs.get("shell")


def test_task_read_error_is_distinct_from_disabled():
    with (
        patch.object(autostart.sys, "platform", "win32"),
        patch.object(autostart, "_run_ps", return_value=subprocess.CompletedProcess([], 1, "", "denied")),
    ):
        assert autostart.get_autostart_info()["mode"] == "unavailable"


def test_icon_atomic_publish(tmp_path, monkeypatch):
    monkeypatch.setattr(icon_gen, "DATA_DIR", tmp_path)
    with patch.object(icon_gen, "create_app_image", side_effect=OSError("test")):
        with pytest.raises(OSError):
            icon_gen.ensure_ico_file()
    assert not list(tmp_path.iterdir())
    ico = icon_gen.ensure_ico_file()
    assert ico.read_bytes().startswith(b"\x00\x00\x01\x00")


def test_windows_exclusive_bind_access_denied_falls_back():
    denied = OSError("reserved")
    denied.winerror = 10013
    reserved, free = MagicMock(), MagicMock()
    reserved.bind.side_effect = denied
    with patch.object(socket, "socket", side_effect=[reserved, free]):
        assert bind_listener(18688, allow_fallback=True) is free
        reserved.close.assert_called_once()
        free.bind.assert_called_once_with((LOOPBACK, 0))


def test_scheduled_network_probe_respects_budget_during_slow_resolver():
    import app
    resume = threading.Event()

    def stalled(*args, **kwargs):
        resume.wait(3)
        return MagicMock()

    with patch.object(socket, "create_connection", side_effect=stalled) as probe:
        assert not app._wait_for_network(0)
        probe.assert_not_called()
        try:
            # 若在主线程调用探测，将等待 3 秒并错误返回成功。
            assert not app._wait_for_network(0.05)
        finally:
            resume.set()
