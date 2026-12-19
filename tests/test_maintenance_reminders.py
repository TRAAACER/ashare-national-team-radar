"""定期维护提醒规则、Win11 桌面弹窗 Outbox 去重与 /api/maintenance 接口测试."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.alert_dialog import _render_alert_html, _theme_for_verdict
from src.db import Database
from src.maintenance import (
    RUNBOOK_REL_PATH,
    build_upcoming_maintenance_schedule,
    evaluate_maintenance_tasks,
    format_maintenance_popup_message,
)
from src.server import create_app
from src.sync_service import BEIJING_TZ, SyncService


def test_maintenance_windows_and_auto_clear() -> None:
    holidays_meta = {
        "verified_years": [2020, 2021, 2022, 2023, 2024, 2025, 2026],
        "provisional_years": [2027],
    }

    # 1. 2026-12-15 不在任何维护窗口，零误报
    tasks_1215 = evaluate_maintenance_tasks(
        now_bj=datetime(2026, 12, 15, 9, 30, tzinfo=BEIJING_TZ),
        holidays_meta=holidays_meta,
    )
    assert tasks_1215 == []

    # 2. 2026-12-20 进入 2027 休市日历校对窗口
    tasks_1220 = evaluate_maintenance_tasks(
        now_bj=datetime(2026, 12, 20, 22, 30, tzinfo=BEIJING_TZ),
        holidays_meta=holidays_meta,
    )
    assert [t["cycle_id"] for t in tasks_1220] == ["holiday_calendar:2027"]
    assert tasks_1220[0]["runbook_path"] == RUNBOOK_REL_PATH
    assert "任务 A" in tasks_1220[0]["agent_prompt"]

    # 一旦 2027 移入 verified_years，自动消警
    holidays_meta_verified = {
        "verified_years": [2020, 2021, 2022, 2023, 2024, 2025, 2026, 2027],
        "provisional_years": [2028],
    }
    assert (
        evaluate_maintenance_tasks(
            now_bj=datetime(2026, 12, 25, 10, 0, tzinfo=BEIJING_TZ),
            holidays_meta=holidays_meta_verified,
        )
        == []
    )

    # 3. 2027-04-05 触发 2026 年报半年度体检；标记完成后消失
    tasks_apr = evaluate_maintenance_tasks(
        now_bj=datetime(2027, 4, 5, 22, 30, tzinfo=BEIJING_TZ),
        holidays_meta=holidays_meta_verified,
    )
    assert [t["cycle_id"] for t in tasks_apr] == ["semiannual_review:2027-annual"]
    assert "2026 年报" in tasks_apr[0]["title"]
    assert (
        evaluate_maintenance_tasks(
            now_bj=datetime(2027, 4, 5, 22, 30, tzinfo=BEIJING_TZ),
            holidays_meta=holidays_meta_verified,
            completed_cycles={"semiannual_review:2027-annual": {"completed_at": "2027-04-06T10:00:00+08:00"}},
        )
        == []
    )

    # 4. 2027-09-03 触发 2027 中报半年度体检
    tasks_sep = evaluate_maintenance_tasks(
        now_bj=datetime(2027, 9, 3, 22, 30, tzinfo=BEIJING_TZ),
        holidays_meta=holidays_meta_verified,
    )
    assert [t["cycle_id"] for t in tasks_sep] == ["semiannual_review:2027-interim"]
    assert "2027 中报" in tasks_sep[0]["title"]

    # 5. 未来 12 个月预告按时间升序返回 2026-12-20 / 2027-04-01 / 2027-09-01 等节点
    upcoming = build_upcoming_maintenance_schedule(
        now_bj=datetime(2026, 12, 15, 9, 30, tzinfo=BEIJING_TZ),
        holidays_meta=holidays_meta,
    )
    assert upcoming[0]["cycle_id"] == "holiday_calendar:2027"
    assert upcoming[0]["next_date"] == "2026-12-20"
    assert any(u["cycle_id"] == "semiannual_review:2027-annual" for u in upcoming)
    assert any(u["cycle_id"] == "semiannual_review:2027-interim" for u in upcoming)


def test_non_integer_split_maintenance_detection() -> None:
    holidays_meta = {"verified_years": [2026, 2027], "provisional_years": []}
    rows = [
        # 普通 2:1 拆合不触发
        {"code": "510300", "trade_date": "2027-02-10", "split_factor": 2.0001, "flow_status": "split_adjusted"},
        # 已登记 official_split_factors 不触发
        {"code": "510310", "trade_date": "2027-02-12", "split_factor": 0.49977589, "flow_status": "split_adjusted"},
        # 未登记的非整数合并 -> 触发
        {"code": "510500", "trade_date": "2027-02-15", "split_factor": 0.487654, "flow_status": "split_adjusted"},
        # 超过 30 天的旧记录不触发
        {"code": "159919", "trade_date": "2026-11-01", "split_factor": 0.481234, "flow_status": "split_adjusted"},
    ]
    wl_cfg = {
        "official_split_factors": [
            {"code": "510310", "trade_date": "2027-02-12", "factor": 0.49977589, "published_at": "2027-02-05"}
        ]
    }
    tasks = evaluate_maintenance_tasks(
        now_bj=datetime(2027, 2, 20, 22, 30, tzinfo=BEIJING_TZ),
        holidays_meta=holidays_meta,
        watchlist_cfg=wl_cfg,
        recent_split_rows=rows,
    )
    assert [t["cycle_id"] for t in tasks] == ["non_integer_split:510500:2027-02-15"]


def test_maintenance_popup_dispatch_dedup_and_api(tmp_path: Path) -> None:
    db = Database(tmp_path / "maint_test.db")
    db.update_settings({"notify_win_toast": True, "notify_maintenance_reminders": True})
    svc = SyncService(db)
    app = create_app(db, svc)
    client = TestClient(app)

    # 2026-12-15 零待办、不弹窗
    r0 = client.get("/api/maintenance?as_of=2026-12-15T10:00:00%2B08:00")
    assert r0.status_code == 200
    assert r0.json()["due_count"] == 0
    assert r0.json()["runbook_path"] == RUNBOOK_REL_PATH

    # 2027 已转正移入 verified_years：整个 2026-12-20 ~ 2027-01-31 窗口自动消警（无需手工标记完成）
    for as_of_qs in (
        "2026-12-20T00:00:00%2B08:00",
        "2026-12-22T10:00:00%2B08:00",
        "2027-01-15T10:00:00%2B08:00",
        "2027-01-31T23:59:59%2B08:00",
    ):
        r_cleared = client.get(f"/api/maintenance?as_of={as_of_qs}")
        assert r_cleared.status_code == 200
        body_cleared = r_cleared.json()
        assert body_cleared["due_count"] == 0
        assert body_cleared["due_tasks"] == []
        assert body_cleared["completed_cycles"] == {}
        upcoming_ids = [u["cycle_id"] for u in body_cleared["upcoming_schedule"]]
        assert "holiday_calendar:2027" not in upcoming_ids
        if as_of_qs.startswith(("2026-12-22", "2027-01-")):
            assert "holiday_calendar:2028" in upcoming_ids

    # 2027-12-22 命中 2028 暂定休市日历维护窗口，首次派发弹窗 1 次，再次调用因 Outbox 去重不再弹出
    sent_calls: list[dict] = []

    def _fake_dispatch(settings, title, body, launch_url="", extra=None, channels=None):
        sent_calls.append({"title": title, "body": body, "extra": extra, "channels": channels})
        return {ch: (True, "ok") for ch in (channels or [])}

    settings = db.get_settings()
    with patch("src.sync_service.dispatch_notification", side_effect=_fake_dispatch):
        rem_cleared = svc._dispatch_maintenance_reminders(
            settings, datetime(2026, 12, 22, 22, 30, tzinfo=BEIJING_TZ)
        )
    assert rem_cleared == []
    assert sent_calls == []

    dt_due = datetime(2027, 12, 22, 22, 30, tzinfo=BEIJING_TZ)
    with patch("src.sync_service.dispatch_notification", side_effect=_fake_dispatch):
        rem1 = svc._dispatch_maintenance_reminders(settings, dt_due)
        rem2 = svc._dispatch_maintenance_reminders(settings, dt_due)

    assert rem1 == ["holiday_calendar:2028"]
    assert rem2 == []
    assert len(sent_calls) == 1
    assert sent_calls[0]["extra"]["verdict_code"] == "MAINTENANCE_REMINDER"
    assert RUNBOOK_REL_PATH in sent_calls[0]["body"]
    assert "holiday_calendar:2028" in sent_calls[0]["body"]

    # 弹窗 HTML 渲染与主题色验证
    assert _theme_for_verdict("MAINTENANCE_REMINDER")[0] == "#4F46E5"
    html_out = _render_alert_html(
        {
            "title": sent_calls[0]["title"],
            "body": sent_calls[0]["body"],
            "verdict_code": "MAINTENANCE_REMINDER",
            "verdict_label": "定期维护提醒",
            "trade_date": "2027-12-22",
        }
    )
    assert "定期维护提醒" in html_out
    assert RUNBOOK_REL_PATH in html_out

    # API 标记某半年度周期完成后自动清零，且不再弹窗
    r_apr_before = client.get("/api/maintenance?as_of=2027-04-02T10:00:00%2B08:00").json()
    assert [t["cycle_id"] for t in r_apr_before["due_tasks"]] == ["semiannual_review:2027-annual"]

    r_done = client.post(
        "/api/maintenance/complete",
        json={"cycle_id": "semiannual_review:2027-annual", "note": "unit test done"},
    )
    assert r_done.status_code == 200
    r_apr_after = client.get("/api/maintenance?as_of=2027-04-02T10:00:00%2B08:00").json()
    assert r_apr_after["due_count"] == 0

    # 关闭开关时不弹窗
    db.update_settings({"notify_maintenance_reminders": False})
    with patch("src.sync_service.dispatch_notification", side_effect=_fake_dispatch):
        rem_off = svc._dispatch_maintenance_reminders(
            db.get_settings(), datetime(2027, 9, 2, 22, 30, tzinfo=BEIJING_TZ)
        )
    assert rem_off == []

    # 多条任务合并格式化检查
    title_multi, body_multi = format_maintenance_popup_message(
        [
            {"title": "任务1", "summary": "说明1", "agent_prompt": "指令1"},
            {"title": "任务2", "summary": "说明2", "agent_prompt": "指令2"},
        ]
    )
    assert "2 项例行维护到期" in title_multi
    assert "指令1" in body_multi and "指令2" in body_multi
