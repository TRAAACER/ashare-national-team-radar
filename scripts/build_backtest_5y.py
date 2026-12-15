"""独立 5 年离线回测库构建脚本（完全隔离于生产库 data/gjdjk.db）。

默认输出：data/backtest_work.db
覆盖范围：
  - 行情与官方净值（warmup 含 60/120 日窗口）：2021-07-01 ~ 2026-11-27
  - 沪深交易所官方日频 ETF 份额：2021-10-01 ~ 2026-11-27（>5 个完整年度，覆盖 2021H2~2026H2 共 10 个半年度）
  - 东财前十大实名持有人（保留 holder_rank 杜绝同名覆盖）：2020-12-31 ~ 最新
  - 东财持有人结构（机构/个人/联接，含 2026-06-30 中报）：2020-12-31 ~ 2026-06-30
  - 东财季度毛申购/毛赎回（gmbd）：2021-06-30 ~ 2026-09-30
  - 巨潮 5 年国家队公告

用法：
  .\\.venv\\Scripts\\python.exe scripts/build_backtest_5y.py
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import akshare as ak
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.offline_paths import require_work_db
from src.config import DATA_DIR, load_watchlist
from src.db import _statutory_published_at
from src.fetchers.holdings_ann import fetch_cninfo_announcements, match_national_team_entity
from src.fetchers.http_client import request_with_fallback
from src.fetchers.market import fetch_benchmark_daily, fetch_etf_daily_one
from src.fetchers.shares import fetch_sse_shares_for_date, fetch_szse_shares_range

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("build_backtest_5y")

TZ_CN = timezone(timedelta(hours=8))
DEFAULT_DB = DATA_DIR / "backtest_work.db"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _clean_tag(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html or "").replace("&nbsp;", " ").strip()


def _parse_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in ("-", "--", "---", "nan", "None", "null"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def init_backtest_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        PRAGMA busy_timeout=30000;

        CREATE TABLE IF NOT EXISTS benchmark_daily (
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            pct_chg REAL,
            volume REAL,
            amount REAL,
            updated_at TEXT,
            PRIMARY KEY (trade_date, code)
        );
        CREATE INDEX IF NOT EXISTS idx_bt_bm_code_date ON benchmark_daily(code, trade_date);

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
            share_source TEXT,
            updated_at TEXT,
            PRIMARY KEY (trade_date, code)
        );
        CREATE INDEX IF NOT EXISTS idx_bt_etf_date ON etf_daily(trade_date);
        CREATE INDEX IF NOT EXISTS idx_bt_etf_code_date ON etf_daily(code, trade_date);

        CREATE TABLE IF NOT EXISTS etf_holdings_raw (
            code TEXT NOT NULL,
            etf_name TEXT,
            report_date TEXT NOT NULL,
            holder_rank INTEGER NOT NULL,
            holder_name TEXT NOT NULL,
            holder_type TEXT DEFAULT '',
            hold_shares REAL,
            hold_ratio REAL,
            entity_label TEXT DEFAULT '',
            entity_category TEXT DEFAULT '',
            published_at TEXT NOT NULL,
            source TEXT DEFAULT 'eastmoney_top10',
            updated_at TEXT,
            PRIMARY KEY (code, report_date, holder_rank)
        );
        CREATE INDEX IF NOT EXISTS idx_bt_hr_code_rd ON etf_holdings_raw(code, report_date);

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
            published_at TEXT NOT NULL,
            source TEXT DEFAULT 'eastmoney_cyrjg',
            updated_at TEXT,
            PRIMARY KEY (code, report_date)
        );

        CREATE TABLE IF NOT EXISTS etf_gross_flows (
            code TEXT NOT NULL,
            report_date TEXT NOT NULL,
            period_creation_yi REAL,
            period_redemption_yi REAL,
            end_shares_yi REAL,
            end_nav_yi REAL,
            nav_chg_pct REAL,
            published_at TEXT NOT NULL,
            source TEXT DEFAULT 'eastmoney_gmbd',
            updated_at TEXT,
            PRIMARY KEY (code, report_date)
        );

        CREATE TABLE IF NOT EXISTS announcements (
            ann_id TEXT PRIMARY KEY,
            publish_date TEXT,
            title TEXT,
            org_name TEXT,
            matched_keyword TEXT,
            event_category TEXT,
            url TEXT,
            created_at TEXT
        );

        CREATE TABLE IF NOT EXISTS build_meta (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TEXT
        );
        """
    )


def _quarter_statutory_published_at(report_date: str) -> str:
    if not report_date or len(report_date) < 10:
        return report_date or ""
    yr = int(report_date[:4])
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


