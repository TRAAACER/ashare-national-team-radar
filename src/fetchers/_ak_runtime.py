"""仅在应用的 AKShare 入口收紧网络超时，不修改 requests 或启动遗留后台线程。"""
from __future__ import annotations

import threading
import time
from concurrent.futures import CancelledError
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Iterator

from src.fetchers.http_client import stopping

_AK_CONFIG_LOCK = threading.Lock()
_LOCK_TIMEOUT = 18.0


@contextmanager
def interruptible_lock(lock: Any) -> Iterator[None]:
    """排队等锁时也响应退出。超时由调用者按原有数据源顺序降级。"""
    deadline = time.monotonic() + _LOCK_TIMEOUT
    while not stopping():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("等待数据源访问锁超时")
        if lock.acquire(timeout=min(0.1, remaining)):
            try:
                if stopping():
                    raise CancelledError()
                yield
            finally:
                lock.release()
            return
    raise CancelledError()


def _bounded_timeout(old: Any) -> tuple[float, float]:
    def cap(value: Any, maximum: float) -> float:
        return value if isinstance(value, (int, float)) and 0 < value < maximum else maximum

    connect, read = old if isinstance(old, tuple) and len(old) == 2 else (old, old)
    return cap(connect, 5.0), cap(read, 12.0)


def call_ak(ak: Any, fn: Callable[..., Any], *, v8_lock: Any = None, **kwargs: Any) -> Any:
    """AKShare 的超时配置全局共享，四个入口串行设置并还原。

    锁定版支持连接/读空闲超时，不能中断进行中的 DNS、解析或持续下载。
    不支持官方超时接口的旧版本保留其原生行为。先排 AK 队列，再进入 V8。
    """
    with interruptible_lock(_AK_CONFIG_LOCK), (
        interruptible_lock(v8_lock) if v8_lock is not None else nullcontext()
    ):
        get = getattr(ak, "get_timeout", None)
        set_ = getattr(ak, "set_timeout", None)
        if callable(get) and callable(set_):
            old = get()
            bounded = _bounded_timeout(old)
            set_(bounded)
            try:
                result = fn(**kwargs)
            finally:
                if get() == bounded:
                    set_(old)
        else:
            result = fn(**kwargs)
    return None if stopping() else result
