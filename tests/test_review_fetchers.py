"""离线采集回归。固定上游回包，不依赖代理、实网或真实通知渠道。"""

from __future__ import annotations

import json
from concurrent.futures import CancelledError
from datetime import datetime
from threading import Event
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import requests

from src import notifier
from src.fetchers import holdings_ann as ann
from src.fetchers import http_client as http
from src.fetchers import market, shares

URL = "https://example.invalid/query"
ETF = {"code": "510300", "name": "ETF", "exchange": "SH", "group": "HS300"}


def response(status=200, obj=None, **headers):
    res = requests.Response()
    res.url = URL
    res.status_code = status
    res.headers.update(headers)
    res._content = json.dumps(obj).encode()
    res._content_consumed = True
    return res


def test_http_retries_bounded_with_retry_after_and_closes_sessions():
    limit = response(429, **{"Retry-After": "3"})
    with (
        patch.object(requests.Session, "request", side_effect=[limit, response()]) as req,
        patch.object(requests.Session, "close") as closed,
        patch.object(http.time, "sleep") as sleep,
    ):
        assert http.request_with_fallback("GET", URL).status_code == 200
        sleep.assert_called_once_with(3)
        closed.assert_called_once()
        assert req.call_count == 2 and req.call_args.kwargs["timeout"] == (5, 12)

    for bad in [response(429, **{"Retry-After": "600"}), response(403), requests.exceptions.SSLError()]:
        with (
            patch.object(requests.Session, "request", side_effect=[bad]) as req,
            patch.object(requests.utils, "get_environ_proxies") as proxy,
            patch.object(requests.Session, "close") as closed,
            pytest.raises(requests.RequestException),
        ):
            http.request_with_fallback("GET", URL)
        closed.assert_called_once()
        proxy.assert_not_called()
        assert req.call_count == 1


def test_http_proxy_only_after_transport_failure_and_no_https_downgrade():
    attempts = []

    def send(session, **options):
        attempts.append((session.trust_env, dict(session.proxies), session.verify))
        if len(attempts) == 1:
            raise requests.ConnectTimeout()
        return response()

    proxies = {"https": "http://127.0.0.1:3128"}
    with (
        patch.object(requests.Session, "request", send),
        patch.object(requests.utils, "get_environ_proxies", return_value=proxies),
    ):
        http.request_with_fallback("GET", URL, retries=1)
    assert attempts == [(False, {}, True), (False, proxies, True)]
    with patch.object(requests.adapters.HTTPAdapter, "send", return_value=response(302, Location="http://example.invalid")) as send_mock:
        with pytest.raises(requests.exceptions.SSLError):
            http.request_with_fallback("GET", URL)
        assert send_mock.call_count == 1


def test_shutdown_skips_queued_requests_and_interrupts_retry_without_cross_run_leak():
    stop = Event()
    started = Event()
    next_work = Mock()

    def fail(*args, **kwargs):
        started.set()
        raise requests.Timeout()

    with patch.object(requests.Session, "request", side_effect=fail) as request:
        with http.cancel_pending_on(stop), http.FetchPool(max_workers=1) as pool:
            active = pool.submit(http.request_with_fallback, "GET", URL)
            queued = pool.submit(next_work)
            assert started.wait(2)
            stop.set()
            with pytest.raises(CancelledError):
                active.result(timeout=2)
            with pytest.raises(CancelledError):
                queued.result(timeout=2)
        assert request.call_count == 1
        next_work.assert_not_called()
    assert not http.stopping()


def test_shares_reject_wrong_day_and_out_of_range_radar():
    def sse_row(day, code="510300", num="120,000"):
        return {"SEC_CODE": code, "SEC_NAME": "沪深300ETF", "STAT_DATE": day, "TOT_VOL": num}

    radar = []
    rows = [
        sse_row("2026-12-08"), sse_row("2026-12-10", "510310"),
        sse_row("2026-12-09", num=[1, 2]), sse_row("2026-12-09"),
    ]
    with patch.object(shares, "request_with_fallback", return_value=response(obj={"result": rows})) as req:
        got = shares.fetch_sse_shares_for_dates(["2026-12-09"] * 2, {"510300"}, radar_sink=radar)
    assert [(x["trade_date"], x["total_shares"]) for x in got] == [("2026-12-09", 1.2e9)]
    assert req.call_count == 1 and radar == []

    data = pd.DataFrame([
        {"基金代码": code, "日期": d, "基金份额": "900,000,000", "基金简称": "沪深300ETF"}
        for code, d in [("159919", "2026-12-09"), ("159919", "2026-12-10"), ("159900", "2026-12-10")]
    ])
    with patch.object(shares.ak, "fund_scale_daily_szse", return_value=data):
        sz = shares.fetch_szse_shares_range("2026-12-09", "2026-12-09", {"159919"}, radar_sink=radar)
    assert [(x["trade_date"], x["total_shares"]) for x in sz] == [("2026-12-09", 9e8)]
    assert radar == []


