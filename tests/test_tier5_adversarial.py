"""Tier 5 White-Box Adversarial Tests (GAP-01 through GAP-11)."""

from __future__ import annotations

import csv
import io
import json
import math
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import MagicMock, patch

import httpx
import pandas as pd
import pytest

from src.analyzer import NationalTeamAnalyzer
from src.config import load_watchlist
from src.db import Database
from src.fetchers.holdings_ann import (
    fetch_cct_events,
    fetch_cninfo_announcements,
    fetch_crhc_events,
    fetch_csrc_events,
)
from src.fetchers.market import (
    _fetch_etf_daily_sina_json,
    _fetch_etf_daily_tencent,
    fetch_benchmark_daily,
)
from src.fetchers.shares import (
    fetch_sse_shares_for_date,
    fetch_szse_latest_snapshot,
    fetch_szse_shares_range,
)
from src.sync_service import SyncService
from tests.e2e.cdp_client import EdgeCDPClient
from tests.e2e.conftest import (
    FIXTURE_DB_PATH,
    _copy_sqlite_ro,
    _ephemeral_server,
    _sanitize_copied_settings,
)


@pytest.fixture(scope="module")
def tier5_base_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    work_dir = tmp_path_factory.mktemp("tier5_base")
    db_path = work_dir / "tier5_fixture.db"
    _copy_sqlite_ro(FIXTURE_DB_PATH, db_path)
    db = Database(db_path)
    NationalTeamAnalyzer(db).recompute_all()
    _sanitize_copied_settings(db_path)
    return db_path


@pytest.fixture(scope="function")
def tier5_server(tier5_base_db: Path, tmp_path: Path) -> Iterator[dict[str, Any]]:
    db_path = tmp_path / "tier5_srv.db"
    _copy_sqlite_ro(tier5_base_db, db_path)
    with _ephemeral_server(db_path) as srv:
        yield srv


@pytest.fixture(scope="module")
def _tier5_edge_session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[EdgeCDPClient]:
    user_data_dir = tmp_path_factory.mktemp("tier5_edge_profile")
    client = EdgeCDPClient(user_data_dir=user_data_dir).start()
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(scope="function")
def tier5_browser(_tier5_edge_session: EdgeCDPClient) -> Iterator[EdgeCDPClient]:
    _tier5_edge_session.reset_page()
    yield _tier5_edge_session
    _tier5_edge_session.reset_page()


# ==============================================================================
# GAP-01: Nullable fields in Markdown export & multi-day alerts
# ==============================================================================


def test_gap01_markdown_export_handles_nullable_confidence_and_text(tmp_path: Path) -> None:
    db_path = tmp_path / "gap01_md.db"
    db = Database(db_path)
    db.upsert_daily_log(
        {
            "trade_date": "2025-05-06",
            "data_stage": "MARKET_PRELIM",
            "sh_shares_ready": False,
            "sz_shares_ready": False,
            "verdict_code": "PRELIM_WATCH",
            "verdict_label": None,
            "nt_confidence": None,
            "total_net_flow_yi": None,
            "nt_est_low_yi": 5.0,
            "nt_est_mid_yi": 10.0,
            "nt_est_high_yi": None,
            "auto_summary": None,
            "user_tags": "观察",
            "user_note": None,
            "lamps": [],
            "group_flows": [],
            "meta": {"wave_regime": {"cum5_yi": None, "cum10_yi": None}},
        }
    )
    # Explicitly force NULLs in SQLite in case upsert defaults any text column
    with db.connect(immediate=True) as conn:
        conn.execute(
            """
            UPDATE daily_logs
            SET nt_confidence = NULL, verdict_label = NULL, user_note = NULL, auto_summary = NULL
            WHERE trade_date = '2025-05-06'
            """
        )

    with _ephemeral_server(db_path) as srv:
        r = httpx.get(f"{srv['base_url']}/api/logs/export?fmt=markdown", timeout=5.0)
        assert r.status_code == 200
        assert "信号强度 0" in r.text
        assert "None" not in r.text


def test_gap01_multiday_alert_summary_handles_null_confidence(tmp_path: Path) -> None:
    db_path = tmp_path / "gap01_alert.db"
    db = Database(db_path)
    for d in ("2025-05-06", "2025-05-07"):
        db.upsert_daily_log(
            {
                "trade_date": d,
                "data_stage": "VERIFIED",
                "sh_shares_ready": True,
                "sz_shares_ready": True,
                "verdict_code": "STRONG_BUY",
                "verdict_label": "疑似国家队买入",
                "nt_confidence": None,
                "total_net_flow_yi": 90.0,
                "nt_est_low_yi": 60.0,
                "nt_est_mid_yi": 80.0,
                "nt_est_high_yi": 95.0,
                "auto_summary": "核心宽基同步净申购",
                "lamps": [],
                "group_flows": [],
                "meta": {
                    "decision": {
                        "final_direction": "STRONG_BUY",
                        "final_direction_label": "疑似国家队买入",
                        "alert_kind": "directional",
                        "alert_transition_eligible": True,
                    }
                },
            }
        )
        with db.connect(immediate=True) as conn:
            conn.execute(
                "UPDATE daily_logs SET nt_confidence = NULL WHERE trade_date = ?",
                (d,),
            )

    svc = SyncService(db)
    dispatched: list[dict[str, Any]] = []

    def fake_dispatch(settings, title, body, *, launch_url="", extra=None, channels=None):
        dispatched.append({"title": title, "body": body, "extra": extra})
        return {ch: (True, "ok") for ch in (channels or ["win_toast"])}

    settings = {**db.get_settings(), "notify_win_toast": True, "alert_flow_yi": 50.0}
    with patch("src.sync_service.dispatch_notification", side_effect=fake_dispatch):
        sent_dates = svc._dispatch_daily_alerts(["2025-05-06", "2025-05-07"], settings)

    assert sent_dates == ["2025-05-06", "2025-05-07"]
    assert len(dispatched) == 1
    assert "信号强度 0" in dispatched[0]["body"]
    assert "None" not in dispatched[0]["body"]


