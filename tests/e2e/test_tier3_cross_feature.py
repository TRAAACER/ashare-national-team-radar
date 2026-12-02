"""Tier 3 E2E Tests: Cross-Feature & Multi-Step Pairwise Workflows in Live Server + Browser."""

from __future__ import annotations

import csv
import io
import re
from typing import Any

import httpx
import pytest

from src.alert_dialog import _render_alert_html
from src.db import Database
from tests.e2e.cdp_client import EdgeCDPClient


@pytest.mark.e2e_browser
def test_t3_01_overview_date_jump_group_click_to_journal_drawer_note_export(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_mutating_server["base_url"]
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")

    # 1. Overview: select 2025-04-07 and click HS300 group block
    e2e_browser.select("#overview-date-select", "2025-04-07")
    e2e_browser.wait_for("document.querySelector('#hero-date-tag').innerText.includes('2025-04-07')")
    e2e_browser.click("#group-blocks-grid .gblock[data-bm='000300']")
    e2e_browser.wait_for("document.querySelector('#trend-benchmark-select').value === '000300'")

    # 2. Switch to Journal, filter BUY, open 2025-04-07 drawer, tag & note
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 10")
    e2e_browser.click("#journal-verdict-pills .pill[data-verdict='BUY']")
    e2e_browser.wait_for("document.querySelector('#journal-list .journal-card[data-date=\"2025-04-07\"]') !== null")

    e2e_browser.click("#journal-list .journal-card[data-date='2025-04-07']")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    e2e_browser.click("#drawer-quick-tags .qtag[data-tag='护盘有效']")
    e2e_browser.fill("#drawer-note-input", "=CMD_NOTE_TEST")
    e2e_browser.click("#btn-save-note")
    e2e_browser.wait_for(
        "document.querySelector('#journal-list .journal-card[data-date=\"2025-04-07\"] .j-note-preview') !== null"
    )

    # 3. Reload page & verify persistence
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for(
        "document.querySelector('#journal-list .journal-card[data-date=\"2025-04-07\"] .j-note-preview') !== null"
    )
    card_txt = e2e_browser.text("#journal-list .journal-card[data-date='2025-04-07']")
    assert "护盘有效" in card_txt and "=CMD_NOTE_TEST" in card_txt

    # 4. Export CSV & Markdown with only_with_note=true
    r_csv = httpx.get(f"{base}/api/logs/export?fmt=csv&only_with_note=true", timeout=5.0)
    assert r_csv.status_code == 200 and r_csv.content.startswith(b"\xef\xbb\xbf")
    csv_rows = list(csv.reader(io.StringIO(r_csv.content.decode("utf-8-sig"))))
    assert len(csv_rows) == 2 and len(csv_rows[0]) == 21
    assert csv_rows[1][-1] == "'=CMD_NOTE_TEST"

    r_md = httpx.get(f"{base}/api/logs/export?fmt=markdown&only_with_note=true", timeout=5.0)
    assert r_md.status_code == 200
    assert "2025-04-07" in r_md.text and "=CMD_NOTE_TEST" in r_md.text
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t3_02_settings_scale_mutation_recompute_preserves_note_and_updates_overview(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_mutating_server["base_url"]
    # Seed a user note first
    r_note = httpx.put(
        f"{base}/api/logs/2025-04-07/note",
        json={"user_note": "标尺重算保留测试", "user_tags": "跟买"},
        timeout=5.0,
    )
    assert r_note.status_code == 200

    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")

    e2e_browser.click("#set-scale-bs-tabs .seg-btn[data-bs='0.70']")
    e2e_browser.click("#btn-save-settings")
    e2e_browser.wait_for("document.querySelector('#app-toast').innerText.includes('设置已保存')")

    st_res = httpx.get(f"{base}/api/settings", timeout=5.0).json()
    assert st_res["scale_bs_pct"] == pytest.approx(0.70)
    assert st_res["current_scale"]["b_s_pct"] == pytest.approx(0.70)

    # Verify user note survived recompute and Overview loads cleanly
    log_after = httpx.get(f"{base}/api/logs/2025-04-07", timeout=5.0).json()["log"]
    assert log_after["user_note"] == "标尺重算保留测试"

    e2e_browser.click(".nav-item[data-view='overview']")
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    assert e2e_browser.text("#hero-verdict-pill") != ""
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t3_03_sync_busy_lock_collision_across_settings_and_journal(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_mutating_server["base_url"]
    db: Database = e2e_mutating_server["db"]
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")

    assert db.acquire_sync_lease("other-worker", ttl_seconds=60)
    try:
        e2e_browser.click("#set-scale-bs-tabs .seg-btn[data-bs='0.70']")
        e2e_browser.click("#btn-save-settings")
        e2e_browser.wait_for("document.querySelector('#app-toast').innerText.includes('保存设置失败')")
        assert db.get_settings()["scale_bs_pct"] == pytest.approx(0.65)

        # Non-scale setting and journal note still succeed while lease held
        r_ns = httpx.put(f"{base}/api/settings", json={"notify_daily_summary": True}, timeout=5.0)
        assert r_ns.status_code == 200
        r_note = httpx.put(
            f"{base}/api/logs/2025-04-07/note",
            json={"user_note": "并发期间笔记可用", "user_tags": ""},
            timeout=5.0,
        )
        assert r_note.status_code == 200
    finally:
        db.release_sync_lease("other-worker")
    e2e_browser.assert_no_errors(ignore_http_statuses={409})


@pytest.mark.e2e_browser
def test_t3_04_health_degradation_triggers_banner_and_alert_html(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_mutating_server["base_url"]
    db: Database = e2e_mutating_server["db"]
    for i in range(2):
        rid = db.start_sync_run("scheduled", f"fail_{i}")
        db.finish_sync_run(rid, "error", f"模拟网络超时 {i}")

    st = httpx.get(f"{base}/api/status", timeout=5.0).json()
    assert st["health"]["status"] == "error"
    err_issue = next(i for i in st["health"]["issues"] if i["severity"] == "error")

    e2e_browser.goto(base)
    e2e_browser.wait_for("!document.querySelector('#health-banner').classList.contains('hidden')")
    assert e2e_browser.is_visible("#health-banner")
    assert e2e_browser.is_visible("#btn-health-resync")
    assert err_issue["title"] in e2e_browser.text("#health-banner-title")

    html_doc = _render_alert_html(
        {
            "title": f"数据源异常：{err_issue['title']}",
            "body": err_issue["detail"],
            "verdict_code": "HEALTH_ALERT",
            "verdict_label": "数据源异常预警",
            "trade_date": "2026-11-27",
        }
    )
    assert "#EA580C" in html_doc
    assert "数据源异常预警" in html_doc
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t3_05_dual_clock_holdings_announcement_alignment(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_readonly_server["base_url"]
    h_api = httpx.get(f"{base}/api/holdings", timeout=5.0).json()
    assert h_api["named_anchor_age_days"] > h_api["struct_anchor_age_days"]

    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='holdings']")
    e2e_browser.wait_for("document.querySelectorAll('#holdings-table-body tr').length === 31")

    assert e2e_browser.text("#h-report-date") == h_api["named_anchor_report_date"]
    assert e2e_browser.text("#h-struct-date") == h_api["struct_anchor_report_date"]
    assert "不计入" in e2e_browser.text("#h-cand-sub") or e2e_browser.is_visible("#candidate-holdings-card")

    # Expand feeder-quarterly if M2 collapsed it
    e2e_browser.eval(
        """(() => {
            const card = document.querySelector('#feeder-quarterly-card');
            if (!card) return;
            card.querySelectorAll('details').forEach(d => { d.open = true; });
            const tog = card.querySelector('[data-toggle-feeder], .collapse-toggle, summary');
            if (tog && document.querySelector('#feeder-quarterly-body')?.offsetParent === null) tog.click();
        })()"""
    )
    assert e2e_browser.eval("document.querySelectorAll('#feeder-quarterly-body tr').length") >= 5
    ann_txt = e2e_browser.text("#ann-list")
    assert "汇金" in ann_txt
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t3_06_mocked_sync_button_completes_and_refreshes_cleanly(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_mutating_server["base_url"]
    svc = e2e_mutating_server["sync_service"]
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")

    e2e_browser.click("#btn-sync-now")
    e2e_browser.wait_for("!document.querySelector('#app-toast').classList.contains('hidden')")
    assert svc.wait_idle(timeout=8.0)

    e2e_browser.wait_for(
        "!document.querySelector('#sidebar-status-dot').classList.contains('running') && "
        "!document.querySelector('#sidebar-status-dot').classList.contains('error') && "
        "document.querySelector('#sync-banner').classList.contains('hidden') && "
        "document.querySelector('#btn-sync-now').disabled === false"
    )
    status_txt = e2e_browser.text("#sidebar-status-text")
    assert "正在同步" not in status_txt and "异常" not in status_txt
    st_api = httpx.get(f"{base}/api/status", timeout=5.0).json()
    assert st_api["is_running"] is False
    assert e2e_browser.eval("document.querySelectorAll('#etf-table-body tr').length") == 31
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t3_07_benchmark_scope_and_etf_filter_consistency(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")

    e2e_browser.select("#trend-benchmark-select", "000852")
    e2e_browser.wait_for("document.querySelector('#trend-chart-title').innerText.includes('中证1000')")
    assert e2e_browser.eval("document.querySelector('#btn-scope-group').disabled") is False

    e2e_browser.select("#trend-benchmark-select", "000001")
    e2e_browser.wait_for(
        "document.querySelector('#btn-scope-group').disabled === true && "
        "document.querySelector('#trend-chart-title').innerText.includes('全宽基')"
    )
    assert "全宽基" in e2e_browser.text("#trend-chart-title")

    e2e_browser.click("#etf-group-pills .pill[data-gid='ZZ1000']")
    zz_rows = e2e_browser.eval("document.querySelectorAll('#etf-table-body tr').length")
    assert 1 <= zz_rows <= 10
    e2e_browser.click("#etf-group-pills .pill[data-gid='ALL']")
    assert e2e_browser.eval("document.querySelectorAll('#etf-table-body tr').length") == 31
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t3_08_settings_test_notify_channels_mocked_e2e_flow(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    mocks = e2e_mutating_server["mocks"]
    e2e_browser.goto(e2e_mutating_server["base_url"])
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")

    e2e_browser.click("[data-test-channel='win_toast']")
    e2e_browser.wait_for("document.querySelector('#app-toast').innerText.includes('测试发送成功')")
    assert len(mocks["win_toasts"]) == 1

    e2e_browser.fill("#set-feishu-webhook", "https://example.invalid/feishu_hook")
    e2e_browser.click("[data-test-channel='feishu']")
    e2e_browser.wait_for("document.querySelector('#app-toast').innerText.includes('feishu')")
    assert len(mocks["webhook_posts"]) == 1
    assert mocks["webhook_posts"][0]["url"] == "https://example.invalid/feishu_hook"
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t3_09_journal_verdict_filter_date_range_and_export_roundtrip(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_readonly_server["base_url"]
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 30")

    e2e_browser.fill("#journal-start-date", "2025-04-01")
    e2e_browser.wait_for(
        "Array.from(document.querySelectorAll('#journal-list .journal-card')).every(c => c.dataset.date >= '2025-04-01')"
    )
    e2e_browser.fill("#journal-end-date", "2025-04-15")
    e2e_browser.wait_for(
        "(() => { const cs = Array.from(document.querySelectorAll('#journal-list .journal-card')); "
        "return cs.length > 0 && cs.every(c => c.dataset.date >= '2025-04-01' && c.dataset.date <= '2025-04-15'); })()"
    )
    e2e_browser.click("#journal-verdict-pills .pill[data-verdict='BUY']")
    e2e_browser.wait_for(
        "(() => { const cs = Array.from(document.querySelectorAll('#journal-list .journal-card')); "
        "return cs.length > 0 && cs.every(c => c.dataset.date >= '2025-04-01' && c.dataset.date <= '2025-04-15' "
        "&& c.querySelector('.verdict-pill.buy, .verdict-pill.prelim') !== null "
        "&& c.querySelector('.verdict-pill.quiet, .verdict-pill.sell') === null); })()"
    )
    dates_ui = e2e_browser.eval("Array.from(document.querySelectorAll('#journal-list .journal-card')).map(c => c.dataset.date)")
    assert "2025-04-07" in dates_ui and "2025-04-08" in dates_ui

    r_csv = httpx.get(
        f"{base}/api/logs/export?fmt=csv&verdict=BUY&start_date=2025-04-01&end_date=2025-04-15",
        timeout=5.0,
    )
    csv_rows = list(csv.reader(io.StringIO(r_csv.content.decode("utf-8-sig"))))
    assert {r[0] for r in csv_rows[1:]} == set(dates_ui)
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_m2_gate
@pytest.mark.e2e_browser
def test_t3_10_cross_view_m2_copy_and_terminology_consistency(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    base = e2e_readonly_server["base_url"]
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")

    overview_txt = e2e_browser.text("#view-overview")
    assert "信号强度" in overview_txt
    assert "异动共振强度" not in overview_txt

    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 10")
    journal_txt = e2e_browser.text("#view-journal")
    assert "信号强度" in journal_txt

    e2e_browser.click("#journal-list .journal-card[data-date='2025-04-07']")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    drawer_txt = e2e_browser.text("#log-drawer")
    assert "信号强度" in drawer_txt
    assert not re.search(r"\b(STRONG_BUY|MODERATE_BUY|WAVE_PULLBACK|ISOLATED_FLOW)\b", drawer_txt)

    r_md = httpx.get(f"{base}/api/logs/export?fmt=markdown", timeout=5.0)
    assert "信号强度" in r_md.text
    assert "v4.3" not in r_md.text
    e2e_browser.assert_no_errors()