def step_benchmarks(conn: sqlite3.Connection, cfg: dict[str, Any], start_date: str, end_date: str) -> list[str]:
    logger.info("Step 1/7: Fetching 8 benchmark indices (%s ~ %s)...", start_date, end_date)
    now = _now_str()
    total_rows = 0
    for bm in cfg["benchmarks"]:
        code = bm["code"]
        sym = ("sh" if bm["market"].upper() == "SH" else "sz") + code
        rows: list[tuple[Any, ...]] = []
        try:
            df = ak.index_zh_daily_sina(symbol=sym)
            df["date_str"] = df["date"].astype(str).str[:10]
            df = df[(df["date_str"] >= start_date) & (df["date_str"] <= end_date)].sort_values("date_str")
            prev_c: float | None = None
            for _, r in df.iterrows():
                c = float(r["close"])
                pct = round((c - prev_c) / prev_c * 100.0, 3) if (prev_c and prev_c > 0) else None
                prev_c = c
                rows.append(
                    (
                        r["date_str"],
                        code,
                        bm["name"],
                        _parse_float(r.get("open")),
                        _parse_float(r.get("high")),
                        _parse_float(r.get("low")),
                        round(c, 4),
                        pct,
                        _parse_float(r.get("volume")),
                        _parse_float(r.get("amount")) if "amount" in df.columns else _parse_float(r.get("volume")),
                        now,
                    )
                )
        except Exception as e:
            logger.warning("index_zh_daily_sina failed for %s: %s; using fallback", code, e)
            fb = fetch_benchmark_daily(code, bm["name"], bm["market"], days=1500)
            for item in fb:
                if start_date <= item["trade_date"] <= end_date:
                    rows.append(
                        (
                            item["trade_date"],
                            code,
                            bm["name"],
                            None,
                            None,
                            None,
                            item["close"],
                            item["pct_chg"],
                            None,
                            item.get("amount"),
                            now,
                        )
                    )
        conn.executemany(
            """
            INSERT INTO benchmark_daily (trade_date, code, name, open, high, low, close, pct_chg, volume, amount, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date, code) DO UPDATE SET
                name=excluded.name, open=COALESCE(excluded.open, benchmark_daily.open),
                high=COALESCE(excluded.high, benchmark_daily.high),
                low=COALESCE(excluded.low, benchmark_daily.low),
                close=excluded.close, pct_chg=COALESCE(excluded.pct_chg, benchmark_daily.pct_chg),
                volume=COALESCE(excluded.volume, benchmark_daily.volume),
                amount=COALESCE(excluded.amount, benchmark_daily.amount),
                updated_at=excluded.updated_at
            """,
            rows,
        )
        total_rows += len(rows)
    conn.commit()
    hs300_dates = [
        r[0]
        for r in conn.execute(
            "SELECT trade_date FROM benchmark_daily WHERE code='000300' ORDER BY trade_date ASC"
        ).fetchall()
    ]
    logger.info("Benchmarks done: %d total rows, HS300 calendar %d days (%s ~ %s)", total_rows, len(hs300_dates), hs300_dates[0], hs300_dates[-1])
    return hs300_dates