# ==============================================================================
# GAP-02: CNINFO missing/non-numeric announcementTime never fabricates today
# ==============================================================================


def test_gap02_cninfo_missing_or_string_timestamp_and_nondict_payload() -> None:
    today_str = datetime.now().strftime("%Y-%m-%d")

    def fake_request(method: str, url: str, **kwargs: Any) -> MagicMock:
        params = kwargs.get("params") or {}
        searchkey = params.get("searchkey", "")
        resp = MagicMock()
        if searchkey == "中央汇金 增持":
            resp.json.return_value = {
                "announcements": [
                    {
                        "announcementId": "cn_none",
                        "announcementTitle": "中央汇金公司增持ETF公告",
                        "secName": "中央汇金",
                        "announcementTime": None,
                        "adjunctUrl": "finalpage/2023-10-23/1.PDF",
                    },
                    {
                        "announcementId": "cn_zero",
                        "announcementTitle": "中央汇金公司再次增持ETF公告",
                        "secName": "中央汇金",
                        "announcementTime": 0,
                        "adjunctUrl": "finalpage/2023-10-23/2.PDF",
                    },
                    {
                        "announcementId": "cn_str",
                        "announcementTitle": "中央汇金公司已增持交易型开放式指数基金",
                        "secName": "中央汇金",
                        "announcementTime": "2023-10-23",
                        "adjunctUrl": "finalpage/2023-10-23/3.PDF",
                    },
                    {
                        "announcementId": "cn_ms_tz",
                        # 2024-04-02 20:00:00 UTC == 2024-04-03 04:00:00 UTC+8 (Beijing)
                        "announcementTitle": "中央汇金公司坚定增持ETF",
                        "secName": "中央汇金",
                        "announcementTime": 1712088000000,
                        "adjunctUrl": "finalpage/2024-04-03/4.PDF",
                    },
                ],
                "hasMore": False,
                "totalAnnouncement": 4,
            }
        elif searchkey == "中央汇金":
            # Non-dict JSON payload must be handled gracefully
            resp.json.return_value = ["unexpected-list"]
        else:
            resp.json.return_value = {"announcements": [], "hasMore": False, "totalAnnouncement": 0}
        return resp

    with patch("src.fetchers.holdings_ann.request_with_fallback", side_effect=fake_request):
        events = fetch_cninfo_announcements(lookback_days=30)

    by_id = {e["ann_id"]: e for e in events}
    assert "cn_none" not in by_id
    assert "cn_zero" not in by_id
    assert by_id["cn_str"]["publish_date"] == "2023-10-23"
    assert by_id["cn_ms_tz"]["publish_date"] == "2024-04-03"
    assert all(e["publish_date"] != today_str for e in events)


# ==============================================================================
# GAP-03: Guarded float(...) parsing in market & SZSE share fetchers
# ==============================================================================


def test_gap03_market_fallback_fetchers_skip_malformed_and_nan_rows() -> None:
    etf = {"code": "510300", "name": "沪深300ETF", "exchange": "SH", "group": "HS300"}

    # 1. Sina JSON
    sina_resp = MagicMock()
    sina_resp.json.return_value = [
        {"day": "2025-01-02", "open": None, "high": "4.0", "low": "3.9", "close": "4.0", "volume": "100"},
        {"day": "2025-01-03", "open": "4.0", "high": "4.1", "low": "3.9", "close": "-", "volume": "100"},
        {"day": "2025-01-06", "open": "4.0", "high": "4.1", "low": "3.9", "close": "NaN", "volume": "100"},
        {"day": "2025-01-07", "open": "4.00", "high": "4.10", "low": "3.95", "close": "4.05", "volume": "1000"},
    ]
    with patch("src.fetchers.market.request_with_fallback", return_value=sina_resp):
        rows_sina = _fetch_etf_daily_sina_json(etf, days=10)
    assert len(rows_sina) == 1
    assert rows_sina[0]["trade_date"] == "2025-01-07"
    assert math.isfinite(rows_sina[0]["close"])

    # 2. Tencent ETF
    tx_resp = MagicMock()
    tx_resp.json.return_value = {
        "data": {
            "sh510300": {
                "day": [
                    ["2025-01-02", "-", "4.0", "4.1", "3.9", "100"],
                    ["2025-01-03", "4.0", "NaN", "4.1", "3.9", "100"],
                    ["2025-01-06", "4.0", "4.05", "4.1", "3.95", "-"],
                ]
            }
        }
    }
    with patch("src.fetchers.market.request_with_fallback", return_value=tx_resp):
        rows_tx = _fetch_etf_daily_tencent(etf, days=10)
    assert len(rows_tx) == 1
    assert rows_tx[0]["trade_date"] == "2025-01-06"
    assert rows_tx[0]["volume"] == 0.0

    # 3. Benchmark Tencent fallback
    def bm_request(method: str, url: str, **kwargs: Any) -> MagicMock:
        if "sina.com.cn" in url:
            raise RuntimeError("Sina down")
        r = MagicMock()
        r.json.return_value = {
            "data": {
                "sh000300": {
                    "day": [
                        ["2025-01-02", "3800", "-", "3810", "3790", "100"],
                        ["2025-01-03", "3800", "NaN", "3810", "3790", "100"],
                        ["2025-01-06", "3800", "3820.5", "3830", "3795", "None"],
                    ]
                }
            }
        }
        return r

    with (
        patch("src.fetchers.market.request_with_fallback", side_effect=bm_request),
        patch("akshare.index_zh_daily_sina", side_effect=RuntimeError("akshare down")),
    ):
        bm_rows = fetch_benchmark_daily("000300", "沪深300", "SH", days=10)
    assert len(bm_rows) == 1
    assert bm_rows[0]["trade_date"] == "2025-01-06"
    assert bm_rows[0]["close"] == 3820.5


