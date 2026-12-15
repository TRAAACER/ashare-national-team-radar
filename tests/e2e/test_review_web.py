"""Regression checks against an isolated fixture, with deterministic response ordering."""

from __future__ import annotations

from typing import Any

import pytest

from tests.e2e.cdp_client import EdgeCDPClient

pytestmark = pytest.mark.e2e_browser


@pytest.fixture()
def page(e2e_browser: EdgeCDPClient, e2e_readonly_server: dict[str, Any]) -> EdgeCDPClient:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("state.dashboardData && $('view-overview').getAttribute('aria-busy') === 'false'")
    return e2e_browser


def test_sidecar_labels_are_scoped_to_the_module_and_cutoff(page: EdgeCDPClient) -> None:
    result = page.eval("""
        (() => {
          const rb = { strict_replay_state: 'UNPROVEN_TIMESTAMP', freeze_status: 'INCOMPLETE',
            trade_date: '2026-12-16', pool_reduction_confirmed_10: true, net_lb_10_yi: 123 };
          const hs = { strict_replay_state: 'WAIT', freeze_status: 'PREVIEW', provisional_ready: true,
            trade_date: rb.trade_date, provisional_state: 'WATCH', provisional_side: 1,
            data_ready_at: '2026-12-17T08:05:00Z', earliest_next_close: '2026-12-17T15:00:00+08:00',
            semiannual_large_buy_candidates: {period: '2026H1', top_candidates: [{code:'test'}]} };
          const previous = {strict_replay_state: 'ABSTAIN', freeze_status: 'ELIGIBLE', trade_date:'2026-12-15'};
          const later = {strict_replay_state: 'READY', freeze_status: 'FROZEN', trade_date:'2026-12-21'};
          const compare = { ...previous, trade_date: hs.trade_date, freeze_status:'FROZEN',
            ledger_record_kind:'late_arrival' };
          renderSidecarEvidence({ hs300_corroboration: hs, reduction_lower_bound: rb,
            hs300_corroboration_floorrob: compare },
            { hs300_corroboration: previous, reduction_lower_bound: later }, null);
          return [$('sidecar-hs300-box').textContent, $('sidecar-bounds-box').textContent];
        })()
    """)
    assert "实盘预览" in result[0] and "16:05" in result[0]
    assert "最近达标待入账" in result[0] and "2026H1" not in result[0]
    assert "60日成交量地板对照" in result[0] and "迟到定格" in result[0]
    assert "时间戳未获证" in result[1]
    assert "证实全池净减" not in result[1] and "2026-12-21" not in result[1]


def test_renderers_keep_untrusted_values_as_text_and_reuse_dates(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (() => {
          const sample = '<b data-untrusted>sample</b>';
          const valid = ['2026-12-16', '2026-12-15'];
          renderDateSelector(valid, valid[0]);
          const first = $('overview-date-select').firstChild;
          renderDateSelector([...valid, sample], valid[1]);
          renderSidecarEvidence({reduction_lower_bound: {
            strict_replay_state:'READY', freeze_status:'FROZEN', breach_count_10:sample,
            breach_etfs_10:[{code:'510300', h_yi:sample, s_yi:sample}]
          }});
          renderReductionBoundReview(Array(16).fill({quarter_end:'2026-06-30', report_breach:sample}));
          renderAnnouncements([{title:sample, url:'https://user:password@example.invalid/'}]);
          return first === $('overview-date-select').firstChild &&
            $('overview-date-select').value === valid[1] && $('overview-date-select').length === 2 &&
            $('holdings-reduction-review-body').rows.length === 16 &&
            !document.querySelector('[data-untrusted]') && $('sidecar-bounds-box').textContent.includes(sample) &&
            $('ann-list').querySelector('a').getAttribute('href') === '#';
        })()
    """)


def test_dashboard_restores_previous_controls_on_read_error(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (async () => {
          const read = apiGet;
          const old = $('overview-date-select').value;
          try {
            apiGet = async () => readApiResponse(new Response('offline', {status: 503}));
            state.selectedDate = $('overview-date-select').options[1].value;
            $('overview-date-select').value = state.selectedDate;
            state.trendDays = 30;
            await loadDashboard();
            return $('overview-date-select').value === old && state.selectedDate === null &&
              state.trendDays === 60 && $('app-toast').textContent.includes('503') &&
              $('view-overview').getAttribute('aria-busy') === 'false';
          } finally { apiGet = read; }
        })()
    """)


def test_journal_append_uses_filter_and_raw_offset(page: EdgeCDPClient) -> None:
    result = page.eval("""
        (async () => {
          const read = apiGet;
          const offsets = [];
          try {
            apiGet = async url => {
              if (!url.startsWith('/api/logs?')) return read(url);
              const query = new URL(url, location.href).searchParams;
              offsets.push(Number(query.get('offset')));
              const dates = query.has('keyword') ? ['2025-04-07'] :
                offsets.length === 1 ? ['2025-04-10'] : ['2025-04-10', '2025-04-09', '2025-04-09'];
              return {total:5, has_more:true, items: dates.map(trade_date => ({trade_date}))};
            };
            await loadJournal();
            const first = $('journal-list').firstElementChild;
            await loadJournal(true);
            const preserved = $('journal-list').firstElementChild === first;
            const count = state.journalItems.length;
            const offset = state.journalOffset;
            $('journal-keyword').value = '新筛选';
            $('journal-keyword').dispatchEvent(new Event('input'));
            const blocked = $('btn-journal-load-more').disabled;
            await loadJournal(true);
            return [offsets, preserved, count, offset, blocked, state.journalItems.map(x => x.trade_date)];
          } finally { apiGet = read; }
        })()
    """)
    assert result == [[0, 1, 0], True, 2, 4, True, ["2025-04-07"]]


