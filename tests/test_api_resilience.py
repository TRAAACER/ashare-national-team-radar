"""本机请求边界、同一读取版本、回看、导出及 Windows 设置失败路径。"""

import csv
import io
import os
import sqlite3
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src import config
from src.api_http import MAX_BODY_BYTES
from src.db import Database
from src.server import create_app
from src.sync_service import SyncService


@pytest.fixture
def api(tmp_path):
    db = Database(tmp_path / "api.db")
    service = SyncService(db)
    with TestClient(create_app(db, service)) as client:
        yield db, service, client


def test_poll_does_not_launch_windows_tasks_or_return_run_details(api):
    _, service, client = api
    with patch("src.server.get_autostart_info") as tasks:
        info = client.get("/api/status?brief=true").json()
        tasks.assert_not_called()
    assert "recent_runs" not in info and "autostart_info" not in info
    assert info["server_pid"] == os.getpid() and info["app_id"] == "GJDJK"
    assert info["is_running"] == service.state["is_running"]
    assert {"health", "last_run_at", "progress", "total_logs", "latest_trade_date"} <= info.keys()


def test_security_headers_and_bounded_json(api):
    db, _, client = api
    page = client.get("/")
    assert "script-src 'self';" in page.headers["content-security-policy"]
    assert page.headers["cross-origin-resource-policy"] == "same-origin"
    endpoint = "/api/settings"
    original = db.get_settings()
    assert client.put(endpoint, content=b" " * (MAX_BODY_BYTES + 1)).status_code == 413
    chunks = iter([b'{"server_port":20000}', b" " * MAX_BODY_BYTES])
    assert client.put(endpoint, content=chunks).status_code == 413
    assert client.put(endpoint, data={"server_port": 2020}).status_code == 415
    forged = [("origin", "http://testserver"), ("origin", "https://example.invalid")]
    assert client.put(endpoint, headers=forged, json={"server_port": 2020}).status_code == 403
    assert client.put(endpoint, json={"auto_schedule_time": "1１:30"}).status_code == 422
    assert db.get_settings() == original


def test_failures_are_json_without_raw_exception_text(api, caplog):
    db, _, client = api
    with patch.object(db, "get_settings", side_effect=sqlite3.OperationalError("database is locked")):
        r = client.get("/api/settings")
    assert r.status_code == 503 and r.headers["retry-after"] == "1"
    with patch.object(db, "get_settings", side_effect=ValueError("unpublished_test_token")):
        r = client.get("/api/settings")
    assert r.status_code == 500 and r.json()["detail"] and r.headers["cache-control"] == "no-store"
    assert "unpublished_test_token" not in r.text + caplog.text


def test_querying_task_failure_does_not_disable_it(api):
    db, _, client = api
    db.update_settings({"auto_start_enabled": True, "auto_schedule_time": "22:01"})
    unavailable = {"mode": "unavailable", "enabled": False, "error": "读取状态失败"}
    with patch("src.server.get_autostart_info", return_value=unavailable), patch("src.server.set_autostart") as set_task:
        incoming = {"auto_start_enabled": False, "auto_schedule_time": "22:02", "backfill_days": 80}
        result = client.put("/api/settings", json=incoming).json()
        assert result["autostart_message"]
        assert client.get("/api/settings").json()["auto_start_enabled"]
        set_task.assert_not_called()
    saved = db.get_settings()
    assert saved["auto_start_enabled"] and saved["auto_schedule_time"] == "22:01"
    assert saved["backfill_days"] == 80


def test_manual_delta_at_one_tenth_triggers_recompute(api):
    db, service, client = api
    db.update_settings({"auto_calibrate_thresholds": False, "alert_flow_yi": 150.0})
    with patch.object(service, "recompute_with_lock", return_value={"status": "ok"}) as recompute:
        assert client.put("/api/settings", json={"alert_flow_yi": 150.1}).status_code == 200
        recompute.assert_called_once_with(settings_patch={"alert_flow_yi": 150.1})


