"""数据库运行时。连接只在当前上下文存活，同步写入在持锁后核对归属。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Self

from src.config import DEFAULT_SETTINGS
from src.sync_runtime import SyncInterrupted


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            import ctypes

            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                # 只有 ERROR_INVALID_PARAMETER 表示不存在，拒绝访问时等租约自然过期。
                return ctypes.get_last_error() != 87
            try:
                return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0 表示已退出
            finally:
                kernel.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True  # 权限受限等不确定情形下不抢占有效租约


@dataclass
class _PendingSettings:
    patch: dict[str, Any]
    owner: str
    thread: int
    committed: bool = False


class DatabaseRuntime:
    """Database 的连接、租约、设置发布、作业记录与分通道通知状态。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._reader: sqlite3.Connection | None = None
        self._writer = threading.local()
        self._stage_lock = threading.Lock()
        self._pending: _PendingSettings | None = None

    @contextmanager
    def read_snapshot(self) -> Iterator[Self]:
        """共享单个 WAL 只读快照。即使首次业务查询前发生发布，也固定在入口版本。"""
        if self._reader is not None:
            yield self
            return
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            view = copy(self)
            view._reader = conn
            view._pending = None
            yield view

    @staticmethod
    def _enable_wal(conn: sqlite3.Connection) -> None:
        # WAL 是文件级持久属性，仅首次打开数据库时协商，避免每次查询都竞争模式切换。
        for attempt in range(5):
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if mode.lower() != "wal":
                    raise sqlite3.OperationalError("未能启用 WAL 模式")
                return
            except sqlite3.OperationalError as exc:
                if attempt == 4 or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                    raise
                time.sleep(0.025 * (2 ** attempt))

    @contextmanager
    def connect(
        self, immediate: bool = False, *, initialize: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        if self._reader is not None:
            if immediate or initialize:
                raise sqlite3.OperationalError("只读快照禁止写入")
            yield self._reader
            return
        with closing(sqlite3.connect(
            str(self.db_path), timeout=30, isolation_level=None if immediate else "",
        )) as conn:
            conn.row_factory = sqlite3.Row
            if initialize:
                self._enable_wal(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            # REPLACE 的隐式 DELETE 也必须触发不可变审计约束。
            conn.execute("PRAGMA recursive_triggers=ON")
            with conn:
                if immediate:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn

    @contextmanager
    def guard_sync_writes(self, owner_id: str) -> Iterator[None]:
        """仅约束本线程同步写入，其他线程的批注、设置等正常工作。"""
        previous = getattr(self._writer, "owner", None)
        if self._reader is not None or not owner_id or previous not in (None, owner_id):
            raise SyncInterrupted("当前数据库上下文不可绑定此租约")
        self._writer.owner = owner_id
        try:
            yield
        finally:
            self._writer.owner = previous

    @contextmanager
    def _write(self, connection: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
        # 心跳检查与 BEGIN 之间也可能发生抢占，须在同一写事务中再做验证。
        owner = getattr(self._writer, "owner", None)
        if connection is not None:
            if self._reader is not None or not connection.in_transaction:
                raise ValueError("写入需要已开启的事务")
            files = connection.execute("PRAGMA database_list")
            if not any(row[1] == "main" and bool(row[2]) and Path(row[2]).resolve() == self.db_path.resolve() for row in files):
                raise ValueError("外部事务不属于当前数据库")
            self._require_sync_lease(connection, owner)
            yield connection
            self._require_sync_lease(connection, owner)
            return
        with self.connect(immediate=True) as conn:
            self._require_sync_lease(conn, owner)
            yield conn
            # 如果持写锁期间机器休眠或大批量操作耗尽租约，整批回滚。
            self._require_sync_lease(conn, owner)

    # ---------- Cross-process Sync Leases ----------
    @staticmethod
    def _require_sync_lease(conn: sqlite3.Connection, owner_id: str | None) -> None:
        if owner_id is None:
            return
        row = conn.execute(
            """SELECT expires_at FROM sync_leases
               WHERE lease_name = 'main_sync' AND owner_id = ? AND owner_pid = ?""",
            (owner_id, os.getpid()),
        ).fetchone()
        if row is None or (_parse_dt(row["expires_at"]) or datetime.min) <= datetime.now():
            raise SyncInterrupted("同步租约已失效或被其他进程接管，中止发布以防覆写")

    def acquire_sync_lease(
        self, owner_id: str, ttl_seconds: int = 900, lease_name: str = "main_sync"
    ) -> bool:
        """基于 SQLite BEGIN IMMEDIATE 的跨进程+多实例同步互斥租约."""
        if not owner_id or ttl_seconds <= 0:
            return False
        pid = os.getpid()
        with self.connect(immediate=True) as conn:
            now_dt = datetime.now()
            now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            exp_s = (now_dt + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%d %H:%M:%S")
            row = conn.execute(
                "SELECT owner_id, owner_pid, expires_at FROM sync_leases WHERE lease_name = ?",
                (lease_name,),
            ).fetchone()
            active = False
            if row is not None:
                existing_owner = row["owner_id"]
                existing_pid = int(row["owner_pid"] or 0)
                exp_dt = _parse_dt(row["expires_at"])
                not_expired = exp_dt is not None and exp_dt > now_dt
                active = not_expired and _is_pid_alive(existing_pid)
                if active and (existing_owner != owner_id or existing_pid != pid):
                    return False
            if not active and lease_name == "main_sync":
                self._interrupt_orphan_runs(conn)
            conn.execute(
                """
                INSERT INTO sync_leases (lease_name, owner_id, owner_pid, acquired_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(lease_name) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    owner_pid = excluded.owner_pid,
                    acquired_at = excluded.acquired_at,
                    expires_at = excluded.expires_at
                """,
                (lease_name, owner_id, pid, now_s, exp_s),
            )
            return True

    def renew_sync_lease(
        self, owner_id: str, ttl_seconds: int = 900, lease_name: str = "main_sync"
    ) -> bool:
        """只续期持有中的同一进程租约，不复活已过期或已移交的租约。"""
        if ttl_seconds <= 0:
            return False
        with self.connect(immediate=True) as conn:
            now = datetime.now()
            row = conn.execute(
                """SELECT expires_at FROM sync_leases
                   WHERE lease_name = ? AND owner_id = ? AND owner_pid = ?""",
                (lease_name, owner_id, os.getpid()),
            ).fetchone()
            if row is None or (_parse_dt(row["expires_at"]) or datetime.min) <= now:
                return False
            expires = (now + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%d %H:%M:%S")
            cur = conn.execute(
                """UPDATE sync_leases SET expires_at = ?
                   WHERE lease_name = ? AND owner_id = ? AND owner_pid = ?""",
                (expires, lease_name, owner_id, os.getpid()),
            )
            return cur.rowcount == 1

    def release_sync_lease(self, owner_id: str, lease_name: str = "main_sync") -> None:
        with self.connect(immediate=True) as conn:
            conn.execute(
                "DELETE FROM sync_leases WHERE lease_name = ? AND owner_id = ? AND owner_pid = ?",
                (lease_name, owner_id, os.getpid()),
            )

    def is_sync_lease_held_by_other(self, owner_id: str, lease_name: str = "main_sync") -> bool:
        """快速检查跨进程租约是否被其他存活实例持有（供设置变更 409 预检使用）."""
        now_dt = datetime.now()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT owner_id, owner_pid, expires_at FROM sync_leases WHERE lease_name = ?",
                (lease_name,),
            ).fetchone()
            if row is None:
                return False
            exp_dt = _parse_dt(row["expires_at"])
            return bool(
                (row["owner_id"] != owner_id or row["owner_pid"] != os.getpid())
                and exp_dt is not None
                and exp_dt > now_dt
                and _is_pid_alive(int(row["owner_pid"] or 0))
            )

    def mark_stale_sync_runs_interrupted(self) -> int:
        with self.connect(immediate=True) as conn:
            lease = conn.execute(
                "SELECT owner_pid, expires_at FROM sync_leases WHERE lease_name = 'main_sync'"
            ).fetchone()
            if lease and (_parse_dt(lease["expires_at"]) or datetime.min) > datetime.now():
                if _is_pid_alive(int(lease["owner_pid"] or 0)):
                    return 0
            return self._interrupt_orphan_runs(conn)

    @staticmethod
    def _interrupt_orphan_runs(conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            """
            UPDATE sync_runs
            SET status = 'interrupted', finished_at = ?, message = COALESCE(message, '') || ' (上次未正常完成)'
            WHERE status = 'running'
            """,
            (_now_str(),),
        )
        return int(cur.rowcount)

    # ---------- Settings ----------
    def get_settings(self) -> dict[str, Any]:
        settings = deepcopy(DEFAULT_SETTINGS)
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM app_settings").fetchall()
            for r in rows:
                k = r["key"]
                if not k or str(k).startswith("_"):
                    continue
                try:
                    settings[k] = json.loads(r["value_json"])
                except Exception:
                    pass
        # 同实例直接查询可见正在重算的标尺，其他线程不暴露待提交的凭据。
        # 对外读取用 read_snapshot()，只返回已发布的结果和对应设置。
        pending = self._pending
        if pending is not None and not pending.committed:
            if pending.thread == threading.get_ident():
                settings.update(deepcopy(pending.patch))
            elif "scale_bs_pct" in pending.patch:
                settings["scale_bs_pct"] = pending.patch["scale_bs_pct"]
        return settings

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._write() as conn:
            self._save_settings(conn, updates)
        return self.get_settings()

    @staticmethod
    def _save_settings(conn: sqlite3.Connection, updates: dict[str, Any]) -> None:
        now = _now_str()
        for k, v in updates.items():
            if k not in DEFAULT_SETTINGS:
                continue
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (k, json.dumps(v, ensure_ascii=False), now),
            )

    @contextmanager
    def stage_settings(self, patch: dict[str, Any], owner_id: str) -> Iterator[None]:
        """试算中不写库，发布时只保存变化项。空历史正常结束时单独提交设置。"""
        with self.guard_sync_writes(owner_id):
            if not self._stage_lock.acquire(blocking=False):
                raise SyncInterrupted("已有设置正在重算")
            try:
                changes = {k: deepcopy(v) for k, v in patch.items() if k in DEFAULT_SETTINGS}
                pending = _PendingSettings(changes, owner_id, threading.get_ident())
                self._pending = pending
                yield
                if not pending.committed and changes:
                    with self._write() as conn:
                        self._save_settings(conn, changes)
            finally:
                self._pending = None
                self._stage_lock.release()

    def _stage_for_publish(self, owner: str | None) -> _PendingSettings | None:
        pending = self._pending
        if pending is None or pending.committed:
            return None
        if pending.owner != owner or pending.thread != threading.get_ident():
            raise SyncInterrupted("设置重算发布租约不匹配")
        return pending

    # ---------- Notifications Outbox & History ----------
    _OUTBOX_STALE_SECONDS = 300

    def claim_notification_channel(
        self,
        dedup_key: str,
        channel: str,
        trade_date: str,
        stage: str,
        title: str,
        body: str,
        stale_seconds: int = _OUTBOX_STALE_SECONDS,
    ) -> bool:
        """保留原布尔契约，新调用方使用 claim_notification_attempt 绑定回执。"""
        return self.claim_notification_attempt(
            dedup_key, channel, trade_date, stage, title, body, stale_seconds
        ) is not None

    def claim_notification_attempt(
        self,
        dedup_key: str,
        channel: str,
        trade_date: str,
        stage: str,
        title: str,
        body: str,
        stale_seconds: int = _OUTBOX_STALE_SECONDS,
    ) -> int | None:
        """
        原子认领单通道发送权（跨进程+并发安全）：
        - 若该 (dedup_key, channel) 已 status='sent'，返回 None（绝不重复发）；
        - 若正在发送且未超过 stale_seconds，返回 None（防并发双发）；
        - 若尚未发送或上次 failed，认领并标记 status='sending'，允许重试！
        """
        with self._write() as conn:
            now_dt = datetime.now()
            now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            row = conn.execute(
                "SELECT status, attempts, claimed_at FROM notification_outbox WHERE dedup_key = ? AND channel = ?",
                (dedup_key, channel),
            ).fetchone()
            if row is not None:
                st = row["status"]
                if st == "sent":
                    return None
                if st == "sending":
                    c_dt = _parse_dt(row["claimed_at"])
                    if c_dt is not None and (now_dt - c_dt).total_seconds() < stale_seconds:
                        return None
                attempts = int(row["attempts"] or 0) + 1
                conn.execute(
                    """
                    UPDATE notification_outbox
                    SET status = 'sending', attempts = ?, claimed_at = ?, updated_at = ?,
                        trade_date = ?, stage = ?, title = ?, body = ?
                    WHERE dedup_key = ? AND channel = ?
                    """,
                    (attempts, now_s, now_s, trade_date, stage, title, body, dedup_key, channel),
                )
                return attempts

            conn.execute(
                """
                INSERT INTO notification_outbox (
                    dedup_key, channel, trade_date, stage, title, body,
                    status, attempts, last_error, claimed_at, sent_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'sending', 1, '', ?, NULL, ?)
                """,
                (dedup_key, channel, trade_date, stage, title, body, now_s, now_s),
            )
            return 1

    def complete_notification_channel(
        self,
        dedup_key: str,
        channel: str,
        ok: bool,
        error: str = "",
        trade_date: str = "",
        stage: str = "",
        title: str = "",
        body: str = "",
        *,
        attempt: int | None = None,
    ) -> None:
        now_s = _now_str()
        with self.connect(immediate=True) as conn:
            claim = conn.execute(
                "SELECT status, attempts, trade_date, stage, title, body FROM notification_outbox WHERE dedup_key = ? AND channel = ?",
                (dedup_key, channel),
            ).fetchone()
            # 发送超时后另一进程可能已取得新一轮发送权，旧回调绝不能推进或回退新状态。
            if claim is None or claim["status"] != "sending":
                return
            if attempt is not None and claim["attempts"] != attempt:
                return
            if ok:
                conn.execute(
                    """
                    UPDATE notification_outbox
                    SET status = 'sent', last_error = '', sent_at = ?, updated_at = ?
                    WHERE dedup_key = ? AND channel = ?
                    """,
                    (now_s, now_s, dedup_key, channel),
                )
                # 同步维护 notifications_sent 汇总（仅记录真正送达成功的通道）
                sent_rows = conn.execute(
                    "SELECT channel FROM notification_outbox WHERE dedup_key = ? AND status = 'sent' ORDER BY channel",
                    (dedup_key,),
                ).fetchall()
                ok_channels = [r["channel"] for r in sent_rows]
                conn.execute(
                    """
                    INSERT INTO notifications_sent (dedup_key, trade_date, stage, title, body, channels_json, sent_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dedup_key) DO UPDATE SET
                        title = COALESCE(NULLIF(excluded.title, ''), notifications_sent.title),
                        body = COALESCE(NULLIF(excluded.body, ''), notifications_sent.body),
                        channels_json = excluded.channels_json,
                        sent_at = excluded.sent_at
                    """,
                    (
                        dedup_key,
                        trade_date or claim["trade_date"],
                        stage or claim["stage"],
                        title or claim["title"],
                        body or claim["body"],
                        json.dumps(ok_channels, ensure_ascii=False),
                        now_s,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE notification_outbox
                    SET status = 'failed', last_error = ?, updated_at = ?
                    WHERE dedup_key = ? AND channel = ?
                    """,
                    ((error or "unknown error")[:300], now_s, dedup_key, channel),
                )

    def is_channel_sent(self, dedup_key: str, channel: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM notification_outbox WHERE dedup_key = ? AND channel = ? AND status = 'sent'",
                (dedup_key, channel),
            ).fetchone()
            return row is not None

    def is_notified(self, dedup_key: str) -> bool:
        """兼容接口：仅当至少有一个通道真正成功送达时才视为已通知."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT channels_json FROM notifications_sent WHERE dedup_key = ?", (dedup_key,)
            ).fetchone()
            if not row:
                return False
            try:
                chs = json.loads(row["channels_json"] or "[]")
                return isinstance(chs, list) and any(isinstance(ch, str) and ch for ch in chs)
            except Exception:
                return False

    def record_notification(
        self, dedup_key: str, trade_date: str, stage: str, title: str, body: str, channels: list[str]
    ) -> None:
        if not channels:
            return
        with self._write() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO notifications_sent (
                    dedup_key, trade_date, stage, title, body, channels_json, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (dedup_key, trade_date, stage, title, body, json.dumps(channels, ensure_ascii=False), _now_str()),
            )

    def get_recent_notifications(self, limit: int = 30) -> list[dict[str, Any]]:
        # 先按通知截断，再展开失败通道。避免 N+1 查询和并发回执下的跨版本拼接。
        with self.connect() as conn:
            rows = conn.execute(
                """
                WITH recent AS (
                    SELECT * FROM notifications_sent ORDER BY sent_at DESC, dedup_key LIMIT ?
                )
                SELECT r.*, o.channel, o.last_error, o.attempts FROM recent r
                LEFT JOIN notification_outbox o ON o.dedup_key = r.dedup_key AND o.status = 'failed'
                ORDER BY r.sent_at DESC, r.dedup_key, o.channel
                """, (limit,),
            )
            history = {}
            for row in rows:
                key = row["dedup_key"]
                if key not in history:
                    entry = {k: row[k] for k in row.keys() if k not in ("channel", "last_error", "attempts")}
                    try:
                        channels = json.loads(entry.pop("channels_json") or "[]")
                    except (TypeError, ValueError):
                        channels = []
                    entry["channels"] = [c for c in channels if isinstance(c, str)] if isinstance(channels, list) else []
                    entry["failed_channels"] = []
                    history[key] = entry
                if row["channel"] is not None:
                    history[key]["failed_channels"].append({k: row[k] for k in ("channel", "last_error", "attempts")})
            return list(history.values())

    def start_sync_run(self, run_type: str, message: str = "") -> int:
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO sync_runs (run_type, started_at, status, message) VALUES (?, ?, 'running', ?)",
                (run_type, _now_str(), message),
            )
            return int(cur.lastrowid)

    def finish_sync_run(self, run_id: int, status: str, message: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE sync_runs SET finished_at = ?, status = ?, message = ? WHERE id = ? AND status = 'running'",
                (_now_str(), status, message, run_id),
            )

    def get_recent_sync_runs(self, limit: int = 15) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def enqueue_notification_outbox(
        self,
        dedup_key: str,
        channels: list[str],
        trade_date: str,
        stage: str,
        title: str,
        body: str,
        *,
        meta: dict[str, Any] | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> int:
        """与上游业务数据同一事务预写入 pending 待发任务，防止入库后、发送前崩溃导致永久漏发。"""
        clean_channels = [str(c) for c in channels if c]
        if not dedup_key or not clean_channels:
            return 0
        now_s = _now_str()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        with self._write(connection) as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO notification_outbox (
                    dedup_key, channel, trade_date, stage, title, body,
                    status, attempts, last_error, claimed_at, sent_at, updated_at, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, '', NULL, NULL, ?, ?)
                """,
                [
                    (dedup_key, ch, trade_date, stage, title, body, now_s, meta_json)
                    for ch in clean_channels
                ],
            )
        return len(clean_channels)

    def get_failed_outbox_entries(self, stage: str, since_date: str) -> list[dict[str, Any]]:
        """查询近 window 内指定阶段（如 ANNOUNCEMENT）待发、失败或认领后宕机超时的记录（重试仍须原子认领）."""
        stale = datetime.now() - timedelta(seconds=self._OUTBOX_STALE_SECONDS)
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT dedup_key, channel, trade_date, stage, title, body, attempts, last_error, meta_json
                FROM notification_outbox
                WHERE stage = ? AND trade_date >= ?
                  AND (status IN ('pending', 'failed') OR
                       (status = 'sending' AND (datetime(claimed_at) IS NULL OR claimed_at <= ?)))
                ORDER BY trade_date DESC, dedup_key ASC
                """,
                (stage, since_date, stale.strftime("%Y-%m-%d %H:%M:%S")),
            ).fetchall()
            return [dict(r) for r in rows]