def test_gap03_szse_shares_range_and_snapshot_skip_dash_and_nan_rows() -> None:
    df_range = pd.DataFrame(
        [
            {"基金代码": "159915", "基金份额": "-", "日期": "2025-01-02"},
            {"基金代码": "159919", "基金份额": "1,234,567,890", "日期": "2025-01-02"},
            {"基金代码": "159901", "基金份额": "NaN", "日期": "2025-01-02"},
            {"基金代码": "159949", "基金份额": "987,654,321", "日期": "2025-01-02"},
        ]
    )
    with patch("src.fetchers.shares.ak.fund_scale_daily_szse", return_value=df_range):
        rows_range = fetch_szse_shares_range("2025-01-02", "2025-01-02", {"159915", "159919", "159901", "159949"})
    assert {r["code"] for r in rows_range} == {"159919", "159949"}

    df_snap = pd.DataFrame(
        [
            {"基金代码": "159915", "基金份额": "-", "日期": "2025-01-03"},
            {"基金代码": "159919", "基金份额": "2,000,000,000", "日期": "2025-01-03"},
            {"基金代码": "159901", "基金份额": "NaN", "日期": "2025-01-03"},
        ]
    )
    with patch("src.fetchers.shares.ak.fund_etf_scale_szse", return_value=df_snap):
        rows_snap = fetch_szse_latest_snapshot({"159915", "159919", "159901"}, "2025-01-03")
    assert len(rows_snap) == 1
    assert rows_snap[0]["code"] == "159919"
    assert rows_snap[0]["total_shares"] == 2_000_000_000.0


def test_gap03_sse_shares_and_tencent_nondict_guards() -> None:
    sse_resp = MagicMock()
    sse_resp.json.return_value = {
        "result": [
            {"SEC_CODE": "510300", "TOT_VOL": "NaN", "STAT_DATE": "2025-01-02"},
            {"SEC_CODE": "510300", "TOT_VOL": "Inf", "STAT_DATE": "2025-01-03"},
            {"SEC_CODE": "510300", "TOT_VOL": "-Inf", "STAT_DATE": "2025-01-06"},
            {"SEC_CODE": "510300", "TOT_VOL": "1,234.5", "STAT_DATE": "2025-01-07"},
            {"SEC_CODE": "510500", "TOT_VOL": "0", "STAT_DATE": "2025-01-07"},
            {"SEC_CODE": "512100", "SEC_NAME": "中证1000ETF", "TOT_VOL": "NaN", "STAT_DATE": "2025-01-07"},
        ]
    }
    radar_sink: list[dict[str, Any]] = []
    with patch("src.fetchers.shares.request_with_fallback", return_value=sse_resp):
        sse_rows = fetch_sse_shares_for_date("2025-01-07", {"510300", "510500"}, radar_sink=radar_sink)
    assert len(sse_rows) == 1
    assert sse_rows[0]["code"] == "510300"
    assert sse_rows[0]["trade_date"] == "2025-01-07"
    assert sse_rows[0]["total_shares"] == 12_345_000.0
    assert math.isfinite(sse_rows[0]["total_shares"])
    assert radar_sink == []

    etf = {"code": "510300", "name": "沪深300ETF", "exchange": "SH", "group": "HS300"}
    for bad_payload in (["not-a-dict"], {"data": ["not-a-dict"]}, {"data": {"sh510300": "bad"}}):
        tx_resp = MagicMock()
        tx_resp.json.return_value = bad_payload
        with patch("src.fetchers.market.request_with_fallback", return_value=tx_resp):
            assert _fetch_etf_daily_tencent(etf, days=10) == []

        def bm_bad_req(method: str, url: str, **kwargs: Any) -> MagicMock:
            if "sina.com.cn" in url:
                raise RuntimeError("Sina down")
            r = MagicMock()
            r.json.return_value = bad_payload
            return r

        with (
            patch("src.fetchers.market.request_with_fallback", side_effect=bm_bad_req),
            patch("akshare.index_zh_daily_sina", side_effect=RuntimeError("akshare down")),
        ):
            assert fetch_benchmark_daily("000300", "沪深300", "SH", days=10) == []


# ==============================================================================
# GAP-04: Out-of-order async race conditions in loadDashboard / loadJournal / openLogDrawer
# ==============================================================================


