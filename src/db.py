"""SQLite 本地数据库层（WAL 模式，线程与跨进程安全，支持原子发布、通知 Outbox 与独立批注表）."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from src.db_inputs import (
    _fhsp_differs,
    _merge_fhsp_value,
    _val_to_log_str,
    _vals_differ,
    load_etf_snapshot,
    merge_etf_input,
    resolve_share_source,
)
from src.db_schema import ensure_column, initialize_schema
from src.config import DB_PATH, DEFAULT_SETTINGS, PROVENANCE_CUTOVER_DATE

try:
    from zoneinfo import ZoneInfo

    _BJ_TZ: Any = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    _BJ_TZ = timezone(timedelta(hours=8))


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_bj_iso() -> str:
    return datetime.now(_BJ_TZ).isoformat(timespec="seconds")


def _validate_frozen_observation(
    entry: dict[str, Any], kind: str, proven: int, recorded: str, computed: str, published: str
) -> None:
    """写入层最后一道约束。按传入的冻结时钟校验，不读取当前系统时间替代 asof。"""
    from src.trading_calendar import is_trading_day, load_holiday_calendar, next_trading_day
    from src.sidecar_evidence import verified_calendar_years

    def as_bj(raw: Any) -> datetime:
        if len(str(raw).strip()) <= 10:
            raise ValueError("前瞻记录需要精确时间")
        value = datetime.fromisoformat(str(raw))
        return value.astimezone(_BJ_TZ) if value.tzinfo else value.replace(tzinfo=_BJ_TZ)

    trade_date = str(entry["trade_date"])
    holidays, metadata = load_holiday_calendar()
    if not proven or not is_trading_day(trade_date, holidays=holidays):
        raise ValueError("前瞻定格缺少可证时戳或非交易日")
    ready = as_bj(entry.get("data_ready_at"))
    floor = as_bj(entry.get("earliest_next_close"))
    following = next_trading_day(trade_date, holidays=holidays)
    if not {trade_date[:4], following[:4]} <= verified_calendar_years(metadata, holidays):
        raise ValueError("前瞻定格所用日历尚未核验")
    if floor != as_bj(f"{following}T15:00:00"):
        raise ValueError("前瞻定格截止时间与离线交易日历不一致")
    if ready < as_bj(f"{trade_date}T15:00:00") or (ready > floor) != (kind == "late_arrival"):
        raise ValueError("前瞻定格时间或迟到归类异常")
    if min(map(as_bj, (computed, recorded, published))) < max(ready, floor):
        raise ValueError("不得提前写入前瞻定格")


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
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
    except OSError:
        return True  # 权限受限等不确定情形下不抢占有效租约


def _statutory_published_at(report_date: str) -> str:
    """若数据源未提供实际披露日，按基金信息披露法定最晚日期推算有效可用日，避免历史前视偏差."""
    if not report_date or len(report_date) < 10:
        return report_date or ""
    try:
        year = int(report_date[:4])
    except ValueError:
        return report_date
    mmdd = report_date[5:10]
    if mmdd == "12-31":
        # 年报法定披露截止次年 3 月 31 日
        return f"{year + 1}-03-31"
    if mmdd == "06-30":
        # 半年报法定披露截止当年 8 月 31 日
        return f"{year}-08-31"
    return report_date


def _quarter_statutory_published_at(report_date: str) -> str:
    """季度报告法定披露兜底截止日（供 eastmoney_gmbd 缺失 JJGG 精确公告日时使用）."""
    if not report_date or len(report_date) < 10:
        return report_date or ""
    try:
        yr = int(report_date[:4])
    except ValueError:
        return report_date
    mmdd = report_date[5:10]
    if mmdd == "03-31":
        return f"{yr}-04-25"
    if mmdd == "06-30":
        return f"{yr}-08-31"
    if mmdd == "09-30":
        return f"{yr}-10-28"
    if mmdd == "12-31":
        return f"{yr + 1}-03-31"
    return _statutory_published_at(report_date)


class Database:
    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=False,
            isolation_level=None if immediate else "",
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            # 首次同时启动时 WAL 升级可能直接返回 SQLITE_BUSY，SQLite 不一定调用 busy handler。
            for attempt in range(5):
                try:
                    conn.execute("PRAGMA journal_mode=WAL").fetchone()
                    break
                except sqlite3.OperationalError as exc:
                    if attempt == 4 or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                        raise
                    time.sleep(0.025 * (2 ** attempt))
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            # SQLite REPLACE 的隐式 DELETE 仅在 recursive_triggers 开启时执行 DELETE 触发器。
            conn.execute("PRAGMA recursive_triggers=ON")
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    _ensure_column = staticmethod(ensure_column)

    def init_schema(self) -> None:
        # 同一写锁覆盖存在性检查、建表、旧库迁移、不可变触发器和标记。
        with self.connect(immediate=True) as conn:
            initialize_schema(conn, _now_str, self._ensure_column)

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
            raise RuntimeError("同步租约已失效或被其他进程接管，中止发布以防覆写")

    def acquire_sync_lease(
        self, owner_id: str, ttl_seconds: int = 900, lease_name: str = "main_sync"
    ) -> bool:
        """基于 SQLite BEGIN IMMEDIATE 的跨进程+多实例同步互斥租约."""
        pid = os.getpid()
        with self.connect(immediate=True) as conn:
            now_dt = datetime.now()
            now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            exp_s = (now_dt + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%d %H:%M:%S")
            row = conn.execute(
                "SELECT owner_id, owner_pid, expires_at FROM sync_leases WHERE lease_name = ?",
                (lease_name,),
            ).fetchone()
            if row is not None:
                existing_owner = row["owner_id"]
                existing_pid = int(row["owner_pid"] or 0)
                exp_dt = _parse_dt(row["expires_at"])
                not_expired = exp_dt is not None and exp_dt > now_dt
                if (existing_owner != owner_id or existing_pid != pid) and not_expired and _is_pid_alive(existing_pid):
                    return False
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
            expires = (now + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%d %H:%M:%S")
            cur = conn.execute(
                """UPDATE sync_leases SET expires_at = ?
                   WHERE lease_name = ? AND owner_id = ? AND owner_pid = ? AND expires_at > ?""",
                (expires, lease_name, owner_id, os.getpid(), now.strftime("%Y-%m-%d %H:%M:%S")),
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
        return settings

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        now = _now_str()
        with self.connect() as conn:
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
        return self.get_settings()

    def complete_maintenance_cycle(self, cycle_id: str, record: dict[str, Any]) -> None:
        """同一事务内读取和合并，避免多窗口同时确认不同周期时相互覆盖。"""
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT value_json FROM app_settings WHERE key = 'maintenance_completed_cycles'"
            ).fetchone()
            cycles = json.loads(row["value_json"]) if row else {}
            if not isinstance(cycles, dict):
                raise ValueError("维护周期记录格式异常，未写入")
            cycles[cycle_id] = record
            conn.execute(
                """INSERT INTO app_settings (key, value_json, updated_at)
                   VALUES ('maintenance_completed_cycles', ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                       value_json = excluded.value_json, updated_at = excluded.updated_at""",
                (json.dumps(cycles, ensure_ascii=False), _now_str()),
            )

    # ---------- Provenance Cutover, Pre-Cutover Baseline & Revision Audit (v4.6.1) ----------
    def _get_provenance_cutover_in_conn(self, conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT value_json FROM app_settings WHERE key = 'provenance_cutover_date'"
        ).fetchone()
        if row and row["value_json"]:
            try:
                val = json.loads(row["value_json"])
                if isinstance(val, str):
                    return datetime.strptime(val, "%Y-%m-%d").date().isoformat()
            except Exception:
                pass
        return PROVENANCE_CUTOVER_DATE

    def get_provenance_cutover_date(self) -> str:
        with self.connect() as conn:
            return self._get_provenance_cutover_in_conn(conn)

    def set_provenance_cutover_date(self, cutover_date: str) -> None:
        val = datetime.strptime(str(cutover_date)[:10], "%Y-%m-%d").date().isoformat()
        with self.connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES ('provenance_cutover_date', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (json.dumps(val), _now_str()),
            )

    def _should_stamp_first_seen(
        self,
        conn: sqlite3.Connection,
        row_date: str | None,
        now_iso: str,
        cutover: str | None = None,
    ) -> bool:
        """
        前瞻时点防污染门禁：
          - 当当前日期 >= cutover 且目标记录业务日期 < cutover 时，禁止将当前时刻补造为历史 first_seen_at；
          - 其余情况（正式前瞻日期 >= cutover，或模拟回放时钟早于 cutover 的实时写入）允许记录真实首见时间。
        """
        eff_cutover = cutover or self._get_provenance_cutover_in_conn(conn)
        rd = str(row_date or "")[:10]
        now_d = str(now_iso or "")[:10]
        if len(rd) == 10 and len(now_d) == 10 and rd < eff_cutover and now_d >= eff_cutover:
            return False
        return True

    @staticmethod
    def _append_revision_logs(
        conn: sqlite3.Connection,
        revisions: list[tuple[str, str, str, str, str | None, str | None, str]],
    ) -> None:
        if not revisions:
            return
        conn.executemany(
            """
            INSERT INTO input_revision_log (
                observed_at, table_name, record_key, field_name, old_val, new_val, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            revisions,
        )

    def get_input_revision_logs(
        self,
        *,
        table_name: str | None = None,
        record_key: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM input_revision_log WHERE 1=1"
        params: list[Any] = []
        if table_name:
            query += " AND table_name = ?"
            params.append(table_name)
        if record_key:
            query += " AND record_key = ?"
            params.append(record_key)
        query += " ORDER BY observed_at DESC, id DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def count_input_revision_logs(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM input_revision_log").fetchone()
            return int(row["cnt"] or 0) if row else 0

    def needs_tail_rev_recompute(self) -> bool:
        """检查 _v461_tail_rev_cleanup 是否命中清理并待执行一次全量重算刷新 daily_logs 缓存."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM app_settings WHERE key = '_v461_tail_rev_needs_recompute'"
            ).fetchone()
            return row is not None and str(row["value_json"] or "").strip().lower() == "true"

    def get_noted_log_dates_before(self, min_log_date: str) -> list[str]:
        """返回早于 min_log_date 但因含个人备注/标签而在窗口裁剪后仍保留的 daily_logs 日期列表."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT trade_date FROM daily_logs
                WHERE trade_date < ?
                  AND (
                      TRIM(COALESCE(user_note, '')) != ''
                      OR TRIM(COALESCE(user_tags, '')) != ''
                      OR trade_date IN (
                          SELECT trade_date FROM user_notes
                          WHERE TRIM(COALESCE(user_note, '')) != '' OR TRIM(COALESCE(user_tags, '')) != ''
                      )
                  )
                ORDER BY trade_date ASC
                """,
                (min_log_date,),
            ).fetchall()
            return [str(r["trade_date"]) for r in rows]

    @staticmethod
    def _registered_baseline(conn: sqlite3.Connection, cutover: str) -> dict[str, Any] | None:
        row = conn.execute(
            """SELECT payload_json, code_hash FROM shadow_evidence_ledger
               WHERE trade_date=? AND module_name='pre_cutover_baseline' AND record_kind='baseline_snapshot'
               ORDER BY recorded_at ASC, rowid ASC LIMIT 1""",
            (cutover,),
        ).fetchone()
        if row is None:
            return None
        snapshot = json.loads(row["payload_json"])
        digest = snapshot.get("sha256") if isinstance(snapshot, dict) else None
        if (not isinstance(digest, str) or len(digest) != 64 or digest[:16] != row["code_hash"]
                or snapshot.get("cutover_date") != cutover):
            raise ValueError("已登记的历史基线指纹异常")
        return snapshot

    def get_pre_cutover_baseline(self) -> dict[str, Any] | None:
        # 不能仅凭可变的 app_settings 项证明已登记，分界日切换也不沿用旧指纹。
        with self.connect() as conn:
            return self._registered_baseline(conn, self._get_provenance_cutover_in_conn(conn))

    def register_pre_cutover_baseline(self, cutover_date: str | None = None) -> dict[str, Any]:
        """
        在正式前瞻盲测开始前，对 < cutover_date 的历史基线数据计算确定性 SHA-256 指纹并幂等登记，
        供前瞻首日（如 2026-12-15）衔接历史前日份额与既有实名锚而不补造伪时间戳。
        """
        with self.connect(immediate=True) as conn:
            eff_cutover = (
                datetime.strptime(str(cutover_date)[:10], "%Y-%m-%d").date().isoformat()
                if cutover_date else self._get_provenance_cutover_in_conn(conn)
            )
            # 只追加台账是权威登记。设置项意外丢失时从台账恢复，禁止重新给已改动的历史签名。
            existing = self._registered_baseline(conn, eff_cutover)
            if existing is not None:
                conn.execute(
                    """INSERT INTO app_settings (key, value_json, updated_at)
                       VALUES ('_provenance_baseline_snapshot', ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                           updated_at=excluded.updated_at WHERE app_settings.value_json IS NOT excluded.value_json""",
                    (json.dumps(existing, ensure_ascii=False), _now_str()),
                )
                return existing
            now_iso = _now_bj_iso()
            now_s = _now_str()
            h = hashlib.sha256()
            etf_rows = conn.execute(
                """
                SELECT trade_date, code, close, nav, total_shares, share_source, split_factor
                FROM etf_daily
                WHERE trade_date < ?
                ORDER BY trade_date ASC, code ASC
                """,
                (eff_cutover,),
            ).fetchall()
            bm_rows = conn.execute(
                """
                SELECT trade_date, code, close, volume, volume_unit, data_source
                FROM benchmark_daily
                WHERE trade_date < ? AND code = '000300'
                ORDER BY trade_date ASC
                """,
                (eff_cutover,),
            ).fetchall()
            hr_rows = conn.execute(
                """
                SELECT code, report_date, holder_rank, holder_name, hold_shares, entity_tier, published_at, pub_date_source
                FROM etf_holdings_raw
                WHERE published_at < ?
                ORDER BY code ASC, report_date ASC, holder_rank ASC
                """,
                (eff_cutover,),
            ).fetchall()

            for tag, rows_q in (("etf", etf_rows), ("bm300", bm_rows), ("hr", hr_rows)):
                h.update(f"[{tag}:{len(rows_q)}]\n".encode("utf-8"))
                for rq in rows_q:
                    h.update(
                        json.dumps(list(rq), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    )
                    h.update(b"\n")

            snap = {
                "cutover_date": eff_cutover,
                "sha256": h.hexdigest(),
                "registered_at": now_iso,
                "counts": {
                    "etf_daily_rows": len(etf_rows),
                    "benchmark_000300_rows": len(bm_rows),
                    "holdings_raw_rows": len(hr_rows),
                },
            }
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES ('_provenance_baseline_snapshot', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (json.dumps(snap, ensure_ascii=False), now_s),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO shadow_evidence_ledger (
                    trade_date, module_name, code_hash, param_hash, record_kind,
                    data_ready_at, earliest_next_close, computed_at, recorded_at, published_at,
                    timestamps_proven, state, side, payload_json
                ) VALUES (?, 'pre_cutover_baseline', ?, ?, 'baseline_snapshot', ?, ?, ?, ?, ?, 1, 'REGISTERED', NULL, ?)
                """,
                (
                    eff_cutover,
                    snap["sha256"][:16],
                    eff_cutover,
                    now_iso,
                    f"{eff_cutover}T15:00:00+08:00",
                    now_iso,
                    now_iso,
                    now_iso,
                    json.dumps(snap, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            return snap

    # ---------- Benchmark & ETF Daily ----------
    def upsert_benchmark_rows(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        now = _now_str()
        dates_in = [str(r["trade_date"])[:10] for r in rows if r.get("trade_date")]
        if not dates_in:
            return
        min_d, max_d = min(dates_in), max(dates_in)
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            existing_map: dict[tuple[str, str], dict[str, Any]] = {}
            for er in conn.execute(
                """
                SELECT trade_date, code, name, close, pct_chg, amount,
                       volume, volume_unit, data_source, first_seen_at, last_revised_at
                FROM benchmark_daily
                WHERE trade_date >= ? AND trade_date <= ?
                """,
                (min_d, max_d),
            ).fetchall():
                existing_map[(er["trade_date"], er["code"])] = dict(er)

            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            payload_rows: list[tuple[Any, ...]] = []
            for r in rows:
                td = str(r["trade_date"])[:10]
                code = str(r["code"])
                ex = existing_map.get((td, code))
                inc_unit = str(r.get("volume_unit") or "")
                inc_src = str(r.get("data_source") or "")
                inc_vol = r.get("volume")
                inc_amt = r.get("amount")
                inc_close = r.get("close")
                inc_pct = r.get("pct_chg")
                inc_name = r.get("name")
                explicit_fs = str(r.get("first_seen_at") or "").strip() or None
                can_stamp = self._should_stamp_first_seen(conn, td, now_iso, cutover)

                if ex is None:
                    fs_val = explicit_fs or (now_iso if can_stamp else None)
                    rev_val = None
                    final_name = inc_name
                    final_close = inc_close
                    final_pct = inc_pct
                    final_amt = inc_amt
                    final_vol = inc_vol
                    final_unit = inc_unit
                    final_src = inc_src
                else:
                    ex_unit = str(ex.get("volume_unit") or "")
                    if ex_unit == "sina_shares" and inc_unit != "sina_shares":
                        # 不能将降级源收盘价、涨跌幅或量写入已核验的新浪记录。
                        continue
                    final_name = inc_name if inc_name is not None else ex.get("name")
                    final_close = inc_close if inc_close is not None else ex.get("close")
                    final_pct = inc_pct if inc_pct is not None else ex.get("pct_chg")
                    if inc_unit and inc_unit != ex_unit:
                        # 严禁把旧腾讯原始量（或遗留 amount）重新贴标为新浪股数。
                        if inc_vol is None and inc_amt is None:
                            continue
                        final_amt, final_vol = inc_amt, inc_vol
                        final_unit, final_src = inc_unit, inc_src
                    else:
                        final_amt = inc_amt if inc_amt is not None else ex.get("amount")
                        final_vol = inc_vol if inc_vol is not None else ex.get("volume")
                        final_unit = inc_unit or ex_unit
                        final_src = inc_src or str(ex.get("data_source") or "")

                    upgraded_to_sina = (ex_unit != "sina_shares" and final_unit == "sina_shares")
                    vol_arrived = (
                        ex.get("volume") is None and (final_vol is not None or (
                            final_unit == "sina_shares" and ex.get("amount") is None and final_amt is not None
                        ))
                    )

                    rec_key = f"{td}:{code}"
                    row_revised = False
                    for fname, old_v, new_v in (
                        ("close", ex.get("close"), final_close),
                        ("volume", ex.get("volume"), final_vol),
                        # 仅在 amount 确实用作后备分母时单列其变更，避免与 volume 重复。
                        ("amount", ex.get("amount") if final_vol is None else None, final_amt),
                        ("pct_chg", ex.get("pct_chg"), final_pct),
                        ("volume_unit", ex_unit or None, final_unit or None),
                    ):
                        if _vals_differ(old_v, new_v):
                            revisions.append(
                                (
                                    now_iso,
                                    "benchmark_daily",
                                    rec_key,
                                    fname,
                                    _val_to_log_str(old_v),
                                    _val_to_log_str(new_v),
                                    "upsert_benchmark_rows",
                                )
                            )
                            row_revised = True

                    # 严禁对已存在的历史行用 now_iso 补填 NULL first_seen_at；
                    # 仅在从非 sina_shares 升格为 sina_shares 或 volume 首次到达且允许打标时更新 first_seen_at
                    if upgraded_to_sina or vol_arrived:
                        fs_val = explicit_fs or (now_iso if can_stamp else None)
                    elif ex.get("first_seen_at") is not None:
                        fs_val = ex.get("first_seen_at")
                    else:
                        fs_val = explicit_fs  # stays None for pre-existing NULL historical rows

                    rev_val = now_iso if row_revised else ex.get("last_revised_at")

                existing_map[(td, code)] = {
                    "trade_date": td,
                    "code": code,
                    "name": final_name,
                    "close": final_close,
                    "pct_chg": final_pct,
                    "amount": final_amt,
                    "volume": final_vol,
                    "volume_unit": final_unit,
                    "data_source": final_src,
                    "first_seen_at": fs_val,
                    "last_revised_at": rev_val,
                }

                payload_rows.append(
                    (
                        td,
                        code,
                        final_name,
                        final_close,
                        final_pct,
                        final_amt,
                        final_vol,
                        final_unit,
                        final_src,
                        fs_val,
                        rev_val,
                        now,
                    )
                )

            conn.executemany(
                """
                INSERT INTO benchmark_daily (
                    trade_date, code, name, close, pct_chg, amount,
                    volume, volume_unit, data_source, first_seen_at, last_revised_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, code) DO UPDATE SET
                    name = excluded.name,
                    close = excluded.close,
                    pct_chg = excluded.pct_chg,
                    amount = excluded.amount,
                    volume = excluded.volume,
                    volume_unit = excluded.volume_unit,
                    data_source = excluded.data_source,
                    first_seen_at = excluded.first_seen_at,
                    last_revised_at = excluded.last_revised_at,
                    updated_at = excluded.updated_at
                """,
                payload_rows,
            )
            self._append_revision_logs(conn, revisions)
            self._fill_missing_benchmark_pct_chg(conn)

    def fill_missing_benchmark_pct_chg(self) -> None:
        with self.connect(immediate=True) as conn:
            self._fill_missing_benchmark_pct_chg(conn)

    @staticmethod
    def _fill_missing_benchmark_pct_chg(conn: sqlite3.Connection) -> None:
        """与行情写入在同一事务，只查缺口及其前一条正收盘价，保持原 Python 舍入。"""
        rows = conn.execute(
            """SELECT b.trade_date, b.code, b.close,
                      (SELECT p.close FROM benchmark_daily p
                       WHERE p.code = b.code AND p.trade_date < b.trade_date AND p.close > 0
                       ORDER BY p.trade_date DESC LIMIT 1) AS prev_close
               FROM benchmark_daily b WHERE b.pct_chg IS NULL AND b.close IS NOT NULL"""
        )
        updates = []
        for row in rows:
            if row["prev_close"] is not None:
                prev = float(row["prev_close"])
                pct = round((float(row["close"]) - prev) / prev * 100.0, 3)
                updates.append((pct, row["trade_date"], row["code"]))
        if updates:
            conn.executemany(
                "UPDATE benchmark_daily SET pct_chg = ? WHERE trade_date = ? AND code = ? AND pct_chg IS NULL",
                updates,
            )

    def upsert_etf_daily_rows(self, rows: list[dict[str, Any]]) -> None:
        """
        原始行情/净值/份额/尾盘字段补丁写入：仅覆盖非 None 的原始字段，避免行情写入抹掉已拉到的净值、份额或尾盘数据。
        同时执行 v4.6.1 防历史回填时间戳污染门禁与字段级修订审计（input_revision_log + last_revised_at）。
        派生字段（share_delta/net_flow_yi/amount_ma20/amount_ratio/flow_status/split_factor/eff_ratio/tail_ma5）
        请统一走 update_etf_derived_rows 或 publish_analysis_results，确保可显式写回 NULL。
        """
        if not rows:
            return
        now = _now_str()
        dates_in = [str(r["trade_date"])[:10] for r in rows if r.get("trade_date")]
        if not dates_in:
            return
        min_d, max_d = min(dates_in), max(dates_in)
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            existing_map = load_etf_snapshot(conn, rows, min_d, max_d, patch=False)
            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            payload_rows: list[tuple[Any, ...]] = []
            for r in rows:
                td = str(r["trade_date"])[:10]
                code = str(r["code"])
                ex = existing_map.get((td, code))
                can_stamp = self._should_stamp_first_seen(conn, td, now_iso, cutover)
                merged = merge_etf_input(ex, r, now_iso, can_stamp, revisions, patch=False)
                existing_map[(td, code)] = merged
                payload_rows.append(
                    (
                        td,
                        code,
                        r.get("name"),
                        r.get("exchange"),
                        r.get("group_id"),
                        r.get("open"),
                        r.get("high"),
                        r.get("low"),
                        r.get("close"),
                        r.get("pct_chg"),
                        r.get("volume"),
                        r.get("amount"),
                        (int(bool(r["amount_is_estimated"])) if "amount_is_estimated" in r and r["amount_is_estimated"] is not None else None),
                        r.get("nav"),
                        r.get("acc_nav"),
                        r.get("nav_pct_chg"),
                        merged.get("fhsp") if "fhsp" in r and r.get("fhsp") is not None else None,
                        r.get("total_shares"),
                        r.get("share_delta"),
                        r.get("net_flow_yi"),
                        r.get("flow_status", ""),
                        r.get("split_factor", 1.0),
                        r.get("eff_ratio"),
                        r.get("amount_ma20"),
                        r.get("amount_ratio"),
                        r.get("tail_amount"),
                        r.get("tail_share"),
                        r.get("tail_ma5"),
                        r.get("tail_ratio"),
                        merged.get("share_source"),
                        merged.get("first_seen_at"),
                        merged.get("shares_first_seen_at"),
                        merged.get("nav_first_seen_at"),
                        merged.get("last_revised_at"),
                        now,
                    )
                )

            conn.executemany(
                """
                INSERT INTO etf_daily (
                    trade_date, code, name, exchange, group_id,
                    open, high, low, close, pct_chg, volume, amount, amount_is_estimated,
                    nav, acc_nav, nav_pct_chg, fhsp, total_shares, share_delta, net_flow_yi,
                    flow_status, split_factor, eff_ratio,
                    amount_ma20, amount_ratio, tail_amount, tail_share, tail_ma5, tail_ratio,
                    share_source, first_seen_at, shares_first_seen_at, nav_first_seen_at, last_revised_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, code) DO UPDATE SET
                    name = COALESCE(excluded.name, etf_daily.name),
                    exchange = COALESCE(excluded.exchange, etf_daily.exchange),
                    group_id = COALESCE(excluded.group_id, etf_daily.group_id),
                    open = COALESCE(excluded.open, etf_daily.open),
                    high = COALESCE(excluded.high, etf_daily.high),
                    low = COALESCE(excluded.low, etf_daily.low),
                    close = COALESCE(excluded.close, etf_daily.close),
                    pct_chg = COALESCE(excluded.pct_chg, etf_daily.pct_chg),
                    volume = COALESCE(excluded.volume, etf_daily.volume),
                    amount = CASE
                        WHEN etf_daily.amount IS NOT NULL AND etf_daily.amount > 0
                             AND COALESCE(etf_daily.amount_is_estimated, 1) = 0
                             AND excluded.amount_is_estimated = 1
                             AND (
                                 excluded.volume IS NULL
                                 OR ABS(excluded.volume - COALESCE(etf_daily.volume, 0)) <= MAX(1.0, COALESCE(etf_daily.volume, 0) * 0.05)
                             )
                        THEN etf_daily.amount
                        ELSE COALESCE(excluded.amount, etf_daily.amount)
                    END,
                    amount_is_estimated = CASE
                        WHEN etf_daily.amount IS NOT NULL AND etf_daily.amount > 0
                             AND COALESCE(etf_daily.amount_is_estimated, 1) = 0
                             AND excluded.amount_is_estimated = 1
                             AND (
                                 excluded.volume IS NULL
                                 OR ABS(excluded.volume - COALESCE(etf_daily.volume, 0)) <= MAX(1.0, COALESCE(etf_daily.volume, 0) * 0.05)
                             )
                        THEN 0
                        ELSE COALESCE(excluded.amount_is_estimated, etf_daily.amount_is_estimated)
                    END,
                    nav = COALESCE(excluded.nav, etf_daily.nav),
                    acc_nav = COALESCE(excluded.acc_nav, etf_daily.acc_nav),
                    nav_pct_chg = COALESCE(excluded.nav_pct_chg, etf_daily.nav_pct_chg),
                    fhsp = COALESCE(excluded.fhsp, etf_daily.fhsp),
                    total_shares = COALESCE(excluded.total_shares, etf_daily.total_shares),
                    tail_amount = COALESCE(excluded.tail_amount, etf_daily.tail_amount),
                    tail_share = COALESCE(excluded.tail_share, etf_daily.tail_share),
                    tail_ratio = COALESCE(excluded.tail_ratio, etf_daily.tail_ratio),
                    share_source = COALESCE(excluded.share_source, etf_daily.share_source),
                    first_seen_at = excluded.first_seen_at,
                    shares_first_seen_at = excluded.shares_first_seen_at,
                    nav_first_seen_at = excluded.nav_first_seen_at,
                    last_revised_at = excluded.last_revised_at,
                    updated_at = excluded.updated_at
                """,
                payload_rows,
            )
            self._append_revision_logs(conn, revisions)

    def patch_etf_daily_rows(self, rows: list[dict[str, Any]]) -> int:
        """
        仅更新 etf_daily 中已存在的有效交易日行情行（close > 0）：
        供官方 NAV、尾盘 5m 特征与沪深官方份额补充使用，绝不为非交易周末（如 12-31/06-30）、
        上市前募集期或全天停牌日插入 close=NULL 的幽灵行。
        同步执行 v4.6.1 历史回填防污染与字段修订审计（input_revision_log + last_revised_at）。
        """
        if not rows:
            return 0
        now = _now_str()
        dates_in = [str(r["trade_date"])[:10] for r in rows if r.get("trade_date")]
        if not dates_in:
            return 0
        min_d, max_d = min(dates_in), max(dates_in)
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            existing_map = load_etf_snapshot(conn, rows, min_d, max_d, patch=True)
            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            updates: list[tuple[Any, ...]] = []
            for r in rows:
                td = str(r["trade_date"])[:10]
                code = str(r["code"])
                ex = existing_map.get((td, code))
                if ex is None:
                    continue
                can_stamp = self._should_stamp_first_seen(conn, td, now_iso, cutover)
                merged = merge_etf_input(ex, r, now_iso, can_stamp, revisions, patch=True)
                existing_map[(td, code)] = merged
                updates.append(
                    (
                        r.get("nav"),
                        r.get("acc_nav"),
                        r.get("nav_pct_chg"),
                        merged.get("fhsp") if r.get("fhsp") is not None else None,
                        r.get("total_shares"),
                        r.get("tail_amount"),
                        r.get("tail_share"),
                        r.get("tail_ratio"),
                        merged.get("share_source"),
                        merged.get("first_seen_at"),
                        merged.get("shares_first_seen_at"),
                        merged.get("nav_first_seen_at"),
                        merged.get("last_revised_at"),
                        now,
                        td,
                        code,
                    )
                )

            if not updates:
                return 0
            cur = conn.executemany(
                """
                UPDATE etf_daily SET
                    nav = COALESCE(?, nav),
                    acc_nav = COALESCE(?, acc_nav),
                    nav_pct_chg = COALESCE(?, nav_pct_chg),
                    fhsp = COALESCE(?, fhsp),
                    total_shares = COALESCE(?, total_shares),
                    tail_amount = COALESCE(?, tail_amount),
                    tail_share = COALESCE(?, tail_share),
                    tail_ratio = COALESCE(tail_ratio, ?),
                    share_source = COALESCE(?, share_source),
                    first_seen_at = ?,
                    shares_first_seen_at = ?,
                    nav_first_seen_at = ?,
                    last_revised_at = ?,
                    updated_at = ?
                WHERE trade_date = ? AND code = ? AND close IS NOT NULL AND close > 0
                """,
                updates,
            )
            self._append_revision_logs(conn, revisions)
            return int(cur.rowcount or 0)

    def _apply_derived_updates(self, conn: sqlite3.Connection, rows: list[dict[str, Any]], now: str) -> None:
        """显式写回派生字段（允许 None 覆写为 NULL），绝不用 COALESCE 保留过期脏值."""
        if not rows:
            return
        conn.executemany(
            """
            UPDATE etf_daily SET
                pct_chg = COALESCE(?, pct_chg),
                amount_ma20 = ?,
                amount_ratio = ?,
                share_delta = ?,
                net_flow_yi = ?,
                flow_status = ?,
                split_factor = ?,
                eff_ratio = ?,
                tail_ma5 = ?,
                tail_ratio = ?,
                updated_at = ?
            WHERE trade_date = ? AND code = ?
            """,
            [
                (
                    r.get("pct_chg"),
                    r.get("amount_ma20"),
                    r.get("amount_ratio"),
                    r.get("share_delta"),
                    r.get("net_flow_yi"),
                    r.get("flow_status") or "",
                    r.get("split_factor") if r.get("split_factor") is not None else 1.0,
                    r.get("eff_ratio"),
                    r.get("tail_ma5"),
                    r.get("tail_ratio"),
                    now,
                    r["trade_date"],
                    r["code"],
                )
                for r in rows
            ],
        )

    @staticmethod
    def _apply_inventory_updates(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
        """原子写入逐 ETF 逐日库存状态、修订差额与情景归因."""
        if not rows:
            return
        conn.executemany(
            """
            INSERT INTO etf_inventory_daily (
                trade_date, code, anchor_status, anchor_report_date, w_prior,
                h_est_yi, h_low_yi, h_high_yi, inventory_revision_yi,
                nt_dH_yi, nt_dF_yi, nt_dF_low_yi, nt_dF_high_yi, m4_dF_yi, ctl_residual_pct
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date, code) DO UPDATE SET
                anchor_status = excluded.anchor_status,
                anchor_report_date = excluded.anchor_report_date,
                w_prior = excluded.w_prior,
                h_est_yi = excluded.h_est_yi,
                h_low_yi = excluded.h_low_yi,
                h_high_yi = excluded.h_high_yi,
                inventory_revision_yi = excluded.inventory_revision_yi,
                nt_dH_yi = excluded.nt_dH_yi,
                nt_dF_yi = excluded.nt_dF_yi,
                nt_dF_low_yi = excluded.nt_dF_low_yi,
                nt_dF_high_yi = excluded.nt_dF_high_yi,
                m4_dF_yi = excluded.m4_dF_yi,
                ctl_residual_pct = excluded.ctl_residual_pct
            """,
            [
                (
                    r["trade_date"],
                    r["code"],
                    r.get("anchor_status") or "NO_REPORT",
                    r.get("anchor_report_date"),
                    r.get("w_prior"),
                    r.get("h_est_yi"),
                    r.get("h_low_yi"),
                    r.get("h_high_yi"),
                    r.get("inventory_revision_yi", 0.0),
                    r.get("nt_dH_yi"),
                    r.get("nt_dF_yi"),
                    r.get("nt_dF_low_yi"),
                    r.get("nt_dF_high_yi"),
                    r.get("m4_dF_yi"),
                    r.get("ctl_residual_pct"),
                )
                for r in rows
            ],
        )

    def update_etf_derived_rows(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        now = _now_str()
        with self.connect(immediate=True) as conn:
            self._apply_derived_updates(conn, rows, now)

    def _upsert_daily_log_in_conn(self, conn: sqlite3.Connection, log: dict[str, Any], now: str) -> None:
        # 优先从独立 user_notes 表读取个人批注与标签，确保永不因重算或清理丢失
        note_row = conn.execute(
            "SELECT user_note, user_tags FROM user_notes WHERE trade_date = ?",
            (log["trade_date"],),
        ).fetchone()
        preserved_note = note_row["user_note"] if note_row else ""
        preserved_tags = note_row["user_tags"] if note_row else ""

        conn.execute(
            """
            INSERT INTO daily_logs (
                trade_date, data_stage, sh_shares_ready, sz_shares_ready,
                sh_index_close, sh_index_pct, hs300_close, hs300_pct, zz1000_pct, cyb_pct,
                total_net_flow_yi, gross_inflow_yi, gross_outflow_yi,
                nt_est_low_yi, nt_est_mid_yi, nt_est_high_yi, nt_confidence,
                verdict_code, verdict_label, rotation_desc,
                lamps_json, group_flows_json, top_movers_json, scale_json, meta_json,
                auto_summary, user_note, user_tags, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date) DO UPDATE SET
                data_stage = excluded.data_stage,
                sh_shares_ready = excluded.sh_shares_ready,
                sz_shares_ready = excluded.sz_shares_ready,
                sh_index_close = excluded.sh_index_close,
                sh_index_pct = excluded.sh_index_pct,
                hs300_close = excluded.hs300_close,
                hs300_pct = excluded.hs300_pct,
                zz1000_pct = excluded.zz1000_pct,
                cyb_pct = excluded.cyb_pct,
                total_net_flow_yi = excluded.total_net_flow_yi,
                gross_inflow_yi = excluded.gross_inflow_yi,
                gross_outflow_yi = excluded.gross_outflow_yi,
                nt_est_low_yi = excluded.nt_est_low_yi,
                nt_est_mid_yi = excluded.nt_est_mid_yi,
                nt_est_high_yi = excluded.nt_est_high_yi,
                nt_confidence = excluded.nt_confidence,
                verdict_code = excluded.verdict_code,
                verdict_label = excluded.verdict_label,
                rotation_desc = excluded.rotation_desc,
                lamps_json = excluded.lamps_json,
                group_flows_json = excluded.group_flows_json,
                top_movers_json = excluded.top_movers_json,
                scale_json = excluded.scale_json,
                meta_json = excluded.meta_json,
                auto_summary = excluded.auto_summary,
                user_note = CASE
                    WHEN TRIM(COALESCE(daily_logs.user_note, '')) != '' THEN daily_logs.user_note
                    ELSE excluded.user_note
                END,
                user_tags = CASE
                    WHEN TRIM(COALESCE(daily_logs.user_tags, '')) != '' THEN daily_logs.user_tags
                    ELSE excluded.user_tags
                END,
                updated_at = excluded.updated_at
            """,
            (
                log["trade_date"],
                log["data_stage"],
                int(bool(log.get("sh_shares_ready"))),
                int(bool(log.get("sz_shares_ready"))),
                log.get("sh_index_close"),
                log.get("sh_index_pct"),
                log.get("hs300_close"),
                log.get("hs300_pct"),
                log.get("zz1000_pct"),
                log.get("cyb_pct"),
                log.get("total_net_flow_yi"),
                log.get("gross_inflow_yi"),
                log.get("gross_outflow_yi"),
                log.get("nt_est_low_yi"),
                log.get("nt_est_mid_yi"),
                log.get("nt_est_high_yi"),
                log.get("nt_confidence"),
                log.get("verdict_code"),
                log.get("verdict_label"),
                log.get("rotation_desc"),
                json.dumps(log.get("lamps", []), ensure_ascii=False),
                json.dumps(log.get("group_flows", []), ensure_ascii=False),
                json.dumps(log.get("top_movers", []), ensure_ascii=False),
                json.dumps(log.get("scale", {}), ensure_ascii=False),
                json.dumps(log.get("meta", {}), ensure_ascii=False),
                log.get("auto_summary", ""),
                preserved_note,
                preserved_tags,
                now,
            ),
        )

    def publish_analysis_results(
        self,
        derived_rows: list[dict[str, Any]],
        daily_logs: list[dict[str, Any]],
        min_log_date: str | None = None,
        inventory_rows: list[dict[str, Any]] | None = None,
        lease_owner_id: str | None = None,
        *,
        clear_tail_rev_flag: bool = False,
    ) -> int:
        """
        在单次原子短事务中统一发布派生资金流、逐日库存状态与每日日志，杜绝读到“新明细+旧日志”撕裂状态；
        清理窗口外旧日志时，同时保护含个人备注或含个人标签的记录（并保留独立 user_notes 表）；
        若传入 lease_owner_id，事务内校验租约归属防止过期任务覆写新发布结果（B5）。
        """
        now = _now_str()
        with self.connect(immediate=True) as conn:
            self._require_sync_lease(conn, lease_owner_id)
            self._apply_derived_updates(conn, derived_rows, now)
            if inventory_rows:
                self._apply_inventory_updates(conn, inventory_rows)
            if min_log_date:
                # 先备份任何尚未进入 user_notes 的记录
                conn.execute(
                    """
                    INSERT OR REPLACE INTO user_notes (trade_date, user_note, user_tags, updated_at)
                    SELECT trade_date, COALESCE(user_note, ''), COALESCE(user_tags, ''), ?
                    FROM daily_logs
                    WHERE TRIM(COALESCE(user_note, '')) != '' OR TRIM(COALESCE(user_tags, '')) != ''
                    """,
                    (now,),
                )
                conn.execute(
                    """
                    DELETE FROM daily_logs
                    WHERE trade_date < ?
                      AND TRIM(COALESCE(user_note, '')) = ''
                      AND TRIM(COALESCE(user_tags, '')) = ''
                      AND trade_date NOT IN (
                          SELECT trade_date FROM user_notes
                          WHERE TRIM(COALESCE(user_note, '')) != '' OR TRIM(COALESCE(user_tags, '')) != ''
                      )
                    """,
                    (min_log_date,),
                )
            for log_obj in daily_logs:
                self._upsert_daily_log_in_conn(conn, log_obj, now)
            if clear_tail_rev_flag:
                conn.execute("DELETE FROM app_settings WHERE key = '_v461_tail_rev_needs_recompute'")
        return len(daily_logs)

    def get_all_etf_daily(self, start_date: str | None = None, end_date: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM etf_daily WHERE 1=1"
        params: list[Any] = []
        if start_date:
            query += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            query += " AND trade_date <= ?"
            params.append(end_date)
        query += " ORDER BY trade_date ASC, code ASC"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def get_etf_daily_by_date(self, trade_date: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM etf_daily WHERE trade_date = ? ORDER BY COALESCE(ABS(net_flow_yi), 0) DESC, COALESCE(amount, 0) DESC",
                (trade_date,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_benchmarks_by_date(self, trade_date: str) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM benchmark_daily WHERE trade_date = ?", (trade_date,)
            ).fetchall()
            return {r["code"]: dict(r) for r in rows}

    def get_all_benchmarks(self, code: str = "000300", limit: int | None = 300) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if limit is None:
                rows = conn.execute(
                    "SELECT * FROM benchmark_daily WHERE code = ? ORDER BY trade_date ASC",
                    (code,),
                ).fetchall()
                return [dict(r) for r in rows]
            rows = conn.execute(
                "SELECT * FROM benchmark_daily WHERE code = ? ORDER BY trade_date DESC LIMIT ?",
                (code, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def get_distinct_trade_dates(self) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM etf_daily ORDER BY trade_date ASC"
            ).fetchall()
            return [r["trade_date"] for r in rows]

    # ---------- Daily Logs ----------
    def upsert_daily_log(self, log: dict[str, Any]) -> None:
        now = _now_str()
        with self.connect(immediate=True) as conn:
            self._upsert_daily_log_in_conn(conn, log, now)

    @staticmethod
    def _inflate_log(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for field, target, default in [
            ("lamps_json", "lamps", []),
            ("group_flows_json", "group_flows", []),
            ("top_movers_json", "top_movers", []),
            ("scale_json", "scale", {}),
            ("meta_json", "meta", {}),
        ]:
            raw = d.pop(field, None)
            try:
                d[target] = json.loads(raw) if raw else default
            except Exception:
                d[target] = default
        d["sh_shares_ready"] = bool(d.get("sh_shares_ready"))
        d["sz_shares_ready"] = bool(d.get("sz_shares_ready"))
        raw_tags = d.get("user_tags") or ""
        d["user_tags_list"] = [t.strip() for t in raw_tags.split(",") if t.strip()]
        return d

    @staticmethod
    def _build_daily_logs_where(
        verdict_filter: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        keyword: str | None = None,
        only_with_note: bool = False,
    ) -> tuple[str, list[Any]]:
        where = "WHERE 1=1"
        params: list[Any] = []
        if verdict_filter and verdict_filter != "ALL":
            if verdict_filter == "BUY":
                where += " AND verdict_code IN ('STRONG_BUY', 'MODERATE_BUY', 'PRELIM_RESCUE')"
            elif verdict_filter == "SELL":
                where += " AND verdict_code IN ('STRONG_SELL', 'MODERATE_SELL', 'PRELIM_SELL')"
            elif verdict_filter == "ANOMALY":
                where += " AND verdict_code NOT IN ('QUIET', 'ISOLATED_FLOW', 'WAVE_PULLBACK')"
            elif verdict_filter == "ROTATION":
                where += " AND (verdict_code = 'ROTATION' OR TRIM(COALESCE(rotation_desc, '')) != '')"
            elif verdict_filter == "CONFLICT":
                where += " AND verdict_code IN ('CONFLICT', 'UNCERTAIN')"
            else:
                where += " AND verdict_code = ?"
                params.append(verdict_filter)
        if start_date:
            where += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            where += " AND trade_date <= ?"
            params.append(end_date)
        if keyword:
            like = f"%{keyword}%"
            where += " AND (auto_summary LIKE ? OR user_note LIKE ? OR user_tags LIKE ? OR verdict_label LIKE ? OR rotation_desc LIKE ? OR trade_date LIKE ?)"
            params.extend([like, like, like, like, like, like])
        if only_with_note:
            where += " AND (TRIM(COALESCE(user_note, '')) != '' OR TRIM(COALESCE(user_tags, '')) != '')"
        return where, params

    def count_daily_logs(
        self,
        verdict_filter: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        keyword: str | None = None,
        only_with_note: bool = False,
    ) -> int:
        where, params = self._build_daily_logs_where(
            verdict_filter=verdict_filter,
            start_date=start_date,
            end_date=end_date,
            keyword=keyword,
            only_with_note=only_with_note,
        )
        with self.connect() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM daily_logs {where}", params).fetchone()
            return int(row["cnt"]) if row else 0

    def get_daily_logs(
        self,
        limit: int = 300,
        offset: int = 0,
        verdict_filter: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        keyword: str | None = None,
        only_with_note: bool = False,
    ) -> list[dict[str, Any]]:
        where, params = self._build_daily_logs_where(
            verdict_filter=verdict_filter,
            start_date=start_date,
            end_date=end_date,
            keyword=keyword,
            only_with_note=only_with_note,
        )
        query = f"SELECT * FROM daily_logs {where} ORDER BY trade_date DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._inflate_log(r) for r in rows]

    def get_daily_log(self, trade_date: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM daily_logs WHERE trade_date = ?", (trade_date,)
            ).fetchone()
            return self._inflate_log(row) if row else None

    def get_latest_daily_log(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM daily_logs ORDER BY trade_date DESC LIMIT 1"
            ).fetchone()
            return self._inflate_log(row) if row else None

    def update_user_note(self, trade_date: str, user_note: str, user_tags: str) -> dict[str, Any] | None:
        now = _now_str()
        with self.connect(immediate=True) as conn:
            if user_note.strip() or user_tags.strip():
                conn.execute(
                    """
                    INSERT INTO user_notes (trade_date, user_note, user_tags, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(trade_date) DO UPDATE SET
                        user_note = excluded.user_note,
                        user_tags = excluded.user_tags,
                        updated_at = excluded.updated_at
                    """,
                    (trade_date, user_note, user_tags, now),
                )
            else:
                conn.execute("DELETE FROM user_notes WHERE trade_date = ?", (trade_date,))
            conn.execute(
                "UPDATE daily_logs SET user_note = ?, user_tags = ?, updated_at = ? WHERE trade_date = ?",
                (user_note, user_tags, now, trade_date),
            )
        return self.get_daily_log(trade_date)

    def get_log_stages(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT trade_date, data_stage FROM daily_logs").fetchall()
            return {r["trade_date"]: r["data_stage"] for r in rows}

    # ---------- Announcements ----------
    def upsert_announcements(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """返回本次新入库且尚未通知的公告列表；已存在记录可补全结构化事件属性与 event_category，并记录核心修订."""
        if not items:
            return []
        now = _now_str()
        newly_inserted: list[dict[str, Any]] = []
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            for item in items:
                cat = item.get("event_category") or "主体股权事件"
                src = str(item.get("source") or "cninfo")
                asset_scope = str(item.get("asset_scope") or "")
                action = str(item.get("action") or "")
                stage = str(item.get("stage") or "")
                target_indices = item.get("target_indices") or []
                target_indices_json = (
                    target_indices
                    if isinstance(target_indices, str)
                    else json.dumps(list(target_indices), ensure_ascii=False)
                )
                is_exec_etf = int(bool(item.get("is_executed_etf", False)))
                exists = conn.execute(
                    """
                    SELECT publish_date, title, target_indices_json, is_executed_etf, first_seen_at, last_revised_at
                    FROM announcements WHERE ann_id = ?
                    """,
                    (item["ann_id"],),
                ).fetchone()
                if not exists:
                    exp_fs = str(item.get("first_seen_at") or "").strip() or None
                    can_stamp = self._should_stamp_first_seen(conn, item.get("publish_date"), now_iso, cutover)
                    fs_val = exp_fs or (now_iso if can_stamp else None)
                    conn.execute(
                        """
                        INSERT INTO announcements (
                            ann_id, publish_date, title, org_name, matched_keyword, event_category,
                            source, asset_scope, action, stage, target_indices_json, is_executed_etf,
                            url, notified, first_seen_at, last_revised_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?)
                        """,
                        (
                            item["ann_id"],
                            item["publish_date"],
                            item["title"],
                            item.get("org_name", ""),
                            item.get("matched_keyword", ""),
                            cat,
                            src,
                            asset_scope,
                            action,
                            stage,
                            target_indices_json,
                            is_exec_etf,
                            item.get("url", ""),
                            fs_val,
                            now,
                        ),
                    )
                    newly_inserted.append(
                        {
                            **item,
                            "event_category": cat,
                            "source": src,
                            "asset_scope": asset_scope,
                            "action": action,
                            "stage": stage,
                            "is_executed_etf": bool(is_exec_etf),
                        }
                    )
                else:
                    row_revised = False
                    if src == "official_seed":
                        for fname, old_v, new_v in (
                            ("publish_date", exists["publish_date"], item["publish_date"]),
                            ("title", exists["title"], item["title"]),
                            ("target_indices_json", exists["target_indices_json"], target_indices_json),
                            ("is_executed_etf", exists["is_executed_etf"], is_exec_etf),
                        ):
                            if _vals_differ(old_v, new_v):
                                revisions.append(
                                    (
                                        now_iso,
                                        "announcements",
                                        str(item["ann_id"]),
                                        fname,
                                        _val_to_log_str(old_v),
                                        _val_to_log_str(new_v),
                                        "upsert_announcements",
                                    )
                                )
                                row_revised = True
                        rev_val = now_iso if row_revised else exists["last_revised_at"]
                        # 静态权威种子纠偏必须同步更新 publish_date / title / url 与显式 target_indices_json（含 '[]'），同时保留 notified
                        conn.execute(
                            """
                            UPDATE announcements
                            SET publish_date = ?,
                                title = ?,
                                org_name = COALESCE(NULLIF(?, ''), org_name),
                                matched_keyword = COALESCE(NULLIF(?, ''), matched_keyword),
                                event_category = ?,
                                source = ?,
                                asset_scope = ?,
                                action = ?,
                                stage = ?,
                                target_indices_json = ?,
                                is_executed_etf = ?,
                                url = COALESCE(NULLIF(?, ''), url),
                                last_revised_at = ?
                            WHERE ann_id = ?
                            """,
                            (
                                item["publish_date"],
                                item["title"],
                                item.get("org_name", ""),
                                item.get("matched_keyword", ""),
                                cat,
                                src,
                                asset_scope,
                                action,
                                stage,
                                target_indices_json,
                                is_exec_etf,
                                item.get("url", ""),
                                rev_val,
                                item["ann_id"],
                            ),
                        )
                    else:
                        eff_ti = target_indices_json if target_indices_json != "[]" else exists["target_indices_json"]
                        for fname, old_v, new_v in (
                            ("target_indices_json", exists["target_indices_json"], eff_ti),
                            ("is_executed_etf", exists["is_executed_etf"], is_exec_etf),
                        ):
                            if _vals_differ(old_v, new_v):
                                revisions.append(
                                    (
                                        now_iso,
                                        "announcements",
                                        str(item["ann_id"]),
                                        fname,
                                        _val_to_log_str(old_v),
                                        _val_to_log_str(new_v),
                                        "upsert_announcements",
                                    )
                                )
                                row_revised = True
                        rev_val = now_iso if row_revised else exists["last_revised_at"]
                        conn.execute(
                            """
                            UPDATE announcements
                            SET event_category = ?,
                                source = COALESCE(NULLIF(?, ''), source),
                                asset_scope = COALESCE(NULLIF(?, ''), asset_scope),
                                action = COALESCE(NULLIF(?, ''), action),
                                stage = COALESCE(NULLIF(?, ''), stage),
                                target_indices_json = CASE
                                    WHEN ? != '[]' THEN ?
                                    ELSE target_indices_json
                                END,
                                is_executed_etf = ?,
                                last_revised_at = ?
                            WHERE ann_id = ?
                            """,
                            (
                                cat,
                                src,
                                asset_scope,
                                action,
                                stage,
                                target_indices_json,
                                target_indices_json,
                                is_exec_etf,
                                rev_val,
                                item["ann_id"],
                            ),
                        )
            self._append_revision_logs(conn, revisions)
        return newly_inserted

    def mark_announcements_notified(self, ann_ids: list[str]) -> None:
        if not ann_ids:
            return
        with self.connect() as conn:
            conn.executemany(
                "UPDATE announcements SET notified = 1 WHERE ann_id = ?",
                [(aid,) for aid in ann_ids],
            )

    def get_announcements(self, limit: int = 80, until_date: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if until_date:
                rows = conn.execute(
                    "SELECT * FROM announcements WHERE publish_date <= ? ORDER BY publish_date DESC, created_at DESC LIMIT ?",
                    (until_date, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM announcements ORDER BY publish_date DESC, created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                raw_ti = d.get("target_indices_json") or "[]"
                try:
                    d["target_indices"] = json.loads(raw_ti) if isinstance(raw_ti, str) else list(raw_ti)
                except Exception:
                    d["target_indices"] = []
                d["is_executed_etf"] = bool(d.get("is_executed_etf"))
                out.append(d)
            return out

    def get_control_pool_coverage_stats(
        self, recent_dates: list[str] | None = None
    ) -> dict[str, int]:
        """返回精选对照池与季频总申赎的覆盖概况（含近 10 日实时覆盖检查，防旧库仅 20 天即跳过回补）."""
        with self.connect() as conn:
            c_row = conn.execute(
                "SELECT COUNT(*) AS rows_cnt, COUNT(DISTINCT trade_date) AS days_cnt FROM control_etf_daily"
            ).fetchone()
            g_row = conn.execute("SELECT COUNT(*) AS cnt FROM etf_gross_flows").fetchone()
            recent_cnt = 0
            if recent_dates:
                placeholders = ",".join("?" for _ in recent_dates)
                r_row = conn.execute(
                    f"SELECT COUNT(DISTINCT trade_date) AS cnt FROM control_etf_daily WHERE trade_date IN ({placeholders})",
                    list(recent_dates),
                ).fetchone()
                recent_cnt = int(r_row["cnt"] or 0) if r_row else 0
            return {
                "control_rows": int(c_row["rows_cnt"] or 0) if c_row else 0,
                "control_days": int(c_row["days_cnt"] or 0) if c_row else 0,
                "recent_control_days": recent_cnt,
                "gross_flows_rows": int(g_row["cnt"] or 0) if g_row else 0,
            }

    def get_all_announcements_chronological(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM announcements ORDER BY publish_date ASC, ann_id ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                raw_ti = d.get("target_indices_json") or "[]"
                try:
                    d["target_indices"] = json.loads(raw_ti) if isinstance(raw_ti, str) else list(raw_ti)
                except Exception:
                    d["target_indices"] = []
                d["is_executed_etf"] = bool(d.get("is_executed_etf"))
                out.append(d)
            return out

    # ---------- Holdings ----------
    def upsert_holdings(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        now = _now_str()
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO etf_holdings (
                    code, etf_name, report_date, published_at, holder_name, entity_label,
                    entity_category, hold_shares, hold_ratio, est_value_yi, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, report_date, holder_name) DO UPDATE SET
                    etf_name = excluded.etf_name,
                    published_at = COALESCE(NULLIF(excluded.published_at, ''), etf_holdings.published_at),
                    entity_label = excluded.entity_label,
                    entity_category = excluded.entity_category,
                    hold_shares = excluded.hold_shares,
                    hold_ratio = excluded.hold_ratio,
                    est_value_yi = excluded.est_value_yi,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        it["code"],
                        it.get("etf_name", ""),
                        it["report_date"],
                        it.get("published_at") or _statutory_published_at(it["report_date"]),
                        it["holder_name"],
                        it.get("entity_label", ""),
                        it.get("entity_category", ""),
                        it.get("hold_shares"),
                        it.get("hold_ratio"),
                        it.get("est_value_yi"),
                        now,
                    )
                    for it in items
                ],
            )

    def get_latest_holdings(self) -> list[dict[str, Any]]:
        """每个 ETF 取最新一个报告期的国家队/机构持仓明细."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT h.*
                FROM etf_holdings h
                INNER JOIN (
                    SELECT code, MAX(report_date) AS max_rd
                    FROM etf_holdings
                    GROUP BY code
                ) m ON h.code = m.code AND h.report_date = m.max_rd
                ORDER BY COALESCE(h.est_value_yi, 0) DESC, COALESCE(h.hold_ratio, 0) DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_all_holdings(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM etf_holdings ORDER BY report_date ASC, code ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_holdings_timeline(self) -> dict[str, list[dict[str, Any]]]:
        """
        按 ETF 汇总每一份定期报告的实名国家队（Tier A + B）合计占比与中央汇金单独占比（不做人为 15% 地板修饰），
        并附带法定可用日 published_at 供历史时点一致性查询。
        优先读取 v4.0 规范表 etf_holdings_raw；若尚未写入则回退兼容旧表 etf_holdings。
        """
        raw_rows = self.get_all_holdings_raw()
        if raw_rows:
            return self.get_holdings_raw_timeline()
        rows = self.get_all_holdings()
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            key = (r["code"], r["report_date"])
            rec = grouped.get(key)
            if rec is None:
                pub = r.get("published_at") or _statutory_published_at(r["report_date"])
                rec = {
                    "code": r["code"],
                    "report_date": r["report_date"],
                    "published_at": pub,
                    "nt_ratio": 0.0,
                    "huijin_ratio": 0.0,
                    "nt_shares": 0.0,
                    "H_ab_yi": 0.0,
                    "r_ab": 0.0,
                    "H_a_yi": 0.0,
                    "r_a": 0.0,
                    "n_rows": 0,
                    "h10_yi": None,
                    "has_nt_match": False,
                    "has_match_ab": False,
                    "status": "INCOMPLETE",
                    "updated_at": r.get("updated_at") or "",
                }
                grouped[key] = rec
            rec["n_rows"] += 1
            if r.get("entity_label") and r.get("hold_ratio") is not None:
                ratio = float(r["hold_ratio"]) / 100.0
                rec["nt_ratio"] += ratio
                rec["r_ab"] += ratio
                rec["has_nt_match"] = True
                rec["has_match_ab"] = True
                if r.get("hold_shares"):
                    sh = float(r["hold_shares"])
                    rec["nt_shares"] += sh
                    rec["H_ab_yi"] += sh / 1e8
                cat = r.get("entity_category") or ""
                lbl = r.get("entity_label") or ""
                if cat in ("核心主力", "汇金通道") or "汇金" in lbl:
                    rec["huijin_ratio"] += ratio
                    rec["r_a"] += ratio
                    if r.get("hold_shares"):
                        rec["H_a_yi"] += float(r["hold_shares"]) / 1e8

        by_code: dict[str, list[dict[str, Any]]] = {}
        for rec in grouped.values():
            rec["nt_ratio"] = round(min(0.98, rec["nt_ratio"]), 4)
            rec["r_ab"] = rec["nt_ratio"]
            rec["huijin_ratio"] = round(min(0.98, rec["huijin_ratio"]), 4)
            rec["r_a"] = rec["huijin_ratio"]
            rec["status"] = "MATCHED" if rec["has_match_ab"] else ("COMPLETE_NO_MATCH" if rec["n_rows"] >= 10 else "INCOMPLETE")
            by_code.setdefault(rec["code"], []).append(rec)
        for lst in by_code.values():
            lst.sort(key=lambda x: (x["report_date"], x["published_at"]))
        return by_code

    def get_nt_weight_overrides(self) -> dict[str, float]:
        """返回最新一期定期报告的原始实名国家队（Tier A+B）合计持股比例（0~0.98，不做 15% 地板失真修饰）."""
        raw_latest = self.get_latest_holdings_raw()
        if raw_latest:
            sums: dict[str, float] = {}
            for r in raw_latest:
                if r.get("entity_tier") in ("A_HUIJIN", "B_POLICY") and r.get("hold_ratio") is not None:
                    code = r["code"]
                    sums[code] = sums.get(code, 0.0) + float(r["hold_ratio"]) / 100.0
            return {k: round(min(0.98, v), 4) for k, v in sums.items() if v > 0}
        rows = self.get_latest_holdings()
        sums = {}
        for r in rows:
            if r.get("entity_label") and r.get("hold_ratio") is not None:
                code = r["code"]
                sums[code] = sums.get(code, 0.0) + float(r["hold_ratio"]) / 100.0
        return {k: round(min(0.98, v), 4) for k, v in sums.items() if v > 0}

    # ---------- v4.0 Holdings Raw (Rank-Keyed, Snapshot Replace) ----------
    def apply_exact_pub_dates(self, exact_pub_by_code: dict[str, dict[str, str]]) -> int:
        """同一事务校验 JJGG 定期披露，更新两张表并记录日期和来源的升格。"""
        from src.fetchers.holdings_ann import is_valid_periodic_pub_date

        if not exact_pub_by_code:
            return 0
        updated = 0
        revisions = []
        with self.connect(immediate=True) as conn:
            seen = _now_bj_iso()
            for code, by_report in exact_pub_by_code.items():
                for rd, pub in (by_report or {}).items():
                    if not is_valid_periodic_pub_date(rd, pub):
                        continue
                    for table, rank in (("etf_holdings_raw", "holder_rank"), ("etf_holder_structure", "NULL")):
                        rows = conn.execute(
                            f"""SELECT {rank} AS rk, published_at, pub_date_source FROM {table}
                                WHERE code=? AND report_date=?
                                  AND (published_at IS NOT ? OR pub_date_source IS NOT 'jjgg_exact')""",
                            (code, rd, pub),
                        ).fetchall()
                        if not rows:
                            continue
                        for row in rows:
                            key = f"{code}:{rd}" + (f":{row['rk']}" if row["rk"] is not None else "")
                            for field, value in (("published_at", pub), ("pub_date_source", "jjgg_exact")):
                                if row[field] != value:
                                    revisions.append((seen, table, key, field, row[field], value, "jjgg_exact"))
                        conn.execute(
                            f"""UPDATE {table} SET published_at=?, pub_date_source='jjgg_exact', last_revised_at=?
                                WHERE code=? AND report_date=?
                                  AND (published_at IS NOT ? OR pub_date_source IS NOT 'jjgg_exact')""",
                            (pub, seen, code, rd, pub),
                        )
                        updated += len(rows)
            self._append_revision_logs(conn, revisions)
        return updated

    def replace_holdings_raw_snapshots(self, items: list[dict[str, Any]]) -> int:
        """
        按 (code, report_date) 整份快照原子替换写入 etf_holdings_raw（单事务内先删旧快照再插新快照，
        防止修订残留旧行，且主键含 holder_rank 完整保留同名持有人如双中国人寿）。
        v4.6.1：移除 prior_snap_min 倒填缺陷，逐 rank 保留既有 first_seen_at（含 NULL），并对核心字段变更记入 input_revision_log。
        """
        if not items:
            return 0
        now = _now_str()
        by_snap: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for it in items:
            key = (str(it["code"]), str(it["report_date"]))
            by_snap.setdefault(key, []).append(it)

        inserted = 0
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            for (code, rd), snap_rows in by_snap.items():
                prior_rows = conn.execute(
                    """
                    SELECT holder_rank, holder_name, hold_shares, hold_ratio,
                           entity_tier, published_at, pub_date_source, first_seen_at, last_revised_at
                    FROM etf_holdings_raw
                    WHERE code = ? AND report_date = ?
                    """,
                    (code, rd),
                ).fetchall()
                prior_by_rank = {int(pr["holder_rank"]): dict(pr) for pr in prior_rows}
                exact = {pr["published_at"] for pr in prior_rows if pr["pub_date_source"] == "jjgg_exact"}
                conn.execute(
                    "DELETE FROM etf_holdings_raw WHERE code = ? AND report_date = ?",
                    (code, rd),
                )
                params = []
                used_ranks: set[int] = set()
                fallback_rank = 100
                for it in snap_rows:
                    raw_rank = it.get("holder_rank")
                    rank_val: int | None = None
                    if raw_rank is not None:
                        try:
                            rv = int(raw_rank)
                            if rv > 0 and rv not in used_ranks:
                                rank_val = rv
                        except (TypeError, ValueError):
                            rank_val = None
                    if rank_val is None:
                        fallback_rank += 1
                        while fallback_rank in used_ranks:
                            fallback_rank += 1
                        rank_val = fallback_rank
                    used_ranks.add(rank_val)
                    pub = str(it.get("published_at") or "").strip() or _statutory_published_at(rd)
                    pub_src = str(it.get("pub_date_source") or "statutory_fallback")
                    if pub_src == "statutory_fallback" and len(exact) == 1:
                        pub, pub_src = next(iter(exact)), "jjgg_exact"
                    h_name = str(it["holder_name"]).strip()
                    h_shares = it.get("hold_shares")
                    h_ratio = it.get("hold_ratio")
                    h_tier = str(it.get("entity_tier") or "").strip()
                    exp_fs = str(it.get("first_seen_at") or "").strip() or None
                    prior = prior_by_rank.get(rank_val)
                    if prior is not None:
                        rec_key = f"{code}:{rd}:{rank_val}"
                        row_revised = False
                        for fname, old_v, new_v in (
                            ("holder_name", prior.get("holder_name"), h_name),
                            ("hold_shares", prior.get("hold_shares"), h_shares),
                            ("hold_ratio", prior.get("hold_ratio"), h_ratio),
                            ("entity_tier", prior.get("entity_tier") or None, h_tier or None),
                            ("published_at", prior.get("published_at"), pub),
                            ("pub_date_source", prior.get("pub_date_source"), pub_src),
                        ):
                            if (old_v is not None and new_v is None) or _vals_differ(old_v, new_v):
                                revisions.append(
                                    (
                                        now_iso,
                                        "etf_holdings_raw",
                                        rec_key,
                                        fname,
                                        _val_to_log_str(old_v),
                                        _val_to_log_str(new_v),
                                        "replace_holdings_raw_snapshots",
                                    )
                                )
                                row_revised = True
                        first_seen = prior.get("first_seen_at") if prior.get("first_seen_at") is not None else exp_fs
                        last_rev = now_iso if row_revised else prior.get("last_revised_at")
                    else:
                        can_stamp = self._should_stamp_first_seen(conn, pub, now_iso, cutover)
                        first_seen = exp_fs or (now_iso if can_stamp else None)
                        last_rev = None
                    params.append(
                        (
                            code,
                            it.get("etf_name", ""),
                            rd,
                            rank_val,
                            h_name,
                            str(it.get("holder_type") or "").strip(),
                            h_shares,
                            h_ratio,
                            h_tier,
                            str(it.get("entity_label") or "").strip(),
                            pub,
                            pub_src,
                            str(it.get("source") or "eastmoney_top10"),
                            first_seen,
                            last_rev,
                            str(it.get("fetched_at") or now),
                        )
                    )
                # 快照收缩是已有输入的删除，不应在审计中静默消失。
                for removed in sorted(prior_by_rank.keys() - used_ranks):
                    revisions.append((
                        now_iso, "etf_holdings_raw", f"{code}:{rd}:{removed}", "holder_rank",
                        json.dumps(prior_by_rank[removed], ensure_ascii=False, sort_keys=True),
                        None, "replace_holdings_raw_snapshots",
                    ))
                conn.executemany(
                    """
                    INSERT INTO etf_holdings_raw (
                        code, etf_name, report_date, holder_rank, holder_name, holder_type,
                        hold_shares, hold_ratio, entity_tier, entity_label,
                        published_at, pub_date_source, source, first_seen_at, last_revised_at, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    params,
                )
                inserted += len(params)
            self._append_revision_logs(conn, revisions)
        return inserted

    def get_all_holdings_raw(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM etf_holdings_raw ORDER BY code ASC, report_date ASC, holder_rank ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_latest_holdings_raw(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT h.*
                FROM etf_holdings_raw h
                INNER JOIN (
                    SELECT code, MAX(report_date) AS max_rd
                    FROM etf_holdings_raw
                    GROUP BY code
                ) m ON h.code = m.code AND h.report_date = m.max_rd
                ORDER BY h.code ASC, h.holder_rank ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_holdings_raw_timeline(self, first_trade_map: dict[str, str] | None = None) -> dict[str, list[dict[str, Any]]]:
        """
        汇总 etf_holdings_raw 的全部报告期快照（含 Tier A+B 主锚点、B_CANDIDATE 观察、C_LONGTERM 长线与第10名份数 h10_yi）。
        非标准报告日（上市交易公告书）若有 first_trade_map 则按 max(report_date, first_trade) 判定 PIT 可用日。
        """
        rows = self.get_all_holdings_raw()
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            code = r["code"]
            rd = r["report_date"]
            key = (code, rd)
            rec = grouped.get(key)
            if rec is None:
                is_std = len(rd) >= 10 and rd[5:10] in ("06-30", "12-31")
                raw_pub = str(r.get("published_at") or "").strip()
                if is_std:
                    pub = raw_pub or _statutory_published_at(rd)
                else:
                    ft = (first_trade_map or {}).get(code, "")
                    pub = max(rd, ft) if ft else (raw_pub or rd)
                rec = {
                    "code": code,
                    "report_date": rd,
                    "published_at": pub,
                    "is_std": is_std,
                    "n_rows": 0,
                    "H_ab_yi": 0.0,
                    "r_ab": 0.0,
                    "H_a_yi": 0.0,
                    "r_a": 0.0,
                    "H_cand_yi": 0.0,
                    "r_cand": 0.0,
                    "H_c_yi": 0.0,
                    "r_c": 0.0,
                    "nt_shares": 0.0,
                    "nt_ratio": 0.0,
                    "huijin_ratio": 0.0,
                    "h10_yi": None,
                    "has_match_ab": False,
                    "has_nt_match": False,
                    "status": "INCOMPLETE",
                    "updated_at": r.get("fetched_at") or "",
                }
                grouped[key] = rec
            rec["n_rows"] += 1
            sh = float(r["hold_shares"]) if r.get("hold_shares") is not None else 0.0
            rt = float(r["hold_ratio"]) / 100.0 if r.get("hold_ratio") is not None else 0.0
            if r.get("holder_rank") == 10 and r.get("hold_shares") is not None:
                rec["h10_yi"] = sh / 1e8
            tier = str(r.get("entity_tier") or "")
            if tier in ("A_HUIJIN", "B_POLICY"):
                rec["H_ab_yi"] += sh / 1e8
                rec["r_ab"] += rt
                rec["nt_shares"] += sh
                rec["nt_ratio"] += rt
                rec["has_match_ab"] = True
                rec["has_nt_match"] = True
                if tier == "A_HUIJIN":
                    rec["H_a_yi"] += sh / 1e8
                    rec["r_a"] += rt
                    rec["huijin_ratio"] += rt
            elif tier == "B_CANDIDATE":
                rec["H_cand_yi"] += sh / 1e8
                rec["r_cand"] += rt
            elif tier == "C_LONGTERM":
                rec["H_c_yi"] += sh / 1e8
                rec["r_c"] += rt

        by_code: dict[str, list[dict[str, Any]]] = {}
        for rec in grouped.values():
            rec["r_ab"] = round(min(0.98, rec["r_ab"]), 6)
            rec["nt_ratio"] = round(min(0.98, rec["nt_ratio"]), 4)
            rec["r_a"] = round(min(0.98, rec["r_a"]), 6)
            rec["huijin_ratio"] = round(min(0.98, rec["huijin_ratio"]), 4)
            rec["status"] = "MATCHED" if rec["has_match_ab"] else ("COMPLETE_NO_MATCH" if rec["n_rows"] >= 10 else "INCOMPLETE")
            by_code.setdefault(rec["code"], []).append(rec)
        for lst in by_code.values():
            lst.sort(key=lambda x: (x["report_date"], x["published_at"]))
        return by_code

    # ---------- v4.0 Holder Structure (cyrjg Second Anchor) ----------
    def upsert_holder_structure(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = _now_str()
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            existing_map: dict[tuple[str, str], dict[str, Any]] = {}
            for er in conn.execute(
                """
                SELECT code, report_date, inst_pct, indiv_pct, internal_pct, total_shares_yi,
                       wide_inst_shares, direct_inst_shares, reconciled_ok, published_at, pub_date_source,
                       first_seen_at, last_revised_at
                FROM etf_holder_structure
                """
            ).fetchall():
                existing_map[(er["code"], er["report_date"])] = dict(er)

            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            payload_rows: list[tuple[Any, ...]] = []
            for it in items:
                code = str(it["code"])
                rd = str(it["report_date"])
                pub = str(it.get("published_at") or _statutory_published_at(rd))
                exp_fs = str(it.get("first_seen_at") or "").strip() or None
                inst_inc = int(it["inst_includes_internal"]) if it.get("inst_includes_internal") is not None else -1
                rec_ok = int(it.get("reconciled_ok", -1))
                ex = existing_map.get((code, rd))
                pub_src = str(it.get("pub_date_source") or "statutory_fallback")
                if ex and ex.get("pub_date_source") == "jjgg_exact" and pub_src == "statutory_fallback":
                    pub, pub_src = ex["published_at"], "jjgg_exact"
                if ex is None:
                    can_stamp = self._should_stamp_first_seen(conn, pub, now_iso, cutover)
                    fs_val = exp_fs or (now_iso if can_stamp else None)
                    rev_val = None
                else:
                    rec_key = f"{code}:{rd}"
                    row_revised = False
                    for fname, old_v, new_v in (
                        ("inst_pct", ex.get("inst_pct"), it.get("inst_pct")),
                        ("indiv_pct", ex.get("indiv_pct"), it.get("indiv_pct")),
                        ("internal_pct", ex.get("internal_pct"), it.get("internal_pct")),
                        ("total_shares_yi", ex.get("total_shares_yi"), it.get("total_shares_yi")),
                        ("wide_inst_shares", ex.get("wide_inst_shares"), it.get("wide_inst_shares")),
                        ("direct_inst_shares", ex.get("direct_inst_shares"), it.get("direct_inst_shares")),
                        ("reconciled_ok", ex.get("reconciled_ok"), rec_ok),
                        ("published_at", ex.get("published_at"), pub),
                        ("pub_date_source", ex.get("pub_date_source"), pub_src),
                    ):
                        if (old_v is not None and new_v is None) or _vals_differ(old_v, new_v):
                            revisions.append(
                                (
                                    now_iso,
                                    "etf_holder_structure",
                                    rec_key,
                                    fname,
                                    _val_to_log_str(old_v),
                                    _val_to_log_str(new_v),
                                    "upsert_holder_structure",
                                )
                            )
                            row_revised = True
                    fs_val = ex.get("first_seen_at") if ex.get("first_seen_at") is not None else exp_fs
                    rev_val = now_iso if row_revised else ex.get("last_revised_at")

                existing_map[(code, rd)] = {
                    "code": code,
                    "report_date": rd,
                    "inst_pct": it.get("inst_pct"),
                    "indiv_pct": it.get("indiv_pct"),
                    "internal_pct": it.get("internal_pct"),
                    "total_shares_yi": it.get("total_shares_yi"),
                    "wide_inst_shares": it.get("wide_inst_shares"),
                    "direct_inst_shares": it.get("direct_inst_shares"),
                    "reconciled_ok": rec_ok,
                    "published_at": pub,
                    "pub_date_source": pub_src,
                    "first_seen_at": fs_val,
                    "last_revised_at": rev_val,
                }

                payload_rows.append(
                    (
                        code,
                        rd,
                        it.get("inst_pct"),
                        it.get("indiv_pct"),
                        it.get("internal_pct"),
                        it.get("total_shares_yi"),
                        inst_inc,
                        it.get("wide_inst_shares"),
                        it.get("direct_inst_shares"),
                        rec_ok,
                        pub,
                        pub_src,
                        str(it.get("source") or "eastmoney_cyrjg"),
                        fs_val,
                        rev_val,
                        str(it.get("fetched_at") or now),
                    )
                )

            conn.executemany(
                """
                INSERT INTO etf_holder_structure (
                    code, report_date, inst_pct, indiv_pct, internal_pct, total_shares_yi,
                    inst_includes_internal, wide_inst_shares, direct_inst_shares, reconciled_ok,
                    published_at, pub_date_source, source, first_seen_at, last_revised_at, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, report_date) DO UPDATE SET
                    inst_pct = excluded.inst_pct,
                    indiv_pct = excluded.indiv_pct,
                    internal_pct = excluded.internal_pct,
                    total_shares_yi = excluded.total_shares_yi,
                    inst_includes_internal = excluded.inst_includes_internal,
                    wide_inst_shares = excluded.wide_inst_shares,
                    direct_inst_shares = excluded.direct_inst_shares,
                    reconciled_ok = excluded.reconciled_ok,
                    published_at = excluded.published_at,
                    pub_date_source = excluded.pub_date_source,
                    source = excluded.source,
                    first_seen_at = excluded.first_seen_at,
                    last_revised_at = excluded.last_revised_at,
                    fetched_at = excluded.fetched_at
                """,
                payload_rows,
            )
            self._append_revision_logs(conn, revisions)
        return len(items)

    def get_all_holder_structure(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM etf_holder_structure ORDER BY code ASC, report_date ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_latest_holder_structure(self) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT s.*
                FROM etf_holder_structure s
                INNER JOIN (
                    SELECT code, MAX(report_date) AS max_rd
                    FROM etf_holder_structure
                    GROUP BY code
                ) m ON s.code = m.code AND s.report_date = m.max_rd
                ORDER BY s.code ASC
                """
            ).fetchall()
            return {r["code"]: dict(r) for r in rows}

    def get_holder_structure_timeline(self) -> dict[str, list[dict[str, Any]]]:
        rows = self.get_all_holder_structure()
        by_code: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            item = dict(r)
            item["wide_inst_yi"] = (float(r["wide_inst_shares"]) / 1e8) if r.get("wide_inst_shares") is not None else None
            item["direct_inst_yi"] = (float(r["direct_inst_shares"]) / 1e8) if r.get("direct_inst_shares") is not None else None
            by_code.setdefault(r["code"], []).append(item)
        for lst in by_code.values():
            lst.sort(key=lambda x: (x["report_date"], x["published_at"]))
        return by_code

    # ---------- v4.0 ETF Inventory Daily ----------
    def get_latest_inventory_by_code(self) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT i.*
                FROM etf_inventory_daily i
                INNER JOIN (
                    SELECT code, MAX(trade_date) AS max_td
                    FROM etf_inventory_daily
                    GROUP BY code
                ) m ON i.code = m.code AND i.trade_date = m.max_td
                """
            ).fetchall()
            return {r["code"]: dict(r) for r in rows}

    def get_inventory_by_date(self, trade_date: str) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM etf_inventory_daily WHERE trade_date = ?",
                (trade_date,),
            ).fetchall()
            return {r["code"]: dict(r) for r in rows}

    def get_all_inventory(self, start_date: str | None = None, end_date: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM etf_inventory_daily WHERE 1=1"
        params: list[Any] = []
        if start_date:
            query += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            query += " AND trade_date <= ?"
            params.append(end_date)
        query += " ORDER BY trade_date ASC, code ASC"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    # ---------- Notifications Outbox & History ----------
    def claim_notification_channel(
        self,
        dedup_key: str,
        channel: str,
        trade_date: str,
        stage: str,
        title: str,
        body: str,
        stale_seconds: int = 300,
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
        stale_seconds: int = 300,
    ) -> int | None:
        """
        原子认领单通道发送权（跨进程+并发安全）：
        - 若该 (dedup_key, channel) 已 status='sent'，返回 None（绝不重复发）；
        - 若正在发送且未超过 stale_seconds，返回 None（防并发双发）；
        - 若尚未发送或上次 failed，认领并标记 status='sending'，允许重试！
        """
        with self.connect(immediate=True) as conn:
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
                "SELECT status, attempts FROM notification_outbox WHERE dedup_key = ? AND channel = ?",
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
                        trade_date,
                        stage,
                        title,
                        body,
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
                return len(chs) > 0
            except Exception:
                return False

    def record_notification(
        self, dedup_key: str, trade_date: str, stage: str, title: str, body: str, channels: list[str]
    ) -> None:
        if not channels:
            return
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO notifications_sent (
                    dedup_key, trade_date, stage, title, body, channels_json, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (dedup_key, trade_date, stage, title, body, json.dumps(channels, ensure_ascii=False), _now_str()),
            )

    def get_recent_notifications(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM notifications_sent ORDER BY sent_at DESC LIMIT ?", (limit,)
            ).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                try:
                    d["channels"] = json.loads(d.pop("channels_json") or "[]")
                except Exception:
                    d["channels"] = []
                # 附带失败/待重试通道状态
                failed_rows = conn.execute(
                    "SELECT channel, last_error, attempts FROM notification_outbox WHERE dedup_key = ? AND status = 'failed'",
                    (d["dedup_key"],),
                ).fetchall()
                d["failed_channels"] = [dict(fr) for fr in failed_rows]
                result.append(d)
            return result

    def start_sync_run(self, run_type: str, message: str = "") -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO sync_runs (run_type, started_at, status, message) VALUES (?, ?, 'running', ?)",
                (run_type, _now_str(), message),
            )
            return int(cur.lastrowid)

    def finish_sync_run(self, run_id: int, status: str, message: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE sync_runs SET finished_at = ?, status = ?, message = ? WHERE id = ?",
                (_now_str(), status, message, run_id),
            )

    def get_recent_sync_runs(self, limit: int = 15) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- B2 Snapshot Signatures & B3 Failed Outbox Scan ----------
    def get_holdings_raw_signatures(self) -> dict[tuple[str, str], str]:
        """按 (code, report_date) 返回规范内容哈希，供 B2 精准检测单基金补齐或同期修订."""
        rows = self.get_all_holdings_raw()
        grouped: dict[tuple[str, str], list[tuple[Any, ...]]] = {}
        for r in rows:
            key = (str(r["code"]), str(r["report_date"]))
            grouped.setdefault(key, []).append(
                (
                    int(r["holder_rank"]),
                    str(r.get("holder_name") or ""),
                    round(float(r["hold_shares"]), 2) if r.get("hold_shares") is not None else None,
                    round(float(r["hold_ratio"]), 4) if r.get("hold_ratio") is not None else None,
                    str(r.get("entity_tier") or ""),
                    str(r.get("published_at") or ""),
                )
            )
        sigs: dict[tuple[str, str], str] = {}
        for key, items in grouped.items():
            items.sort()
            raw = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            sigs[key] = hashlib.sha256(raw).hexdigest()
        return sigs

    def get_holder_structure_signatures(self) -> dict[tuple[str, str], str]:
        """按 (code, report_date) 返回 cyrjg 持有人结构规范内容哈希."""
        rows = self.get_all_holder_structure()
        sigs: dict[tuple[str, str], str] = {}
        for r in rows:
            key = (str(r["code"]), str(r["report_date"]))
            payload = (
                round(float(r["inst_pct"]), 4) if r.get("inst_pct") is not None else None,
                round(float(r["indiv_pct"]), 4) if r.get("indiv_pct") is not None else None,
                round(float(r["internal_pct"]), 4) if r.get("internal_pct") is not None else None,
                round(float(r["total_shares_yi"]), 4) if r.get("total_shares_yi") is not None else None,
                int(r.get("inst_includes_internal", -1)),
                round(float(r["wide_inst_shares"]), 2) if r.get("wide_inst_shares") is not None else None,
                round(float(r["direct_inst_shares"]), 2) if r.get("direct_inst_shares") is not None else None,
                int(r.get("reconciled_ok", -1)),
                str(r.get("published_at") or ""),
            )
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            sigs[key] = hashlib.sha256(raw).hexdigest()
        return sigs

    def get_failed_outbox_entries(self, stage: str, since_date: str) -> list[dict[str, Any]]:
        """查询近 window 内指定阶段（如 ANNOUNCEMENT）失败待重试的 Outbox 记录（B3）."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT dedup_key, channel, trade_date, stage, title, body, attempts, last_error
                FROM notification_outbox
                WHERE stage = ? AND status = 'failed' AND trade_date >= ?
                ORDER BY trade_date DESC, dedup_key ASC
                """,
                (stage, since_date),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Gross Flows (eastmoney_gmbd) ----------
    def upsert_gross_flows(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = _now_str()
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            existing_map: dict[tuple[str, str], dict[str, Any]] = {}
            for er in conn.execute(
                """
                SELECT code, report_date, period_creation_yi, period_redemption_yi,
                       end_shares_yi, published_at, first_seen_at, last_revised_at
                FROM etf_gross_flows
                """
            ).fetchall():
                existing_map[(er["code"], er["report_date"])] = dict(er)

            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            payload_rows: list[tuple[Any, ...]] = []
            for it in items:
                code = str(it["code"])
                rd = str(it["report_date"])
                stat_pub = _quarter_statutory_published_at(rd)
                fallback_pubs = {stat_pub, _statutory_published_at(rd)}
                raw_pub = str(it.get("published_at") or "").strip()
                pub = raw_pub or stat_pub
                exp_fs = str(it.get("first_seen_at") or "").strip() or None
                ex = existing_map.get((code, rd))
                if ex is not None:
                    ex_pub = str(ex.get("published_at") or "").strip()
                    # 零 Schema 改动保护：已有非兜底精确披露日不被法定截止日覆写（防 JJGG 限频降级刷伪修订并打断季末复核）
                    if ex_pub and ex_pub not in fallback_pubs and (not raw_pub or raw_pub in fallback_pubs):
                        pub = ex_pub
                if ex is None:
                    can_stamp = self._should_stamp_first_seen(conn, pub, now_iso, cutover)
                    fs_val = exp_fs or (now_iso if can_stamp else None)
                    rev_val = None
                else:
                    rec_key = f"{code}:{rd}"
                    row_revised = False
                    for fname, old_v, new_v in (
                        ("period_creation_yi", ex.get("period_creation_yi"), it.get("period_creation_yi")),
                        ("period_redemption_yi", ex.get("period_redemption_yi"), it.get("period_redemption_yi")),
                        ("end_shares_yi", ex.get("end_shares_yi"), it.get("end_shares_yi")),
                        ("published_at", ex.get("published_at"), pub),
                    ):
                        if (old_v is not None and new_v is None) or _vals_differ(old_v, new_v):
                            revisions.append(
                                (
                                    now_iso,
                                    "etf_gross_flows",
                                    rec_key,
                                    fname,
                                    _val_to_log_str(old_v),
                                    _val_to_log_str(new_v),
                                    "upsert_gross_flows",
                                )
                            )
                            row_revised = True
                    fs_val = ex.get("first_seen_at") if ex.get("first_seen_at") is not None else exp_fs
                    rev_val = now_iso if row_revised else ex.get("last_revised_at")

                existing_map[(code, rd)] = {
                    "code": code,
                    "report_date": rd,
                    "period_creation_yi": it.get("period_creation_yi"),
                    "period_redemption_yi": it.get("period_redemption_yi"),
                    "end_shares_yi": it.get("end_shares_yi"),
                    "published_at": pub,
                    "first_seen_at": fs_val,
                    "last_revised_at": rev_val,
                }

                payload_rows.append(
                    (
                        code,
                        rd,
                        it.get("period_creation_yi"),
                        it.get("period_redemption_yi"),
                        it.get("end_shares_yi"),
                        it.get("end_nav_yi"),
                        it.get("nav_chg_pct"),
                        it.get("offset_ratio"),
                        int(it.get("reconciled_ok", -1)),
                        pub,
                        str(it.get("source") or "eastmoney_gmbd"),
                        fs_val,
                        rev_val,
                        now,
                    )
                )

            conn.executemany(
                """
                INSERT INTO etf_gross_flows (
                    code, report_date, period_creation_yi, period_redemption_yi,
                    end_shares_yi, end_nav_yi, nav_chg_pct, offset_ratio,
                    reconciled_ok, published_at, source, first_seen_at, last_revised_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, report_date) DO UPDATE SET
                    period_creation_yi = excluded.period_creation_yi,
                    period_redemption_yi = excluded.period_redemption_yi,
                    end_shares_yi = excluded.end_shares_yi,
                    end_nav_yi = excluded.end_nav_yi,
                    nav_chg_pct = excluded.nav_chg_pct,
                    offset_ratio = excluded.offset_ratio,
                    reconciled_ok = excluded.reconciled_ok,
                    published_at = excluded.published_at,
                    source = excluded.source,
                    first_seen_at = excluded.first_seen_at,
                    last_revised_at = excluded.last_revised_at,
                    updated_at = excluded.updated_at
                """,
                payload_rows,
            )
            self._append_revision_logs(conn, revisions)
        return len(items)

    def get_latest_gross_flows_by_code(self) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT g.*
                FROM etf_gross_flows g
                INNER JOIN (
                    SELECT code, MAX(report_date) AS max_rd
                    FROM etf_gross_flows
                    WHERE period_creation_yi IS NOT NULL AND period_redemption_yi IS NOT NULL
                    GROUP BY code
                ) m ON g.code = m.code AND g.report_date = m.max_rd
                """
            ).fetchall()
            return {r["code"]: dict(r) for r in rows}

    def get_all_gross_flows(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM etf_gross_flows ORDER BY code ASC, report_date ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Control ETF Daily (Curated Peer Pool) ----------
    def upsert_control_etf_daily(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = _now_str()
        dates_in = [str(r["trade_date"])[:10] for r in rows if r.get("trade_date")]
        if not dates_in:
            return 0
        min_d, max_d = min(dates_in), max(dates_in)
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            existing_map: dict[tuple[str, str], dict[str, Any]] = {}
            for er in conn.execute(
                """
                SELECT trade_date, code, nav, fhsp, total_shares, share_source, first_seen_at, last_revised_at
                FROM control_etf_daily
                WHERE trade_date >= ? AND trade_date <= ?
                """,
                (min_d, max_d),
            ).fetchall():
                existing_map[(er["trade_date"], er["code"])] = dict(er)

            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            payload_rows: list[tuple[Any, ...]] = []
            for r in rows:
                td = str(r["trade_date"])[:10]
                code = str(r["code"])
                ex = existing_map.get((td, code))
                share_source = resolve_share_source(ex or {}, r)
                inc_fhsp = r.get("fhsp") if "fhsp" in r else None
                eff_fhsp = _merge_fhsp_value(ex.get("fhsp") if ex else None, inc_fhsp)
                exp_fs = str(r.get("first_seen_at") or "").strip() or None
                can_stamp = self._should_stamp_first_seen(conn, td, now_iso, cutover)
                if ex is None:
                    fs_val = exp_fs or (now_iso if can_stamp else None)
                    rev_val = None
                else:
                    rec_key = f"{td}:{code}"
                    row_revised = False
                    for fname, old_v, new_v in (
                        ("nav", ex.get("nav"), r.get("nav")),
                        ("total_shares", ex.get("total_shares"), r.get("total_shares")),
                        ("share_source", ex.get("share_source"), share_source),
                        ("fhsp", ex.get("fhsp"), eff_fhsp),
                    ):
                        differ = _fhsp_differs(old_v, new_v) if fname == "fhsp" else _vals_differ(old_v, new_v)
                        if new_v is not None and differ:
                            revisions.append(
                                (
                                    now_iso,
                                    "control_etf_daily",
                                    rec_key,
                                    fname,
                                    _val_to_log_str(old_v),
                                    _val_to_log_str(new_v),
                                    "upsert_control_etf_daily",
                                )
                            )
                            row_revised = True
                    fs_val = ex.get("first_seen_at") if ex.get("first_seen_at") is not None else exp_fs
                    rev_val = now_iso if row_revised else ex.get("last_revised_at")

                existing_map[(td, code)] = {
                    "trade_date": td,
                    "code": code,
                    "nav": r.get("nav") if r.get("nav") is not None else (ex.get("nav") if ex else None),
                    "total_shares": r.get("total_shares") if r.get("total_shares") is not None else (ex.get("total_shares") if ex else None),
                    "share_source": share_source,
                    "fhsp": eff_fhsp if eff_fhsp is not None else (ex.get("fhsp") if ex else None),
                    "first_seen_at": fs_val,
                    "last_revised_at": rev_val,
                }

                payload_rows.append(
                    (
                        td,
                        code,
                        r.get("name"),
                        r.get("exchange"),
                        r.get("group_id"),
                        r.get("exact_index"),
                        r.get("nav"),
                        r.get("acc_nav"),
                        r.get("nav_pct_chg"),
                        eff_fhsp,
                        r.get("total_shares"),
                        r.get("share_delta"),
                        r.get("net_flow_yi"),
                        r.get("flow_status", ""),
                        r.get("split_factor", 1.0),
                        share_source,
                        fs_val,
                        rev_val,
                        now,
                    )
                )

            conn.executemany(
                """
                INSERT INTO control_etf_daily (
                    trade_date, code, name, exchange, group_id, exact_index,
                    nav, acc_nav, nav_pct_chg, fhsp, total_shares,
                    share_delta, net_flow_yi, flow_status, split_factor, share_source,
                    first_seen_at, last_revised_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, code) DO UPDATE SET
                    name = COALESCE(excluded.name, control_etf_daily.name),
                    exchange = COALESCE(excluded.exchange, control_etf_daily.exchange),
                    group_id = COALESCE(excluded.group_id, control_etf_daily.group_id),
                    exact_index = COALESCE(excluded.exact_index, control_etf_daily.exact_index),
                    nav = COALESCE(excluded.nav, control_etf_daily.nav),
                    acc_nav = COALESCE(excluded.acc_nav, control_etf_daily.acc_nav),
                    nav_pct_chg = COALESCE(excluded.nav_pct_chg, control_etf_daily.nav_pct_chg),
                    fhsp = COALESCE(excluded.fhsp, control_etf_daily.fhsp),
                    total_shares = COALESCE(excluded.total_shares, control_etf_daily.total_shares),
                    share_source = COALESCE(excluded.share_source, control_etf_daily.share_source),
                    first_seen_at = excluded.first_seen_at,
                    last_revised_at = excluded.last_revised_at,
                    updated_at = excluded.updated_at
                """,
                payload_rows,
            )
            self._append_revision_logs(conn, revisions)
        return len(rows)

    def patch_control_etf_nav(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = _now_str()
        dates_in = [str(r["trade_date"])[:10] for r in rows if r.get("trade_date")]
        if not dates_in:
            return 0
        min_d, max_d = min(dates_in), max(dates_in)
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            existing_map: dict[tuple[str, str], dict[str, Any]] = {}
            for er in conn.execute(
                """
                SELECT trade_date, code, nav, fhsp, last_revised_at
                FROM control_etf_daily
                WHERE trade_date >= ? AND trade_date <= ?
                """,
                (min_d, max_d),
            ).fetchall():
                existing_map[(er["trade_date"], er["code"])] = dict(er)

            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            updates: list[tuple[Any, ...]] = []
            for r in rows:
                td = str(r["trade_date"])[:10]
                code = str(r["code"])
                ex = existing_map.get((td, code))
                if ex is None:
                    continue
                inc_fhsp = r.get("fhsp") if "fhsp" in r else None
                eff_fhsp = _merge_fhsp_value(ex.get("fhsp"), inc_fhsp)
                rec_key = f"{td}:{code}"
                row_revised = False
                for fname, old_v, new_v in (
                    ("nav", ex.get("nav"), r.get("nav")),
                    ("fhsp", ex.get("fhsp"), eff_fhsp),
                ):
                    differ = _fhsp_differs(old_v, new_v) if fname == "fhsp" else _vals_differ(old_v, new_v)
                    if new_v is not None and differ:
                        revisions.append(
                            (
                                now_iso,
                                "control_etf_daily",
                                rec_key,
                                fname,
                                _val_to_log_str(old_v),
                                _val_to_log_str(new_v),
                                "patch_control_etf_nav",
                            )
                        )
                        row_revised = True
                rev_val = now_iso if row_revised else ex.get("last_revised_at")
                if r.get("nav") is not None:
                    ex["nav"] = r.get("nav")
                if eff_fhsp is not None:
                    ex["fhsp"] = eff_fhsp
                ex["last_revised_at"] = rev_val
                updates.append(
                    (
                        r.get("nav"),
                        r.get("acc_nav"),
                        r.get("nav_pct_chg"),
                        eff_fhsp,
                        rev_val,
                        now,
                        td,
                        code,
                    )
                )
            if not updates:
                return 0
            cur = conn.executemany(
                """
                UPDATE control_etf_daily SET
                    nav = COALESCE(?, nav),
                    acc_nav = COALESCE(?, acc_nav),
                    nav_pct_chg = COALESCE(?, nav_pct_chg),
                    fhsp = COALESCE(?, fhsp),
                    last_revised_at = ?,
                    updated_at = ?
                WHERE trade_date = ? AND code = ?
                """,
                updates,
            )
            self._append_revision_logs(conn, revisions)
            return int(cur.rowcount or 0)

    def get_all_control_etf_daily(
        self, start_date: str | None = None, end_date: str | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM control_etf_daily WHERE 1=1"
        params: list[Any] = []
        if start_date:
            query += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            query += " AND trade_date <= ?"
            params.append(end_date)
        query += " ORDER BY trade_date ASC, code ASC"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    # ---------- Auxiliary Events (JJGG Halt/Split, Exact Pub Dates, Feeder Quarterly, Out-of-Pool Radar) ----------
    def upsert_aux_events(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = _now_str()
        ev_ids = [str(it["event_id"]) for it in items if it.get("event_id")]
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            cutover = self._get_provenance_cutover_in_conn(conn)
            existing_map: dict[str, dict[str, Any]] = {}
            if ev_ids:
                # SQLite IN 子句分批查询避免超过参数上限
                for idx in range(0, len(ev_ids), 500):
                    chunk = ev_ids[idx : idx + 500]
                    ph = ",".join("?" for _ in chunk)
                    for er in conn.execute(
                        f"SELECT event_id, event_date, published_at, payload_json, first_seen_at, last_revised_at FROM etf_aux_events WHERE event_id IN ({ph})",
                        chunk,
                    ).fetchall():
                        existing_map[er["event_id"]] = dict(er)

            revisions: list[tuple[str, str, str, str, str | None, str | None, str]] = []
            payload_rows: list[tuple[Any, ...]] = []
            for it in items:
                eid = str(it["event_id"])
                ed = str(it["event_date"])
                pub = str(it.get("published_at") or ed)
                p_json = (
                    it["payload_json"]
                    if isinstance(it.get("payload_json"), str)
                    else json.dumps(it.get("payload") or {}, ensure_ascii=False)
                )
                exp_fs = str(it.get("first_seen_at") or "").strip() or None
                ex = existing_map.get(eid)
                if ex is None:
                    can_stamp = self._should_stamp_first_seen(conn, pub, now_iso, cutover)
                    fs_val = exp_fs or (now_iso if can_stamp else None)
                    rev_val = None
                else:
                    row_revised = False
                    for fname, old_v, new_v in (
                        ("event_date", ex.get("event_date"), ed),
                        ("published_at", ex.get("published_at"), pub),
                        ("payload_json", ex.get("payload_json"), p_json),
                    ):
                        if _vals_differ(old_v, new_v):
                            revisions.append(
                                (
                                    now_iso,
                                    "etf_aux_events",
                                    eid,
                                    fname,
                                    _val_to_log_str(old_v),
                                    _val_to_log_str(new_v),
                                    "upsert_aux_events",
                                )
                            )
                            row_revised = True
                    fs_val = ex.get("first_seen_at") if ex.get("first_seen_at") is not None else exp_fs
                    rev_val = now_iso if row_revised else ex.get("last_revised_at")

                existing_map[eid] = {
                    "event_id": eid,
                    "event_date": ed,
                    "published_at": pub,
                    "payload_json": p_json,
                    "first_seen_at": fs_val,
                    "last_revised_at": rev_val,
                }

                payload_rows.append(
                    (
                        eid,
                        str(it["event_type"]),
                        str(it.get("code") or ""),
                        ed,
                        pub,
                        str(it.get("title") or ""),
                        p_json,
                        str(it.get("source") or ""),
                        fs_val,
                        rev_val,
                        now,
                    )
                )

            conn.executemany(
                """
                INSERT INTO etf_aux_events (
                    event_id, event_type, code, event_date, published_at,
                    title, payload_json, source, first_seen_at, last_revised_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    event_type = excluded.event_type,
                    code = excluded.code,
                    event_date = excluded.event_date,
                    published_at = excluded.published_at,
                    title = excluded.title,
                    payload_json = excluded.payload_json,
                    source = excluded.source,
                    first_seen_at = excluded.first_seen_at,
                    last_revised_at = excluded.last_revised_at,
                    updated_at = excluded.updated_at
                """,
                payload_rows,
            )
            self._append_revision_logs(conn, revisions)
        return len(items)

    def get_aux_events(
        self,
        event_type: str,
        *,
        code: str | None = None,
        since_date: str | None = None,
        until_date: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM etf_aux_events WHERE event_type = ?"
        params: list[Any] = [event_type]
        if code:
            query += " AND code = ?"
            params.append(code)
        if since_date:
            query += " AND event_date >= ?"
            params.append(since_date)
        if until_date:
            query += " AND event_date <= ?"
            params.append(until_date)
        query += " ORDER BY event_date DESC, event_id ASC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                raw_p = d.pop("payload_json", "{}")
                try:
                    d["payload"] = json.loads(raw_p) if raw_p else {}
                except Exception:
                    d["payload"] = {}
                out.append(d)
            return out

    # ---------- v4.6.1 Append-Only Shadow Evidence Ledger (Zero Feedback, Freeze-Once, Immutability Triggered) ----------
    def append_shadow_ledger_entries(
        self, entries: list[dict[str, Any]], *, lease_owner_id: str | None = None
    ) -> int:
        """
        严格只追加（INSERT OR IGNORE）影子观察台账（配合 SQLite BEFORE UPDATE / BEFORE DELETE 触发器）：
          - 主键 (trade_date, module_name, code_hash, param_hash, record_kind) 命中已定格记录时直接忽略，永不覆写；
          - 支持 historical_replay / prospective_frozen / late_arrival / revision_audit / prospective_audit 分类分账；
          - 返回本次新写入的定格/审计条数。
        """
        if not entries:
            return 0
        inserted = 0
        with self.connect(immediate=True) as conn:
            now_iso = _now_bj_iso()
            self._require_sync_lease(conn, lease_owner_id)
            cutover = self._get_provenance_cutover_in_conn(conn)
            for e in entries:
                payload_obj = e.get("payload") if isinstance(e.get("payload"), dict) else {}
                payload_val = e.get("payload_json")
                if not isinstance(payload_val, str):
                    payload_val = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))
                rec_kind = str(e.get("record_kind") or "prospective_frozen")
                if rec_kind in ("prospective_frozen", "late_arrival") and str(e["trade_date"]) < cutover:
                    rec_kind = "historical_replay"
                if rec_kind in ("prospective_frozen", "late_arrival", "historical_replay", "prospective_audit"):
                    # 前置查询和实际插入之间可能有其它进程或新版代码完成定格。
                    # 实际写锁内重核，允许后到资料补充 audit，禁止第二个权威结论。
                    frozen = conn.execute(
                        """SELECT 1 FROM shadow_evidence_ledger
                           WHERE trade_date = ? AND module_name = ?
                             AND record_kind IN ('prospective_frozen', 'late_arrival', 'historical_replay')
                           LIMIT 1""",
                        (str(e["trade_date"]), str(e["module_name"])),
                    ).fetchone()
                    if frozen is not None:
                        continue
                rec_at = str(e.get("recorded_at") or now_iso)
                comp_at = str(e.get("computed_at") or rec_at)
                pub_at = str(e.get("published_at") or rec_at)
                proof = e.get("timestamps_proven")
                if proof is None:
                    proof = payload_obj.get("timestamps_proven")
                ts_proven = int(proof is True or (type(proof) is int and proof == 1))
                if rec_kind in ("prospective_frozen", "late_arrival"):
                    _validate_frozen_observation(e, rec_kind, ts_proven, rec_at, comp_at, pub_at)
                elif rec_kind == "historical_replay" and str(e["trade_date"]) >= cutover:
                    raise ValueError("前瞻日期不能按历史回放占用定格位置")
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO shadow_evidence_ledger (
                        trade_date, module_name, code_hash, param_hash, record_kind,
                        data_ready_at, earliest_next_close, computed_at, recorded_at, published_at,
                        timestamps_proven, state, side, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(e["trade_date"]),
                        str(e["module_name"]),
                        str(e["code_hash"]),
                        str(e["param_hash"]),
                        rec_kind,
                        e.get("data_ready_at"),
                        str(e["earliest_next_close"]),
                        comp_at,
                        rec_at,
                        pub_at,
                        ts_proven,
                        str(e["state"]),
                        e.get("side"),
                        payload_val,
                    ),
                )
                if cur.rowcount and cur.rowcount > 0:
                    inserted += int(cur.rowcount)
        return inserted

    def get_shadow_ledger_entries(
        self,
        *,
        module_name: str | None = None,
        record_kind: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = 200,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM shadow_evidence_ledger WHERE 1=1"
        params: list[Any] = []
        if module_name:
            query += " AND module_name = ?"
            params.append(module_name)
        if record_kind:
            query += " AND record_kind = ?"
            params.append(record_kind)
        if start_date:
            query += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            query += " AND trade_date <= ?"
            params.append(end_date)
        query += " ORDER BY trade_date DESC, recorded_at ASC, rowid ASC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["timestamps_proven"] = bool(d.get("timestamps_proven"))
                raw_p = d.pop("payload_json", "{}")
                try:
                    d["payload"] = json.loads(raw_p) if raw_p else {}
                except Exception:
                    d["payload"] = {}
                out.append(d)
            return out

    def get_shadow_ledger_summary(self) -> dict[str, Any]:
        """汇总影子台账各 record_kind 与 module_name 计数（供 /api/shadow-ledger 审计）."""
        with self.connect() as conn:
            by_kind = {
                str(r["record_kind"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT record_kind, COUNT(*) AS cnt FROM shadow_evidence_ledger GROUP BY record_kind"
                ).fetchall()
            }
            by_module = {
                str(r["module_name"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT module_name, COUNT(*) AS cnt FROM shadow_evidence_ledger GROUP BY module_name"
                ).fetchall()
            }
            total = sum(by_kind.values())
        return {
            "total": total,
            "counts_by_kind": by_kind,
            "counts_by_module": by_module,
        }

    def get_recent_split_events(self, since_date: str) -> list[dict[str, Any]]:
        """返回 since_date 及之后的拆合份日线记录（供定期维护提醒检测未登记的非整数折算）."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT code, trade_date, split_factor, flow_status
                FROM etf_daily
                WHERE trade_date >= ?
                  AND flow_status IN ('split', 'split_adjusted')
                  AND split_factor IS NOT NULL
                ORDER BY trade_date DESC, code ASC
                """,
                (since_date,),
            ).fetchall()
            return [dict(r) for r in rows]
