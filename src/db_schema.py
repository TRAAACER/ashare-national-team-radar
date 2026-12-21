"""Atomic SQLite schema creation and upgrades. Caller owns the transaction."""

from __future__ import annotations

from datetime import datetime
import json
import sqlite3
from typing import Callable

from src.config import PROVENANCE_CUTOVER_DATE


def _latest_observed_at(values: list[str]) -> str | None:
    """按真实时间序取最新 observed_at（兼容不同时区偏移与微秒精度），非 ISO 时退回字典序."""
    valid = [str(v) for v in values if v is not None and str(v).strip()]
    if not valid:
        return None
    parsed: list[tuple[datetime, str]] = []
    for raw in valid:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return max(valid)
        if dt.tzinfo is None:
            return max(valid)
        parsed.append((dt, raw))
    return max(parsed, key=lambda x: x[0])[1]


def _execute_schema(conn: sqlite3.Connection, script: str) -> None:
    """executescript 会先隐式提交。按完整 SQL 逐条执行，保留触发器 BEGIN…END 整体。"""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if ";" in line and sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("Incomplete SQL in database migration")


def ensure_column(conn: sqlite3.Connection, table: str, col: str, col_def: str) -> None:
    existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")


def initialize_schema(
    conn: sqlite3.Connection,
    _now_str: Callable[[], str],
    ensure: Callable[[sqlite3.Connection, str, str, str], None] = ensure_column,
) -> None:
    if not conn.in_transaction:
        raise RuntimeError("Database migration requires an explicit transaction")
    _execute_schema(
        conn,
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
            first_seen_at TEXT,
            shares_first_seen_at TEXT,
            nav_first_seen_at TEXT,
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
            volume REAL,
            volume_unit TEXT DEFAULT '',
            data_source TEXT DEFAULT '',
            first_seen_at TEXT,
            updated_at TEXT,
            PRIMARY KEY (trade_date, code)
        );

        CREATE INDEX IF NOT EXISTS idx_benchmark_date ON benchmark_daily(trade_date);
        CREATE INDEX IF NOT EXISTS idx_benchmark_code_date ON benchmark_daily(code, trade_date);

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
            first_seen_at TEXT,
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
            first_seen_at TEXT,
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

        CREATE INDEX IF NOT EXISTS idx_notifications_recent ON notifications_sent(sent_at DESC, dedup_key);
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
            meta_json TEXT DEFAULT '{}',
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

        CREATE TABLE IF NOT EXISTS shadow_evidence_ledger (
            trade_date TEXT NOT NULL,
            module_name TEXT NOT NULL,
            code_hash TEXT NOT NULL,
            param_hash TEXT NOT NULL,
            record_kind TEXT NOT NULL DEFAULT 'prospective_frozen',
            data_ready_at TEXT,
            earliest_next_close TEXT NOT NULL,
            computed_at TEXT,
            recorded_at TEXT NOT NULL,
            published_at TEXT,
            timestamps_proven INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL,
            side INTEGER,
            payload_json TEXT NOT NULL,
            PRIMARY KEY (trade_date, module_name, code_hash, param_hash, record_kind)
        );
        CREATE INDEX IF NOT EXISTS idx_shadow_ledger_module_date
            ON shadow_evidence_ledger(module_name, trade_date DESC);

        CREATE TABLE IF NOT EXISTS input_revision_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observed_at TEXT NOT NULL,
            table_name TEXT NOT NULL,
            record_key TEXT NOT NULL,
            field_name TEXT NOT NULL,
            old_val TEXT,
            new_val TEXT,
            source TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_rev_log_table_key
            ON input_revision_log(table_name, record_key, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_rev_log_observed
            ON input_revision_log(observed_at DESC);
        """
    )
    # v4.6.1 幂等表升级：先将旧版 shadow_evidence_ledger 存量行标注为 historical_replay，再加不可变触发器
    sl_cols = {
        r["name"]
        for r in conn.execute("PRAGMA table_info(shadow_evidence_ledger)").fetchall()
    }
    if "record_kind" not in sl_cols:
        _execute_schema(
            conn,
            """
            ALTER TABLE shadow_evidence_ledger RENAME TO _shadow_evidence_ledger_v460;
            CREATE TABLE shadow_evidence_ledger (
                trade_date TEXT NOT NULL,
                module_name TEXT NOT NULL,
                code_hash TEXT NOT NULL,
                param_hash TEXT NOT NULL,
                record_kind TEXT NOT NULL DEFAULT 'prospective_frozen',
                data_ready_at TEXT,
                earliest_next_close TEXT NOT NULL,
                computed_at TEXT,
                recorded_at TEXT NOT NULL,
                published_at TEXT,
                timestamps_proven INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL,
                side INTEGER,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (trade_date, module_name, code_hash, param_hash, record_kind)
            );
            INSERT INTO shadow_evidence_ledger (
                trade_date, module_name, code_hash, param_hash, record_kind,
                data_ready_at, earliest_next_close, computed_at, recorded_at, published_at,
                timestamps_proven, state, side, payload_json
            )
            SELECT
                trade_date, module_name, code_hash, param_hash, 'historical_replay',
                data_ready_at, earliest_next_close, recorded_at, recorded_at, recorded_at,
                CASE WHEN json_valid(payload_json) THEN
                    COALESCE(CAST(json_extract(payload_json, '$.timestamps_proven') AS INTEGER), 0)
                ELSE 0 END,
                state, side, payload_json
            FROM _shadow_evidence_ledger_v460;
            DROP TABLE _shadow_evidence_ledger_v460;
            CREATE INDEX IF NOT EXISTS idx_shadow_ledger_module_date
                ON shadow_evidence_ledger(module_name, trade_date DESC);
            """
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_shadow_ledger_kind_date ON shadow_evidence_ledger(record_kind, trade_date DESC)"
    )
    # 幂等迁移：平滑升级旧库字段，零数据丢失
    ensure(conn, "etf_daily", "amount_is_estimated", "INTEGER DEFAULT 0")
    ensure(conn, "etf_daily", "flow_status", "TEXT DEFAULT ''")
    ensure(conn, "etf_daily", "tail_ma5", "REAL")
    ensure(conn, "etf_daily", "acc_nav", "REAL")
    ensure(conn, "etf_daily", "nav_pct_chg", "REAL")
    ensure(conn, "etf_daily", "fhsp", "TEXT DEFAULT ''")
    ensure(conn, "etf_daily", "split_factor", "REAL DEFAULT 1.0")
    ensure(conn, "etf_daily", "eff_ratio", "REAL")
    ensure(conn, "etf_daily", "first_seen_at", "TEXT")
    ensure(conn, "etf_daily", "shares_first_seen_at", "TEXT")
    ensure(conn, "etf_daily", "nav_first_seen_at", "TEXT")
    ensure(conn, "etf_daily", "last_revised_at", "TEXT")
    ensure(conn, "benchmark_daily", "volume", "REAL")
    ensure(conn, "benchmark_daily", "volume_unit", "TEXT DEFAULT ''")
    ensure(conn, "benchmark_daily", "data_source", "TEXT DEFAULT ''")
    ensure(conn, "benchmark_daily", "first_seen_at", "TEXT")
    ensure(conn, "benchmark_daily", "last_revised_at", "TEXT")
    ensure(conn, "daily_logs", "scale_json", "TEXT DEFAULT '{}'")
    ensure(conn, "daily_logs", "meta_json", "TEXT DEFAULT '{}'")
    ensure(conn, "announcements", "event_category", "TEXT DEFAULT '主体股权事件'")
    ensure(conn, "announcements", "source", "TEXT DEFAULT 'cninfo'")
    ensure(conn, "announcements", "asset_scope", "TEXT DEFAULT ''")
    ensure(conn, "announcements", "action", "TEXT DEFAULT ''")
    ensure(conn, "announcements", "stage", "TEXT DEFAULT ''")
    ensure(conn, "announcements", "target_indices_json", "TEXT DEFAULT '[]'")
    ensure(conn, "announcements", "is_executed_etf", "INTEGER DEFAULT 0")
    ensure(conn, "announcements", "first_seen_at", "TEXT")
    ensure(conn, "announcements", "last_revised_at", "TEXT")
    ensure(conn, "etf_holdings", "published_at", "TEXT DEFAULT ''")
    ensure(conn, "etf_holdings_raw", "pub_date_source", "TEXT DEFAULT 'statutory_fallback'")
    ensure(conn, "etf_holdings_raw", "first_seen_at", "TEXT")
    ensure(conn, "etf_holdings_raw", "last_revised_at", "TEXT")
    ensure(conn, "etf_holder_structure", "pub_date_source", "TEXT DEFAULT 'statutory_fallback'")
    ensure(conn, "etf_holder_structure", "first_seen_at", "TEXT")
    ensure(conn, "etf_holder_structure", "last_revised_at", "TEXT")
    ensure(conn, "etf_gross_flows", "first_seen_at", "TEXT")
    ensure(conn, "etf_gross_flows", "last_revised_at", "TEXT")
    ensure(conn, "etf_aux_events", "first_seen_at", "TEXT")
    ensure(conn, "etf_aux_events", "last_revised_at", "TEXT")
    ensure(conn, "control_etf_daily", "first_seen_at", "TEXT")
    ensure(conn, "control_etf_daily", "last_revised_at", "TEXT")
    ensure(conn, "notification_outbox", "meta_json", "TEXT DEFAULT '{}'")

    # v4.6.1 固定前瞻时点分界日（未配置时初始化为 PROVENANCE_CUTOVER_DATE）
    cut_row = conn.execute(
        "SELECT value_json FROM app_settings WHERE key = 'provenance_cutover_date'"
    ).fetchone()
    if cut_row is None:
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value_json, updated_at) VALUES ('provenance_cutover_date', ?, ?)",
            (json.dumps(PROVENANCE_CUTOVER_DATE), _now_str()),
        )

    # v4.6.1 一次性幂等清理：清除 2026-12-15 07:02:46..49 误回填至 9 条基准指数历史行（< 2026-12-15）的伪造 first_seen_at
    bm_ts_cleanup_row = conn.execute(
        "SELECT value_json FROM app_settings WHERE key = '_v461_bm_ts_cleanup'"
    ).fetchone()
    if bm_ts_cleanup_row is None:
        now_s = _now_str()
        conn.execute(
            """
            UPDATE benchmark_daily
            SET first_seen_at = NULL
            WHERE trade_date < '2026-12-15'
              AND first_seen_at >= '2026-12-15T07:02:40'
              AND first_seen_at <= '2026-12-15T07:03:00'
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('_v461_bm_ts_cleanup', 'true', ?)",
            (now_s,),
        )

    # v4.6.1 不可变只追加审计触发器：严禁对 shadow_evidence_ledger 与 input_revision_log 执行 UPDATE / DELETE
    _execute_schema(
        conn,
        """
        CREATE TRIGGER IF NOT EXISTS trg_shadow_ledger_no_update
        BEFORE UPDATE ON shadow_evidence_ledger
        BEGIN
            SELECT RAISE(ABORT, 'shadow_evidence_ledger is append-only: UPDATE forbidden');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_shadow_ledger_no_delete
        BEFORE DELETE ON shadow_evidence_ledger
        BEGIN
            SELECT RAISE(ABORT, 'shadow_evidence_ledger is append-only: DELETE forbidden');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_input_revision_log_no_update
        BEFORE UPDATE ON input_revision_log
        BEGIN
            SELECT RAISE(ABORT, 'input_revision_log is append-only: UPDATE forbidden');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_input_revision_log_no_delete
        BEFORE DELETE ON input_revision_log
        BEGIN
            SELECT RAISE(ABORT, 'input_revision_log is append-only: DELETE forbidden');
        END;
        """
    )

    # v4.6.1 一次性幂等清理：仅针对 input_revision_log 中存在 tail_amount/tail_share/tail_ratio 伪修订记录的
    # etf_daily 行，将其 last_revised_at 重算为非 tail_* 核心修订的 MAX(observed_at)（无则置 NULL）；
    # 严禁触碰只追加表 shadow_evidence_ledger 与 input_revision_log。命中 >0 行时置待重算标记以刷新 daily_logs 缓存。
    tail_rev_cleanup_row = conn.execute(
        "SELECT value_json FROM app_settings WHERE key = '_v461_tail_rev_cleanup'"
    ).fetchone()
    if tail_rev_cleanup_row is None:
        now_s = _now_str()
        tail_keys = [
            str(r["record_key"])
            for r in conn.execute(
                """
                SELECT DISTINCT record_key
                FROM input_revision_log
                WHERE table_name = 'etf_daily'
                  AND field_name IN ('tail_amount', 'tail_share', 'tail_ratio')
                """
            ).fetchall()
        ]
        cleaned_rows = 0
        for rec_key in tail_keys:
            if ":" not in rec_key:
                continue
            td, code = rec_key.split(":", 1)
            obs_rows = conn.execute(
                """
                SELECT observed_at
                FROM input_revision_log
                WHERE table_name = 'etf_daily'
                  AND record_key = ?
                  AND field_name NOT IN ('tail_amount', 'tail_share', 'tail_ratio')
                """,
                (rec_key,),
            ).fetchall()
            true_rev = _latest_observed_at([r["observed_at"] for r in obs_rows])
            cur = conn.execute(
                """
                UPDATE etf_daily
                SET last_revised_at = ?
                WHERE trade_date = ? AND code = ? AND last_revised_at IS NOT ?
                """,
                (true_rev, td, code, true_rev),
            )
            cleaned_rows += int(cur.rowcount or 0)
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('_v461_tail_rev_cleanup', 'true', ?)",
            (now_s,),
        )
        if cleaned_rows > 0:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('_v461_tail_rev_needs_recompute', 'true', ?)",
                (now_s,),
            )

    # v4.6.0 一次性幂等迁移：将旧库已核验的 000300 新浪成交量回填至 volume/volume_unit='sina_shares'/data_source='sina_json'
    bm_mig_row = conn.execute(
        "SELECT value_json FROM app_settings WHERE key = '_v46_benchmark_vol_migrated'"
    ).fetchone()
    if bm_mig_row is None:
        now_s = _now_str()
        conn.execute(
            """
            UPDATE benchmark_daily
            SET volume = amount,
                volume_unit = 'sina_shares',
                data_source = 'sina_json'
            WHERE code = '000300'
              AND volume IS NULL
              AND amount IS NOT NULL AND amount > 0
              AND COALESCE(volume_unit, '') = ''
              AND COALESCE(data_source, '') = ''
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('_v46_benchmark_vol_migrated', 'true', ?)",
            (now_s,),
        )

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

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbox_retry ON notification_outbox(stage, status, trade_date DESC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_running ON sync_runs(status) WHERE status = 'running'")
    # 把旧库 notifications_sent 中已成功送达的记录幂等迁移至 notification_outbox，防止升级后重复弹窗
    sent_rows = conn.execute(
        "SELECT dedup_key, trade_date, stage, title, body, channels_json, sent_at FROM notifications_sent"
    )
    valid_channels = {"win_toast", "feishu", "wecom", "personal_wechat", "custom_webhook"}
    for sr in sent_rows:
        try:
            chs = json.loads(sr["channels_json"] or "[]")
        except Exception:
            chs = []
        if not isinstance(chs, list):
            continue
        for ch in chs:
            if isinstance(ch, str) and ch in valid_channels:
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
