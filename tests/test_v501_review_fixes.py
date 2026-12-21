"""v5.0.1 独立复核边界回归测试：覆盖 6 项核心边界修复 + 3 项工程加固（全离网、临时库、零外部副作用）。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from scripts.parse_quarterly_reports_pdf import build_feeder_events_from_rows
from src import autostart, server, sync_service
from src.db import Database
from src.disclosure_checks import nominee_shares
from src.fetchers import northbound as nb
from src.northbound_sync import complete, merge_batch
from src.sidecar_evidence import compute_reduction_bound_post_review
from src.sync_runtime import SyncInterrupted
from src.sync_service import BEIJING_TZ, SyncService
from tests.test_disclosure_guard import _event as _feeder_event, _post as _feeder_post, _raw as _feeder_raw


# ---------------------------------------------------------------------------
# 1. 北向首次即冲突持久化（重启后单源不得解除冲突，仅双源一致可解除）
# ---------------------------------------------------------------------------


def test_first_conflict_requires_dual_confirmation_after_restart(tmp_path: Path) -> None:
    code, quarter = "510300", "2026-09-30"
    pool = [{"code": code, "exchange": "SH"}]
    start = datetime(2026, 12, 20, 12, tzinfo=BEIJING_TZ)
    path = tmp_path / "northbound.db"

    def sync_and_read(hours: int, sse: int, hkex: dict[str, int]) -> int | None:
        service = SyncService(Database(path))
        with (
            patch.object(nb, "fetch_sse_northbound_holdings", return_value={code: sse}),
            patch.object(nb, "fetch_hkex_northbound_holdings", return_value=(quarter, hkex)),
        ):
            service._sync_northbound_quarterly(pool, now=start + timedelta(hours=hours))
        rows = service.db.get_aux_events(
            "NORTHBOUND_QUARTERLY", since_date=quarter, until_date=quarter
        )
        assert len(rows) <= 1
        return nominee_shares(rows[0]["payload"], code, quarter) if rows else None

    observed = [
        sync_and_read(0, 100, {code: 200}),
        sync_and_read(4, 100, {}),
        sync_and_read(8, 300, {code: 300}),
    ]
    assert observed == [None, None, 300]


# ---------------------------------------------------------------------------
# 2. 未核定披露日季度跨日补齐双源、真实更正、冲突恢复与官方日历补齐 + 纯标签不刷伪修订
# ---------------------------------------------------------------------------


_NB_CODE = "510300"
_NB_QUARTER = "2026-12-31"


def _northbound_coverage(
    rows: list[dict], *, asof_iso: str = "2027-01-26T16:00:00+08:00", pub: str = "2027-01-25",
) -> int:
    days = [
        "2025-12-31", "2026-06-30", _NB_QUARTER, "2027-01-10", "2027-01-11", "2027-01-12",
        "2027-01-13", "2027-01-25", "2027-01-26",
    ]
    daily = []
    for day in days:
        row = dict(code=_NB_CODE, trade_date=day, close=4, nav=4, total_shares=40e8,
                   share_source="sse", split_factor=1, flow_status="ok", fhsp="")
        if day >= "2026-12-15":
            row.update(shares_first_seen_at=day + "T18:00+08:00", nav_first_seen_at=day + "T18:00+08:00")
        daily.append(row)

    report = dict(code=_NB_CODE, published_at=pub, first_seen_at=pub + "T10:00+08:00")
    result = compute_reduction_bound_post_review(
        etf_daily_rows=daily,
        holdings_raw_rows=[dict(
            code=_NB_CODE, report_date=days[0], published_at="2026-03-31",
            pub_date_source="jjgg_exact", entity_tier="A_HUIJIN",
            holder_name="中央汇金投资有限责任公司", hold_shares=80e8,
        )],
        gross_flows_rows=[dict(report, report_date=_NB_QUARTER, end_shares_yi=40)],
        report_pub_events=[dict(report, event_date=_NB_QUARTER, payload={"report_kind": "quarter"})],
        trading_calendar=days,
        etf_meta={_NB_CODE: {"listed_date": "2012-05-28", "feeder_verified": True}},
        holder_structure_rows=[], feeder_quarterly_rows=[], northbound_rows=rows,
        asof=datetime.fromisoformat(asof_iso),
    )
    return result[0]["northbound_covered_etfs"]


def test_next_day_dual_confirmation_keeps_northbound_eligible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(tmp_path / "northbound.db")
    monkeypatch.delitem(nb._CONNECT_PUBLICATIONS, _NB_QUARTER, raising=False)
    etfs = [{"code": _NB_CODE}]
    amount = {_NB_CODE: 100_000_000}
    dates = ("2027-01-11", "2027-01-12", "2027-01-13")
    snapshots = []
    for index, day in enumerate(dates):
        now = day + "T11:00:00+08:00"
        with (
            patch.object(nb, "fetch_sse_northbound_holdings", return_value=amount),
            patch.object(nb, "fetch_hkex_northbound_holdings", return_value=(_NB_QUARTER, amount if index else {})),
            patch.object(nb, "datetime") as clock,
            patch("src.db._now_bj_iso", return_value=now),
        ):
            clock.now.return_value = datetime.fromisoformat(now)
            batch = nb.fetch_northbound_quarterly_events(etfs, _NB_QUARTER)
            edits = merge_batch(db.get_aux_events("NORTHBOUND_QUARTERLY"), batch, _NB_QUARTER)
            db.upsert_aux_events(edits)

        rows = db.get_aux_events("NORTHBOUND_QUARTERLY")
        assert len(rows) == 1
        assert rows[0]["first_seen_at"] == "2027-01-11T11:00:00+08:00"
        snapshots.append((complete(rows, etfs), _northbound_coverage(rows)))

    assert snapshots == [(False, 1), (True, 1), (True, 1)]
    # 第二来源 1 月 12 日 11:00 才到达，严禁倒填至到达之前的时间截断视图
    rows = db.get_aux_events("NORTHBOUND_QUARTERLY")
    assert rows[0]["last_revised_at"] == "2027-01-12T11:00:00+08:00"
    assert _northbound_coverage(rows, asof_iso="2027-01-12T10:59:59+08:00", pub="2027-01-10") == 0
    assert _northbound_coverage(rows, asof_iso="2027-01-13T16:00:00+08:00", pub="2027-01-10") == 1


def test_unverified_quarter_correction_conflict_recovery_and_calendar_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "nb_edges.db")
    monkeypatch.delitem(nb._CONNECT_PUBLICATIONS, _NB_QUARTER, raising=False)
    etfs = [{"code": _NB_CODE}]

    def step(day: str, sse: dict[str, int], hkex: dict[str, int]) -> list[dict]:
        now = day + "T11:00:00+08:00"
        with (
            patch.object(nb, "fetch_sse_northbound_holdings", return_value=sse),
            patch.object(nb, "fetch_hkex_northbound_holdings", return_value=(_NB_QUARTER, hkex)),
            patch.object(nb, "datetime") as clock,
            patch("src.db._now_bj_iso", return_value=now),
        ):
            clock.now.return_value = datetime.fromisoformat(now)
            batch = nb.fetch_northbound_quarterly_events(etfs, _NB_QUARTER)
            edits = merge_batch(db.get_aux_events("NORTHBOUND_QUARTERLY"), batch, _NB_QUARTER)
            if edits:
                db.upsert_aux_events(edits)
        return db.get_aux_events("NORTHBOUND_QUARTERLY")

    # Day 1: 首次即冲突 -> 不可计入
    r1 = step("2027-01-11", {_NB_CODE: 100_000_000}, {_NB_CODE: 200_000_000})
    assert _northbound_coverage(r1) == 0 and not complete(r1, etfs)
    # Day 2: 单源返回 -> 仍不可解除冲突
    r2 = step("2027-01-12", {_NB_CODE: 100_000_000}, {})
    assert _northbound_coverage(r2) == 0 and not complete(r2, etfs)
    # Day 3: 双源一致更正为 120M -> 冲突解除且披露后有效
    r3 = step("2027-01-13", {_NB_CODE: 120_000_000}, {_NB_CODE: 120_000_000})
    assert complete(r3, etfs) and _northbound_coverage(r3) == 1
    assert r3[0]["payload"]["shares"] == 120_000_000

    # 后续官方日历核实补录（published_at='2027-01-08'）-> 平滑升级且保持资格
    monkeypatch.setitem(nb._CONNECT_PUBLICATIONS, _NB_QUARTER, "2027-01-08")
    r4 = step("2027-01-14", {_NB_CODE: 120_000_000}, {_NB_CODE: 120_000_000})
    assert r4[0]["published_at"] == "2027-01-08"
    assert _northbound_coverage(r4) == 1


def test_cosmetic_published_at_rule_change_triggers_zero_revisions(tmp_path: Path) -> None:
    db = Database(tmp_path / "cosmetic.db")
    legacy = {
        "event_id": "nb_qtr:510300:2026-09-30",
        "event_type": "NORTHBOUND_QUARTERLY",
        "code": "510300",
        "event_date": "2026-09-30",
        "published_at": "2026-10-14",
        "title": "510300 北向季度名义持有",
        "source": "sse_hkex_northbound",
        "payload": {
            "quarter_end": "2026-09-30",
            "shares": 100_000_000,
            "shares_yi": 1.0,
            "nominee": "HKSCC_NOMINEES",
            "sources": ["hkex_sh", "sse"],
            "source_agreement": True,
            "published_at_rule": "t_plus_5_trading_days",
        },
    }
    db.upsert_aux_events([legacy])
    fresh = nb.build_northbound_aux_events("2026-09-30", {"510300": (100_000_000, ["hkex_sh", "sse"])})
    assert fresh[0]["payload"]["published_at_rule"] == "connect_day_5"
    edits = merge_batch(db.get_aux_events("NORTHBOUND_QUARTERLY"), fresh, "2026-09-30")
    assert edits == []
    assert db.get_input_revision_logs(limit=10) == []


# ---------------------------------------------------------------------------
# 3. 联接缺 parse_method / report_end_shares / ratio_check_ok 时严禁放行
# ---------------------------------------------------------------------------


def test_missing_pdf_method_and_total_must_not_tighten() -> None:
    key = "direct_feeder_hk_lb_yi"
    assert _feeder_post([])[key] is None
    assert _feeder_post([_feeder_event()])[key] == 199.96

    raw = _feeder_raw(closing_ratio_pct=50)
    del raw["parse_method"], raw["report_end_shares"]
    events = build_feeder_events_from_rows([raw])

    legacy = _feeder_event()
    payload = dict(legacy["payload"])
    payload["closing_ratio_pct"] = 50
    for field in ("report_end_shares", "ratio_check_ok", "ratio_diff_pct"):
        payload.pop(field, None)
    legacy["payload"] = payload
    assert (len(events), _feeder_post(events)[key], _feeder_post([legacy])[key]) == (0, None, None)


# ---------------------------------------------------------------------------
# 4 & 5. 公告原子入库 + 批次 Outbox（中断不漏发、失败重试不刷屏、部分通道独立重试）
# ---------------------------------------------------------------------------


_ANN_NOW = datetime(2026, 12, 21, 16, tzinfo=BEIJING_TZ)


@pytest.fixture
def ann_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rows = [
        dict(ann_id=str(i), publish_date="2026-12-20", title=f"公告{i}", matched_keyword="汇金")
        for i in range(3)
    ]
    send = Mock(return_value={"wecom": (True, "ok")})
    monkeypatch.setattr(sync_service, "_beijing_now", lambda now=None: _ANN_NOW)
    monkeypatch.setattr(sync_service, "load_policy_events_seed", lambda: [])
    monkeypatch.setattr(sync_service, "fetch_cninfo_announcements", lambda **kw: rows)
    monkeypatch.setattr(SyncService, "_fetch_official_site_events", lambda self: [])
    monkeypatch.setattr(sync_service, "get_enabled_channels", lambda settings: ["wecom"])
    monkeypatch.setattr(sync_service, "dispatch_notification", send)
    return tmp_path / "events.db", send


def test_announcement_delivery_survives_restart(ann_env, monkeypatch: pytest.MonkeyPatch) -> None:
    path, send = ann_env
    svc = SyncService(Database(path))
    upsert = svc.db.upsert_announcements

    def interrupt_after_insert(*args, **kwargs):
        upsert(*args, **kwargs)
        raise SyncInterrupted("公告写入后、发送前退出")

    monkeypatch.setattr(svc.db, "upsert_announcements", interrupt_after_insert)
    with pytest.raises(SyncInterrupted):
        svc._sync_announcements({}, is_initial=False)
    send.assert_not_called()

    restarted = SyncService(Database(path))
    restarted._sync_announcements({}, is_initial=False)
    restarted._retry_failed_announcement_outbox({}, _ANN_NOW)
    send.assert_called_once()
    with restarted.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM announcements WHERE notified=1").fetchone()[0] == 3


def test_announcement_delivery_survives_crash_after_commit_before_send(
    ann_env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, send = ann_env
    svc = SyncService(Database(path))

    def crash_before_send(*args, **kwargs):
        raise SyncInterrupted("事务已提交、网络发送前崩溃")

    monkeypatch.setattr(svc, "_deliver_via_outbox", crash_before_send)
    with pytest.raises(SyncInterrupted):
        svc._sync_announcements({}, is_initial=False)
    send.assert_not_called()

    restarted = SyncService(Database(path))
    restarted._sync_announcements({}, is_initial=False)
    send.assert_not_called()
    assert restarted._retry_failed_announcement_outbox({}, _ANN_NOW) == 1
    assert restarted._retry_failed_announcement_outbox({}, _ANN_NOW) == 0
    send.assert_called_once()
    with restarted.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM announcements WHERE notified=1").fetchone()[0] == 3


def test_failed_announcement_digest_retries_once(ann_env) -> None:
    path, send = ann_env
    svc = SyncService(Database(path))
    send.return_value = {"wecom": (False, "通道临时不可用")}
    svc._sync_announcements({}, is_initial=False)
    send.assert_called_once()
    original = send.call_args.args[1:3]

    send.reset_mock()
    send.return_value = {"wecom": (True, "ok")}
    svc._retry_failed_announcement_outbox({}, _ANN_NOW)
    svc._retry_failed_announcement_outbox({}, _ANN_NOW)
    assert [call.args[1:3] for call in send.call_args_list] == [original]


def test_partial_channel_failure_retries_only_failed_channel_once(
    ann_env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, send = ann_env
    monkeypatch.setattr(sync_service, "get_enabled_channels", lambda settings: ["feishu", "wecom"])
    svc = SyncService(Database(path))
    send.return_value = {"feishu": (True, "ok"), "wecom": (False, "timeout")}
    svc._sync_announcements({}, is_initial=False)
    assert send.call_count == 1
    assert send.call_args.kwargs["channels"] == ["feishu", "wecom"]

    send.reset_mock()
    send.return_value = {"wecom": (True, "ok")}
    assert svc._retry_failed_announcement_outbox({}, _ANN_NOW) == 1
    assert send.call_count == 1
    assert send.call_args.kwargs["channels"] == ["wecom"]
    assert svc._retry_failed_announcement_outbox({}, _ANN_NOW) == 0


def test_announcement_filters_preserve_initial_disabled_old_and_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    send = Mock(return_value={"wecom": (True, "ok")})
    monkeypatch.setattr(sync_service, "_beijing_now", lambda now=None: _ANN_NOW)
    monkeypatch.setattr(sync_service, "get_enabled_channels", lambda settings: ["wecom"])
    monkeypatch.setattr(sync_service, "dispatch_notification", send)
    monkeypatch.setattr(SyncService, "_fetch_official_site_events", lambda self: [])
    monkeypatch.setattr(
        sync_service,
        "load_policy_events_seed",
        lambda: [dict(ann_id="seed:1", publish_date="2026-12-20", title="种子", matched_keyword="汇金", source="official_seed")],
    )
    monkeypatch.setattr(
        sync_service,
        "fetch_cninfo_announcements",
        lambda **kw: [dict(ann_id="old:1", publish_date="2026-10-01", title="旧公告", matched_keyword="汇金")],
    )
    svc = SyncService(Database(tmp_path / "flt.db"))
    svc._sync_announcements({"notify_announcements": True}, is_initial=False)
    svc._retry_failed_announcement_outbox({"notify_announcements": True}, _ANN_NOW)
    send.assert_not_called()

    # 初次回填与关闭开关均不建 Outbox
    monkeypatch.setattr(
        sync_service,
        "fetch_cninfo_announcements",
        lambda **kw: [dict(ann_id="fresh:1", publish_date="2026-12-20", title="新公告", matched_keyword="汇金")],
    )
    svc._sync_announcements({"notify_announcements": False}, is_initial=False)
    svc._retry_failed_announcement_outbox({"notify_announcements": True}, _ANN_NOW)
    send.assert_not_called()


# ---------------------------------------------------------------------------
# 6. 并发标尺设置须按已提交快照判定差异（不向未落盘值返回 200）
# ---------------------------------------------------------------------------


def test_concurrent_scale_write_must_not_ack_uncommitted_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Event

    db = Database(tmp_path / "settings.db")
    svc = SyncService(db)
    db.update_settings({"scale_bs_pct": 0.65})
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO daily_logs(trade_date, data_stage, total_net_flow_yi, meta_json) "
            "VALUES ('2026-12-18', 'VERIFIED', 5, '{}')"
        )
    started, release = Event(), Event()

    def fail_after_second_request(**kwargs):
        started.set()
        assert release.wait(15)
        raise RuntimeError("模拟重算失败")

    monkeypatch.setattr(svc.analyzer, "recompute_all", fail_after_second_request)
    monkeypatch.setattr(server, "get_autostart_info", lambda: {"mode": "unavailable"})
    patch_body = {"scale_bs_pct": 0.70}
    with TestClient(server.create_app(db, svc)) as client, ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.put, "/api/settings", json=patch_body)
        try:
            assert started.wait(5)
            second = client.put("/api/settings", json=patch_body)
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 500
    assert db.get_settings()["scale_bs_pct"] == 0.65
    assert second.status_code == 409


# ---------------------------------------------------------------------------
# Bonus #8: 便携版换目录升级时检测计划任务指向旧目录并触发重绑
# ---------------------------------------------------------------------------


def test_autostart_detects_moved_install_dir_and_rebinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dir_a = tmp_path / "GJDJK_v500"
    dir_b = tmp_path / "GJDJK_v501"
    dir_a.mkdir()
    dir_b.mkdir()
    monkeypatch.setattr(autostart, "ROOT_DIR", dir_b)
    ok_same, _ = autostart._task_matches_current_install(
        autostart._get_launch_exec_and_args()[0],
        f'"{dir_b / "app.py"}" --scheduled-check',
        str(dir_b),
    )
    ok_old, reg_wd = autostart._task_matches_current_install(
        autostart._get_launch_exec_and_args()[0],
        f'"{dir_a / "app.py"}" --scheduled-check',
        str(dir_a),
    )
    assert ok_same is True
    assert ok_old is False and Path(reg_wd) == dir_a

    # 在设置保存接口中，即使开关与时间不变，检测到旧目录也自动调用 set_autostart 重绑
    db = Database(tmp_path / "rebind.db")
    svc = SyncService(db)
    stale_info = {
        "enabled": True, "schedule_time": "23:00", "mode": "task_scheduler",
        "next_run": "2026-12-22 23:00", "task_name": autostart.TASK_NAME,
        "matches_current_dir": False, "registered_workdir": str(dir_a),
    }
    fresh_info = {**stale_info, "matches_current_dir": True, "registered_workdir": str(dir_b)}
    with (
        patch.object(server, "get_autostart_info", side_effect=[stale_info, fresh_info]),
        patch.object(server, "set_autostart", return_value=(True, "已切换至当前目录")) as m_set,
        TestClient(server.create_app(db, svc)) as client,
    ):
        resp = client.put("/api/settings", json={"auto_start_enabled": True, "auto_schedule_time": "23:00"})
        assert resp.status_code == 200
        m_set.assert_called_once_with(True, schedule_time="23:00")
        assert resp.json()["settings"]["autostart_info"]["matches_current_dir"] is True
