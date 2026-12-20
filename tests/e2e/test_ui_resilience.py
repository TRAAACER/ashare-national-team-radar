"""Offline browser checks for page lifetime, partial failures and date alignment."""

from typing import Any

import pytest

from tests.e2e.cdp_client import EdgeCDPClient

pytestmark = pytest.mark.e2e_browser


@pytest.fixture()
def page(e2e_browser: EdgeCDPClient, e2e_readonly_server: dict[str, Any]) -> EdgeCDPClient:
    e2e_browser.goto(e2e_readonly_server["base_url"])
    e2e_browser.wait_for("state.dashboardData && !statusPending")
    return e2e_browser


def test_pending_drawer_cannot_open_after_navigation_or_wrong_date(page: EdgeCDPClient) -> None:
    page.click(".nav-item[data-view='journal']")
    page.wait_for("state.journalItems.length > 0")
    assert page.eval("""
        (async () => {
          const read = apiGet;
          const first = state.journalItems[0];
          try {
            apiGet = async () => ({log:state.journalItems[1]});
            await openLogDrawer(first.trade_date);
            if (state.drawerDate) return false;
            let done;
            const future = new Promise(resolve => done = resolve);
            apiGet = url => url.startsWith('/api/logs/') ? future : read(url);
            const open = openLogDrawer(first.trade_date);
            switchView('overview');
            done({log:first});
            await open;
            return !state.drawerDate && $('log-drawer').classList.contains('hidden') &&
              $('drawer-backdrop').classList.contains('hidden') && !document.querySelector('.app-shell').inert;
          } finally { apiGet = read; }
        })()
    """)


def test_modal_focus_and_keyboard_return(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (() => {
          const trigger = $('btn-open-methodology');
          trigger.focus();
          trigger.click();
          const shell = document.querySelector('.app-shell');
          const entered = shell.inert && document.activeElement === $('btn-close-method');
          document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape'}));
          return entered && !shell.inert && document.activeElement === trigger &&
            $('method-modal').classList.contains('hidden');
        })()
    """)


def test_independent_holdings_and_announcements_with_safe_retry(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (async () => {
          const read = apiGet;
          let offline = true;
          try {
            apiGet = async url => {
              if (url === '/api/holdings') return {named_anchor_report_date:'2026-06-30'};
              if (url !== '/api/announcements') return read(url);
              if (offline) throw new Error('<i data-marker>离线</i>');
              return {items:[{title:'公告', url:'https://example.invalid/a' + String.fromCharCode(1)}]};
            };
            await loadHoldingsAndAnnouncements();
            const error = $('read-error-announcements');
            if ($('h-report-date').textContent !== '2026-06-30' || !error || error.querySelector('[data-marker]')) return false;
            offline = false;
            await error.querySelector('button').onclick();
            return !$('read-error-announcements') &&
              $('ann-list').querySelector('a').getAttribute('aria-disabled') === 'true';
          } finally { apiGet = read; }
        })()
    """)


def test_settings_edit_survives_slow_history_and_tab_change(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (async () => {
          const read = apiGet;
          let done;
          const future = new Promise(resolve => done = resolve);
          try {
            apiGet = async url => {
              if (url === '/api/settings') return {backfill_days:111};
              if (url === '/api/notifications') return future;
              return read(url);
            };
            switchView('settings');
            await Promise.resolve();
            if (!settingsReady) return false;
            const field = $('set-backfill-days');
            field.value = '543';
            field.dispatchEvent(new Event('input', {bubbles:true}));
            switchView('journal');
            switchView('settings');
            done({items:[]});
            await Promise.resolve();
            return field.value === '543' && !$('settings-unsaved').classList.contains('hidden');
          } finally { apiGet = read; }
        })()
    """)


def test_polling_drops_stale_results_and_preserves_schedule(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (async () => {
          const read = apiGet;
          const calls = [];
          let done;
          const future = new Promise(resolve => done = resolve);
          const idle = {is_running:false, total_logs:10, last_run_at:'2026-12-18'};
          try {
            pausePolling();
            lastSnapshot = undefined;
            apiGet = async url => {
              calls.push(url);
              if (calls.length === 1) return future;
              if (url === '/api/status') return {...idle, autostart_info:{enabled:true, schedule_time:'21:37'}};
              return idle;
            };
            const first = pollStatus(true);
            await pollStatus();
            await pollStatus(true);
            done({is_running:true});
            await first;
            await pollStatus();
            return calls.join(',') === '/api/status,/api/status,/api/status?brief=true' &&
              !state.wasRunning && !statusPending && $('sidebar-autostart').textContent.includes('21:37');
          } finally { apiGet = read; }
        })()
    """)


def test_empty_chart_disposes_instance_and_recovers(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (() => {
          const first = state.charts.trend;
          const d = state.dashboardData;
          renderTrendChart([]);
          const empty = first.isDisposed() && !state.charts.trend &&
            !$('chart-trend').querySelector('canvas') && $('chart-trend').textContent.includes('暂无');
          renderTrendChart(d.trend, d.benchmark_selected, d.flow_scope, d.groups_meta);
          return empty && state.charts.trend !== first && !!$('chart-trend').querySelector('canvas');
        })()
    """)
    page.assert_no_errors()


def test_dates_and_missing_amounts_cannot_imply_confirmed_reductions(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (() => {
          const log = {trade_date:'2026-12-15'};
          const rb = {strict_replay_state:'READY', freeze_status:'FROZEN',
            pool_reduction_confirmed_10:true, trade_date:'2026-12-16', net_lb_10_yi:150};
          renderSidecarEvidence({reduction_lower_bound:rb}, null, log);
          if (!$('sidecar-evidence-card').classList.contains('hidden')) return false;
          renderSidecarEvidence({reduction_lower_bound:{...rb, ...log, net_lb_10_yi:null}}, null, log);
          renderDateSelector(['2026-02-30', log.trade_date], log.trade_date);
          renderJournalList([{...log, total_net_flow_yi:null}]);
          return $('overview-date-select').length === 1 &&
            !$('sidecar-bounds-box').textContent.includes('证实全池净减') &&
            $('journal-summary-bar').textContent.includes('待披露');
        })()
    """)


def test_timeout_never_replays_or_claims_confirmed_failure(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (async () => {
          const real = window.fetch;
          let calls = 0;
          try {
            window.fetch = (_, opts) => new Promise((resolve, reject) => {
              calls++;
              opts.signal.addEventListener('abort', () => reject(new DOMException('', 'AbortError')));
            });
            await apiSend('/unused', 'POST', {}, {timeoutMs:5});
            return false;
          } catch (error) {
            return calls === 1 && error.message.includes('未收到确认');
          } finally { window.fetch = real; }
        })()
    """)


def test_unavailable_scheduler_never_submits_a_guessed_state(page: EdgeCDPClient) -> None:
    assert page.eval("""
        (async () => {
          const read = apiGet;
          const autostart_info = {mode:'unavailable', enabled:false};
          try {
            apiGet = async url => {
              if (url === '/api/notifications') return {items:[]};
              if (url === '/api/status') return {is_running:false, autostart_info};
              if (url === '/api/settings') return {auto_start_enabled:true, autostart_info};
              return read(url);
            };
            lastSnapshot = undefined;
            await pollStatus(true);
            await loadSettings();
            const form = readSettingsForm();
            return $('sidebar-autostart').textContent.includes('暂不可用') &&
              $('set-autostart').disabled && $('set-schedule-time').disabled &&
              !('auto_start_enabled' in form) && !('auto_schedule_time' in form);
          } finally { apiGet = read; }
        })()
    """)
