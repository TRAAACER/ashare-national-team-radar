"""Tier 4 E2E Tests: Authentic Historical Landmark & Analyst Daily Workflow Scenarios."""

from __future__ import annotations

import csv
import io
import re
from typing import Any

import httpx
import pytest

from src.db import Database
from tests.e2e.cdp_client import EdgeCDPClient


@pytest.mark.e2e_browser
def test_t4_real_01_huijin_official_endorsement_2023_10_and_2024_02(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    """T4-REAL-01: 2023-10-23 & 2024-02-06 official Huijin ETF purchase endorsement."""
    base = e2e_readonly_server["base_url"]
    for d in ("2023-10-23", "2024-02-06"):
        dash = httpx.get(f"{base}/api/dashboard?trade_date={d}", timeout=5.0).json()
        latest = dash["latest"]
        assert latest is not None
        meta = latest.get("meta") or {}
        assert meta.get("evidence_tier") == "OFFICIAL_CONFIRMED"
        assert any("汇金" in (ev.get("entity") or "") or "汇金" in (ev.get("title") or "") for ev in dash["active_official_events"])
        hs300_grp = next(g for g in latest["group_flows"] if g["group_id"] == "HS300")
        assert float(hs300_grp["net_flow_yi"]) > 0.0
        if d == "2024-02-06":
            assert latest["verdict_code"] in ("STRONG_BUY", "MODERATE_BUY")

    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#overview-date-select option').length >= 35")
    e2e_browser.select("#overview-date-select", "2024-02-06")
    e2e_browser.wait_for("document.querySelector('#hero-date-tag').innerText.includes('2024-02-06')")
    assert e2e_browser.is_visible("#hero-official-callout")
    assert "汇金" in e2e_browser.text("#hero-official-callout")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t4_real_02a_924_frenzy_conflict_in_fixture_and_browser(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    """T4-REAL-02 (CI Fixture): 2024-09-30 & 2024-10-08 retail frenzy CONFLICT isolation & conservation."""
    base = e2e_readonly_server["base_url"]
    db: Database = e2e_readonly_server["db"]
    for d in ("2024-09-30", "2024-10-08"):
        dash = httpx.get(f"{base}/api/dashboard?trade_date={d}", timeout=5.0).json()
        latest = dash["latest"]
        meta = latest.get("meta") or {}
        assert latest["verdict_code"] == "CONFLICT"
        assert meta.get("evidence_tier") == "CONFLICT"
        assert (meta.get("wave_regime") or {}).get("regime_code") == "NEUTRAL"
        if d == "2024-10-08":
            assert float(meta["r_ff_yi"]) < -50.0

    with db.connect() as conn:
        bad_inv = conn.execute(
            """
            SELECT COUNT(*) FROM etf_inventory_daily i
            JOIN etf_daily d ON d.trade_date = i.trade_date AND d.code = i.code
            WHERE d.total_shares IS NOT NULL AND d.total_shares > 0
              AND (i.h_low_yi < -1e-4 OR i.h_est_yi < i.h_low_yi - 1e-4
                   OR i.h_high_yi < i.h_est_yi - 1e-4 OR i.h_high_yi > d.total_shares / 1e8 + 1e-3)
            """
        ).fetchone()[0]
    assert bad_inv == 0

    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#overview-date-select option').length >= 35")
    e2e_browser.select("#overview-date-select", "2024-10-08")
    e2e_browser.wait_for("document.querySelector('#hero-date-tag').innerText.includes('2024-10-08')")
    assert e2e_browser.is_visible("#hero-conflict-callout")
    assert "conflict" in e2e_browser.eval("document.querySelector('#hero-verdict-pill').className")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t4_real_02b_924_frenzy_2024q4_unwind_inventory_protection(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    """T4-REAL-02 (Full History M1): 2024-10-17..2024-11-04 unwind avoids phantom STRONG_SELL cascade."""
    db: Database = e2e_full_history_recomputed_server["db"]
    q4 = db.get_daily_logs(start_date="2024-10-17", end_date="2024-11-04", limit=30)
    assert len(q4) >= 10
    strong_sells = [lg for lg in q4 if lg["verdict_code"] == "STRONG_SELL"]
    assert len(strong_sells) <= 1, f"2024Q4 phantom STRONG_SELL cascade: {[x['trade_date'] for x in strong_sells]}"


@pytest.mark.e2e_browser
def test_t4_real_03_2025_04_tariff_panic_rescue_wave_full_e2e(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    """T4-REAL-03: 2025-04-07..08 tariff panic rescue wave across API, Overview & Journal Drawer."""
    base = e2e_readonly_server["base_url"]
    for d in ("2025-04-07", "2025-04-08"):
        dash = httpx.get(f"{base}/api/dashboard?trade_date={d}", timeout=5.0).json()
        latest = dash["latest"]
        meta = latest.get("meta") or {}
        assert latest["verdict_code"] == "STRONG_BUY"
        assert meta.get("evidence_tier") == "OFFICIAL_CONFIRMED"
        assert float(meta["r_ff_yi"]) > 100.0
        l5 = next(l for l in latest["lamps"] if l["id"] == "counter_cyclical_context")
        assert "高位" not in (l5.get("value_text") or "")

    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#overview-date-select option').length >= 35")
    e2e_browser.select("#overview-date-select", "2025-04-07")
    e2e_browser.wait_for("document.querySelector('#hero-date-tag').innerText.includes('2025-04-07')")
    assert "buy" in e2e_browser.eval("document.querySelector('#hero-verdict-pill').className")
    assert e2e_browser.is_visible("#hero-official-callout")
    assert "buy" in e2e_browser.eval("document.querySelector(\"#group-blocks-grid .gblock[data-bm='000300']\").className")

    # Also inspect 2025-04-08 inside Journal drawer
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelector('#journal-list .journal-card[data-date=\"2025-04-08\"]') !== null")
    e2e_browser.click("#journal-list .journal-card[data-date='2025-04-08']")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    assert "2025-04-08" in e2e_browser.text("#drawer-date-title")
    assert e2e_browser.eval("document.querySelectorAll('#drawer-group-blocks .gblock.buy').length") >= 2
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_browser
def test_t4_real_04_2026_post_named_struct_only_and_dual_clocks(
    e2e_readonly_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    """T4-REAL-04: 2026-08-31 & 2026-11-23..27 aged named anchor & cyrjg structural clock."""
    base = e2e_readonly_server["base_url"]
    for d in ("2026-08-31", "2026-11-27"):
        lg = httpx.get(f"{base}/api/logs/{d}", timeout=5.0).json()["log"]
        meta = lg.get("meta") or {}
        assert meta.get("evidence_tier") == "ANCHOR_AGED"
        assert meta["named_anchor_age_days"] > meta["struct_anchor_age_days"] + 100

    h = httpx.get(f"{base}/api/holdings", timeout=5.0).json()
    assert h["named_anchor_age_days"] > h["struct_anchor_age_days"] + 100
    assert any(etf.get("anchor_status") == "STRUCT_ONLY" for etf in h["dual_anchor_etfs"])

    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    e2e_browser.click(".nav-item[data-view='holdings']")
    e2e_browser.wait_for("document.querySelectorAll('#holdings-table-body tr').length === 31")
    assert e2e_browser.text("#h-report-date") != e2e_browser.text("#h-struct-date")
    assert "结构兜底" in e2e_browser.text("#holdings-table-body")
    e2e_browser.assert_no_errors()


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t4_real_05_2026_11_whipsaw_and_lamp5_low_pos_full_history(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    """T4-REAL-05: 2026-11-10..11 opposite-sign whipsaw & 2026-11-30 Lamp 5 low-pos consistency."""
    db: Database = e2e_full_history_recomputed_server["db"]
    for d in ("2026-11-10", "2026-11-11"):
        lg = db.get_daily_log(d)
        assert lg is not None
        assert lg["verdict_code"] not in ("STRONG_BUY", "MODERATE_BUY"), f"{d} emitted {lg['verdict_code']}"

    lg30 = db.get_daily_log("2026-11-30")
    assert lg30 is not None
    l5 = next(l for l in lg30["lamps"] if l["id"] == "counter_cyclical_context")
    m = re.search(r"60日分位\s*(\d+(?:\.\d+)?)%", l5.get("value_text") or "")
    assert m is not None, f"Lamp 5 missing pos60 percentage: {l5}"
    assert float(m.group(1)) < 50.0, f"2026-11-30 expected pos60 < 50%, got {l5['value_text']}"
    assert "高位逢高降温" not in (l5.get("value_text") or ""), f"2026-11-30 Lamp 5 contradiction: {l5['value_text']}"


@pytest.mark.e2e_m1_gate
@pytest.mark.e2e_full_history
def test_t4_real_06_2022h2_2023q1_zero_nt_control_pool_non_dilution(
    e2e_full_history_recomputed_server: dict[str, Any],
) -> None:
    """T4-REAL-06: 2022-12-23..30 & 2023-02-07..28 zero-NT quarters resist zombie dilution & 2024-08-05 outlier guard."""
    db: Database = e2e_full_history_recomputed_server["db"]
    base: str = e2e_full_history_recomputed_server["base_url"]

    dec22 = db.get_daily_logs(start_date="2022-12-23", end_date="2022-12-30", limit=15)
    feb23 = db.get_daily_logs(start_date="2023-02-07", end_date="2023-02-28", limit=25)

    # 1. 2022-12-23..30: zero SELL mislabels; only genuine broad-inflow 2022-12-23 may be strong; 12-28 QUIET
    assert len(dec22) >= 5
    assert not any(x["verdict_code"] in ("STRONG_SELL", "MODERATE_SELL") for x in dec22), (
        f"2022-12 false SELL signals: {[(x['trade_date'], x['verdict_code']) for x in dec22 if 'SELL' in x['verdict_code']]}"
    )
    assert {x["trade_date"] for x in dec22 if x["verdict_code"] in ("STRONG_BUY", "STRONG_SELL")} <= {"2022-12-23"}

    lg_dec23 = db.get_daily_log("2022-12-23")
    r_dec23 = httpx.get(f"{base}/api/logs/2022-12-23", timeout=5.0)
    assert lg_dec23 is not None and r_dec23.status_code == 200
    http_dec23 = r_dec23.json()["log"]
    for row in (lg_dec23, http_dec23):
        meta_row = row.get("meta") or {}
        assert row["verdict_code"] == "STRONG_BUY"
        assert float(row["total_net_flow_yi"]) > 50.0
        assert float(row["nt_est_mid_yi"]) > 30.0
        assert float(meta_row["r_ff_yi"]) > 30.0

    lg_dec28 = db.get_daily_log("2022-12-28")
    r_dec28 = httpx.get(f"{base}/api/logs/2022-12-28", timeout=5.0)
    assert lg_dec28 is not None and r_dec28.status_code == 200
    assert lg_dec28["verdict_code"] == "QUIET"
    assert r_dec28.json()["log"]["verdict_code"] == "QUIET"

    # 2. 2023-02-07..28: zombie-control dilution mitigation + F1 opposite-sign protection + bounded STRONG_SELL
    assert len(feb23) >= 15
    lg_feb07 = db.get_daily_log("2023-02-07")
    r_feb07 = httpx.get(f"{base}/api/logs/2023-02-07", timeout=5.0)
    assert lg_feb07 is not None and r_feb07.status_code == 200
    http_feb07 = r_feb07.json()["log"]
    for row in (lg_feb07, http_feb07):
        meta = row.get("meta") or {}
        assert -20.0 <= float(meta["r_ff_yi"]) < 0.0, f"2023-02-07 r_ff_yi={meta.get('r_ff_yi')}"
        assert abs(float(meta["r_ff_pct"])) <= 0.80, f"2023-02-07 r_ff_pct={meta.get('r_ff_pct')}"
        assert abs(float(row["nt_est_mid_yi"])) < 40.0, f"2023-02-07 mid={row.get('nt_est_mid_yi')}"
    assert http_feb07["verdict_code"] == lg_feb07["verdict_code"]
    assert float((http_feb07.get("meta") or {})["r_ff_yi"]) == pytest.approx(float((lg_feb07.get("meta") or {})["r_ff_yi"]))

    for d_pos in ("2023-02-09", "2023-02-16", "2023-02-28"):
        lg_p = db.get_daily_log(d_pos)
        r_p = httpx.get(f"{base}/api/logs/{d_pos}", timeout=5.0)
        assert lg_p is not None and r_p.status_code == 200
        assert lg_p["verdict_code"] not in ("STRONG_SELL", "MODERATE_SELL"), (
            f"{d_pos} opposite-sign SELL mislabel: {lg_p['verdict_code']}"
        )
        assert r_p.json()["log"]["verdict_code"] == lg_p["verdict_code"]

    strong_sell_feb = [x for x in feb23 if x["verdict_code"] == "STRONG_SELL"]
    assert len(strong_sell_feb) <= 4, f"2023-02 excessive STRONG_SELL cascade: {[x['trade_date'] for x in strong_sell_feb]}"
    for x in strong_sell_feb:
        rff_x = float((x.get("meta") or {}).get("r_ff_yi") or 0.0)
        assert float(x["total_net_flow_yi"]) < -50.0, f"{x['trade_date']} weak total flow {x['total_net_flow_yi']}"
        assert float(x["nt_est_mid_yi"]) < -20.0, f"{x['trade_date']} weak nt_mid {x['nt_est_mid_yi']}"
        assert rff_x < -10.0, f"{x['trade_date']} weak r_ff {rff_x}"

    # 3. 2024-08-05 upper-bound outlier guard (HTTP /api/logs/2024-08-05 parity)
    r_aug05 = httpx.get(f"{base}/api/logs/2024-08-05", timeout=5.0)
    assert r_aug05.status_code == 200
    lg_aug05 = r_aug05.json()["log"]
    assert lg_aug05 is not None
    assert lg_aug05["verdict_code"] == "STRONG_BUY"
    assert float(lg_aug05["nt_est_mid_yi"]) > 50.0
    assert float((lg_aug05.get("meta") or {})["r_ff_yi"]) > 50.0


@pytest.mark.e2e_browser
def test_t4_real_07_personal_analyst_daily_workflow_e2e(
    e2e_mutating_server: dict[str, Any], e2e_browser: EdgeCDPClient
) -> None:
    """T4-REAL-07: End-to-end personal analyst workflow in live headless Edge."""
    base = e2e_mutating_server["base_url"]
    mocks = e2e_mutating_server["mocks"]

    # 1. Overview inspection & date switch
    e2e_browser.goto(base)
    e2e_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    assert e2e_browser.text("#hero-verdict-pill") not in ("", "加载中...")
    e2e_browser.select("#overview-date-select", "2025-04-07")
    e2e_browser.wait_for("document.querySelector('#hero-date-tag').innerText.includes('2025-04-07')")

    # 2. Switch trend metric & range
    e2e_browser.click("#trend-metric-tabs .seg-btn[data-metric='POOL']")
    e2e_browser.click("#trend-range-tabs .seg-btn[data-days='250']")
    e2e_browser.wait_for("document.querySelector('#chart-trend canvas') !== null")

    # 3. Journal filter + note + export
    e2e_browser.click(".nav-item[data-view='journal']")
    e2e_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 30")
    e2e_browser.click("#journal-list .journal-card[data-date='2025-04-07']")
    e2e_browser.wait_for("!document.querySelector('#log-drawer').classList.contains('hidden')")
    e2e_browser.click("#drawer-quick-tags .qtag[data-tag='关键底部']")
    e2e_browser.fill("#drawer-note-input", "投研日报归档：汇金官宣护盘")
    e2e_browser.click("#btn-save-note")
    e2e_browser.wait_for("document.querySelector('#journal-list .journal-card[data-date=\"2025-04-07\"] .j-note-preview') !== null")
    e2e_browser.click("#btn-close-drawer")

    r_csv = httpx.get(f"{base}/api/logs/export?fmt=csv&only_with_note=true", timeout=5.0)
    rows = list(csv.reader(io.StringIO(r_csv.content.decode("utf-8-sig"))))
    assert len(rows) == 2 and "关键底部" in rows[1][-2]

    # 4. Holdings dual-clock verify
    e2e_browser.click(".nav-item[data-view='holdings']")
    e2e_browser.wait_for("document.querySelectorAll('#holdings-table-body tr').length === 31")
    assert e2e_browser.text("#h-total-val") not in ("", "--")

    # 5. Settings test-notify preview
    e2e_browser.click(".nav-item[data-view='settings']")
    e2e_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")
    e2e_browser.click("[data-test-channel='win_toast']")
    e2e_browser.wait_for("document.querySelector('#app-toast').innerText.includes('测试发送成功')")
    assert len(mocks["win_toasts"]) == 1

    e2e_browser.assert_no_errors()
