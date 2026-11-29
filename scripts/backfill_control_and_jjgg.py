"""生产库与离线库 v4.1 增补回填脚本：
  1. 迁入 eastmoney_gmbd 季频总申赎与抵消率 K/C（etf_gross_flows）至 data/gjdjk.db；
  2. 拉取 31 只宽基 JJGG 轻量元数据（HALT_SPLIT 停复牌/折算公告 + REPORT_PUB 精确披露日），补齐 pub_date_source='jjgg_exact'；
  3. 写入静态官方历史事件种子（config/policy_events_seed.yaml）+ 免费官方源（证监会/国新/诚通）；
  4. 拉取 17 只精选宽基对照 ETF 的官方份额 + pingzhongdata NAV 写入 control_etf_daily（同步写入生产库与 backtest_5y.db 独立辅表，绝不改动原有 7 表）；
  5. 执行 NationalTeamAnalyzer(db).recompute_all() 原地重算生产库并校验零物理守恒违约。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.analyzer import NationalTeamAnalyzer
from src.config import DATA_DIR, get_control_etf_map, load_watchlist
from src.db import Database, _statutory_published_at
from src.fetchers.holdings_ann import (
    _nearest_exchange_share,
    _reconcile_report_shares,
    extract_pub_dates_by_kind,
    fetch_all_etf_gross_flows,
    fetch_all_etf_jjgg_metadata,
    fetch_cct_events,
    fetch_crhc_events,
    fetch_csrc_events,
    is_valid_periodic_pub_date,
    load_policy_events_seed,
)
from src.fetchers.market import fetch_all_etf_nav
from src.fetchers.shares import (
    extract_out_of_pool_broad_base_movers,
    fetch_sse_shares_for_date,
    fetch_sse_shares_for_dates,
    fetch_szse_shares_range,
)

PROD_DB = DATA_DIR / "gjdjk.db"
BT_DB = DATA_DIR / "backtest_5y.db"


def _ensure_control_table_in_bt(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS control_etf_daily (
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            exact_index TEXT NOT NULL,
            total_shares REAL,
            nav REAL,
            nav_pct_chg REAL,
            insurer_risk INTEGER DEFAULT 0,
            share_source TEXT DEFAULT '',
            updated_at TEXT,
            PRIMARY KEY (trade_date, code)
        )
        """
    )