def test_log_page_stays_on_count_snapshot_while_writer_commits(api):
    db, _, client = api
    insert = "INSERT INTO daily_logs(trade_date,data_stage) VALUES (?, 'VERIFIED')"
    with db.connect() as conn:
        conn.execute(insert, ("2026-12-14",))
    original = Database.count_daily_logs

    def interleave(view, **filters):
        count = original(view, **filters)
        with db.connect() as other:
            other.execute(insert, ("2026-12-15",))
        return count

    with patch.object(Database, "count_daily_logs", interleave):
        page = client.get("/api/logs").json()
    assert page["total"] == len(page["items"]) == 1
    assert page["items"][0]["trade_date"] == "2026-12-14"
    assert db.count_daily_logs() == 2


def test_announcements_filter_revisions_before_limit_and_dashboard(api):
    db, _, client = api
    with db.connect() as conn:
        conn.executemany(
            """INSERT INTO announcements(ann_id, publish_date, first_seen_at, last_revised_at)
               VALUES (?, ?, ?, ?)""",
            [
                ("older", "2026-12-14", None, None),
                ("unproven", "2026-12-15", None, None),
                ("later", "2026-12-15", "2026-12-17T10:00:00+08:00", None),
                ("edited", "2026-12-16", "2026-12-16T09:00:00+08:00", "2026-12-17T10:00:00+08:00"),
            ],
        )
    clock = {"as_of": "2026-12-17T01:00:00Z"}
    rows = client.get("/api/announcements", params={**clock, "limit": 1}).json()["items"]
    assert [r["ann_id"] for r in rows] == ["older"]
    assert client.get("/api/dashboard", params=clock).json()["recent_announcements"] == rows
    assert client.get("/api/announcements", params={"as_of": "2026-12-17x22:00"}).status_code == 400


def test_export_is_complete_and_escapes_non_note_fields(api):
    db, _, client = api
    first_day = date(2018, 1, 1)
    with db.connect() as conn:
        conn.executemany(
            """INSERT INTO daily_logs(trade_date, data_stage, verdict_label, rotation_desc,
                                       total_net_flow_yi, nt_confidence)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [((first_day + timedelta(days=i)).isoformat(), "VERIFIED", "正常", "", -10, 9)
             for i in range(2002)],
        )
        conn.execute(
            "UPDATE daily_logs SET data_stage=?, verdict_label=?, rotation_desc=?, nt_confidence=? WHERE trade_date=?",
            ("\u200b=1+2", "<i>标题</i>", "[链接](bad)\n## fake", "@cmd", first_day.isoformat()),
        )
    r = client.get("/api/logs/export?fmt=csv")
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert len(rows) == 2002 and rows[-1]["数据核实状态"].startswith("'")
    assert rows[-1]["信号强度"] == "'@cmd"
    assert float(rows[-1]["全池净申赎(亿元)"]) == -10
    md = client.get("/api/logs/export?fmt=markdown").text
    assert "导出条数：2002 条" in md
    assert "<i>" not in md and "[链接]" not in md and "\n## fake" not in md
    assert client.get("/api/logs/export?fmt=xlsx").status_code == 422


def test_watchlist_reloads_by_content_and_preserves_private_copies(tmp_path, monkeypatch):
    path = tmp_path / "watchlist.yaml"
    monkeypatch.setattr(config, "_EXTERNAL_CONFIG", path)
    path.write_text("etfs: [{code: '001', name: first}]", encoding="utf-8")
    original = path.stat()
    cfg = config.load_watchlist()
    cfg["etfs"][0]["name"] = "mutation"
    assert config.load_watchlist()["etfs"][0]["name"] == "first"
    path.write_text("etfs: [{code: '002', name: other}]", encoding="utf-8")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert set(config.get_etf_map()) == {"002"}
    assert set(config.get_etf_map(cfg)) == {"001"}
