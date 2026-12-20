"""Isolated database, ephemeral Uvicorn server, side-effect stubs, and Edge CDP fixtures for E2E tests."""

from __future__ import annotations

import contextlib
import shutil
import socket
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import MagicMock, patch

import httpx
import pytest
import uvicorn

from src.analyzer import NationalTeamAnalyzer
from src.config import DATA_DIR, ROOT_DIR
from src.db import Database
from src.server import create_app
from src.sync_service import BEIJING_TZ, SyncService, _beijing_now as _orig_beijing_now
from tests.e2e.cdp_client import EdgeCDPClient

FIXTURE_DB_PATH = ROOT_DIR / "tests" / "fixtures" / "backtest_fixture.db"
FULL_HISTORY_DB_PATH = DATA_DIR / "gjdjk.db"
BACKTEST_5Y_DB_PATH = DATA_DIR / "backtest_5y.db"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "e2e: all opaque-box E2E tests under tests/e2e/")
    config.addinivalue_line("markers", "e2e_browser: headless Edge CDP browser E2E tests")
    config.addinivalue_line("markers", "e2e_full_history: E2E tests requiring local data/gjdjk.db")
    config.addinivalue_line("markers", "e2e_m1_gate: assertions validating post-M1 algorithmic improvements (F1-F5)")
    config.addinivalue_line("markers", "e2e_m2_gate: assertions validating post-M2 UI decluttering and copy rubric (F7-F10)")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    e2e_root = str(Path(__file__).resolve().parent)
    for item in items:
        try:
            item_path = str(Path(str(item.fspath)).resolve())
        except Exception:
            item_path = str(item.fspath)
        if item_path.startswith(e2e_root):
            item.add_marker(pytest.mark.e2e)


