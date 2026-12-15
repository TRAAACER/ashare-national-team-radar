"""GJDJK v4.0 5年生产库幂等迁移工具（本机优先从已校验 data/backtest_5y.db 秒级冷迁，100% 保护 user_notes）."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.offline_paths import require_work_db
from src.config import DATA_DIR, DB_PATH, load_watchlist
from src.db import Database, _statutory_published_at
from src.fetchers.holdings_ann import (
    classify_announcement_category,
    classify_entity,
    classify_cyrjg_structure,
)
from src.fetchers.market import fetch_benchmark_daily

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("migrate_v4_5y")

DEFAULT_BT_DB = DATA_DIR / "backtest_5y.db"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def migrate_db_to_v4_5y(
    target_db_path: Path,
    source_bt_db_path: Path | None = DEFAULT_BT_DB,
    fetch_missing_000010: bool = True,
    recompute: bool = True,
) -> dict[str, Any]:
    """
    将旧版（或新建）SQLite 库幂等升级至 v4.0 5年生产格式：
      1) 幂等初始化 v4.0 Schema（etf_daily 新列 + etf_holdings_raw / etf_holder_structure / etf_inventory_daily）；
      2) 100% 保护原有 user_notes 与用户通知/Webhook 设置（若 backfill_days 仍为旧默认值 250 则一次性升为 1250）；
      3) 若本机存在 data/backtest_5y.db，秒级灌入 2021-07 起 5 年官方基准/日线/真实成交额/官方NAV/官方份额/前十大底牌/cyrjg结构，
         覆盖清除旧库新浪 JSON 遗留的 amount_is_estimated=0 估算污染，同时保留近期待用的完整尾盘 5m 数据；
      4) 自动补齐 000010（上证180）5 年精确基准（供 510180 计算严格因果 pos60_prev / sigma20_prev）；
      5) 可选执行全量 v4.0 重算并核验数据库完整性与 user_notes 零丢失。
    """
    target_db_path = Path(target_db_path)
    target_db_path = require_work_db(target_db_path)
    db = Database(db_path=target_db_path)
    cfg = load_watchlist()
    entities_cfg = cfg.get("national_team_entities", [])
    now = _now_str()

    # 1. 迁移前备份 user_notes 快照用于严格零丢失校验
    with db.connect() as conn:
        pre_notes = {
            r["trade_date"]: (r["user_note"] or "", r["user_tags"] or "")
            for r in conn.execute(
                "SELECT trade_date, user_note, user_tags FROM user_notes"
            ).fetchall()
        }
        for r in conn.execute(
            "SELECT trade_date, user_note, user_tags FROM daily_logs WHERE TRIM(COALESCE(user_note,'')) != '' OR TRIM(COALESCE(user_tags,'')) != ''"
        ).fetchall():
            if r["trade_date"] not in pre_notes:
                pre_notes[r["trade_date"]] = (r["user_note"] or "", r["user_tags"] or "")

    stats: dict[str, Any] = {
        "target_db": str(target_db_path),
        "used_backtest_db": False,
        "pre_user_notes_count": len(pre_notes),
        "bm_imported": 0,
        "etf_imported": 0,
        "holdings_raw_imported": 0,
        "holder_structure_imported": 0,
        "announcements_imported": 0,
        "truncated_tail_cleaned": 0,
        "bm_000010_rows": 0,
        "recomputed_days": 0,
    }

    # 2. 从本机已校验 data/backtest_5y.db 秒级冷迁 5 年官方数据
    if source_bt_db_path is not None and Path(source_bt_db_path).exists():
        stats["used_backtest_db"] = True
        bt_conn = sqlite3.connect(f"file:{Path(source_bt_db_path)}?mode=ro", uri=True)
        bt_conn.row_factory = sqlite3.Row
        try:
            # 2a. benchmark_daily
            bm_rows = [dict(r) for r in bt_conn.execute("SELECT trade_date, code, name, close, pct_chg, amount FROM benchmark_daily").fetchall()]
            if bm_rows:
                db.upsert_benchmark_rows(bm_rows)
                stats["bm_imported"] = len(bm_rows)

            # 2b. etf_daily（覆盖真实 OHLCV + 真实成交额 + 官方 NAV + 官方份额，保留目标库已有的 tail_amount/tail_share）
            bt_etf_rows = bt_conn.execute(
                """
                SELECT trade_date, code, name, exchange, group_id,
                       open, high, low, close, pct_chg, volume, amount, amount_is_estimated,
                       nav, acc_nav, nav_pct_chg, fhsp, total_shares, share_source
                FROM etf_daily
                ORDER BY trade_date ASC, code ASC
                """
            ).fetchall()
            with db.connect(immediate=True) as conn:
                conn.executemany(
                    """
                    INSERT INTO etf_daily (
                        trade_date, code, name, exchange, group_id,
                        open, high, low, close, pct_chg, volume, amount, amount_is_estimated,
                        nav, acc_nav, nav_pct_chg, fhsp, total_shares, share_source, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(trade_date, code) DO UPDATE SET
                        name = excluded.name,
                        exchange = excluded.exchange,
                        group_id = excluded.group_id,
                        open = excluded.open,
                        high = excluded.high,
                        low = excluded.low,
                        close = excluded.close,
                        pct_chg = COALESCE(excluded.pct_chg, etf_daily.pct_chg),
                        volume = excluded.volume,
                        amount = excluded.amount,
                        amount_is_estimated = excluded.amount_is_estimated,
                        nav = COALESCE(excluded.nav, etf_daily.nav),
                        acc_nav = COALESCE(excluded.acc_nav, etf_daily.acc_nav),
                        nav_pct_chg = COALESCE(excluded.nav_pct_chg, etf_daily.nav_pct_chg),
                        fhsp = COALESCE(excluded.fhsp, etf_daily.fhsp),
                        total_shares = COALESCE(excluded.total_shares, etf_daily.total_shares),
                        share_source = COALESCE(excluded.share_source, etf_daily.share_source),
                        updated_at = excluded.updated_at
                    """,
                    [
                        (
                            r["trade_date"], r["code"], r["name"], r["exchange"], r["group_id"],
                            r["open"], r["high"], r["low"], r["close"], r["pct_chg"],
                            r["volume"], r["amount"], int(r["amount_is_estimated"] or 0),
                            r["nav"], r["acc_nav"], r["nav_pct_chg"], str(r["fhsp"] or ""),
                            r["total_shares"], r["share_source"], now,
                        )
                        for r in bt_etf_rows
                    ],
                )
                stats["etf_imported"] = len(bt_etf_rows)

                # 清理旧版 v3.1.1 宽松尾盘门槛（bars>=44）遗留的缺开盘截断首日脏尾盘数据（如 2026-11-18）
                # 特征：某交易日若 >=15 只 ETF 的 5m 总成交额 (tail_amount / tail_share) 显著偏离真实交易所成交额 > 8%，则该日整日为截断首日
                trunc_dates = [
                    r[0]
                    for r in conn.execute(
                        """
                        SELECT trade_date
                        FROM etf_daily
                        WHERE tail_amount IS NOT NULL
                          AND tail_share IS NOT NULL
                          AND tail_share > 0.05
                          AND amount IS NOT NULL
                          AND amount > 0
                          AND amount_is_estimated = 0
                          AND ABS((tail_amount / tail_share) / amount - 1.0) > 0.08
                        GROUP BY trade_date
                        HAVING COUNT(*) >= 15
                        """
                    ).fetchall()
                ]
                cleaned_cnt = 0
                for td in trunc_dates:
                    cur_clean = conn.execute(
                        """
                        UPDATE etf_daily
                        SET tail_amount = NULL, tail_share = NULL, tail_ma5 = NULL, tail_ratio = NULL
                        WHERE trade_date = ?
                        """,
                        (td,),
                    )
                    cleaned_cnt += int(cur_clean.rowcount)
                stats["truncated_tail_cleaned"] = cleaned_cnt

            # 构建每只 ETF 首个交易日索引与报告期末交易所份额索引
            with db.connect() as conn:
                first_trade_map = dict(
                    conn.execute("SELECT code, MIN(trade_date) FROM etf_daily GROUP BY code").fetchall()
                )
                shares_rows = conn.execute(
                    "SELECT code, trade_date, total_shares FROM etf_daily WHERE total_shares IS NOT NULL ORDER BY code, trade_date"
                ).fetchall()
            shares_by_code: dict[str, list[tuple[str, float]]] = {}
            for r in shares_rows:
                shares_by_code.setdefault(r["code"], []).append((r["trade_date"], float(r["total_shares"])))

            def _nearest_ex_shares(code: str, rd: str) -> float | None:
                pts = shares_by_code.get(code)
                if not pts:
                    return None
                cand = None
                for td, sh in pts:
                    if td <= rd:
                        cand = sh
                    else:
                        break
                return cand

            # 2c. etf_holdings_raw（用 v4.0 分级清洁实体白名单重标 entity_tier & entity_label）
            bt_hr = bt_conn.execute("SELECT * FROM etf_holdings_raw ORDER BY code, report_date, holder_rank").fetchall()
            hr_items: list[dict[str, Any]] = []
            for r in bt_hr:
                code = r["code"]
                rd = r["report_date"]
                hname = str(r["holder_name"] or "").strip()
                tier, lbl, _ = classify_entity(hname, entities_cfg)
                is_std = len(rd) >= 10 and rd[5:10] in ("06-30", "12-31")
                if is_std:
                    pub = str(r["published_at"] or "").strip() or _statutory_published_at(rd)
                else:
                    ft = first_trade_map.get(code, "")
                    pub = max(rd, ft) if ft else (str(r["published_at"] or "").strip() or rd)
                hr_items.append(
                    {
                        "code": code,
                        "etf_name": r["etf_name"],
                        "report_date": rd,
                        "holder_rank": r["holder_rank"],
                        "holder_name": hname,
                        "holder_type": r["holder_type"] or "",
                        "hold_shares": r["hold_shares"],
                        "hold_ratio": r["hold_ratio"],
                        "entity_tier": tier,
                        "entity_label": lbl,
                        "published_at": pub,
                        "source": r["source"] or "eastmoney_top10",
                        "fetched_at": r["updated_at"] or now,
                    }
                )
            stats["holdings_raw_imported"] = db.replace_holdings_raw_snapshots(hr_items)

            # 2d. etf_holder_structure（cyrjg 第二锚点，含交易所份额对账 reconciled_ok）
            bt_hs = bt_conn.execute("SELECT * FROM etf_holder_structure ORDER BY code, report_date").fetchall()
            hs_items: list[dict[str, Any]] = []
            for r in bt_hs:
                code = r["code"]
                rd = r["report_date"]
                inst_pct = r["inst_pct"]
                indiv_pct = r["indiv_pct"]
                internal_pct = r["internal_pct"]
                tot_yi = r["total_shares_yi"]
                inst_inc, wide_sh, direct_sh = classify_cyrjg_structure(inst_pct, indiv_pct, internal_pct, tot_yi)
                ex_sh = _nearest_ex_shares(code, rd)
                reconciled_ok = 1
                if ex_sh is not None and tot_yi is not None and tot_yi > 0:
                    ex_yi = ex_sh / 1e8
                    tol_yi = max(0.05, 0.005 * ex_yi)
                    if abs(float(tot_yi) - ex_yi) > tol_yi:
                        reconciled_ok = 0
                hs_items.append(
                    {
                        "code": code,
                        "report_date": rd,
                        "inst_pct": inst_pct,
                        "indiv_pct": indiv_pct,
                        "internal_pct": internal_pct,
                        "total_shares_yi": tot_yi,
                        "inst_includes_internal": inst_inc,
                        "wide_inst_shares": wide_sh,
                        "direct_inst_shares": direct_sh,
                        "reconciled_ok": reconciled_ok,
                        "published_at": str(r["published_at"] or _statutory_published_at(rd)),
                        "source": r["source"] or "eastmoney_cyrjg",
                        "fetched_at": r["updated_at"] or now,
                    }
                )
            stats["holder_structure_imported"] = db.upsert_holder_structure(hs_items)

            # 2e. announcements（历史公告导入并修正减持分类，旧历史公告标 notified=1 防刷屏）
            bt_anns = bt_conn.execute("SELECT * FROM announcements").fetchall()
            ann_items = []
            for r in bt_anns:
                ann_items.append(
                    {
                        "ann_id": r["ann_id"],
                        "publish_date": r["publish_date"],
                        "title": r["title"],
                        "org_name": r["org_name"],
                        "matched_keyword": r["matched_keyword"],
                        "event_category": classify_announcement_category(r["title"]),
                        "url": r["url"],
                    }
                )
            if ann_items:
                newly = db.upsert_announcements(ann_items)
                if newly:
                    db.mark_announcements_notified([a["ann_id"] for a in newly])
                stats["announcements_imported"] = len(ann_items)
        finally:
            bt_conn.close()

    # 3. 清理历史遗留的无行情幽灵行（close IS NULL / <= 0，如周末 NAV 误插）并重分类公告
    with db.connect(immediate=True) as conn:
        cur_ph = conn.execute("DELETE FROM etf_daily WHERE close IS NULL OR close <= 0")
        stats["phantom_etf_cleaned"] = int(cur_ph.rowcount or 0)
        conn.execute(
            """
            DELETE FROM daily_logs
            WHERE trade_date NOT IN (SELECT DISTINCT trade_date FROM etf_daily WHERE close IS NOT NULL AND close > 0)
              AND TRIM(COALESCE(user_note, '')) = ''
              AND TRIM(COALESCE(user_tags, '')) = ''
              AND trade_date NOT IN (
                  SELECT trade_date FROM user_notes
                  WHERE TRIM(COALESCE(user_note, '')) != '' OR TRIM(COALESCE(user_tags, '')) != ''
              )
            """
        )
        for r in conn.execute("SELECT ann_id, title FROM announcements").fetchall():
            conn.execute(
                "UPDATE announcements SET event_category = ? WHERE ann_id = ?",
                (classify_announcement_category(r["title"]), r["ann_id"]),
            )

    # 4. 补齐 000010（上证180）5 年精确基准
    existing_000010 = db.get_all_benchmarks("000010", limit=None)
    if fetch_missing_000010 and len(existing_000010) < 1200:
        logger.info("Fetching 5-year benchmark 000010 (上证180)...")
        bm_180 = fetch_benchmark_daily("000010", "上证180", "SH", days=1400)
        if bm_180:
            db.upsert_benchmark_rows(bm_180)
            existing_000010 = db.get_all_benchmarks("000010", limit=None)
    stats["bm_000010_rows"] = len(existing_000010)

    # 5. 可选全量 v4.0 重算（排除仅有行情预热而无官方份额的早期前置日）
    if recompute:
        from src.analyzer import NationalTeamAnalyzer

        with db.connect() as conn:
            sh_dates = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT trade_date FROM etf_daily WHERE total_shares IS NOT NULL ORDER BY trade_date ASC"
                ).fetchall()
            ]
        min_log_d = sh_dates[1] if len(sh_dates) > 1 else (sh_dates[0] if sh_dates else None)
        logger.info("Running full v4.0 recompute_all(min_log_date=%s) on %s...", min_log_d, target_db_path)
        analyzer = NationalTeamAnalyzer(db)
        stats["recomputed_days"] = analyzer.recompute_all(min_log_date=min_log_d)

    # 6. 完整性与 user_notes 100% 零丢失核验
    with db.connect() as conn:
        integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integ != "ok":
            raise RuntimeError(f"PRAGMA integrity_check failed: {integ}")
        post_notes = {
            r["trade_date"]: (r["user_note"] or "", r["user_tags"] or "")
            for r in conn.execute("SELECT trade_date, user_note, user_tags FROM user_notes").fetchall()
        }
        for td, expected in pre_notes.items():
            if post_notes.get(td) != expected:
                raise RuntimeError(f"user_notes mismatch after migration for {td}: {post_notes.get(td)} != {expected}")
        stats["post_user_notes_count"] = len(post_notes)
        stats["integrity_check"] = integ

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate GJDJK SQLite DB to v4.0 5-year schema & data")
    parser.add_argument("--target", type=Path, required=True, help="Target SQLite DB path (ALWAYS test on backup first!)")
    parser.add_argument("--source-bt", type=Path, default=DEFAULT_BT_DB, help="Source 5-year backtest DB path")
    parser.add_argument("--no-fetch-000010", action="store_true", help="Skip online fetch of 000010 benchmark")
    parser.add_argument("--no-recompute", action="store_true", help="Skip full v4.0 recompute_all()")
    args = parser.parse_args()

    res = migrate_db_to_v4_5y(
        target_db_path=args.target,
        source_bt_db_path=args.source_bt if args.source_bt.exists() else None,
        fetch_missing_000010=not args.no_fetch_000010,
        recompute=not args.no_recompute,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
