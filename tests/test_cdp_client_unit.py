"""Isolated unit regression tests for EdgeCDPClient startup/teardown hardening."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.e2e import cdp_client


def _make_fake_procs() -> tuple[MagicMock, MagicMock]:
    fake_edge_proc = MagicMock()
    fake_edge_proc.poll.return_value = None
    fake_edge_proc.returncode = 0
    fake_edge_proc.pid = 12345

    sent_ids: list[int] = []
    sent_ready = False

    def fake_stdin_write(data: str) -> int:
        try:
            msg = json.loads(data.strip())
            if "id" in msg:
                sent_ids.append(int(msg["id"]))
        except Exception:
            pass
        return len(data)

    def fake_stdout_readline() -> str:
        nonlocal sent_ready
        if not sent_ready:
            sent_ready = True
            return '{"ready": true}\n'
        if sent_ids:
            req_id = sent_ids.pop(0)
            return json.dumps({"id": req_id, "ok": True}) + "\n"
        return ""

    fake_node_proc = MagicMock()
    fake_node_proc.poll.return_value = None
    fake_node_proc.returncode = 0
    fake_node_proc.stdin = MagicMock()
    fake_node_proc.stdin.write.side_effect = fake_stdin_write
    fake_node_proc.stdout = MagicMock()
    fake_node_proc.stdout.readline.side_effect = fake_stdout_readline
    fake_node_proc.stderr = MagicMock()
    return fake_edge_proc, fake_node_proc


def _patch_cdp_startup_deps(
    monkeypatch: pytest.MonkeyPatch,
    fake_edge_proc: MagicMock,
    fake_node_proc: MagicMock,
) -> None:
    monkeypatch.setattr(cdp_client, "find_edge_executable", lambda: Path("msedge.exe"))
    monkeypatch.setattr(cdp_client, "find_node_executable", lambda: "node")

    popen_calls = 0

    def fake_popen(*args: Any, **kwargs: Any) -> MagicMock:
        nonlocal popen_calls
        popen_calls += 1
        return fake_edge_proc if popen_calls == 1 else fake_node_proc

    monkeypatch.setattr(cdp_client.subprocess, "Popen", fake_popen)

    fake_resp = MagicMock()
    fake_resp.read.return_value = (
        b'[{"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1"}]'
    )
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_resp
    fake_cm.__exit__.return_value = False
    monkeypatch.setattr(cdp_client.urllib.request, "urlopen", lambda *a, **kw: fake_cm)
    monkeypatch.setattr(cdp_client.time, "sleep", lambda _secs: None)


def test_start_retries_transient_permission_error_on_devtools_active_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n", encoding="utf-8")
    fake_edge_proc, fake_node_proc = _make_fake_procs()
    _patch_cdp_startup_deps(monkeypatch, fake_edge_proc, fake_node_proc)

    orig_read_text = Path.read_text
    attempts = 0

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal attempts
        if self.name == "DevToolsActivePort":
            attempts += 1
            if attempts <= 2:
                raise PermissionError(13, "Permission denied", str(self))
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)

    client = cdp_client.EdgeCDPClient(user_data_dir=tmp_path).start()
    try:
        assert attempts >= 3
        assert (tmp_path / "_cdp_worker.mjs").exists()
    finally:
        client.close()

    fake_edge_proc.terminate.assert_called_once()


def test_start_raises_timeout_and_closes_edge_if_permission_error_persists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/test\n", encoding="utf-8")
    fake_edge_proc, fake_node_proc = _make_fake_procs()
    _patch_cdp_startup_deps(monkeypatch, fake_edge_proc, fake_node_proc)

    orig_read_text = Path.read_text

    def always_locked_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "DevToolsActivePort":
            raise PermissionError(13, "Permission denied", str(self))
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", always_locked_read_text)

    now = 100.0

    def advancing_monotonic() -> float:
        nonlocal now
        now += 5.0
        return now

    monkeypatch.setattr(cdp_client.time, "monotonic", advancing_monotonic)

    client = cdp_client.EdgeCDPClient(user_data_dir=tmp_path)
    with pytest.raises(TimeoutError, match="DevToolsActivePort"):
        client.start()

    assert client._closed is True
    fake_edge_proc.terminate.assert_called_once()


def test_close_retries_rmtree_on_permission_error_when_owning_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owned_dir = tmp_path / "owned_edge_profile"
    owned_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cdp_client.tempfile, "mkdtemp", lambda prefix="": str(owned_dir))
    monkeypatch.setattr(cdp_client.time, "sleep", lambda _secs: None)

    orig_rmtree = cdp_client.shutil.rmtree
    rmtree_attempts = 0

    def flaky_rmtree(path: Any, ignore_errors: bool = False, **kwargs: Any) -> None:
        nonlocal rmtree_attempts
        rmtree_attempts += 1
        if rmtree_attempts <= 2:
            raise PermissionError(13, "Access is denied", str(path))
        orig_rmtree(path, ignore_errors=ignore_errors, **kwargs)

    monkeypatch.setattr(cdp_client.shutil, "rmtree", flaky_rmtree)

    client = cdp_client.EdgeCDPClient()
    assert client._owns_user_data_dir is True
    client.close()

    assert rmtree_attempts == 3
    assert client._closed is True
    assert not owned_dir.exists()