def _copy_sqlite_ro(src: Path, dst: Path) -> None:
    """Safely copy a SQLite database (including WAL state) using read-only URI mode + .backup()."""
    if not src.exists():
        raise FileNotFoundError(f"Source SQLite DB does not exist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    uri = f"file:{src.resolve().as_posix()}?mode=ro"
    src_conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    dst_conn = sqlite3.connect(str(dst), timeout=30.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()


def _sanitize_copied_settings(db_path: Path) -> None:
    """Clear noisy/external notification & autostart flags on copied DBs so E2E starts cleanly."""
    db = Database(db_path)
    db.update_settings(
        {
            "auto_start_enabled": False,
            "notify_win_toast": False,
            "feishu_enabled": False,
            "feishu_webhook": "",
            "feishu_secret": "",
            "wecom_enabled": False,
            "wecom_webhook": "",
            "personal_wechat_enabled": False,
            "personal_wechat_key": "",
            "custom_webhook_enabled": False,
            "custom_webhook_url": "",
        }
    )


@pytest.fixture(scope="session", autouse=True)
def _db_integrity_guard() -> Iterator[None]:
    """Assert source DBs and DATA_DIR/alert_*.json are never mutated during the E2E session."""
    watched = [FIXTURE_DB_PATH, FULL_HISTORY_DB_PATH, BACKTEST_5Y_DB_PATH]
    before_stats: dict[Path, tuple[int, int] | None] = {}
    for p in watched:
        if p.exists():
            st = p.stat()
            before_stats[p] = (st.st_size, st.st_mtime_ns)
        else:
            before_stats[p] = None
    alerts_before = set(DATA_DIR.glob("alert_*.json")) if DATA_DIR.exists() else set()

    yield

    for p, prev in before_stats.items():
        if prev is None:
            continue
        assert p.exists(), f"Watched source DB disappeared: {p}"
        st = p.stat()
        now = (st.st_size, st.st_mtime_ns)
        assert now == prev, f"Source DB mutated during E2E run! {p}: before={prev}, after={now}"

    alerts_after = set(DATA_DIR.glob("alert_*.json")) if DATA_DIR.exists() else set()
    new_alerts = alerts_after - alerts_before
    assert not new_alerts, f"Unexpected alert_*.json written to DATA_DIR during E2E: {new_alerts}"


@contextlib.contextmanager
def _side_effect_stubs(db: Database) -> Iterator[dict[str, Any]]:
    """Patch all OS, GUI, webhook, and outbound market/holdings fetchers for deterministic offline E2E."""
    mocks: dict[str, Any] = {
        "autostart_calls": [],
        "win_toasts": [],
        "alert_dialogs": [],
        "webhook_posts": [],
        "dispatched_notifications": [],
        "fetcher_calls": [],
    }

    def fake_get_autostart_info() -> dict[str, Any]:
        return {
            "enabled": False,
            "schedule_time": "22:30",
            "mode": "none",
            "next_run": None,
            "task_name": "GJDJK_DailyCheck",
        }

    def fake_set_autostart(enabled: bool, schedule_time: str = "22:30") -> tuple[bool, str]:
        mocks["autostart_calls"].append({"enabled": enabled, "schedule_time": schedule_time})
        return True, f"mocked autostart (enabled={enabled}, time={schedule_time})"

    def fake_win_toast(title: str, body: str, launch_url: str = "", extra: dict[str, Any] | None = None) -> tuple[bool, str]:
        mocks["win_toasts"].append({"title": title, "body": body, "launch_url": launch_url, "extra": extra})
        return True, "mocked win_toast"

    def fake_alert_dialog(*args: Any, **kwargs: Any) -> tuple[bool, str]:
        mocks["alert_dialogs"].append({"args": args, "kwargs": kwargs})
        return True, "mocked alert_dialog"

    def fake_requests_post(url: str, *args: Any, **kwargs: Any) -> MagicMock:
        mocks["webhook_posts"].append({"url": url, "json": kwargs.get("json"), "data": kwargs.get("data")})
        resp = MagicMock()
        resp.status_code = 200
        resp.text = '{"code": 0, "errcode": 0}'
        resp.json.return_value = {"code": 0, "errcode": 0}
        resp.iter_content.side_effect = lambda **kw: iter([resp.text.encode("utf-8")])
        return resp

    def fake_dispatch_notification(
        settings: dict[str, Any],
        title: str,
        body: str,
        *,
        launch_url: str = "",
        extra: dict[str, Any] | None = None,
        channels: list[str] | None = None,
    ) -> dict[str, tuple[bool, str]]:
        target = channels or ["win_toast"]
        mocks["dispatched_notifications"].append({"title": title, "body": body, "channels": target, "extra": extra})
        return {ch: (True, "mocked dispatch") for ch in target}

    def fake_fetch_benchmark_daily(code: str, name: str, market: str, days: int = 320) -> list[dict[str, Any]]:
        mocks["fetcher_calls"].append(("fetch_benchmark_daily", code))
        rows = db.get_all_benchmarks(code, limit=1)
        if rows:
            return rows
        return []

    def _empty_list(fn_name: str):
        def _fn(*args: Any, **kwargs: Any) -> list[Any]:
            mocks["fetcher_calls"].append((fn_name,))
            return []
        return _fn

    def fake_jjgg(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], list[Any]]:
        mocks["fetcher_calls"].append(("fetch_all_etf_jjgg_metadata",))
        return {}, []

    # Pin wall-clock Beijing time to the frozen DB's latest trade date so static fixtures
    # never trip DATA_STALE_WARNING on future CI runs after the fixture ages >= 3 weekdays.
    pinned_dt: datetime | None = None
    recent_logs = db.get_daily_logs(limit=1)
    if recent_logs:
        td_str = str(recent_logs[0].get("trade_date") or "")[:10]
        try:
            pinned_dt = datetime.strptime(td_str, "%Y-%m-%d").replace(hour=22, minute=30, tzinfo=BEIJING_TZ)
        except Exception:
            pinned_dt = None

    def fake_beijing_now(now: datetime | None = None) -> datetime:
        if now is not None:
            return _orig_beijing_now(now)
        if pinned_dt is not None:
            return pinned_dt
        return _orig_beijing_now(None)

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch("src.sync_service._beijing_now", side_effect=fake_beijing_now))
        stack.enter_context(patch("src.server.get_autostart_info", side_effect=fake_get_autostart_info))
        stack.enter_context(patch("src.server.set_autostart", side_effect=fake_set_autostart))
        stack.enter_context(patch("src.notifier._send_win_toast", side_effect=fake_win_toast))
        stack.enter_context(patch("src.alert_dialog.show_large_alert_dialog", side_effect=fake_alert_dialog))
        stack.enter_context(patch("src.notifier.requests.post", side_effect=fake_requests_post))
        stack.enter_context(patch("src.sync_service.dispatch_notification", side_effect=fake_dispatch_notification))
        stack.enter_context(patch("src.sync_service.fetch_benchmark_daily", side_effect=fake_fetch_benchmark_daily))
        for fname in (
            "fetch_all_etf_daily",
            "fetch_all_etf_nav",
            "fetch_all_tail_metrics",
            "fetch_sse_shares_for_dates",
            "fetch_szse_shares_range",
            "fetch_szse_latest_snapshot",
            "fetch_all_etf_top_holders",
            "fetch_all_etf_holder_structure",
            "fetch_all_etf_gross_flows",
            "fetch_northbound_quarterly_events",
            "fetch_cninfo_announcements",
            "fetch_csrc_events",
            "fetch_crhc_events",
            "fetch_cct_events",
        ):
            stack.enter_context(patch(f"src.sync_service.{fname}", side_effect=_empty_list(fname)))
        stack.enter_context(patch("src.sync_service.fetch_all_etf_jjgg_metadata", side_effect=fake_jjgg))
        yield mocks