def backfill_control_pool(
    prod_db: Database,
    bt_db_path: Path,
    trade_dates: list[str],
    *,
    max_workers: int = 8,
) -> int:
    cfg = load_watchlist()
    ctl_map = get_control_etf_map(cfg)
    if not ctl_map:
        return 0
    ctl_sh = {c for c, e in ctl_map.items() if e.get("exchange") == "SH"}
    ctl_sz = {c for c, e in ctl_map.items() if e.get("exchange") == "SZ"}

    # 按 (code, date) 精细校验缺失份额或缺失 NAV（绝不再用粗放 `<4` 跳过半残日期！）
    with prod_db.connect() as conn:
        existing_pairs = {
            (r[0], r[1]): (r[2], r[3])
            for r in conn.execute(
                "SELECT trade_date, code, total_shares, nav FROM control_etf_daily"
            ).fetchall()
        }
        code_first_seen = dict(
            conn.execute(
                "SELECT code, MIN(trade_date) FROM control_etf_daily GROUP BY code"
            ).fetchall()
        )

    expected_codes_all = set(ctl_map.keys())
    todo_dates: list[str] = []
    nav_missing_dates: list[str] = []
    for d in trade_dates:
        # 已上市对照标的（若库内尚未出现任何记录则保守视为待拉取）
        exp_today = [
            c for c in expected_codes_all
            if (c not in code_first_seen) or (code_first_seen[c] <= d)
        ]
        missing_sh = any(
            (d, c) not in existing_pairs or existing_pairs[(d, c)][0] is None or existing_pairs[(d, c)][0] <= 0
            for c in exp_today
        )
        missing_nav = any(
            (d, c) in existing_pairs and (existing_pairs[(d, c)][1] is None or existing_pairs[(d, c)][1] <= 0)
            for c in exp_today
        )
        if missing_sh:
            todo_dates.append(d)
        elif missing_nav:
            nav_missing_dates.append(d)
    print(
        f"[Control Pool] Target dates: {len(trade_dates)}, missing_shares_dates: {len(todo_dates)}, "
        f"missing_nav_only_dates: {len(nav_missing_dates)} (SH={len(ctl_sh)}, SZ={len(ctl_sz)})"
    )

    ctl_rows: list[dict[str, Any]] = []
    if todo_dates or nav_missing_dates:
        # 1. SSE 并发拉取（仅对缺份额日拉取）
        sse_rows: list[dict[str, Any]] = []
        if todo_dates:
            def _one_sse(d: str) -> list[dict[str, Any]]:
                try:
                    return fetch_sse_shares_for_date(d, ctl_sh)
                except Exception:
                    return []

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = {pool.submit(_one_sse, d): d for d in todo_dates}
                done = 0
                for fut in as_completed(futs):
                    done += 1
                    sse_rows.extend(fut.result())
                    if done % 150 == 0 or done == len(todo_dates):
                        print(f"  SSE control shares: {done}/{len(todo_dates)} dates ({len(sse_rows)} rows)")

        # 2. SZSE 分段拉取（每段 60 天，仅对缺份额日拉取）
        szse_rows: list[dict[str, Any]] = []
        if ctl_sz and todo_dates:
            chunk = 60
            for i in range(0, len(todo_dates), chunk):
                sub = todo_dates[i: i + chunk]
                try:
                    part = fetch_szse_shares_range(sub[0], sub[-1], ctl_sz)
                    szse_rows.extend(part)
                except Exception as e:
                    print(f"  SZSE chunk {sub[0]}~{sub[-1]} failed: {e}")
            print(f"  SZSE control shares: {len(szse_rows)} rows")

        # 3. 补抓 17 只对照 ETF 的 pingzhongdata NAV（防拆合份失真，覆盖全部缺份额与缺 NAV 日）
        earliest_need = min(todo_dates + nav_missing_dates)
        print(f"  Fetching pingzhongdata NAV for {len(ctl_map)} control ETFs since {earliest_need}...")
        nav_rows = fetch_all_etf_nav(list(ctl_map.values()), start_date=earliest_need)
        nav_map = {(r["code"], r["trade_date"]): r for r in nav_rows}
        print(f"  Got {len(nav_rows)} control NAV rows.")

        for r in sse_rows + szse_rows:
            c = r["code"]
            if c not in ctl_map:
                continue
            c_info = ctl_map[c]
            nr = nav_map.get((c, r["trade_date"]), {})
            ctl_rows.append(
                {
                    "trade_date": r["trade_date"],
                    "code": c,
                    "name": c_info.get("name"),
                    "exchange": c_info.get("exchange"),
                    "group_id": c_info.get("group"),
                    "exact_index": c_info.get("exact_index", ""),
                    "total_shares": r.get("total_shares"),
                    "nav": nr.get("nav"),
                    "acc_nav": nr.get("acc_nav"),
                    "nav_pct_chg": nr.get("nav_pct_chg"),
                    "fhsp": nr.get("fhsp", ""),
                    "share_source": r.get("share_source", ""),
                }
            )

        # 对仅缺 NAV 的既有行回补 NAV
        for d in nav_missing_dates:
            for c, c_info in ctl_map.items():
                if (d, c) in existing_pairs and existing_pairs[(d, c)][0]:
                    nr = nav_map.get((c, d))
                    if nr and nr.get("nav"):
                        ctl_rows.append(
                            {
                                "trade_date": d,
                                "code": c,
                                "name": c_info.get("name"),
                                "exchange": c_info.get("exchange"),
                                "group_id": c_info.get("group"),
                                "exact_index": c_info.get("exact_index", ""),
                                "total_shares": existing_pairs[(d, c)][0],
                                "nav": nr.get("nav"),
                                "acc_nav": nr.get("acc_nav"),
                                "nav_pct_chg": nr.get("nav_pct_chg"),
                                "fhsp": nr.get("fhsp", ""),
                                "share_source": "",
                            }
                        )

        if ctl_rows:
            prod_db.upsert_control_etf_daily(ctl_rows)
            print(f"  Upserted {len(ctl_rows)} rows into production control_etf_daily.")

    # 同步全量 control_etf_daily 到 backtest_5y.db 独立辅表（不改动原 7 表）
    all_ctl = prod_db.get_all_control_etf_daily()
    if bt_db_path.exists() and all_ctl:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn_bt = sqlite3.connect(str(bt_db_path))
        _ensure_control_table_in_bt(conn_bt)
        with conn_bt:
            conn_bt.executemany(
                """
                INSERT INTO control_etf_daily
                (trade_date, code, exact_index, total_shares, nav, nav_pct_chg, insurer_risk, share_source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, code) DO UPDATE SET
                    exact_index=excluded.exact_index,
                    total_shares=COALESCE(excluded.total_shares, total_shares),
                    nav=COALESCE(excluded.nav, nav),
                    nav_pct_chg=COALESCE(excluded.nav_pct_chg, nav_pct_chg),
                    insurer_risk=excluded.insurer_risk,
                    share_source=excluded.share_source,
                    updated_at=excluded.updated_at
                """,
                [
                    (
                        r["trade_date"], r["code"], r["exact_index"], r["total_shares"],
                        r["nav"], r["nav_pct_chg"],
                        1 if ctl_map.get(r["code"], {}).get("insurer_risk") else 0,
                        r.get("share_source", ""), now,
                    )
                    for r in all_ctl
                ],
            )
        conn_bt.close()
        print(f"  Mirrored {len(all_ctl)} control_etf_daily rows to {bt_db_path}.")
    return len(all_ctl)


