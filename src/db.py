"""SQLite 本地数据库层（WAL 模式，线程与跨进程安全，支持原子发布、通知 Outbox 与独立批注表）."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from src.config import DB_PATH, DEFAULT_SETTINGS


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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

            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _statutory_published_at(report_date: str) -> str:
    """若数据源未提供实际披露日，按基金信息披露法定最晚日期推算有效可用日，避免历史前视偏差."""
    if not report_date or len(report_date) < 10:
        return report_date or ""
    year = int(report_date[:4])
    mmdd = report_date[5:10]
    if mmdd == "12-31":
        # 年报法定披露截止次年 3 月 31 日
        return f"{year + 1}-03-31"
    if mmdd == "06-30":
        # 半年报法定披露截止当年 8 月 31 日
        return f"{year}-08-31"
    return report_date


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
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=30000;")
        try:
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

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, col: str, col_def: str) -> None:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS etf_daily (
                    trade_date TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT,
                    exchange TEXT,
                    group_id TEXT,
                    open REAL,
                    high REAL,
                    low REAL,
                    close REAL,
                    pct_chg REAL,
                    volume REAL,
                    amount REAL,
                    amount_is_estimated INTEGER DEFAULT 0,
                    nav REAL,
                    acc_nav REAL,
                    nav_pct_chg REAL,
                    fhsp TEXT DEFAULT '',
                    total_shares REAL,
                    share_delta REAL,
                    net_flow_yi REAL,
                    flow_status TEXT DEFAULT '',
                    split_factor REAL DEFAULT 1.0,
                    eff_ratio REAL,
                    amount_ma20 REAL,
                    amount_ratio REAL,
                    tail_amount REAL,
                    tail_share REAL,
                    tail_ma5 REAL,
                    tail_ratio REAL,
                    share_source TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (trade_date, code)
                );

                CREATE INDEX IF NOT EXISTS idx_etf_daily_date ON etf_daily(trade_date);
                CREATE INDEX IF NOT EXISTS idx_etf_daily_code_date ON etf_daily(code, trade_date);

                CREATE TABLE IF NOT EXISTS benchmark_daily (
                    trade_date TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT,
                    close REAL,
                    pct_chg REAL,
                    amount REAL,
                    updated_at TEXT,
                    PRIMARY KEY (trade_date, code)
                );

                CREATE INDEX IF NOT EXISTS idx_benchmark_date ON benchmark_daily(trade_date);

                CREATE TABLE IF NOT EXISTS daily_logs (
                    trade_date TEXT PRIMARY KEY,
                    data_stage TEXT NOT NULL,
                    sh_shares_ready INTEGER DEFAULT 0,
                    sz_shares_ready INTEGER DEFAULT 0,
                    sh_index_close REAL,
                    sh_index_pct REAL,
                    hs300_close REAL,
                    hs300_pct REAL,
                    zz1000_pct REAL,
                    cyb_pct REAL,
                    total_net_flow_yi REAL,
                    gross_inflow_yi REAL,
                    gross_outflow_yi REAL,
                    nt_est_low_yi REAL,
                    nt_est_mid_yi REAL,
                    nt_est_high_yi REAL,
                    nt_confidence REAL,
                    verdict_code TEXT,
                    verdict_label TEXT,
                    rotation_desc TEXT,
                    lamps_json TEXT,
                    group_flows_json TEXT,
                    top_movers_json TEXT,
                    scale_json TEXT DEFAULT '{}',
                    meta_json TEXT DEFAULT '{}',
                    auto_summary TEXT,
                    user_note TEXT DEFAULT '',
                    user_tags TEXT DEFAULT '',
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS user_notes (
                    trade_date TEXT PRIMARY KEY,
                    user_note TEXT DEFAULT '',
                    user_tags TEXT DEFAULT '',
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS announcements (
                    ann_id TEXT PRIMARY KEY,
                    publish_date TEXT,
                    title TEXT,
                    org_name TEXT,
                    matched_keyword TEXT,
                    event_category TEXT DEFAULT '主体股权事件',
                    url TEXT,
                    notified INTEGER DEFAULT 0,
                    created_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_ann_date ON announcements(publish_date DESC);

                CREATE TABLE IF NOT EXISTS etf_holdings (
                    code TEXT NOT NULL,
                    etf_name TEXT,
                    report_date TEXT NOT NULL,
                    published_at TEXT DEFAULT '',
                    holder_name TEXT NOT NULL,
                    entity_label TEXT,
                    entity_category TEXT,
                    hold_shares REAL,
                    hold_ratio REAL,
                    est_value_yi REAL,
                    updated_at TEXT,
                    PRIMARY KEY (code, report_date, holder_name)
                );

                CREATE TABLE IF NOT EXISTS etf_holdings_raw (
                    code TEXT NOT NULL,
                    etf_name TEXT,
                    report_date TEXT NOT NULL,
                    holder_rank INTEGER NOT NULL,
                    holder_name TEXT NOT NULL,
                    holder_type TEXT DEFAULT '',
                    hold_shares REAL,
                    hold_ratio REAL,
                    entity_tier TEXT DEFAULT '',
                    entity_label TEXT DEFAULT '',
                    published_at TEXT NOT NULL,
                    source TEXT DEFAULT 'eastmoney_top10',
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (code, report_date, holder_rank)
                );

                CREATE INDEX IF NOT EXISTS idx_hr_code_rd ON etf_holdings_raw(code, report_date);

                CREATE TABLE IF NOT EXISTS etf_holder_structure (
                    code TEXT NOT NULL,
                    report_date TEXT NOT NULL,
                    inst_pct REAL,
                    indiv_pct REAL,
                    internal_pct REAL,
                    total_shares_yi REAL,
                    inst_includes_internal INTEGER DEFAULT -1,
                    wide_inst_shares REAL,
                    direct_inst_shares REAL,
                    reconciled_ok INTEGER DEFAULT 1,
                    published_at TEXT NOT NULL,
                    source TEXT DEFAULT 'eastmoney_cyrjg',
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (code, report_date)
                );

                CREATE TABLE IF NOT EXISTS etf_inventory_daily (
                    trade_date TEXT NOT NULL,
                    code TEXT NOT NULL,
                    anchor_status TEXT NOT NULL,
                    anchor_report_date TEXT,
                    w_prior REAL,
                    h_est_yi REAL,
                    h_low_yi REAL,
                    h_high_yi REAL,
                    inventory_revision_yi REAL DEFAULT 0.0,
                    nt_dH_yi REAL,
                    nt_dF_yi REAL,
                    nt_dF_low_yi REAL,
                    nt_dF_high_yi REAL,
                    m4_dF_yi REAL,
                    ctl_residual_pct REAL,
                    PRIMARY KEY (trade_date, code)
                );

                CREATE INDEX IF NOT EXISTS idx_inv_code_date ON etf_inventory_daily(code, trade_date);

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS notifications_sent (
                    dedup_key TEXT PRIMARY KEY,
                    trade_date TEXT,
                    stage TEXT,
                    title TEXT,
                    body TEXT,
                    channels_json TEXT,
                    sent_at TEXT
                );

                CREATE TABLE IF NOT EXISTS notification_outbox (
                    dedup_key TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    trade_date TEXT,
                    stage TEXT,
                    title TEXT,
                    body TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT DEFAULT '',
                    claimed_at TEXT,
                    sent_at TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (dedup_key, channel)
                );

                CREATE TABLE IF NOT EXISTS sync_leases (
                    lease_name TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    owner_pid INTEGER NOT NULL,
                    acquired_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_type TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    status TEXT,
                    message TEXT
                );

                CREATE TABLE IF NOT EXISTS etf_gross_flows (
                    code TEXT NOT NULL,
                    report_date TEXT NOT NULL,
                    period_creation_yi REAL,
                    period_redemption_yi REAL,
                    end_shares_yi REAL,
                    end_nav_yi REAL,
                    nav_chg_pct REAL,
                    offset_ratio REAL,
                    reconciled_ok INTEGER DEFAULT -1,
                    published_at TEXT NOT NULL,
                    source TEXT DEFAULT 'eastmoney_gmbd',
                    updated_at TEXT,
                    PRIMARY KEY (code, report_date)
                );

                CREATE TABLE IF NOT EXISTS control_etf_daily (
                    trade_date TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT,
                    exchange TEXT,
                    group_id TEXT,
                    exact_index TEXT,
                    nav REAL,
                    acc_nav REAL,
                    nav_pct_chg REAL,
                    fhsp TEXT DEFAULT '',
                    total_shares REAL,
                    share_delta REAL,
                    net_flow_yi REAL,
                    flow_status TEXT DEFAULT '',
                    split_factor REAL DEFAULT 1.0,
                    share_source TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (trade_date, code)
                );
                CREATE INDEX IF NOT EXISTS idx_ctl_date ON control_etf_daily(trade_date);
                CREATE INDEX IF NOT EXISTS idx_ctl_code_date ON control_etf_daily(code, trade_date);

                CREATE TABLE IF NOT EXISTS etf_aux_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    code TEXT DEFAULT '',
                    event_date TEXT NOT NULL,
                    published_at TEXT NOT NULL,
                    title TEXT DEFAULT '',
                    payload_json TEXT DEFAULT '{}',
                    source TEXT DEFAULT '',
                    updated_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_aux_type_date ON etf_aux_events(event_type, event_date);
                CREATE INDEX IF NOT EXISTS idx_aux_code_type ON etf_aux_events(code, event_type);
                """
            )
            # 幂等迁移：平滑升级旧库字段，零数据丢失
            self._ensure_column(conn, "etf_daily", "amount_is_estimated", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "etf_daily", "flow_status", "TEXT DEFAULT ''")
            self._ensure_column(conn, "etf_daily", "tail_ma5", "REAL")
            self._ensure_column(conn, "etf_daily", "acc_nav", "REAL")
            self._ensure_column(conn, "etf_daily", "nav_pct_chg", "REAL")
            self._ensure_column(conn, "etf_daily", "fhsp", "TEXT DEFAULT ''")
            self._ensure_column(conn, "etf_daily", "split_factor", "REAL DEFAULT 1.0")
            self._ensure_column(conn, "etf_daily", "eff_ratio", "REAL")
            self._ensure_column(conn, "daily_logs", "scale_json", "TEXT DEFAULT '{}'")
            self._ensure_column(conn, "daily_logs", "meta_json", "TEXT DEFAULT '{}'")
            self._ensure_column(conn, "announcements", "event_category", "TEXT DEFAULT '主体股权事件'")
            self._ensure_column(conn, "announcements", "source", "TEXT DEFAULT 'cninfo'")
            self._ensure_column(conn, "announcements", "asset_scope", "TEXT DEFAULT ''")
            self._ensure_column(conn, "announcements", "action", "TEXT DEFAULT ''")
            self._ensure_column(conn, "announcements", "stage", "TEXT DEFAULT ''")
            self._ensure_column(conn, "announcements", "target_indices_json", "TEXT DEFAULT '[]'")
            self._ensure_column(conn, "announcements", "is_executed_etf", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "etf_holdings", "published_at", "TEXT DEFAULT ''")
            self._ensure_column(conn, "etf_holdings_raw", "pub_date_source", "TEXT DEFAULT 'statutory_fallback'")
            self._ensure_column(conn, "etf_holder_structure", "pub_date_source", "TEXT DEFAULT 'statutory_fallback'")

            # v4.0 首次升级一次性检查：旧库若仍为旧默认值 backfill_days == 250，则一次性升为 1250（后续完全尊重用户手动调整）
            mig_row = conn.execute(
                "SELECT value_json FROM app_settings WHERE key = '_v4_backfill_migrated'"
            ).fetchone()
            if mig_row is None:
                bf_row = conn.execute(
                    "SELECT value_json FROM app_settings WHERE key = 'backfill_days'"
                ).fetchone()
                now_s = _now_str()
                if bf_row is not None:
                    try:
                        old_bf = json.loads(bf_row["value_json"])
                        if old_bf == 250:
                            conn.execute(
                                "UPDATE app_settings SET value_json = ?, updated_at = ? WHERE key = 'backfill_days'",
                                (json.dumps(1250), now_s),
                            )
                    except Exception:
                        pass
                conn.execute(
                    "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('_v4_backfill_migrated', 'true', ?)",
                    (now_s,),
                )

            # 把旧库 daily_logs 中已有的个人批注/标签同步迁移到独立 user_notes 表
            conn.execute(
                """
                INSERT OR IGNORE INTO user_notes (trade_date, user_note, user_tags, updated_at)
                SELECT trade_date, COALESCE(user_note, ''), COALESCE(user_tags, ''), COALESCE(updated_at, ?)
                FROM daily_logs
                WHERE TRIM(COALESCE(user_note, '')) != '' OR TRIM(COALESCE(user_tags, '')) != ''
                """,
                (_now_str(),),
            )

            # 把旧库 notifications_sent 中已成功送达的记录幂等迁移至 notification_outbox，防止升级后重复弹窗
            sent_rows = conn.execute(
                "SELECT dedup_key, trade_date, stage, title, body, channels_json, sent_at FROM notifications_sent"
            ).fetchall()
            valid_channels = {"win_toast", "feishu", "wecom", "personal_wechat", "custom_webhook"}
            for sr in sent_rows:
                try:
                    chs = json.loads(sr["channels_json"] or "[]")
                except Exception:
                    chs = []
                if not isinstance(chs, list):
                    continue
                for ch in chs:
                    if ch in valid_channels:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO notification_outbox (
                                dedup_key, channel, trade_date, stage, title, body,
                                status, attempts, last_error, claimed_at, sent_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'sent', 1, '', ?, ?, ?)
                            """,
                            (
                                sr["dedup_key"],
                                ch,
                                sr["trade_date"] or "",
                                sr["stage"] or "",
                                sr["title"] or "",
                                sr["body"] or "",
                                sr["sent_at"] or _now_str(),
                                sr["sent_at"] or _now_str(),
                                sr["sent_at"] or _now_str(),
                            ),
                        )

    # ---------- Cross-process Sync Leases ----------
    def acquire_sync_lease(
        self, owner_id: str, ttl_seconds: int = 900, lease_name: str = "main_sync"
    ) -> bool:
        """基于 SQLite BEGIN IMMEDIATE 的跨进程+多实例同步互斥租约."""
        now_dt = datetime.now()
        now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        exp_s = (now_dt + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%d %H:%M:%S")
        pid = os.getpid()
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT owner_id, owner_pid, expires_at FROM sync_leases WHERE lease_name = ?",
                (lease_name,),
            ).fetchone()
            if row is not None:
                existing_owner = row["owner_id"]
                existing_pid = int(row["owner_pid"] or 0)
                exp_dt = _parse_dt(row["expires_at"])
                not_expired = exp_dt is not None and exp_dt > now_dt
                if existing_owner != owner_id and not_expired and _is_pid_alive(existing_pid):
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

    def release_sync_lease(self, owner_id: str, lease_name: str = "main_sync") -> None:
        with self.connect(immediate=True) as conn:
            conn.execute(
                "DELETE FROM sync_leases WHERE lease_name = ? AND owner_id = ?",
                (lease_name, owner_id),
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
                row["owner_id"] != owner_id
                and exp_dt is not None
                and exp_dt > now_dt
                and _is_pid_alive(int(row["owner_pid"] or 0))
            )

    def mark_stale_sync_runs_interrupted(self) -> int:
        with self.connect() as conn:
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
        settings = dict(DEFAULT_SETTINGS)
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

    # ---------- Benchmark & ETF Daily ----------
    def upsert_benchmark_rows(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        now = _now_str()
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO benchmark_daily (trade_date, code, name, close, pct_chg, amount, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, code) DO UPDATE SET
                    name = COALESCE(excluded.name, benchmark_daily.name),
                    close = COALESCE(excluded.close, benchmark_daily.close),
                    pct_chg = COALESCE(excluded.pct_chg, benchmark_daily.pct_chg),
                    amount = COALESCE(excluded.amount, benchmark_daily.amount),
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        r["trade_date"],
                        r["code"],
                        r.get("name"),
                        r.get("close"),
                        r.get("pct_chg"),
                        r.get("amount"),
                        now,
                    )
                    for r in rows
                ],
            )
        self.fill_missing_benchmark_pct_chg()

    def fill_missing_benchmark_pct_chg(self) -> None:
        """为 pct_chg 为 NULL 的基准指数首日行按库内前一日收盘价自动补算涨跌幅."""
        with self.connect() as conn:
            codes = [r["code"] for r in conn.execute("SELECT DISTINCT code FROM benchmark_daily").fetchall()]
            updates: list[tuple[float, str, str]] = []
            for code in codes:
                series = conn.execute(
                    "SELECT trade_date, close, pct_chg FROM benchmark_daily WHERE code = ? ORDER BY trade_date ASC",
                    (code,),
                ).fetchall()
                prev_close: float | None = None
                for row in series:
                    c = row["close"]
                    if row["pct_chg"] is None and prev_close and prev_close > 0 and c is not None:
                        pct = round((float(c) - prev_close) / prev_close * 100.0, 3)
                        updates.append((pct, row["trade_date"], code))
                    if c is not None and float(c) > 0:
                        prev_close = float(c)
            if updates:
                conn.executemany(
                    "UPDATE benchmark_daily SET pct_chg = ? WHERE trade_date = ? AND code = ?",
                    updates,
                )

    def upsert_etf_daily_rows(self, rows: list[dict[str, Any]]) -> None:
        """
        原始行情/净值/份额/尾盘字段补丁写入：仅覆盖非 None 的原始字段，避免行情写入抹掉已拉到的净值、份额或尾盘数据。
        派生字段（share_delta/net_flow_yi/amount_ma20/amount_ratio/flow_status/split_factor/eff_ratio/tail_ma5）
        请统一走 update_etf_derived_rows 或 publish_analysis_results，确保可显式写回 NULL。
        """
        if not rows:
            return
        now = _now_str()
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO etf_daily (
                    trade_date, code, name, exchange, group_id,
                    open, high, low, close, pct_chg, volume, amount, amount_is_estimated,
                    nav, acc_nav, nav_pct_chg, fhsp, total_shares, share_delta, net_flow_yi,
                    flow_status, split_factor, eff_ratio,
                    amount_ma20, amount_ratio, tail_amount, tail_share, tail_ma5, tail_ratio,
                    share_source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        r["trade_date"],
                        r["code"],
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
                        r.get("fhsp") if "fhsp" in r else None,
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
                        r.get("share_source"),
                        now,
                    )
                    for r in rows
                ],
            )

    def patch_etf_daily_rows(self, rows: list[dict[str, Any]]) -> int:
        """
        仅更新 etf_daily 中已存在的有效交易日行情行（close > 0）：
        供官方 NAV、尾盘 5m 特征与沪深官方份额补充使用，绝不为非交易周末（如 12-31/06-30）、
        上市前募集期或全天停牌日插入 close=NULL 的幽灵行。
        """
        if not rows:
            return 0
        now = _now_str()
        with self.connect() as conn:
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
                    tail_ratio = COALESCE(?, tail_ratio),
                    share_source = COALESCE(?, share_source),
                    updated_at = ?
                WHERE trade_date = ? AND code = ? AND close IS NOT NULL AND close > 0
                """,
                [
                    (
                        r.get("nav"),
                        r.get("acc_nav"),
                        r.get("nav_pct_chg"),
                        r.get("fhsp") if "fhsp" in r else None,
                        r.get("total_shares"),
                        r.get("tail_amount"),
                        r.get("tail_share"),
                        r.get("tail_ratio"),
                        r.get("share_source"),
                        now,
                        r["trade_date"],
                        r["code"],
                    )
                    for r in rows
                ],
            )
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
    ) -> int:
        """
        在单次原子短事务中统一发布派生资金流、逐日库存状态与每日日志，杜绝读到“新明细+旧日志”撕裂状态；
        清理窗口外旧日志时，同时保护含个人备注或含个人标签的记录（并保留独立 user_notes 表）；
        若传入 lease_owner_id，事务内校验租约归属防止过期任务覆写新发布结果（B5）。
        """
        now = _now_str()
        with self.connect(immediate=True) as conn:
            if lease_owner_id is not None:
                row_l = conn.execute(
                    "SELECT owner_id FROM sync_leases WHERE lease_name = 'main_sync'"
                ).fetchone()
                if row_l is None or row_l["owner_id"] != lease_owner_id:
                    raise RuntimeError("同步租约已失效或被其他进程接管，中止发布以防覆写")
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
        """返回本次新入库且尚未通知的公告列表；已存在记录可补全结构化事件属性与 event_category."""
        if not items:
            return []
        now = _now_str()
        newly_inserted: list[dict[str, Any]] = []
        with self.connect() as conn:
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
                    "SELECT 1 FROM announcements WHERE ann_id = ?", (item["ann_id"],)
                ).fetchone()
                if not exists:
                    conn.execute(
                        """
                        INSERT INTO announcements (
                            ann_id, publish_date, title, org_name, matched_keyword, event_category,
                            source, asset_scope, action, stage, target_indices_json, is_executed_etf,
                            url, notified, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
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
                    if src == "official_seed":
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
                                url = COALESCE(NULLIF(?, ''), url)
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
                                item["ann_id"],
                            ),
                        )
                    else:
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
                                is_executed_etf = ?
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
                                item["ann_id"],
                            ),
                        )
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
    def replace_holdings_raw_snapshots(self, items: list[dict[str, Any]]) -> int:
        """
        按 (code, report_date) 整份快照原子替换写入 etf_holdings_raw（单事务内先删旧快照再插新快照，
        防止修订残留旧行，且主键含 holder_rank 完整保留同名持有人如双中国人寿）。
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
            for (code, rd), snap_rows in by_snap.items():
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
                    params.append(
                        (
                            code,
                            it.get("etf_name", ""),
                            rd,
                            rank_val,
                            str(it["holder_name"]).strip(),
                            str(it.get("holder_type") or "").strip(),
                            it.get("hold_shares"),
                            it.get("hold_ratio"),
                            str(it.get("entity_tier") or "").strip(),
                            str(it.get("entity_label") or "").strip(),
                            pub,
                            pub_src,
                            str(it.get("source") or "eastmoney_top10"),
                            str(it.get("fetched_at") or now),
                        )
                    )
                conn.executemany(
                    """
                    INSERT INTO etf_holdings_raw (
                        code, etf_name, report_date, holder_rank, holder_name, holder_type,
                        hold_shares, hold_ratio, entity_tier, entity_label,
                        published_at, pub_date_source, source, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    params,
                )
                inserted += len(params)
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
            conn.executemany(
                """
                INSERT INTO etf_holder_structure (
                    code, report_date, inst_pct, indiv_pct, internal_pct, total_shares_yi,
                    inst_includes_internal, wide_inst_shares, direct_inst_shares, reconciled_ok,
                    published_at, pub_date_source, source, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    fetched_at = excluded.fetched_at
                """,
                [
                    (
                        str(it["code"]),
                        str(it["report_date"]),
                        it.get("inst_pct"),
                        it.get("indiv_pct"),
                        it.get("internal_pct"),
                        it.get("total_shares_yi"),
                        int(it["inst_includes_internal"]) if it.get("inst_includes_internal") is not None else -1,
                        it.get("wide_inst_shares"),
                        it.get("direct_inst_shares"),
                        int(it.get("reconciled_ok", -1)),
                        str(it.get("published_at") or _statutory_published_at(str(it["report_date"]))),
                        str(it.get("pub_date_source") or "statutory_fallback"),
                        str(it.get("source") or "eastmoney_cyrjg"),
                        str(it.get("fetched_at") or now),
                    )
                    for it in items
                ],
            )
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
        """
        原子认领单通道发送权（跨进程+并发安全）：
        - 若该 (dedup_key, channel) 已 status='sent'，返回 False（绝不重复发）；
        - 若正在发送且未超过 stale_seconds，返回 False（防并发双发）；
        - 若尚未发送或上次 failed，认领并标记 status='sending'，允许重试！
        """
        now_dt = datetime.now()
        now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        with self.connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT status, attempts, claimed_at FROM notification_outbox WHERE dedup_key = ? AND channel = ?",
                (dedup_key, channel),
            ).fetchone()
            if row is not None:
                st = row["status"]
                if st == "sent":
                    return False
                if st == "sending":
                    c_dt = _parse_dt(row["claimed_at"])
                    if c_dt is not None and (now_dt - c_dt).total_seconds() < stale_seconds:
                        return False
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
                return True

            conn.execute(
                """
                INSERT INTO notification_outbox (
                    dedup_key, channel, trade_date, stage, title, body,
                    status, attempts, last_error, claimed_at, sent_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'sending', 1, '', ?, NULL, ?)
                """,
                (dedup_key, channel, trade_date, stage, title, body, now_s, now_s),
            )
            return True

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
    ) -> None:
        now_s = _now_str()
        with self.connect(immediate=True) as conn:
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
            conn.executemany(
                """
                INSERT INTO etf_gross_flows (
                    code, report_date, period_creation_yi, period_redemption_yi,
                    end_shares_yi, end_nav_yi, nav_chg_pct, offset_ratio,
                    reconciled_ok, published_at, source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        str(it["code"]),
                        str(it["report_date"]),
                        it.get("period_creation_yi"),
                        it.get("period_redemption_yi"),
                        it.get("end_shares_yi"),
                        it.get("end_nav_yi"),
                        it.get("nav_chg_pct"),
                        it.get("offset_ratio"),
                        int(it.get("reconciled_ok", -1)),
                        str(it.get("published_at") or _statutory_published_at(str(it["report_date"]))),
                        str(it.get("source") or "eastmoney_gmbd"),
                        now,
                    )
                    for it in items
                ],
            )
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
        with self.connect(immediate=True) as conn:
            conn.executemany(
                """
                INSERT INTO control_etf_daily (
                    trade_date, code, name, exchange, group_id, exact_index,
                    nav, acc_nav, nav_pct_chg, fhsp, total_shares,
                    share_delta, net_flow_yi, flow_status, split_factor, share_source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        r["trade_date"],
                        r["code"],
                        r.get("name"),
                        r.get("exchange"),
                        r.get("group_id"),
                        r.get("exact_index"),
                        r.get("nav"),
                        r.get("acc_nav"),
                        r.get("nav_pct_chg"),
                        r.get("fhsp") if "fhsp" in r else None,
                        r.get("total_shares"),
                        r.get("share_delta"),
                        r.get("net_flow_yi"),
                        r.get("flow_status", ""),
                        r.get("split_factor", 1.0),
                        r.get("share_source"),
                        now,
                    )
                    for r in rows
                ],
            )
        return len(rows)

    def patch_control_etf_nav(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = _now_str()
        with self.connect(immediate=True) as conn:
            cur = conn.executemany(
                """
                UPDATE control_etf_daily SET
                    nav = COALESCE(?, nav),
                    acc_nav = COALESCE(?, acc_nav),
                    nav_pct_chg = COALESCE(?, nav_pct_chg),
                    fhsp = COALESCE(?, fhsp),
                    updated_at = ?
                WHERE trade_date = ? AND code = ?
                """,
                [
                    (
                        r.get("nav"),
                        r.get("acc_nav"),
                        r.get("nav_pct_chg"),
                        r.get("fhsp") if "fhsp" in r else None,
                        now,
                        r["trade_date"],
                        r["code"],
                    )
                    for r in rows
                ],
            )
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
        with self.connect(immediate=True) as conn:
            conn.executemany(
                """
                INSERT INTO etf_aux_events (
                    event_id, event_type, code, event_date, published_at,
                    title, payload_json, source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    event_type = excluded.event_type,
                    code = excluded.code,
                    event_date = excluded.event_date,
                    published_at = excluded.published_at,
                    title = excluded.title,
                    payload_json = excluded.payload_json,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        str(it["event_id"]),
                        str(it["event_type"]),
                        str(it.get("code") or ""),
                        str(it["event_date"]),
                        str(it.get("published_at") or it["event_date"]),
                        str(it.get("title") or ""),
                        (
                            it["payload_json"]
                            if isinstance(it.get("payload_json"), str)
                            else json.dumps(it.get("payload") or {}, ensure_ascii=False)
                        ),
                        str(it.get("source") or ""),
                        now,
                    )
                    for it in items
                ],
            )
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