@pytest.mark.e2e_browser
def test_gap04_browser_async_races_discard_stale_responses(
    tier5_server: dict[str, Any], tier5_browser: EdgeCDPClient
) -> None:
    base = tier5_server["base_url"]
    tier5_browser.goto(base)
    tier5_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")

    # Install fetch delay interceptor in page: delay days=1250, verdict=BUY, and /api/logs/2025-04-07
    tier5_browser.eval(
        """
        (() => {
          const origFetch = window.fetch.bind(window);
          window.fetch = async (input, init) => {
            const url = typeof input === 'string' ? input : (input?.url || '');
            const resp = await origFetch(input, init);
            if (url.includes('/api/dashboard') && url.includes('days=1250')) {
              await new Promise(r => setTimeout(r, 600));
            } else if (url.includes('/api/logs?') && url.includes('verdict=BUY')) {
              await new Promise(r => setTimeout(r, 600));
            } else if (url.endsWith('/api/logs/2025-04-07')) {
              await new Promise(r => setTimeout(r, 600));
            }
            return resp;
          };
        })()
        """
    )

    # 1. Dashboard race: click 1250 (slow) then 30 (fast)
    tier5_browser.click("#trend-range-tabs .seg-btn[data-days='1250']")
    time.sleep(0.05)
    tier5_browser.click("#trend-range-tabs .seg-btn[data-days='30']")
    tier5_browser.wait_for("state.dashboardData && state.dashboardData.trend.length <= 30")
    time.sleep(0.8)  # Wait past slow 1250 response arrival
    dash_res = tier5_browser.eval(
        """({
          trendLen: state.dashboardData.trend.length,
          activeDays: document.querySelector('#trend-range-tabs .seg-btn.active')?.dataset?.days || ''
        })"""
    )
    assert dash_res["trendLen"] <= 30
    assert dash_res["activeDays"] == "30"

    # 2. Journal race: switch to journal, click BUY (slow) then SELL (fast)
    tier5_browser.click(".nav-item[data-view='journal']")
    tier5_browser.wait_for("document.querySelectorAll('#journal-list .journal-card').length >= 1")
    tier5_browser.click("#journal-verdict-pills .pill[data-verdict='BUY']")
    time.sleep(0.05)
    tier5_browser.click("#journal-verdict-pills .pill[data-verdict='SELL']")
    tier5_browser.wait_for(
        "state.journalVerdict === 'SELL' && state.journalItems.every(x => ['STRONG_SELL','MODERATE_SELL'].includes(x.verdict_code))"
    )
    time.sleep(0.8)  # Wait past slow BUY response arrival
    j_res = tier5_browser.eval(
        """({
          verdict: state.journalVerdict,
          codes: state.journalItems.map(x => x.verdict_code),
          activePill: document.querySelector('#journal-verdict-pills .pill.active')?.dataset?.verdict || ''
        })"""
    )
    assert j_res["verdict"] == "SELL"
    assert j_res["activePill"] == "SELL"
    assert all(c in ("STRONG_SELL", "MODERATE_SELL") for c in j_res["codes"])

    # 3. Drawer race: open 2025-04-07 (slow) then 2025-04-08 (fast)
    tier5_browser.eval("openLogDrawer('2025-04-07'); setTimeout(() => openLogDrawer('2025-04-08'), 50);")
    tier5_browser.wait_for("state.drawerDate === '2025-04-08' && !document.querySelector('#log-drawer').classList.contains('hidden')")
    time.sleep(0.8)
    assert tier5_browser.eval("state.drawerDate") == "2025-04-08"
    assert "2025-04-08" in tier5_browser.text("#drawer-date-title")
    tier5_browser.assert_no_errors()


# ==============================================================================
# GAP-05: Safe URL validation in holdings_ann.py and web/app.js
# ==============================================================================


def test_gap05_official_fetchers_reject_unsafe_schemes_and_resolve_relative_urls() -> None:
    def fake_req(method: str, url: str, **kwargs: Any) -> MagicMock:
        resp = MagicMock()
        if "csrc.gov.cn" in url:
            resp.text = """
            <html><body><ul>
              <li><span>2025-04-07</span><a href="javascript:alert(1)/c100028/content.shtml">中央汇金增持ETF</a></li>
              <li><span>2025-04-07</span><a href="csrc/c100028/t20250407_content.shtml">中央汇金公司坚定增持ETF</a></li>
            </ul></body></html>
            """
        elif "crhc.cn" in url:
            resp.text = """
            <html><body>
              <div>07 2025-04 <a href="data:text/html,xss.htm">国新投资增持央企科技类指数基金</a></div>
              <div>07 2025-04 <a href="202504/t20250407.htm">国新投资继续增持央企科技类指数基金</a></div>
            </body></html>
            """
        elif "cctgroup.com.cn" in url:
            resp.text = """
            <html><body><ul>
              <li><span>2025-04-07</span><a href="javascript:alert(1)">中国诚通增持交易型开放式指数基金</a></li>
              <li><span>2025-04-07</span><a href="202504/t20250407.html">中国诚通持续增持交易型开放式指数基金</a></li>
            </ul></body></html>
            """
        return resp

    with patch("src.fetchers.holdings_ann.request_with_fallback", side_effect=fake_req):
        csrc_evs = fetch_csrc_events()
        crhc_evs = fetch_crhc_events()
        cct_evs = fetch_cct_events()

    assert len(csrc_evs) == 1
    assert csrc_evs[0]["url"] == "https://www.csrc.gov.cn/csrc/c100028/t20250407_content.shtml"
    assert len(crhc_evs) >= 1
    assert any(e["url"] == "https://www.crhc.cn/rmzx/tzggs/202504/t20250407.htm" for e in crhc_evs)
    assert len(cct_evs) == 1
    assert cct_evs[0]["url"] == "https://www.cctgroup.com.cn/cctgroup/xwzx/jtdt/202504/t20250407.html"

    for ev in csrc_evs + crhc_evs + cct_evs:
        assert not ev["url"].lower().startswith(("javascript:", "data:"))
        assert ev["url"].startswith("https://")


