"""AKShare 入口的锁、超时还原、取消与深市分片边界，全程模拟上游。"""
from concurrent.futures import CancelledError
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from src.fetchers import _ak_runtime as runtime, market, shares
from src.fetchers.http_client import cancel_pending_on


@pytest.mark.parametrize("original,bounded", [(None, (5, 12)), (2, (2, 2)), ((4, 60), (4, 12))])
def test_ak_limits_preserve_shorter_timeout_and_restore_on_error(original, bounded):
    ak = SimpleNamespace(timeout=original)
    ak.get_timeout = lambda: ak.timeout
    ak.set_timeout = lambda value: setattr(ak, "timeout", value)
    v8 = Lock()

    def fail(symbol):
        assert symbol == "sh000300" and v8.locked()
        assert ak.timeout == bounded
        raise ValueError("invalid data")

    with pytest.raises(ValueError, match="invalid data"):
        runtime.call_ak(ak, fail, v8_lock=v8, symbol="sh000300")
    assert ak.timeout == original and not v8.locked()
    assert runtime.call_ak(ak, lambda: ak.timeout) == bounded
    assert ak.timeout == original
    assert runtime.call_ak(object(), lambda: 1) == 1


def test_ak_stops_while_queued_without_running_or_releasing_another_owner():
    event, blocker = Event(), Mock()
    target = Mock()

    def wait(timeout):
        assert timeout <= .1
        event.set()
        return False

    blocker.acquire.side_effect = wait
    with cancel_pending_on(event), pytest.raises(CancelledError):
        runtime.call_ak(object(), target, v8_lock=blocker)
    target.assert_not_called()
    blocker.release.assert_not_called()
    assert not runtime._AK_CONFIG_LOCK.locked()


def test_v8_timeout_falls_back_without_retrying_after_stop(monkeypatch):
    event = Event()
    monkeypatch.setattr(runtime, "_LOCK_TIMEOUT", 0)
    with pytest.raises(TimeoutError):
        market._decode_sina_klc_payload('var t="data";')

    def primary(*args, **kwargs):
        event.set()
        raise TimeoutError()

    with (
        cancel_pending_on(event),
        patch.object(market, "_fetch_etf_daily_sina_real", side_effect=primary),
        patch.object(market, "_fetch_etf_daily_eastmoney_push2his") as secondary,
        patch.object(market, "request_with_fallback") as http,
    ):
        assert market.fetch_etf_daily_one({"code": "510300"}) == []
        assert market.fetch_benchmark_daily("000300", "沪深300", "SH") == []
        secondary.assert_not_called()
        http.assert_not_called()


def test_szse_radar_uses_last_two_dates_across_chunk_boundary_and_discards_after_cancel():
    def data(day):
        return pd.DataFrame([
            {"日期": day, "基金代码": code, "基金简称": "沪深300ETF", "基金份额": 9e8}
            for code in ["159919", "159900"]
        ])

    args = ("2026-01-01", "2026-02-15", {"159919"})
    days = ["2026-02-14", "2026-02-15"]
    radar = []
    with patch.object(shares.ak, "fund_scale_daily_szse", side_effect=[data(d) for d in days]):
        got = shares.fetch_szse_shares_range(*args, radar_sink=radar)
    assert [(r["code"], r["trade_date"]) for r in got] == [("159919", d) for d in days]
    assert [(r["code"], r["trade_date"]) for r in radar] == [("159900", d) for d in days]

    event = Event()
    radar.clear()

    def cancel(**kwargs):
        if kwargs["end_date"] == "20260215":
            event.set()
        return data(days[int(event.is_set())])

    with cancel_pending_on(event), patch.object(shares.ak, "fund_scale_daily_szse", side_effect=cancel):
        assert shares.fetch_szse_shares_range(*args, radar_sink=radar) == []
    assert radar == []
