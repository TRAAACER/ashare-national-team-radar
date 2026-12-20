"""同步作业跨进程租约。心跳只续原租约，绝不在任务途中重新抢锁。"""

from __future__ import annotations

import logging
import threading
from datetime import date, timedelta
from typing import TYPE_CHECKING

from src.trading_calendar import trading_days_between

if TYPE_CHECKING:
    from src.db import Database

logger = logging.getLogger(__name__)


class SyncInterrupted(RuntimeError):
    """关闭窗口或丢失原租约，需要在下一写入边界停止。"""


class SyncLease:
    def __init__(
        self,
        db: Database,
        owner_id: str,
        ttl: int = 900,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.db = db
        self.owner_id = owner_id
        self.ttl = ttl
        self._done = threading.Event()
        self._lost = threading.Event()
        self._stop_event = stop_event
        self._thread = threading.Thread(target=self._heartbeat, name="sync-lease", daemon=True)

    def acquire(self) -> bool:
        if self._done.is_set() or (self._stop_event is not None and self._stop_event.is_set()):
            return False
        if not self.db.acquire_sync_lease(self.owner_id, ttl_seconds=self.ttl):
            return False
        try:
            self._thread.start()
        except BaseException:
            self.db.release_sync_lease(self.owner_id)
            raise
        return True

    def stop_heartbeat(self, join_timeout: float | None = None) -> None:
        """停止续约心跳，避免关停阶段继续延长数据库租约。"""
        self._done.set()
        if (
            join_timeout is not None
            and self._thread.ident is not None
            and threading.current_thread() is not self._thread
        ):
            self._thread.join(timeout=max(0.0, join_timeout))

    def _heartbeat(self) -> None:
        while not self._done.wait(self.ttl / 3):
            if self._stop_event is not None and self._stop_event.is_set():
                self._done.set()
                return
            try:
                self.check()
            except SyncInterrupted:
                if self._done.is_set() or (self._stop_event is not None and self._stop_event.is_set()):
                    self._done.set()
                    return
                logger.exception("同步租约心跳失败，停止续约")
                return

    def _mark_lost(self) -> None:
        self._lost.set()
        if self._stop_event is not None:
            self._stop_event.set()

    def check(self) -> None:
        """长抓取返回后主动核对所有者，覆盖休眠唤醒时心跳尚未恢复的窗口。"""
        if self._done.is_set() or (self._stop_event is not None and self._stop_event.is_set()):
            raise SyncInterrupted("同步已请求停止，停止租约续约")
        if not self._lost.is_set():
            try:
                if self.db.renew_sync_lease(self.owner_id, ttl_seconds=self.ttl):
                    return
            except Exception as exc:
                self._mark_lost()
                raise SyncInterrupted("无法确认同步租约，中止当前任务") from exc
            self._mark_lost()
        raise SyncInterrupted("同步租约失效，中止当前任务")

    def close(self) -> None:
        self._done.set()
        if self._thread.ident is not None:
            self._thread.join()
        try:
            self.db.release_sync_lease(self.owner_id)
        except Exception:
            logger.exception("释放同步租约失败，请检查数据库")


def benchmark_windows(
    db: Database, today: date, *, backfill_days: int, full_days: int, force: bool
) -> dict[str, int]:
    """按每个指数最早缺日扩窗，保留 45 日修订窗口。返回值中没有的指数由调用方全量获取。"""
    if force:
        return {}
    expected = trading_days_between(today - timedelta(days=backfill_days * 2), today)[-backfill_days:]
    if not expected:
        return {}
    available: dict[str, set[str]] = {}
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT code, trade_date FROM benchmark_daily
               WHERE trade_date BETWEEN ? AND ? AND close > 0
                 AND (code != '000300' OR (volume_unit = 'sina_shares' AND volume > 0))""",
            (expected[0], expected[-1]),
        )
        for code, day in rows:
            available.setdefault(code, set()).add(day)
    windows = {}
    for code, days in available.items():
        missing = next((i for i, day in enumerate(expected) if day not in days), len(expected))
        if missing:
            windows[code] = min(full_days, max(45, len(expected) - missing + 35))
    return windows