def test_holdings_stale_response_cannot_hide_review_error(page: EdgeCDPClient) -> None:
    result = page.eval("""
        (async () => {
          const read = apiGet;
          let release;
          const early = new Promise(resolve => { release = resolve; });
          let calls = 0;
          try {
            apiGet = async url => {
              if (url === '/api/announcements') return {items:[]};
              if (url !== '/api/holdings') return read(url);
              return ++calls === 1 ? early : {total_nt_value_yi:0, reduction_bound_review_error:'复核失败'};
            };
            const delayed = loadHoldingsAndAnnouncements();
            await loadHoldingsAndAnnouncements();
            release({ total_nt_value_yi:88 });
            await delayed;
            return [$('h-total-val').textContent, $('holdings-reduction-review-error').textContent];
          } finally { apiGet = read; }
        })()
    """)
    assert result == ["--", "复核失败"]


def test_duplicate_sync_and_note_submissions_are_suppressed(page: EdgeCDPClient) -> None:
    result = page.eval("""
        (async () => {
          const send = apiSend;
          const calls = [];
          try {
            apiSend = async url => { calls.push(url); return {message:'完成'}; };
            await Promise.all([triggerSync(false), triggerSync(true)]);
            state.drawerDate = '2025-04-07';
            const pending = saveDrawerNote();
            const duplicate = saveDrawerNote();
            closeLogDrawer();
            await Promise.all([pending, duplicate]);
            return [calls, state.drawerDate, $('app-toast').textContent];
          } finally { apiSend = send; }
        })()
    """)
    assert result[0] == ["/api/sync", "/api/logs/2025-04-07/note"]
    assert result[1] is None
    assert "2025-04-07" in result[2]


def test_settings_inflight_save_preserves_subsequent_edits(page: EdgeCDPClient) -> None:
    page.click(".nav-item[data-view='settings']")
    page.wait_for("settingsReady")
    result = page.eval("""
        (async () => {
          const send = apiSend;
          let calls = 0;
          try {
            apiSend = async () => { calls++; return {}; };
            const pending = saveSettings();
            const duplicate = saveSettings();
            $('set-backfill-days').value = '543';
            $('set-backfill-days').dispatchEvent(new Event('input', {bubbles:true}));
            await Promise.all([pending, duplicate]);
            return [calls, $('set-backfill-days').value, $('set-custom-url').type];
          } finally { apiSend = send; }
        })()
    """)
    assert result == [1, "543", "password"]


def test_narrow_views_keep_document_within_viewport(page: EdgeCDPClient) -> None:
    page.cdp("Emulation.setDeviceMetricsOverride", {
        "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": False,
    })
    try:
        for view, ready in (
            ("overview", "$('view-overview').getAttribute('aria-busy') === 'false'"),
            ("journal", "state.journalItems.length > 0"),
            ("holdings", "$('h-report-date').textContent !== '--'"),
            ("settings", "settingsReady"),
        ):
            page.click(f".nav-item[data-view='{view}']")
            page.wait_for(ready)
            overflow = page.eval("""
                Array.from(document.querySelectorAll('.view.active *'))
                  .filter(el => !el.closest('.table-wrap') && el.getBoundingClientRect().right > innerWidth + 1)
                  .map(el => [el.id || el.className, el.getBoundingClientRect().right]).slice(0,8)
            """)
            assert page.eval("document.documentElement.scrollWidth <= innerWidth + 1"), (view, overflow)
    finally:
        page.cdp("Emulation.clearDeviceMetricsOverride")


def test_original_verdict_is_distinct_from_current_recomputation(page: EdgeCDPClient) -> None:
    result = page.eval("""
        (async () => {
          const read = apiGet;
          const date = '2026-12-15';
          const original = {trade_date:date, verdict_code:'STRONG_BUY', verdict_label:'原始买入',
            recorded_at:'2026-12-16T07:10:00Z', record_kind:'prospective_frozen',
            nt_est_mid_yi:56, nt_est_low_yi:45, nt_est_high_yi:60, total_net_flow_yi:90};
          const log = {...state.dashboardData.latest, trade_date:date,
            verdict_code:'CONFLICT', verdict_label:'当前冲突', nt_est_mid_yi:1,
            main_verdict_differs:true, main_verdict_source:'CURRENT_RECOMPUTATION',
            frozen_main_verdict:original, main_verdict_changed_fields:['verdict_code','nt_est_mid_yi']};
          try {
            apiGet = async url => url === '/api/logs/' + date ? {log, etf_details:[]} : read(url);
            renderHero(log);
            const pill = $('hero-verdict-pill').textContent;
            const notice = $('hero-main-verdict-callout').textContent;
            renderJournalList([log]);
            await openLogDrawer(date);
            const drawer = $('drawer-main-verdict-callout').textContent;
            const journal = $('journal-list').querySelector('.j-main-verdict')?.textContent;
            renderHero({...log, main_verdict_differs:false});
            return [pill, notice, drawer, journal, $('hero-main-verdict-callout').classList.contains('hidden'),
              mainVerdictNotice({...log, trade_date:'2026-12-14'}),
              mainVerdictNotice({...log, frozen_main_verdict:{...original,record_kind:'historical_replay'}})];
          } finally { apiGet = read; }
        })()
    """)
    assert result[0] == "当前冲突"
    assert result[1] == result[2] and "终判、估算中值" in result[1]
    assert "原始买入" in result[1] and "+56.00亿" in result[1] and "15:10" in result[1]
    assert "原始买入" in result[3] and "当前重算" in result[3]
    assert result[4] and not result[5]
    assert "历史回放" in result[6]