@pytest.mark.e2e_browser
def test_gap05_browser_render_announcements_blocks_javascript_href(
    tier5_server: dict[str, Any], tier5_browser: EdgeCDPClient
) -> None:
    db: Database = tier5_server["db"]
    db.upsert_announcements(
        [
            {
                "ann_id": "xss_probe_1",
                "publish_date": "2026-11-27",
                "title": "恶意脚本链接测试公告",
                "org_name": "测试机构",
                "matched_keyword": "中央汇金",
                "event_category": "增持ETF公告",
                "source": "cct_jtdt",
                "asset_scope": "A_BROAD",
                "action": "增持",
                "stage": "已执行",
                "target_indices": ["000300"],
                "is_executed_etf": True,
                "url": "javascript:window.__xss_probe=true",
            },
            {
                "ann_id": "safe_probe_1",
                "publish_date": "2026-11-26",
                "title": "正常HTTPS链接测试公告",
                "org_name": "证监会",
                "matched_keyword": "中央汇金",
                "event_category": "增持ETF公告",
                "source": "csrc_c100028",
                "asset_scope": "A_BROAD",
                "action": "增持",
                "stage": "已执行",
                "target_indices": ["000300"],
                "is_executed_etf": True,
                "url": "https://www.csrc.gov.cn/csrc/safe.html",
            },
        ]
    )

    tier5_browser.goto(tier5_server["base_url"])
    tier5_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")
    tier5_browser.click(".nav-item[data-view='holdings']")
    tier5_browser.wait_for("document.querySelectorAll('#ann-list .ann-item').length >= 2")

    bad_count = tier5_browser.eval("document.querySelectorAll('#ann-list a[href^=\"javascript:\"]').length")
    assert bad_count == 0
    hrefs = tier5_browser.eval(
        "Array.from(document.querySelectorAll('#ann-list a')).map(a => ({text: a.textContent, href: a.getAttribute('href')}))"
    )
    bad_item = next(h for h in hrefs if "恶意脚本链接测试公告" in h["text"])
    safe_item = next(h for h in hrefs if "正常HTTPS链接测试公告" in h["text"])
    assert bad_item["href"] == "#"
    assert safe_item["href"] == "https://www.csrc.gov.cn/csrc/safe.html"
    tier5_browser.assert_no_errors()


# ==============================================================================
# GAP-06: renderHero partial null safety & readSettingsForm "0" preservation
# ==============================================================================


@pytest.mark.e2e_browser
def test_gap06_browser_render_hero_partial_null_and_settings_zero_validation(
    tier5_server: dict[str, Any], tier5_browser: EdgeCDPClient
) -> None:
    tier5_browser.goto(tier5_server["base_url"])
    tier5_browser.wait_for("document.querySelectorAll('#etf-table-body tr').length === 31")

    # Partial null / undefined flow fields in renderHero must not throw TypeError
    split_txt = tier5_browser.eval(
        """(() => {
          renderHero({
            trade_date: '2025-04-07',
            verdict_code: 'QUIET',
            verdict_label: '平静',
            data_stage: 'SHARES_PARTIAL',
            total_net_flow_yi: 5.0,
            gross_inflow_yi: 10.0,
            gross_outflow_yi: null,
            nt_est_low_yi: 1.0,
            nt_est_mid_yi: null,
            nt_est_high_yi: undefined,
            nt_confidence: 12,
            lamps: [],
            meta: {}
          });
          return document.querySelector('#metric-pool-split').textContent;
        })()"""
    )
    assert "交易所每日盘后更新份额后自动计算" in split_txt

    # Settings "0" must NOT be coerced to 1250; instead server 422 surfaces toast
    tier5_browser.click(".nav-item[data-view='settings']")
    tier5_browser.wait_for("Number(document.querySelector('#set-backfill-days').value) >= 30")
    tier5_browser.fill("#set-backfill-days", "0")
    assert tier5_browser.eval("readSettingsForm().backfill_days") == 0
    tier5_browser.fill("#set-alert-flow", "0")
    assert tier5_browser.eval("readSettingsForm().alert_flow_yi") == 0

    tier5_browser.click("#btn-save-settings")
    tier5_browser.wait_for("!document.querySelector('#app-toast').classList.contains('hidden')")
    toast_txt = tier5_browser.text("#app-toast")
    assert "保存设置失败" in toast_txt and "30" in toast_txt

    # Browser-side HTTP 422 is expected from PUT /api/settings; assert zero JS/console/other errors
    tier5_browser.assert_no_errors(ignore_http_statuses={422})


# ==============================================================================
# GAP-07: SyncService.run_in_background TOCTOU race & lock respect
# ==============================================================================


def test_gap07_sync_run_in_background_prevents_toctou_and_respects_lock(tmp_path: Path) -> None:
    db = Database(tmp_path / "gap07.db")
    svc = SyncService(db)

    # 1. Held in-process lock blocks run_in_background
    assert svc._lock.acquire(blocking=False)
    try:
        assert svc.run_in_background(trigger="manual") is False
    finally:
        svc._lock.release()

    # 2. Held cross-process SQLite lease blocks run_in_background
    assert db.acquire_sync_lease("other-worker", ttl_seconds=60)
    try:
        assert svc.run_in_background(trigger="manual") is False
    finally:
        db.release_sync_lease("other-worker")

    # 3. Concurrent rapid calls: at most 1 succeeds
    gate = threading.Event()
    entered = threading.Event()

    def slow_sync(trigger: str = "boot", force: bool = False) -> dict[str, Any]:
        with svc._lock:
            entered.set()
            gate.wait(timeout=2.0)
            return {"status": "ok"}

    with patch.object(svc, "run_smart_sync", side_effect=slow_sync):
        start_barrier = threading.Barrier(6)
        results: list[bool] = []
        res_lock = threading.Lock()

        def worker() -> None:
            start_barrier.wait()
            ok = svc.run_in_background(trigger="manual")
            with res_lock:
                results.append(ok)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        assert entered.wait(timeout=2.0)
        gate.set()
        for t in threads:
            t.join(timeout=2.0)

    assert results.count(True) == 1
    assert results.count(False) == 5
    assert svc.wait_idle(timeout=2.0)
    assert svc.is_busy() is False

    # 4. Also verify HTTP POST /api/sync returns started=False while lease is held
    with _ephemeral_server(tmp_path / "gap07_srv.db") as srv:
        s_db: Database = srv["db"]
        assert s_db.acquire_sync_lease("other-proc", ttl_seconds=60)
        try:
            r = httpx.post(f"{srv['base_url']}/api/sync", json={"force": False}, timeout=5.0)
            assert r.status_code == 200
            assert r.json()["started"] is False
        finally:
            s_db.release_sync_lease("other-proc")