def test_benchmark_reverse_order_duplicate_day_and_no_ak_downgrade():
    recent = [
        {"day": "2026-12-11", "close": 121, "volume": 300},
        None,
        {"day": "2026-12-10", "close": 110, "volume": 200},
        {"day": "2026-12-10", "close": 110, "volume": None},
        {"day": "2026-11-31", "close": 100, "volume": 100},
    ]
    long = pd.DataFrame([
        {"date": "2026-12-09", "close": 100, "volume": 100},
        {"date": "2026-12-10", "close": 110, "volume": 2},
    ])
    with (
        patch.object(market, "datetime", Mock(now=lambda tz: datetime(2026, 12, 15, tzinfo=tz))),
        patch.object(market, "request_with_fallback", return_value=response(obj=recent)),
        patch("akshare.index_zh_daily_sina", return_value=long),
    ):
        got = market.fetch_benchmark_daily("000300", "沪深300", "SH", 1350)
    assert [r["pct_chg"] for r in got] == [None, 10, 10]
    assert [r["volume_unit"] for r in got] == ["ak_sina_shares", "sina_shares", "sina_shares"]
    assert [r["volume"] for r in got] == [100, 200, 300]


def test_etf_daily_sources_keep_units_and_amount_flags():
    latest = ["2026-12-10", "4.05", "4.4", "4.50", "4.00", "300"]
    earlier = ["2026-12-09", "4.00", "4.00", "4.10", "3.90", "100"]
    tencent = {"data": {"sh510300": {"day": [latest, earlier, earlier]}}}
    east = {"data": {"code": "510300", "klines": [",".join(x + ["40000"]) for x in [latest, earlier]]}}
    sina = [{**dict(zip(("day", "open", "close", "high", "low", "volume"), x)), "volume": str(int(x[5]) * 100)}
            for x in [latest, earlier]]
    with patch.object(market, "request_with_fallback", side_effect=[response(obj=x) for x in (tencent, east, sina)]):
        tx = market._fetch_etf_daily_tencent(ETF)
        em = market._fetch_etf_daily_eastmoney_push2his(ETF)
        sn = market._fetch_etf_daily_sina_json(ETF)
    for batch in (tx, em, sn):
        assert [row["volume"] for row in batch] == [10000, 30000]
        assert [row["pct_chg"] for row in batch] == [None, 10]
    assert tx == sn and tx[1]["amount_is_estimated"] == 1
    assert em[1]["amount"] == 40000 and em[1]["amount_is_estimated"] == 0
    with (
        patch.object(market, "request_with_fallback", side_effect=requests.HTTPError()),
        patch("akshare.fund_etf_hist_sina") as ak,
        pytest.raises(requests.HTTPError),
    ):
        market._fetch_etf_daily_sina_real(ETF)
    ak.assert_not_called()


def test_nav_invalid_row_isolation_and_one_fallback_no_nested_retries():
    millis = int(datetime(2026, 12, 10, tzinfo=market.TZ_CN).timestamp() * 1000)
    nw = [None, {"x": "bad", "y": 1}, {"x": millis, "y": 4.11}]
    ac = [["bad", 4], [millis, 5]]
    js = f'var fS_code="510300"; Data_netWorthTrend={json.dumps(nw)}; Data_ACWorthTrend={json.dumps(ac)};'
    with patch.object(market, "request_with_fallback", return_value=Mock(text=js)) as req:
        got = market.fetch_etf_nav_pingzhongdata("510300")
        assert req.call_count == 1 and got[0]["acc_nav"] == 5
    records = [None, {"FSRQ": "2026-12-10", "DWJZ": "-"}, {"FSRQ": "2026-12-10", "DWJZ": 4.11}]
    fallback = response(obj={"Data": {"LSJZList": records}})
    with patch.object(market, "request_with_fallback", side_effect=[Mock(text=js), fallback]) as req:
        got = market.fetch_etf_nav_pingzhongdata("510310")
        assert req.call_count == 2 and got[0]["code"] == "510310" and got[0]["nav"] == 4.11