def main() -> None:
    parser = argparse.ArgumentParser(description="回填 v4.1 生产库与离线库增补表并重算生产日志")
    parser.add_argument("--control-days", type=int, default=1312, help="精选对照池回填最近交易日数（默认全量 1312 天）")
    parser.add_argument("--skip-control", action="store_true", help="跳过精选对照池回填")
    args = parser.parse_args()

    cfg = load_watchlist()
    etfs = cfg["etfs"]
    db = Database(PROD_DB)

    # 读取交易所份额供 gmbd 发起式对账
    ex_shares_map: dict[str, dict[str, float]] = {}
    with db.connect() as conn:
        for r in conn.execute("SELECT code, trade_date, total_shares FROM etf_daily WHERE total_shares IS NOT NULL"):
            ex_shares_map.setdefault(r["code"], {})[r["trade_date"]] = float(r["total_shares"])
        all_dates = [r[0] for r in conn.execute("SELECT DISTINCT trade_date FROM etf_daily ORDER BY trade_date")]

    # 1. JJGG 轻量元数据（HALT_SPLIT 覆盖 2021+ + 严格分离年报/中报 vs 季报 REPORT_PUB 精确披露日）
    print("[1/5] Fetching JJGG lightweight metadata (deep HALT_SPLIT 2021+ & strict periodic/quarterly REPORT_PUB) for 31 ETFs...")
    periodic_pub_by_code, jjgg_events = fetch_all_etf_jjgg_metadata(
        etfs, max_report_pages=4, max_all_pages=15, min_halt_date="2021-01-01"
    )
    _, quarterly_pub_by_code = extract_pub_dates_by_kind(jjgg_events)
    with db.connect(immediate=True) as conn:
        # 清理旧版可能混入的旧格式 REPORT_PUB 与停牌股票估值类误抓，再全量写入干净事件
        conn.execute("DELETE FROM etf_aux_events WHERE event_type IN ('REPORT_PUB', 'HALT_SPLIT') AND source='eastmoney_jjgg'")
    n_jjgg = db.upsert_aux_events(jjgg_events)

    # 先将全部标准定期报告重置为法定截止代理日（彻底肃清此前被 Q2/Q4 季报误覆盖的前视泄露！），再用严格验证的年报/中报日精确覆写
    patched_pub = 0
    reconciled_fixed = 0
    with db.connect(immediate=True) as conn:
        for tbl in ("etf_holdings_raw", "etf_holder_structure"):
            for r_rd in conn.execute(f"SELECT DISTINCT report_date FROM {tbl}").fetchall():
                rd = str(r_rd[0])
                if rd[5:10] in ("06-30", "12-31"):
                    conn.execute(
                        f"UPDATE {tbl} SET published_at=?, pub_date_source='statutory_fallback' WHERE report_date=?",
                        (_statutory_published_at(rd), rd),
                    )
        for code, rd_map in periodic_pub_by_code.items():
            for rd, pd_exact in rd_map.items():
                if is_valid_periodic_pub_date(rd, pd_exact):
                    c1 = conn.execute(
                        "UPDATE etf_holdings_raw SET published_at=?, pub_date_source='jjgg_exact' WHERE code=? AND report_date=?",
                        (pd_exact, code, rd),
                    )
                    c2 = conn.execute(
                        "UPDATE etf_holder_structure SET published_at=?, pub_date_source='jjgg_exact' WHERE code=? AND report_date=?",
                        (pd_exact, code, rd),
                    )
                    patched_pub += (c1.rowcount or 0) + (c2.rowcount or 0)
        # 同步用新发起式容差重算历史 etf_holder_structure.reconciled_ok（修复 510310 0.56%/0.95% 误杀）
        for r_st in conn.execute("SELECT code, report_date, total_shares_yi, reconciled_ok FROM etf_holder_structure").fetchall():
            c_st = str(r_st["code"])
            ex_map = ex_shares_map.get(c_st)
            sorted_d = sorted(ex_map.keys()) if ex_map else []
            ex_sh = _nearest_exchange_share(ex_map, sorted_d, str(r_st["report_date"]))
            new_ok = _reconcile_report_shares(r_st["total_shares_yi"], ex_sh)
            if new_ok != int(r_st["reconciled_ok"]):
                conn.execute(
                    "UPDATE etf_holder_structure SET reconciled_ok=? WHERE code=? AND report_date=?",
                    (new_ok, c_st, str(r_st["report_date"])),
                )
                reconciled_fixed += 1
    print(f"  -> Upserted {n_jjgg} JJGG aux events, patched {patched_pub} valid periodic published_at rows, re-reconciled {reconciled_fixed} cyrjg rows.")

    # 2. eastmoney_gmbd 季度总申赎与抵消率 K/C（仅使用季报发布日 quarterly_pub_by_code）
    print("[2/5] Fetching eastmoney_gmbd gross flows for 31 ETFs...")
    gf_rows = fetch_all_etf_gross_flows(
        etfs,
        exchange_shares_map=ex_shares_map,
        exact_pub_dates_by_code=quarterly_pub_by_code,
    )
    n_gf = db.upsert_gross_flows(gf_rows)
    print(f"  -> Upserted {n_gf} etf_gross_flows rows.")

    # 3. 写入静态历史事件种子 + 免费官方源
    print("[3/5] Syncing policy_events_seed.yaml + CSRC/CRHC/CCT official feeds...")
    evs = list(load_policy_events_seed())
    for fn in (fetch_csrc_events, fetch_crhc_events, fetch_cct_events):
        try:
            evs.extend(fn())
        except Exception as e:
            print(f"  Warning {fn.__name__}: {e}")
    ins = db.upsert_announcements(evs)
    if ins:
        db.mark_announcements_notified([a["ann_id"] for a in ins])
    print(f"  -> Processed {len(evs)} official events ({len(ins)} newly inserted).")

    # 4. 精选对照池 + 最新交易日池外宽基雷达
    if not args.skip_control and all_dates:
        target_dates = all_dates[-args.control_days:] if args.control_days < len(all_dates) else all_dates
        print(f"[4/5] Backfilling curated 17-ETF control pool ({target_dates[0]} ~ {target_dates[-1]})...")
        backfill_control_pool(db, BT_DB, target_dates)
    else:
        print("[4/5] Skipped control pool backfill.")

    if len(all_dates) >= 2:
        try:
            ctl_map = get_control_etf_map(cfg)
            all_tracked = {e["code"] for e in etfs} | set(ctl_map.keys())
            sh_tr = {e["code"] for e in etfs if e["exchange"] == "SH"} | {c for c, e in ctl_map.items() if e.get("exchange") == "SH"}
            sz_tr = {e["code"] for e in etfs if e["exchange"] == "SZ"} | {c for c, e in ctl_map.items() if e.get("exchange") == "SZ"}
            recent_2 = all_dates[-2:]
            rad_sink: list[dict[str, Any]] = []
            fetch_sse_shares_for_dates(recent_2, sh_tr, radar_sink=rad_sink, radar_exclude_codes=all_tracked)
            fetch_szse_shares_range(recent_2[0], recent_2[-1], sz_tr, radar_sink=rad_sink, radar_exclude_codes=all_tracked)
            rad_evs = extract_out_of_pool_broad_base_movers(rad_sink, exclude_codes=all_tracked, top_n=12)
            if rad_evs:
                db.upsert_aux_events(rad_evs)
            print(f"  -> Refreshed latest out-of-pool broad-base radar ({recent_2[-1]}): {len(rad_evs)} movers.")
        except Exception as e:
            print(f"  Warning radar backfill skipped: {e}")

    # 5. 重算生产库并校验守恒与关键日期
    print("[5/5] Recomputing production data/gjdjk.db with v4.1 analyzer...")
    analyzer = NationalTeamAnalyzer(db)
    n_logs = analyzer.recompute_all()
    with db.connect() as conn:
        bad_inv = conn.execute(
            """
            SELECT COUNT(*) FROM etf_inventory_daily i
            JOIN etf_daily d ON d.trade_date = i.trade_date AND d.code = i.code
            WHERE d.total_shares IS NOT NULL AND d.total_shares > 0
              AND (i.h_low_yi < -1e-4 OR i.h_est_yi < i.h_low_yi - 1e-4
                   OR i.h_high_yi < i.h_est_yi - 1e-4 OR i.h_high_yi > d.total_shares / 1e8 + 1e-3)
            """
        ).fetchone()[0]
    latest = db.get_latest_daily_log()
    print(f"DONE: Recomputed {n_logs} daily logs. Conservation violations = {bad_inv}.")
    if latest:
        lm = latest.get("meta") or {}
        print(
            f"Latest log {latest['trade_date']}: stage={latest['data_stage']}, verdict={latest['verdict_code']}({latest['verdict_label']}), "
            f"nt_mid={latest['nt_est_mid_yi']}, evidence={lm.get('evidence_tier')}, "
            f"named_age={lm.get('named_anchor_age_days')}, struct_age={lm.get('struct_anchor_age_days')}"
        )


if __name__ == "__main__":
    main()