# ==============================================================================
# GAP-08: Sparse gap (>25 days) resets rolling_F_slots, rolling_r_ff_slots & streaks
# ==============================================================================


def test_gap08_sparse_gap_resets_multiscale_rolling_slots_and_streaks(tmp_path: Path) -> None:
    db_path = tmp_path / "gap08_sparse.db"
    db = Database(db_path)
    cfg = load_watchlist()

    pre_dates = ["2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11", "2024-01-12", "2024-01-15"]
    post_dates = ["2024-03-15", "2024-03-18"]  # > 55 days after 2024-01-15
    dates = pre_dates + post_dates

    bm_rows = []
    for i, d in enumerate(dates):
        for bm in cfg["benchmarks"]:
            bm_rows.append(
                {
                    "trade_date": d,
                    "code": bm["code"],
                    "name": bm["name"],
                    "close": 3400.0 + i * 5.0,
                    "pct_chg": -1.5 if d in pre_dates[1:] else 0.1,
                    "amount": 1e11,
                }
            )
    db.upsert_benchmark_rows(bm_rows)

    # Strong buy surge across pre_dates[1:], then flat quiet on post_dates
    etf_rows = []
    ctl_rows = []
    sh_mults = [1.00, 1.05, 1.10, 1.15, 1.20, 1.25, 1.25, 1.25]
    for idx, d in enumerate(dates):
        m = sh_mults[idx]
        pm = sh_mults[idx - 1] if idx > 0 else 1.0
        for e in cfg["etfs"]:
            sh_now = 100e8 * m
            delta = 100e8 * (m - pm) if idx > 0 else 0.0
            etf_rows.append(
                {
                    "trade_date": d,
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "close": 4.0,
                    "pct_chg": -1.0 if d in pre_dates[1:] else 0.0,
                    "amount": 50e8,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.0,
                    "total_shares": sh_now,
                    "share_delta": delta,
                    "net_flow_yi": delta * 4.0 / 1e8,
                }
            )
        for c_e in cfg["control_etfs"]:
            if not c_e.get("insurer_risk"):
                ctl_rows.append(
                    {
                        "trade_date": d,
                        "code": c_e["code"],
                        "name": c_e["name"],
                        "exchange": c_e["exchange"],
                        "group_id": c_e["group"],
                        "exact_index": c_e["exact_index"],
                        "nav": 4.0,
                        "total_shares": 25e8,
                    }
                )
    db.upsert_etf_daily_rows(etf_rows)
    db.upsert_control_etf_daily(ctl_rows)
    db.replace_holdings_raw_snapshots(
        [
            {
                "code": e["code"],
                "etf_name": e["name"],
                "report_date": "2023-12-31",
                "holder_rank": 1,
                "holder_name": "中央汇金投资有限责任公司",
                "holder_type": "机构",
                "hold_shares": 50e8,
                "hold_ratio": 50.0,
                "entity_tier": "A_HUIJIN",
                "entity_label": "中央汇金投资",
                "published_at": "2024-01-02",
                "source": "test_seed",
            }
            for e in cfg["etfs"]
        ]
    )

    NationalTeamAnalyzer(db).recompute_all()

    pre_log = db.get_daily_log("2024-01-15")
    assert pre_log is not None
    assert pre_log["meta"]["direction_layer"]["multiscale"]["buy_days_20"] >= 3

    post_log = db.get_daily_log("2024-03-15")
    assert post_log is not None
    post_dl = post_log["meta"]["direction_layer"]
    assert post_dl["multiscale"]["buy_days_20"] == 0
    assert post_dl["multiscale"]["cum20_yi"] == 0.0
    assert post_dl["multiscale"]["cum5_yi"] == 0.0
    assert post_dl["wave_regime"]["cum5_yi"] == 0.0
    assert "已连买" not in (post_log.get("auto_summary") or "")


def test_gap08_backtest_fixture_sparse_gap_has_zero_bleed(tier5_base_db: Path) -> None:
    db = Database(tier5_base_db)
    lg_sep = db.get_daily_log("2024-09-26")
    assert lg_sep is not None
    assert lg_sep["meta"]["direction_layer"]["multiscale"]["buy_days_20"] == 0
    lg_nov = db.get_daily_log("2025-11-25")
    assert lg_nov is not None
    assert lg_nov["meta"]["direction_layer"]["multiscale"]["buy_days_20"] == 0


# ==============================================================================
# GAP-09: /api/dashboard?trade_date=<nonexistent> truncates future data
# ==============================================================================


