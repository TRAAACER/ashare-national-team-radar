"""v4.6.1 工程复核，只使用临时库，禁止碰生产、回测与 fixture。"""

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest

from src.db import Database, _is_pid_alive


DAY = "2026-12-15"
FIRST = "2026-12-15T16:00:00+08:00"
SECOND = "2026-12-16T16:00:00+08:00"
ETF = {"code": "510300", "trade_date": DAY}
BENCHMARK = {"code": "000300", "trade_date": DAY}
ENTRY = {
    "trade_date": DAY, "module_name": "main_verdict", "code_hash": "v1", "param_hash": "p",
    "data_ready_at": FIRST, "earliest_next_close": "2026-12-16T15:00:00+08:00",
    "recorded_at": SECOND, "timestamps_proven": True, "state": "ABSTAIN",
    "record_kind": "prospective_frozen",
}


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "review.db")


def test_legacy_migration_is_atomic_and_retryable(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE shadow_evidence_ledger (
                trade_date TEXT, module_name TEXT, code_hash TEXT, param_hash TEXT, data_ready_at TEXT,
                earliest_next_close TEXT, recorded_at TEXT, state TEXT, side INTEGER, payload_json TEXT,
                PRIMARY KEY(trade_date,module_name,code_hash,param_hash)
            );
            INSERT INTO shadow_evidence_ledger VALUES
                ('2026-12-10','old','c','p',NULL,'f','r','ABSTAIN',NULL,'{}');
        """)
    # 注入迁移后段失败，检查旧表数据、列与其余 DDL 一起回滚。
    with patch.object(Database, "_ensure_column", side_effect=RuntimeError("injected")):
        with pytest.raises(RuntimeError, match="injected"):
            Database(path)
    with closing(sqlite3.connect(path)) as conn:
        assert "record_kind" not in {r[1] for r in conn.execute("PRAGMA table_info(shadow_evidence_ledger)")}
        assert conn.execute("SELECT module_name FROM shadow_evidence_ledger").fetchall() == [("old",)]
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='app_settings'").fetchall()
    assert Database(path).get_shadow_ledger_entries()[0]["record_kind"] == "historical_replay"


def test_concurrent_initialization_maintenance_and_frozen_identity(tmp_path: Path) -> None:
    path = tmp_path / "startup.db"
    start = Barrier(5)

    def write(i: int) -> int:
        start.wait(timeout=10)
        db = Database(path)
        db.complete_maintenance_cycle(str(i), {"note": str(i)})
        return db.append_shadow_ledger_entries([{**ENTRY, "code_hash": str(i)}])

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(write, range(5))) == 1
    db = Database(path)
    assert len(db.get_settings()["maintenance_completed_cycles"]) == 5
    assert db.append_shadow_ledger_entries([{**ENTRY, "record_kind": "late_arrival"}]) == 0
    assert db.append_shadow_ledger_entries([{**ENTRY, "record_kind": "revision_audit"}]) == 1
    assert len(db.get_shadow_ledger_entries()) == 2


def test_replace_cannot_remove_append_only_rows(db: Database) -> None:
    db.append_shadow_ledger_entries([ENTRY])
    db.upsert_etf_daily_rows([{**ETF, "close": 4}, {**ETF, "close": 5}])
    for table in ("input_revision_log", "shadow_evidence_ledger"):
        with pytest.raises(sqlite3.IntegrityError, match="DELETE forbidden"):
            with db.connect() as conn:
                conn.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}")
    assert db.count_input_revision_logs() == 1
    assert db.get_shadow_ledger_entries()[0]["code_hash"] == "v1"


def test_active_lease_protects_runs_expiry_blocks_both_publications(db: Database) -> None:
    assert db.acquire_sync_lease("A")
    assert db.renew_sync_lease("A")
    assert not db.renew_sync_lease("B")
    db.start_sync_run("manual")
    assert db.mark_stale_sync_runs_interrupted() == 0
    with db.connect() as conn:
        conn.execute("UPDATE sync_leases SET expires_at='2001-01-01 00:00:00'")
    assert not db.renew_sync_lease("A")
    with pytest.raises(RuntimeError, match="租约"):
        db.publish_analysis_results([], [], lease_owner_id="A")
    with pytest.raises(RuntimeError, match="租约"):
        db.append_shadow_ledger_entries([ENTRY], lease_owner_id="A")
    assert not db.get_shadow_ledger_entries()
    assert db.mark_stale_sync_runs_interrupted() == 1
    assert db.acquire_sync_lease("B")
    db.release_sync_lease("A")
    assert db.renew_sync_lease("B")


@pytest.mark.skipif(os.name != "posix", reason="POSIX kill(pid, 0) semantics")
def test_permission_denied_is_not_a_dead_process(db: Database) -> None:
    assert db.acquire_sync_lease("A")
    with db.connect() as conn:
        conn.execute("UPDATE sync_leases SET owner_pid = ?", (os.getpid() + 1,))
    with patch("src.db.os.kill", side_effect=PermissionError):
        assert _is_pid_alive(os.getpid() + 1)
        assert db.is_sync_lease_held_by_other("A")
        assert not db.acquire_sync_lease("A")
        assert not db.renew_sync_lease("A")
        db.release_sync_lease("A")
        assert db.is_sync_lease_held_by_other("A")


def test_baseline_recovery_does_not_resign_mutated_data(db: Database) -> None:
    history = {**ETF, "trade_date": "2026-12-14"}
    db.upsert_etf_daily_rows([{**history, "close": 4}])
    original = db.register_pre_cutover_baseline()
    with db.connect() as conn:
        conn.execute("DELETE FROM app_settings WHERE key='_provenance_baseline_snapshot'")
    db.upsert_etf_daily_rows([{**history, "close": 5}])
    assert db.register_pre_cutover_baseline() == original == db.get_pre_cutover_baseline()
    assert len(db.get_shadow_ledger_entries(record_kind="baseline_snapshot")) == 1
    db.append_shadow_ledger_entries([{**ENTRY, "trade_date": "2026-12-14"}])
    assert len(db.get_shadow_ledger_entries(record_kind="historical_replay")) == 1


def test_benchmark_downgrade_partial_upgrade_and_missing_volume(db: Database) -> None:
    tc = {**BENCHMARK, "volume_unit": "tencent_raw", "data_source": "tencent_fqkline",
          "close": 3998, "pct_chg": 0.1, "volume": 1000}
    sina = {**BENCHMARK, "volume_unit": "sina_shares", "data_source": "sina_json",
            "close": 4000, "pct_chg": 0.2}
    with patch("src.db._now_bj_iso", return_value=FIRST):
        db.upsert_benchmark_rows([tc, sina])
    assert db.get_all_benchmarks()[0]["volume_unit"] == "tencent_raw"
    with patch("src.db._now_bj_iso", return_value=SECOND):
        db.upsert_benchmark_rows([{**sina, "volume": 100000}, tc])
    row = db.get_all_benchmarks()[0]
    assert (row["close"], row["pct_chg"], row["volume"]) == (4000, 0.2, 100000)
    assert row["first_seen_at"] == SECOND
    later = {**sina, "trade_date": "2026-12-16"}
    with patch("src.db._now_bj_iso", return_value=FIRST):
        db.upsert_benchmark_rows([later])
    with patch("src.db._now_bj_iso", return_value=SECOND):
        db.upsert_benchmark_rows([{**later, "volume": 120000}])
    assert db.get_benchmarks_by_date("2026-12-16")["000300"]["first_seen_at"] == SECOND


def test_benchmark_gap_fill_and_market_write_commit_together(db: Database) -> None:
    db.upsert_benchmark_rows([{**BENCHMARK, "close": 200}])
    today = {**BENCHMARK, "trade_date": "2026-12-16", "close": 202}
    with patch.object(db, "_fill_missing_benchmark_pct_chg", side_effect=RuntimeError("fail")):
        with pytest.raises(RuntimeError):
            db.upsert_benchmark_rows([today])
    assert len(db.get_all_benchmarks()) == 1
    db.upsert_benchmark_rows([today])
    assert db.get_benchmarks_by_date("2026-12-16")["000300"]["pct_chg"] == 1


@pytest.mark.parametrize("method", ("upsert_etf_daily_rows", "patch_etf_daily_rows"))
def test_unattributed_new_shares_cannot_inherit_verified_source(db: Database, method: str) -> None:
    with patch("src.db._now_bj_iso", return_value=FIRST):
        db.upsert_etf_daily_rows([{**ETF, "close": 4, "total_shares": 1000, "share_source": "sse", "fhsp": "split"}])
    write = getattr(db, method)
    write([{**ETF, "nav": 4, "share_source": ""}])
    assert db.get_etf_daily_by_date(DAY)[0]["share_source"] == "sse"
    with patch("src.db._now_bj_iso", return_value=SECOND):
        write([{**ETF, "total_shares": 2000, "fhsp": ""}])
    row = db.get_etf_daily_by_date(DAY)[0]
    assert row["share_source"] == ""
    assert row["last_revised_at"] == SECOND and row["shares_first_seen_at"] == FIRST
    fields = {r["field_name"] for r in db.get_input_revision_logs()}
    assert fields == {"share_source", "total_shares", "fhsp"}


def test_snapshot_rank_removal_and_structural_null_revision(db: Database) -> None:
    key = {"code": "510300", "report_date": "2026-12-31"}
    rank = {**key, "holder_name": "A", "holder_rank": 1, "hold_shares": 10}
    db.replace_holdings_raw_snapshots([rank, {**rank, "holder_rank": 2, "holder_name": "B"}])
    db.replace_holdings_raw_snapshots([rank])
    removed = db.get_input_revision_logs(table_name="etf_holdings_raw")[0]
    assert removed["new_val"] is None and json.loads(removed["old_val"])["holder_name"] == "B"
    db.upsert_holder_structure([{**key, "direct_inst_shares": 5}])
    db.upsert_holder_structure([{**key, "direct_inst_shares": None}])
    cleared = db.get_input_revision_logs(table_name="etf_holder_structure")[0]
    assert cleared["field_name"] == "direct_inst_shares" and cleared["new_val"] is None


def test_stale_notification_callback_does_not_overwrite_new_attempt(db: Database) -> None:
    args = ("event", "win_toast", DAY, "final", "title", "body")
    first = db.claim_notification_attempt(*args)
    second = db.claim_notification_attempt(*args, stale_seconds=0)
    assert (first, second) == (1, 2)
    db.complete_notification_channel(*args[:2], False, attempt=first)
    assert not db.claim_notification_channel(*args)
    db.complete_notification_channel(*args[:2], True, attempt=second)
    db.complete_notification_channel(*args[:2], False, "old callback")
    assert db.is_channel_sent(*args[:2])
    assert not db.claim_notification_channel(*args)


def test_baseline_requires_immutable_registration_for_current_cutover(db: Database) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("_provenance_baseline_snapshot", json.dumps({"sha256": "fake", "cutover_date": DAY}), FIRST),
        )
    assert db.get_pre_cutover_baseline() is None
    baseline = db.register_pre_cutover_baseline()
    assert len(baseline["sha256"]) == 64
    db.set_provenance_cutover_date("2026-12-16")
    assert db.get_pre_cutover_baseline() is None


def test_unproven_or_early_direct_ledger_writes_are_atomic(db: Database) -> None:
    for invalid in (
        {"timestamps_proven": "false"},
        {"earliest_next_close": "2026-12-15T15:00:00+08:00"},
        {"recorded_at": FIRST},
        {"data_ready_at": SECOND},
        {"data_ready_at": "2026-12-15T14:59:59+08:00"},
        {"record_kind": "historical_replay"},
    ):
        with pytest.raises(ValueError):
            db.append_shadow_ledger_entries([ENTRY, {**ENTRY, **invalid, "module_name": "invalid"}])
        assert db.get_shadow_ledger_entries() == []
    assert db.append_shadow_ledger_entries([{**ENTRY, "record_kind": "late_arrival", "data_ready_at": SECOND}]) == 1


def test_jjgg_promotion_audited_once_and_kept_after_fallback_refresh(db: Database) -> None:
    key = {"code": "510300", "report_date": "2026-12-31"}
    raw = {**key, "holder_rank": 1, "holder_name": "A", "hold_shares": 10}
    with patch("src.db._now_bj_iso", return_value="2027-03-29T16:30:00+08:00"):
        db.replace_holdings_raw_snapshots([raw])
        db.upsert_holder_structure([key])
    revised = "2027-03-30T17:00:00+08:00"
    exact = {"510300": {"2026-12-31": "2027-03-29"}}
    with patch("src.db._now_bj_iso", return_value=revised):
        assert db.apply_exact_pub_dates(exact) == 2
    db.replace_holdings_raw_snapshots([raw])
    db.upsert_holder_structure([key])
    assert db.apply_exact_pub_dates(exact) == 0
    for row in (db.get_all_holdings_raw()[0], db.get_all_holder_structure()[0]):
        assert row["published_at"] == "2027-03-29" and row["pub_date_source"] == "jjgg_exact"
        assert row["last_revised_at"] == revised
    assert db.count_input_revision_logs() == 4


def test_direct_append_only_allows_verified_years_and_precise_instants(db):
    # 不能绕过生产生成器把暂定日历或只有自然日的未获证记录写成有效样本。
    with pytest.raises(ValueError, match="精确时间"):
        db.append_shadow_ledger_entries([dict(ENTRY, data_ready_at="2026-12-16")])
    from src.trading_calendar import load_holiday_calendar
    holidays, metadata = load_holiday_calendar()
    with patch("src.trading_calendar.load_holiday_calendar",
               return_value=(holidays, {**metadata, "provisional_years": [2026]})):
        with pytest.raises(ValueError, match="日历尚未核验"):
            db.append_shadow_ledger_entries([ENTRY])
    assert db.get_shadow_ledger_entries() == []
