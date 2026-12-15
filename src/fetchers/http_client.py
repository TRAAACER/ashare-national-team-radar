"""HTTP 会话辅助：针对国内金融数据源提供直连优先 + 系统代理降级 + 指数退避重试."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from threading import Event
from urllib.parse import urljoin, urlsplit
from typing import Any
import requests

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


_stop: ContextVar[Event | None] = ContextVar("fetch_stop", default=None)


@contextmanager
def cancel_pending_on(event: Event | None) -> Iterator[None]:
    """停止信号只对当前同步及显式传入的工作线程生效，不跨实例污染。"""
    token = _stop.set(event)
    try:
        yield
    finally:
        _stop.reset(token)


def stopping() -> bool:
    event = _stop.get()
    return event is not None and event.is_set()


class FetchPool(ThreadPoolExecutor):
    """等待在途请求自然退出，已排队任务在执行前再次检查停止标记。"""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future:
        event = _stop.get()
        if event is None:
            return super().submit(fn, *args, **kwargs)

        def invoke() -> Any:
            with cancel_pending_on(event):
                if event.is_set():
                    raise CancelledError()
                return fn(*args, **kwargs)

        return super().submit(invoke)


def completed_fetches(futures: dict[Future, Any]) -> Iterator[Future]:
    for future in as_completed(futures):
        if stopping():
            for pending in futures:
                pending.cancel()
            return
        yield future


_TRANSIENT = frozenset({408, 429, 500, 502, 503, 504, 514})
_MAX_WAIT = 8.0


def _verify_redirect(response: requests.Response, **kwargs: Any) -> None:
    """在 requests 跟随每一跳之前阻止从已验证的 HTTPS 降级。"""
    if response.is_redirect and urlsplit(response.url).scheme == "https":
        dest = urljoin(response.url, response.headers["Location"])
        if urlsplit(dest).scheme != "https":
            raise requests.exceptions.SSLError("Refusing HTTPS downgrade", response=response)


def _wait_seconds(response: requests.Response, attempt: int) -> float:
    delay = (1.2 if response.status_code in (429, 503, 514) else 0.4) * 2**attempt
    raw = response.headers.get("Retry-After", "").strip()
    if raw:
        try:
            if raw.isascii() and raw.isdigit():
                return max(delay, float(raw))
            when = parsedate_to_datetime(raw)
            if when.tzinfo is not None:
                return max(delay, when.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return delay


def make_session(trust_env: bool = False) -> requests.Session:
    s = requests.Session()
    s.trust_env = trust_env
    s.headers.update(DEFAULT_HEADERS)
    s.max_redirects = 4
    s.hooks["response"].append(_verify_redirect)
    return s


def request_with_fallback(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    json: dict[str, Any] | None = None,
    timeout: float = 12.0,
    retries: int = 2,
) -> requests.Response:
    """仅供只读查询（含查询型 POST）。retries 为每条线路含首次的尝试次数。

    仅在直连传输失败且存在可用代理时切换，不用代理重放 HTTP 拒绝或 TLS 错误。
    保留系统 NO_PROXY 规则，只取代理配置，不隐式读取机器上的 .netrc 凭据。
    """
    if not math.isfinite(timeout) or timeout <= 0 or not 1 <= retries <= 5:
        raise ValueError("需要正的有限超时和 1 至 5 次尝试")
    with make_session(trust_env=False) as session:
        via_proxy = False
        attempt = 0
        while True:
            if stopping():
                raise CancelledError()
            try:
                resp = session.request(
                    method=method, url=url, params=params, data=data, json=json,
                    headers=headers, timeout=(min(timeout, 5.0), timeout),
                )
            except requests.exceptions.SSLError:
                raise
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
                if attempt + 1 >= retries:
                    if via_proxy:
                        raise
                    proxies = requests.utils.get_environ_proxies(url)
                    if not requests.utils.select_proxy(url, proxies):
                        raise
                    session.proxies.update(proxies)
                    via_proxy = True
                    attempt = 0
                    continue
                delay = 0.4 * 2**attempt
            else:
                if resp.status_code not in _TRANSIENT or attempt + 1 >= retries:
                    resp.raise_for_status()
                    return resp
                delay = _wait_seconds(resp, attempt)
                if delay > _MAX_WAIT:
                    # 长时限流交给下一轮调度；不可截断 Retry-After 后提前重发。
                    resp.raise_for_status()
                resp.close()
            event = _stop.get()
            if event is None:
                time.sleep(delay)
            elif event.wait(delay):
                raise CancelledError()
            attempt += 1