def test_gap09_dashboard_missing_trade_date_truncates_future_data(tier5_server: dict[str, Any]) -> None:
    base = tier5_server["base_url"]
    db: Database = tier5_server["db"]

    # Seed radar events before and after 2024-10-01
    db.upsert_aux_events(
        [
            {
                "event_id": "rad_pre_2024",
                "event_type": "OUT_OF_POOL_RADAR",
                "code": "512100",
                "event_date": "2024-09-30",
                "published_at": "2024-09-30",
                "title": "Pre-holiday radar",
                "source": "exchange_full_sidecar",
                "payload": {"name": "中证1000ETF", "share_delta_yi": 2.5},
            },
            {
                "event_id": "rad_post_2025",
                "event_type": "OUT_OF_POOL_RADAR",
                "code": "512100",
                "event_date": "2025-04-08",
                "published_at": "2025-04-08",
                "title": "Future radar",
                "source": "exchange_full_sidecar",
                "payload": {"name": "中证1000ETF", "share_delta_yi": 5.0},
            },
        ]
    )

    # 1. Date earlier than all data
    r_early = httpx.get(f"{base}/api/dashboard?trade_date=1999-01-01", timeout=5.0)
    assert r_early.status_code == 200
    d_early = r_early.json()
    assert d_early["latest"] is None
    assert d_early["as_of_date"] is None
    assert d_early["trend"] == []
    assert d_early["window_stats"]["d5"]["days"] == 0
    assert d_early["window_stats"]["d1250"]["days"] == 0
    assert d_early["out_of_pool_radar"]["items"] == []
    assert d_early["recent_announcements"] == []

    # 2. Holiday date inside historical range (2024-10-01 has no log)
    r_hol = httpx.get(f"{base}/api/dashboard?trade_date=2024-10-01", timeout=5.0)
    assert r_hol.status_code == 200
    d_hol = r_hol.json()
    assert d_hol["latest"] is None
    assert d_hol["as_of_date"] is None
    assert len(d_hol["trend"]) > 0
    assert all(x["trade_date"] <= "2024-10-01" for x in d_hol["trend"])
    assert all(a["publish_date"] <= "2024-10-01" for a in d_hol["recent_announcements"])
    if d_hol["out_of_pool_radar"]["trade_date"]:
        assert d_hol["out_of_pool_radar"]["trade_date"] <= "2024-10-01"

    # 3. Malformed trade_date
    r_bad = httpx.get(f"{base}/api/dashboard?trade_date=not-a-date", timeout=5.0)
    assert r_bad.status_code == 200
    d_bad = r_bad.json()
    assert d_bad["latest"] is None
    assert d_bad["trend"] == []
    assert d_bad["window_stats"]["d5"]["days"] == 0
    assert d_bad["out_of_pool_radar"]["items"] == []
    assert d_bad["recent_announcements"] == []


# ==============================================================================
# GAP-10: /api/dashboard normalizes non-zero-padded / whitespace trade_date
# ==============================================================================


def test_gap10_dashboard_trade_date_normalization_prevents_future_leak(tier5_server: dict[str, Any]) -> None:
    base = tier5_server["base_url"]
    db: Database = tier5_server["db"]

    db.upsert_aux_events(
        [
            {
                "event_id": "gap10_rad_pre",
                "event_type": "OUT_OF_POOL_RADAR",
                "code": "512100",
                "event_date": "2024-04-30",
                "published_at": "2024-04-30",
                "title": "Pre-May radar",
                "source": "exchange_full_sidecar",
                "payload": {"name": "中证1000ETF", "share_delta_yi": 1.2},
            },
            {
                "event_id": "gap10_rad_future",
                "event_type": "OUT_OF_POOL_RADAR",
                "code": "512100",
                "event_date": "2024-10-08",
                "published_at": "2024-10-08",
                "title": "Future Oct radar",
                "source": "exchange_full_sidecar",
                "payload": {"name": "中证1000ETF", "share_delta_yi": 9.9},
            },
        ]
    )

    # 1. Non-zero-padded date without log must normalize to 2024-05-06 and truncate future data
    r_nonpad = httpx.get(f"{base}/api/dashboard?trade_date=2024-5-6", timeout=5.0)
    assert r_nonpad.status_code == 200
    d_nonpad = r_nonpad.json()
    assert d_nonpad["latest"] is None
    assert d_nonpad["as_of_date"] is None
    assert all(x["trade_date"] <= "2024-05-06" for x in d_nonpad["trend"])
    assert all(a["publish_date"] <= "2024-05-06" for a in d_nonpad["recent_announcements"])
    if d_nonpad["out_of_pool_radar"]["trade_date"]:
        assert d_nonpad["out_of_pool_radar"]["trade_date"] <= "2024-05-06"

    # 2. Non-zero-padded existing date resolves normalized 2025-04-07
    r_nonpad_hit = httpx.get(f"{base}/api/dashboard?trade_date=2025-4-7", timeout=5.0)
    assert r_nonpad_hit.status_code == 200
    d_nonpad_hit = r_nonpad_hit.json()
    assert d_nonpad_hit["latest"] is not None
    assert d_nonpad_hit["latest"]["trade_date"] == "2025-04-07"
    assert d_nonpad_hit["as_of_date"] == "2025-04-07"
    assert all(x["trade_date"] <= "2025-04-07" for x in d_nonpad_hit["trend"])

    # 3. Whitespace-padded existing date resolves 2025-04-07
    r_ws = httpx.get(f"{base}/api/dashboard", params={"trade_date": " 2025-04-07 "}, timeout=5.0)
    assert r_ws.status_code == 200
    d_ws = r_ws.json()
    assert d_ws["latest"] is not None
    assert d_ws["latest"]["trade_date"] == "2025-04-07"
    assert d_ws["as_of_date"] == "2025-04-07"

    # 4. Invalid calendar date returns empty slices
    r_cal = httpx.get(f"{base}/api/dashboard?trade_date=2024-02-30", timeout=5.0)
    assert r_cal.status_code == 200
    d_cal = r_cal.json()
    assert d_cal["latest"] is None
    assert d_cal["trend"] == []
    assert d_cal["window_stats"]["d5"]["days"] == 0
    assert d_cal["out_of_pool_radar"]["items"] == []
    assert d_cal["recent_announcements"] == []


# ==============================================================================
# GAP-11: /api/logs, /api/logs/export, /api/logs/{trade_date} date normalization
#         & fetch_sse_shares_for_date top-level non-dict guard
# ==============================================================================