def step_etf_daily_ohlcv(conn: sqlite3.Connection, cfg: dict[str, Any], start_date: str, end_date: str) -> None:
    """使用 ak.fund_etf_hist_sina（单线程安全）拉取全部 31 只 ETF 未复权日线 + 真实官方成交额 amount。"""
    logger.info("Step 2/7: Fetching 31 ETF unadjusted daily OHLCV + real turnover (%s ~ %s)...", start_date, end_date)
    now = _now_str()
    total_rows = 0
    est_rows = 0
    for idx, etf in enumerate(cfg["etfs"], 1):
        code = etf["code"]
        sym = ("sh" if etf["exchange"].upper() == "SH" else "sz") + code
        rows: list[tuple[Any, ...]] = []
        used_fallback = False
        try:
            df = ak.fund_etf_hist_sina(symbol=sym)
            df["date_str"] = df["date"].astype(str).str[:10]
            df = df[(df["date_str"] >= start_date) & (df["date_str"] <= end_date)].sort_values("date_str")
            prev_c: float | None = None
            for _, r in df.iterrows():
                o = float(r["open"])
                h = float(r["high"])
                l = float(r["low"])
                c = float(r["close"])
                vol = float(r["volume"])
                raw_amt = _parse_float(r.get("amount"))
                if raw_amt is not None and raw_amt > 0:
                    amt = round(raw_amt, 2)
                    is_est = 0
                else:
                    amt = round(vol * ((o + h + l + c) / 4.0), 2)
                    is_est = 1
                    est_rows += 1
                pct = round((c - prev_c) / prev_c * 100.0, 3) if (prev_c and prev_c > 0) else None
                prev_c = c
                rows.append(
                    (
                        r["date_str"],
                        code,
                        etf["name"],
                        etf["exchange"],
                        etf["group"],
                        o,
                        h,
                        l,
                        c,
                        pct,
                        vol,
                        amt,
                        is_est,
                        now,
                    )
                )
        except Exception as e:
            used_fallback = True
            logger.warning("fund_etf_hist_sina failed for %s: %s; using fallback", code, e)
            fb = fetch_etf_daily_one(etf, days=1500)
            for item in fb:
                if start_date <= item["trade_date"] <= end_date:
                    is_est = int(bool(item.get("amount_is_estimated", 0)))
                    est_rows += is_est
                    rows.append(
                        (
                            item["trade_date"],
                            code,
                            etf["name"],
                            etf["exchange"],
                            etf["group"],
                            item.get("open"),
                            item.get("high"),
                            item.get("low"),
                            item.get("close"),
                            item.get("pct_chg"),
                            item.get("volume"),
                            item.get("amount"),
                            is_est,
                            now,
                        )
                    )
        conn.executemany(
            """
            INSERT INTO etf_daily (
                trade_date, code, name, exchange, group_id,
                open, high, low, close, pct_chg, volume, amount, amount_is_estimated, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date, code) DO UPDATE SET
                name=excluded.name, exchange=excluded.exchange, group_id=excluded.group_id,
                open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
                pct_chg=COALESCE(excluded.pct_chg, etf_daily.pct_chg),
                volume=excluded.volume, amount=excluded.amount,
                amount_is_estimated=excluded.amount_is_estimated,
                updated_at=excluded.updated_at
            """,
            rows,
        )
        total_rows += len(rows)
        if idx % 10 == 0 or idx == len(cfg["etfs"]) or used_fallback:
            logger.info("  OHLCV %d/%d (%s: %d rows, fallback=%s)", idx, len(cfg["etfs"]), code, len(rows), used_fallback)
    conn.commit()
    logger.info("ETF OHLCV done: %d rows, estimated_amount=%d", total_rows, est_rows)