@contextlib.contextmanager
def _ephemeral_server(db_path: Path) -> Iterator[dict[str, Any]]:
    """Start an ephemeral FastAPI/Uvicorn server bound to 127.0.0.1:0 with side-effect stubs."""
    db = Database(db_path)
    svc = SyncService(db)
    app = create_app(db, svc)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        port = sock.getsockname()[1]

        uv_config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            log_config=None,
            access_log=False,
        )
        uv_server = uvicorn.Server(uv_config)
        thread = threading.Thread(target=uv_server.run, kwargs={"sockets": [sock]}, daemon=True)

        with _side_effect_stubs(db) as mocks:
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                deadline = time.monotonic() + 10.0
                ready = False
                while time.monotonic() < deadline:
                    try:
                        r = httpx.get(f"{base_url}/api/status", timeout=1.0)
                        if r.status_code == 200 and r.json().get("app_id") == "GJDJK":
                            ready = True
                            break
                    except Exception:
                        pass
                    time.sleep(0.05)
                if not ready:
                    raise RuntimeError(f"Ephemeral Uvicorn server failed to start on {base_url}")

                yield {
                    "base_url": base_url,
                    "port": port,
                    "db": db,
                    "db_path": db_path,
                    "sync_service": svc,
                    "mocks": mocks,
                }
            finally:
                svc.request_stop()
                uv_server.should_exit = True
                svc.wait_idle(timeout=3.0)
                thread.join(timeout=3.0)
    finally:
        try:
            sock.close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def e2e_base_fixture_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Module-scoped recomputed copy of tests/fixtures/backtest_fixture.db."""
    work_dir = tmp_path_factory.mktemp("e2e_base_fix")
    db_path = work_dir / "fixture_recomputed.db"
    _copy_sqlite_ro(FIXTURE_DB_PATH, db_path)
    db = Database(db_path)
    n_logs = NationalTeamAnalyzer(db).recompute_all()
    assert n_logs >= 35
    _sanitize_copied_settings(db_path)
    return db_path


@pytest.fixture(scope="module")
def e2e_readonly_server(e2e_base_fixture_db: Path) -> Iterator[dict[str, Any]]:
    """Module-scoped live Uvicorn server over recomputed backtest_fixture.db (for read-only tests)."""
    with _ephemeral_server(e2e_base_fixture_db) as srv:
        yield srv


@pytest.fixture(scope="function")
def e2e_mutating_server(e2e_base_fixture_db: Path, tmp_path: Path) -> Iterator[dict[str, Any]]:
    """Function-scoped isolated copy of pre-recomputed fixture DB for mutating workflows."""
    db_path = tmp_path / "mutating_fixture.db"
    _copy_sqlite_ro(e2e_base_fixture_db, db_path)
    with _ephemeral_server(db_path) as srv:
        yield srv


@pytest.fixture(scope="function")
def e2e_empty_server(tmp_path: Path) -> Iterator[dict[str, Any]]:
    """Function-scoped live Uvicorn server over a brand-new empty schema DB."""
    db_path = tmp_path / "empty_gjdjk.db"
    Database(db_path)
    with _ephemeral_server(db_path) as srv:
        yield srv


@pytest.fixture(scope="module")
def e2e_full_history_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Optional module-scoped read-only backup of data/gjdjk.db (skipped only if absent)."""
    if not FULL_HISTORY_DB_PATH.exists():
        pytest.skip(f"Optional full history DB not present: {FULL_HISTORY_DB_PATH}")
    work_dir = tmp_path_factory.mktemp("e2e_full_hist")
    db_path = work_dir / "gjdjk_copy.db"
    _copy_sqlite_ro(FULL_HISTORY_DB_PATH, db_path)
    _sanitize_copied_settings(db_path)
    return db_path


@pytest.fixture(scope="module")
def e2e_full_history_server(e2e_full_history_db: Path) -> Iterator[dict[str, Any]]:
    """Optional module-scoped live server over snapshot copy of data/gjdjk.db."""
    with _ephemeral_server(e2e_full_history_db) as srv:
        yield srv


@pytest.fixture(scope="module")
def e2e_full_history_recomputed_db(
    e2e_full_history_db: Path, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """Optional module-scoped copy of data/gjdjk.db recomputed with active NationalTeamAnalyzer."""
    work_dir = tmp_path_factory.mktemp("e2e_full_recomp")
    db_path = work_dir / "gjdjk_recomputed.db"
    _copy_sqlite_ro(e2e_full_history_db, db_path)
    db = Database(db_path)
    n_logs = NationalTeamAnalyzer(db).recompute_all()
    assert n_logs >= 1000
    return db_path


@pytest.fixture(scope="module")
def e2e_full_history_recomputed_server(
    e2e_full_history_recomputed_db: Path,
) -> Iterator[dict[str, Any]]:
    """Optional module-scoped live server over recomputed full history data/gjdjk.db."""
    with _ephemeral_server(e2e_full_history_recomputed_db) as srv:
        yield srv


@pytest.fixture(scope="module")
def _e2e_edge_session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[EdgeCDPClient]:
    user_data_dir = tmp_path_factory.mktemp("edge_cdp_profile")
    client = EdgeCDPClient(user_data_dir=user_data_dir)
    try:
        client.start()
        yield client
    finally:
        client.close()


@pytest.fixture(scope="function")
def e2e_browser(_e2e_edge_session: EdgeCDPClient) -> Iterator[EdgeCDPClient]:
    """Per-test clean page & error collector backed by module-scoped headless Edge."""
    _e2e_edge_session.reset_page()
    yield _e2e_edge_session
    _e2e_edge_session.reset_page()