def test_gap11_logs_and_export_date_normalization(tier5_server: dict[str, Any]) -> None:
    base = tier5_server["base_url"]

    # 1. /api/logs with non-zero-padded and whitespace-padded dates matches canonical YYYY-MM-DD
    r_canon = httpx.get(
        f"{base}/api/logs",
        params={"start_date": "2025-01-01", "end_date": "2025-04-08", "limit": 200},
        timeout=5.0,
    )
    assert r_canon.status_code == 200
    d_canon = r_canon.json()
    canon_dates = [x["trade_date"] for x in d_canon["items"]]
    assert d_canon["total"] > 0
    assert all("2025-01-01" <= dt <= "2025-04-08" for dt in canon_dates)

    for s_raw, e_raw in (
        ("2025-1-1", "2025-4-8"),
        (" 2025-01-01 ", " 2025-04-08 "),
    ):
        r_var = httpx.get(
            f"{base}/api/logs",
            params={"start_date": s_raw, "end_date": e_raw, "limit": 200},
            timeout=5.0,
        )
        assert r_var.status_code == 200
        d_var = r_var.json()
        assert d_var["total"] == d_canon["total"]
        assert [x["trade_date"] for x in d_var["items"]] == canon_dates
        assert not any(x["trade_date"] > "2025-04-08" for x in d_var["items"])

    # 2. /api/logs?end_date=2024-5-6 normalizes to 2024-05-06; malformed/inverted dates return empty
    r_may_canon = httpx.get(
        f"{base}/api/logs",
        params={"end_date": "2024-05-06", "limit": 1500},
        timeout=5.0,
    )
    r_may_nonpad = httpx.get(
        f"{base}/api/logs",
        params={"end_date": "2024-5-6", "limit": 1500},
        timeout=5.0,
    )
    assert r_may_canon.status_code == 200 and r_may_nonpad.status_code == 200
    d_may_canon = r_may_canon.json()
    d_may_nonpad = r_may_nonpad.json()
    assert d_may_nonpad["total"] == d_may_canon["total"]
    assert all(x["trade_date"] <= "2024-05-06" for x in d_may_nonpad["items"])

    for bad_params in (
        {"end_date": "abc"},
        {"start_date": "2024-02-30"},
        {"start_date": "2025-04-08", "end_date": "2025-01-01"},
    ):
        r_bad = httpx.get(f"{base}/api/logs", params=bad_params, timeout=5.0)
        assert r_bad.status_code == 200
        d_bad = r_bad.json()
        assert d_bad["total"] == 0
        assert d_bad["items"] == []
        assert d_bad["has_more"] is False

    # 3. /api/logs/export (csv & markdown) matches canonical export and returns 0 data rows for invalid end_date
    csv_canon = httpx.get(
        f"{base}/api/logs/export",
        params={"fmt": "csv", "start_date": "2025-01-01", "end_date": "2025-04-08"},
        timeout=5.0,
    )
    csv_nonpad = httpx.get(
        f"{base}/api/logs/export",
        params={"fmt": "csv", "start_date": "2025-1-1", "end_date": "2025-4-8"},
        timeout=5.0,
    )
    assert csv_canon.status_code == 200 and csv_nonpad.status_code == 200
    assert csv_nonpad.text == csv_canon.text
    csv_rows = list(csv.reader(io.StringIO(csv_nonpad.text.lstrip("\ufeff"))))
    assert len(csv_rows) == 1 + d_canon["total"]
    assert [row[0] for row in csv_rows[1:]] == canon_dates

    md_canon = httpx.get(
        f"{base}/api/logs/export",
        params={"fmt": "markdown", "start_date": "2025-01-01", "end_date": "2025-04-08"},
        timeout=5.0,
    )
    md_nonpad = httpx.get(
        f"{base}/api/logs/export",
        params={"fmt": "markdown", "start_date": "2025-1-1", "end_date": "2025-4-8"},
        timeout=5.0,
    )
    assert md_canon.status_code == 200 and md_nonpad.status_code == 200
    assert md_nonpad.text == md_canon.text
    assert f"导出条数：{d_canon['total']} 条" in md_nonpad.text

    csv_bad = httpx.get(
        f"{base}/api/logs/export",
        params={"fmt": "csv", "end_date": "abc"},
        timeout=5.0,
    )
    assert csv_bad.status_code == 200
    csv_bad_rows = list(csv.reader(io.StringIO(csv_bad.text.lstrip("\ufeff"))))
    assert len(csv_bad_rows) == 1

    md_bad = httpx.get(
        f"{base}/api/logs/export",
        params={"fmt": "markdown", "end_date": "abc"},
        timeout=5.0,
    )
    assert md_bad.status_code == 200
    assert "导出条数：0 条" in md_bad.text
    assert "\n## " not in md_bad.text

    # 4. /api/logs/{trade_date} and /api/logs/{trade_date}/note normalize trade_date
    for path_td in ("2025-4-7", "%202025-04-07%20"):
        r_det = httpx.get(f"{base}/api/logs/{path_td}", timeout=5.0)
        assert r_det.status_code == 200
        assert r_det.json()["log"]["trade_date"] == "2025-04-07"

    r_det_bad = httpx.get(f"{base}/api/logs/abc", timeout=5.0)
    assert r_det_bad.status_code == 404

    r_note_ok = httpx.put(
        f"{base}/api/logs/2025-4-7/note",
        json={"user_note": "gap11 note", "user_tags": "测试"},
        timeout=5.0,
    )
    assert r_note_ok.status_code == 200
    assert r_note_ok.json()["log"]["trade_date"] == "2025-04-07"
    assert r_note_ok.json()["log"]["user_note"] == "gap11 note"

    r_note_bad = httpx.put(
        f"{base}/api/logs/abc/note",
        json={"user_note": "bad", "user_tags": ""},
        timeout=5.0,
    )
    assert r_note_bad.status_code == 404

    # 5. fetch_sse_shares_for_date top-level non-dict JSON payload returns [] cleanly
    bad_sse_resp = MagicMock()
    bad_sse_resp.json.return_value = ["not-a-dict"]
    with patch("src.fetchers.shares.request_with_fallback", return_value=bad_sse_resp):
        assert fetch_sse_shares_for_date("2025-01-07", {"510300"}) == []