def _fetch_pingzhongdata_nav_one(code: str, start_date: str, end_date: str) -> list[tuple[Any, ...]]:
    for attempt in range(3):
        try:
            resp = request_with_fallback(
                "GET",
                f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
                headers={"Referer": f"https://fund.eastmoney.com/{code}.html"},
                timeout=15.0,
            )
            txt = resp.text
            m_nw = re.search(r"Data_netWorthTrend\s*=\s*(\[.*?\]);", txt, re.S)
            m_ac = re.search(r"Data_ACWorthTrend\s*=\s*(\[.*?\]);", txt, re.S)
            nw = json.loads(m_nw.group(1)) if m_nw else []
            ac_raw = json.loads(m_ac.group(1)) if m_ac else []
            ac_map: dict[str, float] = {}
            for pair in ac_raw:
                if isinstance(pair, list) and len(pair) >= 2 and pair[1] is not None:
                    d_str = datetime.fromtimestamp(pair[0] / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d")
                    ac_map[d_str] = float(pair[1])
            now = _now_str()
            out: list[tuple[Any, ...]] = []
            for it in nw:
                ts = it.get("x")
                val = it.get("y")
                if ts is None or val is None:
                    continue
                d_str = datetime.fromtimestamp(ts / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d")
                if start_date <= d_str <= end_date:
                    out.append(
                        (
                            float(val),
                            ac_map.get(d_str),
                            _parse_float(it.get("equityReturn")),
                            str(it.get("unitMoney") or "").strip(),
                            now,
                            d_str,
                            code,
                        )
                    )
            return out
        except Exception as e:
            if attempt == 2:
                logger.warning("NAV pingzhongdata failed for %s: %s", code, e)
            else:
                time.sleep(0.5 * (attempt + 1))
    return []


def step_etf_nav(conn: sqlite3.Connection, cfg: dict[str, Any], start_date: str, end_date: str) -> None:
    logger.info("Step 3/7: Fetching official daily NAV & dividend/split flags for 31 ETFs...")
    all_updates: list[tuple[Any, ...]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {
            pool.submit(_fetch_pingzhongdata_nav_one, e["code"], start_date, end_date): e["code"]
            for e in cfg["etfs"]
        }
        for fut in as_completed(futs):
            code = futs[fut]
            rows = fut.result()
            all_updates.extend(rows)
            if not rows:
                logger.warning("  NAV empty for %s", code)
    conn.executemany(
        """
        UPDATE etf_daily
        SET nav = ?, acc_nav = ?, nav_pct_chg = ?, fhsp = ?, updated_at = ?
        WHERE trade_date = ? AND code = ?
        """,
        all_updates,
    )
    conn.commit()
    nav_cnt = conn.execute("SELECT COUNT(*) FROM etf_daily WHERE nav IS NOT NULL").fetchone()[0]
    tot_cnt = conn.execute("SELECT COUNT(*) FROM etf_daily").fetchone()[0]
    logger.info("Official NAV done: %d/%d etf_daily rows populated (%.2f%%)", nav_cnt, tot_cnt, nav_cnt / max(1, tot_cnt) * 100.0)


def step_sse_shares(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    trade_dates: list[str],
    share_start: str,
    resume: bool = True,
) -> None:
    sh_codes = {e["code"] for e in cfg["etfs"] if e["exchange"].upper() == "SH"}
    target_dates = [d for d in trade_dates if d >= share_start]
    if resume:
        existing_counts = dict(
            conn.execute(
                "SELECT trade_date, COUNT(*) FROM etf_daily WHERE exchange='SH' AND total_shares IS NOT NULL GROUP BY trade_date"
            ).fetchall()
        )
        # 若该日已具备当日有行情的 SH 标的份额，跳过
        expected_counts = dict(
            conn.execute(
                "SELECT trade_date, COUNT(*) FROM etf_daily WHERE exchange='SH' GROUP BY trade_date"
            ).fetchall()
        )
        todo = [d for d in target_dates if existing_counts.get(d, 0) < expected_counts.get(d, 1)]
    else:
        todo = target_dates

    logger.info("Step 4/7: Fetching SSE official daily shares (%d/%d dates todo)...", len(todo), len(target_dates))
    if not todo:
        return

    def _fetch_with_retry(d: str) -> tuple[str, list[dict[str, Any]]]:
        for attempt in range(3):
            try:
                rows = fetch_sse_shares_for_date(d, sh_codes)
                if rows:
                    return d, rows
            except Exception as e:
                if attempt == 2:
                    logger.warning("SSE %s failed after 3 attempts: %s", d, e)
            time.sleep(0.3 * (attempt + 1))
        return d, []

    batch: list[tuple[Any, ...]] = []
    failed_dates: list[str] = []
    now = _now_str()
    done = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_fetch_with_retry, d): d for d in todo}
        for fut in as_completed(futs):
            d, rows = fut.result()
            done += 1
            if not rows:
                failed_dates.append(d)
            for r in rows:
                batch.append((r["total_shares"], r["share_source"], now, r["trade_date"], r["code"]))
            if len(batch) >= 2000:
                conn.executemany(
                    "UPDATE etf_daily SET total_shares=?, share_source=?, updated_at=? WHERE trade_date=? AND code=?",
                    batch,
                )
                conn.commit()
                batch.clear()
            if done % 150 == 0 or done == len(todo):
                elapsed = time.time() - t0
                logger.info("  SSE shares %d/%d dates (%.1fs, failed=%d)", done, len(todo), elapsed, len(failed_dates))
    if batch:
        conn.executemany(
            "UPDATE etf_daily SET total_shares=?, share_source=?, updated_at=? WHERE trade_date=? AND code=?",
            batch,
        )
        conn.commit()
    if failed_dates:
        logger.warning("SSE failed dates (%d): %s", len(failed_dates), sorted(failed_dates)[:15])


def step_szse_shares(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    share_start: str,
    end_date: str,
    resume: bool = True,
) -> None:
    sz_codes = {e["code"] for e in cfg["etfs"] if e["exchange"].upper() == "SZ"}
    dt_start = datetime.strptime(share_start, "%Y-%m-%d")
    dt_end = datetime.strptime(end_date, "%Y-%m-%d")
    chunks: list[tuple[str, str]] = []
    cur = dt_start
    while cur <= dt_end:
        nxt = min(dt_end, cur + timedelta(days=44))
        chunks.append((cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")))
        cur = nxt + timedelta(days=1)

    if resume:
        existing_counts = dict(
            conn.execute(
                "SELECT trade_date, COUNT(*) FROM etf_daily WHERE exchange='SZ' AND total_shares IS NOT NULL GROUP BY trade_date"
            ).fetchall()
        )
        expected_counts = dict(
            conn.execute(
                "SELECT trade_date, COUNT(*) FROM etf_daily WHERE exchange='SZ' GROUP BY trade_date"
            ).fetchall()
        )
        todo_chunks = []
        for s, e in chunks:
            need = any(
                existing_counts.get(d, 0) < cnt
                for d, cnt in expected_counts.items()
                if s <= d <= e
            )
            if need:
                todo_chunks.append((s, e))
    else:
        todo_chunks = chunks

    logger.info("Step 5/7: Fetching SZSE official daily shares (%d/%d chunks todo)...", len(todo_chunks), len(chunks))
    now = _now_str()
    total_written = 0
    for idx, (s, e) in enumerate(todo_chunks, 1):
        rows: list[dict[str, Any]] = []
        for attempt in range(3):
            try:
                rows = fetch_szse_shares_range(s, e, sz_codes)
                if rows:
                    break
            except Exception as ex:
                logger.warning("SZSE %s~%s attempt %d err: %s", s, e, attempt + 1, ex)
            time.sleep(0.5 * (attempt + 1))
        if rows:
            conn.executemany(
                "UPDATE etf_daily SET total_shares=?, share_source=?, updated_at=? WHERE trade_date=? AND code=?",
                [(r["total_shares"], r["share_source"], now, r["trade_date"], r["code"]) for r in rows],
            )
            conn.commit()
            total_written += len(rows)
        if idx % 10 == 0 or idx == len(todo_chunks):
            logger.info("  SZSE chunks %d/%d (%s~%s, total rows=%d)", idx, len(todo_chunks), s, e, total_written)


def _fetch_top10_all_periods_one(etf: dict[str, Any], entities_cfg: list[dict[str, Any]], min_rd: str) -> list[tuple[Any, ...]]:
    code = etf["code"]
    now = _now_str()
    all_items: list[dict[str, Any]] = []
    for page in range(1, 5):
        try:
            resp = request_with_fallback(
                "GET",
                "https://datacenter-web.eastmoney.com/api/data/v1/get",
                params={
                    "reportName": "RPT_F10_FUND_HOLDERTOP10",
                    "columns": "ALL",
                    "filter": f'(SECURITY_CODE="{code}")',
                    "sortColumns": "REPORT_DATE,HOLDER_RANK",
                    "sortTypes": "-1,1",
                    "pageSize": "100",
                    "pageNumber": str(page),
                },
                timeout=12.0,
            )
            js = resp.json()
            data = (js.get("result") or {}).get("data") or []
            if not data:
                break
            all_items.extend(data)
            oldest = min(str(x.get("REPORT_DATE", ""))[:10] for x in data)
            if oldest < min_rd or len(data) < 100:
                break
        except Exception as e:
            logger.warning("Top10 fetch failed %s page %d: %s", code, page, e)
            break

    # 按 (report_date, holder_rank) 保留完整逐行，缺失 rank 时按顺序补号
    rows: list[tuple[Any, ...]] = []
    rank_counter: dict[str, int] = {}
    for item in all_items:
        rd = str(item.get("REPORT_DATE", ""))[:10]
        if len(rd) != 10 or rd < min_rd:
            continue
        hname = str(item.get("ORG_NAME") or "").strip()
        if not hname:
            continue
        raw_rank = item.get("HOLDER_RANK")
        hrank: int | None = None
        if raw_rank is not None:
            try:
                f_rank = float(raw_rank)
                if f_rank.is_integer() and int(f_rank) > 0:
                    hrank = int(f_rank)
            except (TypeError, ValueError):
                hrank = None
        if hrank is None:
            rank_counter[rd] = rank_counter.get(rd, 0) + 1
            hrank = 100 + rank_counter[rd]
        ent_lbl, ent_cat = match_national_team_entity(hname, entities_cfg)
        rows.append(
            (
                code,
                etf["name"],
                rd,
                hrank,
                hname,
                str(item.get("HOLDER_TYPE") or "").strip(),
                _parse_float(item.get("HOLD_SHARE")),
                _parse_float(item.get("HOLD_SHARE_RATIO")),
                ent_lbl,
                ent_cat,
                _statutory_published_at(rd),
                "eastmoney_top10",
                now,
            )
        )
    return rows


def classify_cyrjg_structure(
    inst_pct: float | None,
    indiv_pct: float | None,
    internal_pct: float | None,
    tot_yi: float | None,
) -> tuple[int, float | None, float | None]:
    """统一判定东财 cyrjg 机构比例是否包含内部/联接基金，并输出一致口径的宽/直持机构份额。

    口径统一约定（全 31 只 ETF 一致）：
      - wide_inst_shares   : 含联接/内部在内的机构总份额上界
      - direct_inst_shares : 剔除联接/内部后的直接机构份额上界
      - inst_includes_internal:
          1 = inst_pct + indiv_pct ≈ 100%（且更接近 100%）且 internal_pct > 0.2%，说明 inst 已含联接
          0 = inst_pct + indiv_pct + internal_pct ≈ 100%（或 internal <= 0.2%），说明 inst 不含联接
         -1 = 无法归类，保守将 wide 与 direct 均置为 inst_pct 对应份额
    """
    if tot_yi is None or tot_yi <= 0 or inst_pct is None:
        return -1, None, None
    indiv = indiv_pct or 0.0
    intern = internal_pct or 0.0
    s2 = inst_pct + indiv
    s3 = s2 + intern
    d2 = abs(s2 - 100.0)
    d3 = abs(s3 - 100.0)

    if intern > 0.2 and d2 <= 1.2 and d2 < d3:
        # 机构 + 个人 ≈ 100%（严格优于三项和），说明机构比例已包含联接基金
        wide_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
        direct_sh = round(tot_yi * 1e8 * max(0.0, inst_pct - intern) / 100.0, 2)
        return 1, wide_sh, direct_sh
    if d3 <= 1.2 or (d2 <= 1.2 and intern <= 0.2):
        # 机构 + 个人 + 内部(联接) ≈ 100%，说明机构比例已剔除联接；宽上界需加回 internal_pct 以保持跨标的口径一致
        direct_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
        wide_sh = round(tot_yi * 1e8 * min(100.0, inst_pct + intern) / 100.0, 2)
        return 0, wide_sh, direct_sh
    fallback_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
    return -1, fallback_sh, fallback_sh


def _fetch_cyrjg_one(code: str, min_rd: str) -> list[tuple[Any, ...]]:
    now = _now_str()
    try:
        resp = request_with_fallback(
            "GET",
            "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
            params={"type": "cyrjg", "code": code},
            headers={"Referer": f"https://fundf10.eastmoney.com/cyrjg_{code}.html"},
            timeout=12.0,
        )
        trs = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.S)
        rows: list[tuple[Any, ...]] = []
        for tr in trs:
            tds = [_clean_tag(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(tds) < 5:
                continue
            rd = tds[0][:10]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", rd) or rd < min_rd:
                continue
            inst_pct = _parse_float(tds[1])
            indiv_pct = _parse_float(tds[2])
            internal_pct = _parse_float(tds[3])
            tot_yi = _parse_float(tds[4])
            inst_inc, wide_sh, direct_sh = classify_cyrjg_structure(
                inst_pct, indiv_pct, internal_pct, tot_yi
            )
            rows.append(
                (
                    code,
                    rd,
                    inst_pct,
                    indiv_pct,
                    internal_pct,
                    tot_yi,
                    inst_inc,
                    wide_sh,
                    direct_sh,
                    _statutory_published_at(rd),
                    "eastmoney_cyrjg",
                    now,
                )
            )
        return rows
    except Exception as e:
        logger.warning("cyrjg failed for %s: %s", code, e)
        return []


def _fetch_gmbd_one(code: str, min_rd: str) -> list[tuple[Any, ...]]:
    now = _now_str()
    try:
        resp = request_with_fallback(
            "GET",
            "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
            params={"type": "gmbd", "code": code},
            headers={"Referer": f"https://fundf10.eastmoney.com/gmbd_{code}.html"},
            timeout=12.0,
        )
        trs = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.S)
        rows: list[tuple[Any, ...]] = []
        for tr in trs:
            tds = [_clean_tag(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(tds) < 6:
                continue
            rd = tds[0][:10]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", rd) or rd < min_rd:
                continue
            rows.append(
                (
                    code,
                    rd,
                    _parse_float(tds[1]),
                    _parse_float(tds[2]),
                    _parse_float(tds[3]),
                    _parse_float(tds[4]),
                    _parse_float(tds[5]),
                    _quarter_statutory_published_at(rd),
                    "eastmoney_gmbd",
                    now,
                )
            )
        return rows
    except Exception as e:
        logger.warning("gmbd failed for %s: %s", code, e)
        return []


def step_holdings_and_structure(conn: sqlite3.Connection, cfg: dict[str, Any]) -> None:
    logger.info("Step 6/7: Fetching multi-year Top-10 holders (rank-keyed), cyrjg holder structure, and gmbd gross flows...")
    etfs = cfg["etfs"]
    entities_cfg = cfg.get("national_team_entities", [])

    top10_rows: list[tuple[Any, ...]] = []
    cyrjg_rows: list[tuple[Any, ...]] = []
    gmbd_rows: list[tuple[Any, ...]] = []

    with ThreadPoolExecutor(max_workers=6) as pool:
        f_top = {pool.submit(_fetch_top10_all_periods_one, e, entities_cfg, "2020-12-31"): e["code"] for e in etfs}
        f_cyr = {pool.submit(_fetch_cyrjg_one, e["code"], "2020-12-31"): e["code"] for e in etfs}
        f_gmb = {pool.submit(_fetch_gmbd_one, e["code"], "2021-06-30"): e["code"] for e in etfs}
        for f in as_completed(f_top):
            top10_rows.extend(f.result())
        for f in as_completed(f_cyr):
            cyrjg_rows.extend(f.result())
        for f in as_completed(f_gmb):
            gmbd_rows.extend(f.result())

    conn.executemany(
        """
        INSERT INTO etf_holdings_raw (
            code, etf_name, report_date, holder_rank, holder_name, holder_type,
            hold_shares, hold_ratio, entity_label, entity_category, published_at, source, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code, report_date, holder_rank) DO UPDATE SET
            holder_name=excluded.holder_name, holder_type=excluded.holder_type,
            hold_shares=excluded.hold_shares, hold_ratio=excluded.hold_ratio,
            entity_label=excluded.entity_label, entity_category=excluded.entity_category,
            published_at=excluded.published_at, updated_at=excluded.updated_at
        """,
        top10_rows,
    )
    conn.executemany(
        """
        INSERT INTO etf_holder_structure (
            code, report_date, inst_pct, indiv_pct, internal_pct, total_shares_yi,
            inst_includes_internal, wide_inst_shares, direct_inst_shares, published_at, source, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code, report_date) DO UPDATE SET
            inst_pct=excluded.inst_pct, indiv_pct=excluded.indiv_pct, internal_pct=excluded.internal_pct,
            total_shares_yi=excluded.total_shares_yi, inst_includes_internal=excluded.inst_includes_internal,
            wide_inst_shares=excluded.wide_inst_shares, direct_inst_shares=excluded.direct_inst_shares,
            published_at=excluded.published_at, updated_at=excluded.updated_at
        """,
        cyrjg_rows,
    )
    conn.executemany(
        """
        INSERT INTO etf_gross_flows (
            code, report_date, period_creation_yi, period_redemption_yi,
            end_shares_yi, end_nav_yi, nav_chg_pct, published_at, source, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code, report_date) DO UPDATE SET
            period_creation_yi=excluded.period_creation_yi, period_redemption_yi=excluded.period_redemption_yi,
            end_shares_yi=excluded.end_shares_yi, end_nav_yi=excluded.end_nav_yi,
            nav_chg_pct=excluded.nav_chg_pct, published_at=excluded.published_at, updated_at=excluded.updated_at
        """,
        gmbd_rows,
    )
    conn.commit()
    logger.info("Holdings done: top10_raw=%d rows, cyrjg=%d rows, gmbd=%d rows", len(top10_rows), len(cyrjg_rows), len(gmbd_rows))


def step_announcements(conn: sqlite3.Connection) -> None:
    logger.info("Step 7/7: Fetching 5-year CNINFO announcements...")
    now = _now_str()
    anns = fetch_cninfo_announcements(lookback_days=1900)
    conn.executemany(
        """
        INSERT INTO announcements (ann_id, publish_date, title, org_name, matched_keyword, event_category, url, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ann_id) DO UPDATE SET
            event_category=excluded.event_category
        """,
        [
            (
                a["ann_id"],
                a["publish_date"],
                a["title"],
                a.get("org_name", ""),
                a.get("matched_keyword", ""),
                a.get("event_category", ""),
                a.get("url", ""),
                now,
            )
            for a in anns
        ],
    )
    conn.commit()
    logger.info("Announcements done: %d items", len(anns))


def run_audit(conn: sqlite3.Connection, db_path: Path) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    summary["db_path"] = str(db_path)
    summary["integrity_check"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
    summary["benchmark_daily"] = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date) FROM benchmark_daily"
    ).fetchone()
    summary["etf_daily"] = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date) FROM etf_daily"
    ).fetchone()
    summary["etf_shares"] = conn.execute(
        "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM etf_daily WHERE total_shares IS NOT NULL"
    ).fetchone()
    summary["etf_nav"] = conn.execute(
        "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM etf_daily WHERE nav IS NOT NULL"
    ).fetchone()
    summary["est_amount_rows"] = conn.execute(
        "SELECT COUNT(*) FROM etf_daily WHERE amount_is_estimated = 1"
    ).fetchone()[0]
    summary["holdings_raw_periods"] = conn.execute(
        "SELECT report_date, COUNT(*), COUNT(DISTINCT code) FROM etf_holdings_raw GROUP BY report_date ORDER BY report_date"
    ).fetchall()
    summary["holder_structure_2026h1"] = conn.execute(
        "SELECT COUNT(*), SUM(CASE WHEN inst_includes_internal=0 THEN 1 ELSE 0 END), SUM(CASE WHEN inst_includes_internal=1 THEN 1 ELSE 0 END) FROM etf_holder_structure WHERE report_date='2026-06-30'"
    ).fetchone()
    summary["gross_flows"] = conn.execute(
        "SELECT COUNT(*), MIN(report_date), MAX(report_date) FROM etf_gross_flows"
    ).fetchone()
    summary["announcements"] = conn.execute("SELECT COUNT(*) FROM announcements").fetchone()[0]
    summary["588000_2025_rows"] = conn.execute(
        "SELECT COUNT(*) FROM etf_holdings_raw WHERE code='588000' AND report_date='2025-12-31'"
    ).fetchone()[0]

    # 检测 5 年内所有拆合份/折算日（采用精确 NAV 折算因子 + 份额方向交叉确认，杜绝漏抓小比例折算与误报大额分红）
    splits = conn.execute(
        """
        WITH s AS (
            SELECT code, trade_date, close, nav, nav_pct_chg, total_shares, fhsp,
                   LAG(total_shares) OVER (PARTITION BY code ORDER BY trade_date) AS prev_sh,
                   LAG(close) OVER (PARTITION BY code ORDER BY trade_date) AS prev_cl,
                   LAG(nav) OVER (PARTITION BY code ORDER BY trade_date) AS prev_nav
            FROM etf_daily
            WHERE total_shares IS NOT NULL AND close > 0
        ),
        calc AS (
            SELECT *,
                   CASE WHEN prev_nav > 0 AND nav > 0 AND nav_pct_chg IS NOT NULL
                        THEN (prev_nav * (1.0 + nav_pct_chg / 100.0)) / nav
                        ELSE NULL END AS implied_a,
                   CASE WHEN prev_sh > 0 THEN total_shares / prev_sh ELSE NULL END AS sh_ratio
            FROM s
        )
        SELECT code, trade_date, prev_sh, total_shares, prev_cl, close, prev_nav, nav,
               ROUND(implied_a, 5) AS implied_a, ROUND(sh_ratio, 5) AS sh_ratio, fhsp
        FROM calc
        WHERE prev_sh > 0
          AND (
              (implied_a IS NOT NULL
               AND ABS(implied_a - 1.0) > 0.05
               AND COALESCE(fhsp, '') NOT LIKE '%分红%'
               AND (sh_ratio - 1.0) * (implied_a - 1.0) > 0
               AND ABS(sh_ratio / implied_a - 1.0) < ABS(sh_ratio - 1.0))
              OR (implied_a IS NULL
                  AND ABS(sh_ratio - 1.0) > 0.35
                  AND ABS((total_shares * close) / (prev_sh * prev_cl) - 1.0) < 0.08)
          )
        ORDER BY trade_date, code
        """
    ).fetchall()
    summary["detected_splits"] = splits

    now = _now_str()
    conn.execute(
        "INSERT OR REPLACE INTO build_meta (key, value, updated_at) VALUES (?, ?, ?)",
        ("audit_summary", json.dumps(summary, ensure_ascii=False, default=str), now),
    )
    conn.commit()
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Build independent 5-year offline backtest SQLite DB")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Target SQLite path")
    parser.add_argument("--start-date", default="2021-07-01", help="Warmup OHLCV/NAV start date")
    parser.add_argument("--share-start", default="2021-10-01", help="Official shares start date")
    parser.add_argument("--end-date", default="2026-11-27", help="End date")
    parser.add_argument("--no-resume", action="store_true", help="Force re-fetch all share dates")
    args = parser.parse_args()

    cfg = load_watchlist()
    args.db = require_work_db(args.db)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Building independent 5-year offline backtest DB at: %s", args.db)
    t_all = time.time()

    conn = sqlite3.connect(str(args.db))
    try:
        init_backtest_schema(conn)
        hs300_dates = step_benchmarks(conn, cfg, args.start_date, args.end_date)
        step_etf_daily_ohlcv(conn, cfg, args.start_date, args.end_date)
        step_etf_nav(conn, cfg, args.start_date, args.end_date)
        step_sse_shares(conn, cfg, hs300_dates, args.share_start, resume=not args.no_resume)
        step_szse_shares(conn, cfg, args.share_start, args.end_date, resume=not args.no_resume)
        step_holdings_and_structure(conn, cfg)
        step_announcements(conn)

        summary = run_audit(conn, args.db)
        logger.info("=== 5-YEAR BACKTEST DB AUDIT (%.1fs) ===", time.time() - t_all)
        for k, v in summary.items():
            if k == "holdings_raw_periods":
                logger.info("  holdings_raw_periods (%d periods): %s ... %s", len(v), v[:3], v[-4:])
            else:
                logger.info("  %s: %s", k, v)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
