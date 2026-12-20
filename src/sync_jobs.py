"""进程内作业名额及跨进程租约生命周期。业务流程只需在写入和长抓取边界检查。"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from src.sync_runtime import SyncInterrupted, SyncLease

logger = logging.getLogger(__name__)


class SyncJobs:
    def _init_jobs(self) -> None:
        self._lock = threading.Lock()
        self._bg_lock = threading.Lock()
        self._bg_thread: threading.Thread | None = None
        self._lease: SyncLease | None = None
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._stop_requested = threading.Event()
        self._owner_id = f"sync-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._job_cancel = threading.Event()

    def _new_lease(self, ttl: int) -> SyncLease:
        raise NotImplementedError

    def is_busy(self) -> bool:
        """检查本进程或跨进程同步/重算任务是否正在占用锁（供 PUT /api/settings B4 并发防护）."""
        if self.state.get("is_running") or self._bg_thread is not None or self._lock.locked():
            return True
        try:
            return self.db.is_sync_lease_held_by_other(self._owner_id)
        except Exception:
            logger.exception("无法核对跨进程同步租约")
            return True

    def request_stop(self) -> None:
        self._stop_requested.set()
        with self._bg_lock:
            self._job_cancel.set()
            lease = self._lease
        if lease is not None:
            lease.stop_heartbeat()

    def release_lease_on_shutdown_timeout(self) -> None:
        """关停等待超时兜底：停掉续约心跳并主动释放跨进程租约，防止卡死网络调用阻塞下次启动。"""
        with self._bg_lock:
            lease = self._lease
        if lease is not None:
            lease.stop_heartbeat(join_timeout=1.0)
        try:
            self.db.release_sync_lease(self._owner_id)
        except Exception:
            logger.exception("关停超时释放同步租约失败")

    def wait_idle(self, timeout: float = 3.0) -> bool:
        return self._idle_event.wait(timeout=timeout)

    def _checkpoint(self) -> None:
        if self._stop_requested.is_set():
            raise SyncInterrupted("用户关闭窗口，已中止同步")
        if self._lease is not None:
            self._lease.check()

    def _reserve_job(self, trigger: str, worker: threading.Thread | None = None) -> bool:
        # 先预留本地名额。SQLite 获取租约可能等锁，不能占着 _bg_lock 等待。
        with self._bg_lock:
            if self._stop_requested.is_set():
                return False
            if self._bg_thread is threading.current_thread():
                return self._lock.acquire(blocking=False)
            if self._bg_thread is not None or self._lock.locked():
                return False
            if worker is None:
                if not self._lock.acquire(blocking=False):
                    return False
            self._bg_thread = worker
            self._idle_event.clear()
            self._job_cancel = threading.Event()
            self._owner_id = f"sync-{os.getpid()}-{uuid.uuid4().hex}"
        reserved = False
        try:
            lease = self._new_lease(600 if trigger == "recompute" else 900)
            if not lease.acquire():
                return False
            with self._bg_lock:
                self._lease = lease
                stopped = self._stop_requested.is_set()
            if stopped:
                lease.stop_heartbeat()
                return False
            self.state.update(is_running=True, trigger=trigger, last_error=None)
            reserved = True
            return True
        finally:
            if not reserved:
                self._finish_job()

    def _finish_job(self) -> None:
        # wait_idle 为真时，租约、心跳线程与本地名额必须都已释放。
        try:
            if self._lease is not None:
                self._lease.close()
        finally:
            with self._bg_lock:
                self._job_cancel.set()
                self._lease = None
                if self._bg_thread is None:
                    self._lock.release()
                self._bg_thread = None
                self.state["is_running"] = False
                self._idle_event.set()

    def _run_background_target(self, trigger: str = "manual", force: bool = False) -> None:
        try:
            self.run_smart_sync(trigger=trigger, force=force)
        finally:
            self._finish_job()

    def run_in_background(self, trigger: str = "manual", force: bool = False) -> bool:
        worker = threading.Thread(
            target=self._run_background_target,
            kwargs={"trigger": trigger, "force": force},
            name="gjdjk-sync",
            daemon=True,
        )
        # 在向 HTTP 调用方返回 started=True 之前真正取得租约，防两个进程都报告启动成功。
        if not self._reserve_job(trigger, worker):
            return False
        try:
            worker.start()
        except BaseException:
            self._finish_job()
            raise
        return True