def test_repeated_invalid_nav_page_cannot_loop_through_max_pages():
    bad = response(obj={"Data": {"LSJZList": [{"FSRQ": "2026-12-10", "DWJZ": "-"}] * 100}})
    with patch.object(market, "request_with_fallback", return_value=bad) as req:
        assert market._fetch_etf_nav_lsjz("510300", start_date="2026-01-01") == []
        assert req.call_count == 2


def test_tail_no_spurious_bars_in_missing_open():
    full = [[f"20261210{t}", 4, 4, 4, 4, 100] for t in sorted(market._TRADING_BARS)]
    assert len(market._parse_tail_metrics_from_klines("510300", [None] + full)) == 1
    fake = ["202612100915", 4, 4, 4, 4, 100]
    assert market._parse_tail_metrics_from_klines("510300", full[1:] + [fake]) == []


def test_top10_refuses_partial_repeated_or_wrong_security_page_without_dropping_namesakes():
    rows = [{"REPORT_DATE": "2025-12-31", "ORG_NAME": "甲", "HOLDER_RANK": rank,
             "HOLD_SHARE": 1000, "HOLD_SHARE_RATIO": 2, "SECURITY_CODE": "510300"} for rank in (1, 2)]
    first = response(obj={"result": {"pages": 2, "count": 2, "data": rows[:1]}})
    for broken in ([], [None], rows[:1], [{**rows[1], "SECURITY_CODE": "510310"}], [{**rows[1], "HOLD_SHARE": None}]):
        second = response(obj={"result": {"pages": 2, "count": 2, "data": broken}})
        with patch.object(ann, "request_with_fallback", side_effect=[first, second]) as req:
            assert ann.fetch_etf_top_holders_one(ETF) == []
            assert req.call_count == 2
    second = response(obj={"result": {"pages": 2, "count": 2, "data": rows[1:]}})
    with patch.object(ann, "request_with_fallback", side_effect=[first, second]):
        got = ann.fetch_etf_top_holders_one(ETF)
    assert [r["holder_rank"] for r in got] == [1, 2]


def test_invalid_calendar_or_holder_structure_cannot_become_anchor():
    assert not ann.is_valid_periodic_pub_date("2025-12-31", "2026-02-31")
    assert ann._parse_cninfo_pub_date(20250229) is None
    assert ann._parse_cninfo_pub_date("20250228") == "2025-02-28"
    assert ann._normalize_safe_http_url("https://[", URL) == ""
    html = "<tr><td>2026-06-30</td><td>101%</td><td>0%</td><td>0%</td><td>20</td></tr>"
    with patch.object(ann, "request_with_fallback", return_value=Mock(text=html)):
        assert ann.fetch_etf_holder_structure_one("510300") == []


def test_webhook_bad_authority_and_no_redirect_no_secret_echo():
    for url in ("https://[", "https://:90", "http://a:65536", "http://a:0", "https://evil@ok", "https://bad host/"):
        assert notifier.validate_webhook_url(url)[0] is False
    assert notifier.validate_webhook_url("http://[::1]:8080/hook")[0] is True
    key = "not-a-real-secret"
    with patch.object(requests, "post", side_effect=[
        response(307, {"msg": key}), requests.ConnectTimeout(URL + key),
        response(obj={"errcode": False, "msg": key}), response(obj={"code": 3, "StatusCode": 0, "msg": key}),
        response(obj={"StatusCode": 0}), response(204),
    ]) as send:
        results = [
            notifier._send_personal_wechat("serverchan", key, "t", "b"),
            notifier._send_personal_wechat("pushplus", key, "t", "b"),
            notifier._send_wecom(URL, "t", "b"),
            notifier._send_feishu(URL, key, "t", "b"),
            notifier._send_feishu(URL, key, "t", "b"),
            notifier._send_custom_webhook(URL, "t", "b"),
        ]
        assert [ok for ok, _ in results] == [False, False, False, False, True, True]
        assert key not in str(results)
        assert send.call_count == 6
        assert all(call.kwargs["allow_redirects"] is False for call in send.call_args_list)
