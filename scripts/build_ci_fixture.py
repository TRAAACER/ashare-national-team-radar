"""生成 <2MB 冻结真实数据夹具 （工作副本）（供 CI 在无大库环境下强制实跑，禁止静默 skip）."""

from __future__ import annotations

import argparse
from contextlib import closing
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.offline_paths import require_work_db
from src.config import DATA_DIR
from src.db import Database

PROD_DB = DATA_DIR / "gjdjk.db"
FIXTURE_DB = ROOT / "build" / "backtest_fixture.db"

# 覆盖全部关键历史机制窗口（当前快照 45 个真实交易日：2023-10 护盘、2024-02 救市与新通道、2024-09/10 924反例、
# 2025-04 关税护盘、2025-11/12 A500、2026H1/08-31 后实名结构锚重放、2026-11 近期）
KEY_WINDOWS = [
    ("2023-10-18", "2023-10-26"),
    ("2024-02-01", "2024-02-08"),
    ("2024-09-26", "2024-10-10"),
    ("2025-04-03", "2025-04-10"),
    ("2025-11-25", "2025-12-02"),
    ("2026-06-26", "2026-07-02"),
    ("2026-08-27", "2026-09-02"),
    ("2026-11-23", "2026-11-27"),
]


def _in_windows(d: str) -> bool:
    return any(s <= d <= e for s, e in KEY_WINDOWS)


def build_fixture(src_path: Path = PROD_DB, dst_path: Path = FIXTURE_DB) -> int:
    if not src_path.exists():
        raise FileNotFoundError(f"Source DB not found: {src_path}")
    dst_path = require_work_db(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    # 排他创建。不能先删路径，尤其是命令行误把源文件作为目标时。
    dst_path.touch(exist_ok=False)

    # 用 Database 初始化干净的目标表结构
    dst_db = Database(dst_path)
    with closing(sqlite3.connect(src_path.resolve().as_uri() + "?mode=ro", uri=True)) as src, dst_db.connect(immediate=True) as dst:
        src.row_factory = sqlite3.Row
        src.execute("BEGIN")
        # 1. benchmark_daily（严格含 61 个交易日预热窗，保证每窗首日 60 日位置 pos60_prev 真实无截断）
        all_bm_dates = sorted({r[0] for r in src.execute("SELECT DISTINCT trade_date FROM benchmark_daily WHERE code='000300'")})
        win_indices = {i for i, d in enumerate(all_bm_dates) if _in_windows(d)}
        keep_bm_dates = set()
        for i in win_indices:
            for j in range(max(0, i - 61), i + 1):
                keep_bm_dates.add(all_bm_dates[j])
        keep_etf_dates = {d for d in all_bm_dates if _in_windows(d)}

        bm_cols = [r[1] for r in dst.execute("PRAGMA table_info(benchmark_daily)")]
        bm_rows = [
            tuple(row[c] for c in bm_cols)
            for row in src.execute("SELECT * FROM benchmark_daily")
            if row["trade_date"] in keep_bm_dates
        ]
        dst.executemany(
            f"INSERT OR REPLACE INTO benchmark_daily ({','.join(bm_cols)}) VALUES ({','.join('?' for _ in bm_cols)})",
            bm_rows,
        )

        # 2. etf_daily
        etf_cols = [r[1] for r in dst.execute("PRAGMA table_info(etf_daily)")]
        src_etf_cols = {r[1] for r in src.execute("PRAGMA table_info(etf_daily)")}
        common_etf_cols = [c for c in etf_cols if c in src_etf_cols]
        etf_rows = [
            tuple(row[c] for c in common_etf_cols)
            for row in src.execute("SELECT * FROM etf_daily")
            if row["trade_date"] in keep_etf_dates
        ]
        dst.executemany(
            f"INSERT OR REPLACE INTO etf_daily ({','.join(common_etf_cols)}) VALUES ({','.join('?' for _ in common_etf_cols)})",
            etf_rows,
        )

        # 3. control_etf_daily
        src_tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "control_etf_daily" in src_tables:
            ctl_cols = [r[1] for r in dst.execute("PRAGMA table_info(control_etf_daily)")]
            src_ctl_cols = {r[1] for r in src.execute("PRAGMA table_info(control_etf_daily)")}
            common_ctl = [c for c in ctl_cols if c in src_ctl_cols]
            ctl_rows = [
                tuple(row[c] for c in common_ctl)
                for row in src.execute("SELECT * FROM control_etf_daily")
                if row["trade_date"] in keep_etf_dates
            ]
            dst.executemany(
                f"INSERT OR REPLACE INTO control_etf_daily ({','.join(common_ctl)}) VALUES ({','.join('?' for _ in common_ctl)})",
                ctl_rows,
            )

        # 4. 冻结表（2023+ 完整底牌/结构/总申赎/公告/停复牌，保证总夹具严格 <2MB）
        tbl_filters = {
            "etf_holdings_raw": "WHERE report_date >= '2023-06-30'",
            "etf_holder_structure": "WHERE report_date >= '2023-06-30'",
            "etf_gross_flows": "WHERE report_date >= '2025-06-30'",
            "announcements": "",
            "etf_aux_events": "WHERE event_type = 'HALT_SPLIT' OR event_date >= '2024-06-30'",
        }
        for tbl, where_sql in tbl_filters.items():
            if tbl not in src_tables:
                continue
            dst_cols = [r[1] for r in dst.execute(f"PRAGMA table_info({tbl})")]
            src_cols = {r[1] for r in src.execute(f"PRAGMA table_info({tbl})")}
            common = [c for c in dst_cols if c in src_cols]
            rows = [tuple(row[c] for c in common) for row in src.execute(f"SELECT * FROM {tbl} {where_sql}")]
            if rows:
                dst.executemany(
                    f"INSERT OR REPLACE INTO {tbl} ({','.join(common)}) VALUES ({','.join('?' for _ in common)})",
                    rows,
                )

    # 仅精简新建工作夹具的可再生查询索引。保留所有主键、唯一约束、触发器、输入行。
    with closing(sqlite3.connect(str(dst_path))) as conn_v:
        conn_v.execute("PRAGMA journal_mode=DELETE;")
        for table in ("benchmark_daily", "etf_daily", "control_etf_daily", "etf_holdings_raw", "etf_aux_events"):
            for _, name, unique, origin, _ in conn_v.execute(f"PRAGMA index_list({table})").fetchall():
                if not unique and origin == "c" and name.startswith("idx_"):
                    conn_v.execute('DROP INDEX "' + name.replace('"', '""') + '"')
        conn_v.execute("PRAGMA page_size=2048")
        conn_v.execute("VACUUM;")
        if not keep_etf_dates or conn_v.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Incomplete or damaged fixture")

    size_bytes = dst_path.stat().st_size
    print(f"Built CI frozen fixture: {dst_path} ({size_bytes / 1024:.1f} KB, {len(keep_etf_dates)} real trade dates)")
    if size_bytes >= 2 * 1024 * 1024:
        raise RuntimeError(f"CI fixture exceeded 2MB limit: {size_bytes} bytes")
    return size_bytes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=FIXTURE_DB, help="New output file, never overwritten")
    build_fixture(dst_path=parser.parse_args().out)
