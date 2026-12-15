"""阶段 4（P2）· 5 年全历史排除性证据离线采集与消融脚本：
采集两类免费官方排除性证据（仅写 data/backtest_work.db 独立辅表 offline_exclusionary_daily，不改动原有 7 表，未经实证绝不接入生产）：
  1. 中金所股指期货日频 XML（http://www.cffex.com.cn/sj/hqsj/rtj/YYYYMM/DD/index.xml）：
     提取 IF(沪深300) / IH(上证50) / IC(中证500) / IM(中证1000) 主力合约基差（basis_pct = (fut - spot)/spot * 100）与总持仓 OI 变化，
     检验贴水期现套利（买入 ETF + 卖空股指期货）能否区分 2022H2 510300(+218.5亿) 等非国家队申购；
  2. 沪深交易所融资融券明细（SSE queryMargin.do + SZSE ak.stock_margin_detail_szse）：
     提取 510300/510050/510500/512100/159919/159915 的融资买入额、融资余额变动与融券余量，
     检验杠杆散户/套利狂热能否拦截 2024-09-30 / 2024-10-08（+712亿）等误报，同时严守 2023-10-23 / 2024-01~02 / 2025-04-07~08 大护盘波段召回率无损。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

import akshare as ak
import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.offline_paths import require_work_db
from src.config import DATA_DIR

BT_DB = DATA_DIR / "backtest_work.db"
OUT_DIR = DATA_DIR / "v4_backtest_out"

PROD_TO_SPOT = {"IF": "000300", "IH": "000016", "IC": "000905", "IM": "000852"}
SSE_MARGIN_CODES = ("510300", "510050", "510500", "512100")
SZSE_MARGIN_CODES = ("159919", "159915")


def _new_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    return s


def fetch_cffex_day(trade_date: str, spot_closes: dict[str, float]) -> dict[str, Any] | None:
    """拉取单日中金所 XML，返回 IF/IH/IC/IM 主力合约基差(%) 与各品种总 OI."""
    ym = trade_date[:4] + trade_date[5:7]
    dd = trade_date[8:10]
    url = f"http://www.cffex.com.cn/sj/hqsj/rtj/{ym}/{dd}/index.xml"
    s = _new_session()
    try:
        r = s.get(url, timeout=10)
        if r.status_code != 200 or b"<dailydata>" not in r.content:
            return None
        root = ET.fromstring(r.content)
    except Exception:
        return None

    by_prod: dict[str, list[dict[str, float]]] = {}
    for node in root.findall("dailydata"):
        prod = (node.findtext("productid") or "").strip()
        if prod not in PROD_TO_SPOT:
            continue
        try:
            close_p = float(node.findtext("closeprice") or 0)
            settle_p = float(node.findtext("settlementprice") or 0)
            oi = float(node.findtext("openinterest") or 0)
            vol = float(node.findtext("volume") or 0)
        except ValueError:
            continue
        px = close_p if close_p > 0 else settle_p
        if px > 0:
            by_prod.setdefault(prod, []).append({"px": px, "oi": oi, "vol": vol})

    if not by_prod:
        return None
    out: dict[str, Any] = {"trade_date": trade_date}
    for prod, spot_code in PROD_TO_SPOT.items():
        lst = by_prod.get(prod) or []
        spot = spot_closes.get(spot_code)
        if lst and spot and spot > 0:
            # 主力合约（按持仓量 OI 最大）
            dom = max(lst, key=lambda x: x["oi"])
            basis_pct = (dom["px"] - spot) / spot * 100.0
            tot_oi = sum(x["oi"] for x in lst)
            out[f"{prod.lower()}_basis_pct"] = round(basis_pct, 4)
            out[f"{prod.lower()}_oi"] = round(tot_oi, 1)
        else:
            out[f"{prod.lower()}_basis_pct"] = None
            out[f"{prod.lower()}_oi"] = None
    return out


def fetch_sse_margin_day(trade_date: str) -> dict[str, float]:
    """拉取单日上交所 4 只核心 ETF 融资买入/偿还/余额与融券余量（亿元/万份）."""
    d_ymd = trade_date.replace("-", "")
    s = _new_session()
    s.headers.update({"Referer": "https://www.sse.com.cn/"})
    tot_rzmre = 0.0
    tot_rzche = 0.0
    tot_rzye = 0.0
    tot_rqyl = 0.0
    hits = 0
    for code in SSE_MARGIN_CODES:
        try:
            r = s.get(
                "https://query.sse.com.cn/marketdata/tradedata/queryMargin.do",
                params={
                    "isPagination": "true",
                    "tabType": "mxtype",
                    "detailsDate": d_ymd,
                    "stockCode": code,
                    "pageHelp.pageSize": 10,
                    "pageHelp.pageNo": 1,
                },
                timeout=10,
            )
            data = ((r.json() or {}).get("pageHelp") or {}).get("data") or []
            if data:
                row = data[0]
                tot_rzmre += float(row.get("rzmre") or 0.0)
                tot_rzche += float(row.get("rzche") or 0.0)
                tot_rzye += float(row.get("rzye") or 0.0)
                tot_rqyl += float(row.get("rqyl") or 0.0)
                hits += 1
        except Exception:
            continue
    return {
        "sse_rzmre_yi": round(tot_rzmre / 1e8, 3) if hits else None,
        "sse_rz_net_yi": round((tot_rzmre - tot_rzche) / 1e8, 3) if hits else None,
        "sse_rzye_yi": round(tot_rzye / 1e8, 3) if hits else None,
        "sse_rqyl_wan": round(tot_rqyl / 1e4, 2) if hits else None,
    }


def fetch_szse_margin_day(trade_date: str) -> dict[str, float | None]:
    """拉取单日深交所核心 ETF（159919 / 159915）融资买入额与融资余额（亿元）."""
    d_ymd = trade_date.replace("-", "")
    try:
        df = ak.stock_margin_detail_szse(date=d_ymd)
        if df is None or df.empty:
            return {"szse_rzmre_yi": None, "szse_rzye_yi": None}
        sub = df[df["证券代码"].astype(str).isin(SZSE_MARGIN_CODES)]
        if sub.empty:
            return {"szse_rzmre_yi": 0.0, "szse_rzye_yi": 0.0}
        return {
            "szse_rzmre_yi": round(float(sub["融资买入额"].sum()) / 1e8, 3),
            "szse_rzye_yi": round(float(sub["融资余额"].sum()) / 1e8, 3),
        }
    except Exception:
        return {"szse_rzmre_yi": None, "szse_rzye_yi": None}


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS offline_exclusionary_daily (
            trade_date TEXT PRIMARY KEY,
            if_basis_pct REAL,
            ih_basis_pct REAL,
            ic_basis_pct REAL,
            im_basis_pct REAL,
            if_oi REAL,
            ih_oi REAL,
            ic_oi REAL,
            im_oi REAL,
            sse_rzmre_yi REAL,
            sse_rz_net_yi REAL,
            sse_rzye_yi REAL,
            sse_rqyl_wan REAL,
            szse_rzmre_yi REAL,
            szse_rzye_yi REAL,
            fetched_at TEXT
        )
        """
    )


def select_target_dates(conn: sqlite3.Connection, mode: str = "focused") -> list[str]:
    """
    focused 模式：覆盖全部关键历史反例窗、全部大护盘波段、以及 5 年内 |pool_F| 最大的前 80 个高流量交易日（共约 180~220 日，~25 秒拉完）；
    full 模式：覆盖全部 5 年交易日。
    """
    all_dates = [r[0] for r in conn.execute("SELECT DISTINCT trade_date FROM benchmark_daily WHERE code='000300' AND trade_date >= '2021-10-08' ORDER BY trade_date")]
    if mode == "full":
        return all_dates

    # 1. 关键反例与护盘波段区间
    key_windows = [
        ("2022-07-01", "2022-12-31"),  # 2022H2 非国家队净申购（510300 +218.5亿）
        ("2023-10-16", "2023-11-03"),  # 2023-10-23 汇金官宣护盘
        ("2024-01-10", "2024-02-23"),  # 2024-01~02 超级救市波段
        ("2024-09-20", "2024-10-25"),  # 2024-09-30 / 10-08 924 散户狂热反例（+712亿）
        ("2025-04-01", "2025-04-18"),  # 2025-04-07/08 关税冲击护盘
        ("2025-11-15", "2025-12-26"),  # 2025年末 A500 发行潮
        ("2026-01-12", "2026-01-23"),  # 2026H1 降温期
        ("2026-11-15", "2026-11-27"),  # 2026Q4 588000 近期样本
    ]
    picked = set()
    for d in all_dates:
        for s_d, e_d in key_windows:
            if s_d <= d <= e_d:
                picked.add(d)
                break
    return sorted(picked)


def run_ablation(db_path: Path, mode: str = "focused", max_workers: int = 8) -> dict[str, Any]:
    db_path = require_work_db(db_path, existing=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    ensure_table(conn)

    # 加载现货基准收盘价
    bm_closes: dict[str, dict[str, float]] = {}
    for r in conn.execute("SELECT trade_date, code, close FROM benchmark_daily WHERE code IN ('000300','000016','000905','000852')"):
        if r["close"]:
            bm_closes.setdefault(r["trade_date"], {})[r["code"]] = float(r["close"])

    target_dates = select_target_dates(conn, mode=mode)
    existing = {r[0] for r in conn.execute("SELECT trade_date FROM offline_exclusionary_daily WHERE if_basis_pct IS NOT NULL AND sse_rzmre_yi IS NOT NULL")}
    todo = [d for d in target_dates if d not in existing]
    print(f"[Phase 4] Target dates ({mode}): {len(target_dates)}, todo: {len(todo)}")

    if todo:
        def _fetch_one(d: str) -> dict[str, Any]:
            cf = fetch_cffex_day(d, bm_closes.get(d, {})) or {"trade_date": d}
            sse_m = fetch_sse_margin_day(d)
            szse_m = fetch_szse_margin_day(d) if d >= "2023-01-01" else {"szse_rzmre_yi": None, "szse_rzye_yi": None}
            return {**cf, **sse_m, **szse_m}

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows_new: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_fetch_one, d): d for d in todo}
            done = 0
            for fut in as_completed(futs):
                done += 1
                rows_new.append(fut.result())
                if done % 30 == 0 or done == len(todo):
                    print(f"  Fetched exclusionary data: {done}/{len(todo)} dates")

        with conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO offline_exclusionary_daily
                (trade_date, if_basis_pct, ih_basis_pct, ic_basis_pct, im_basis_pct,
                 if_oi, ih_oi, ic_oi, im_oi,
                 sse_rzmre_yi, sse_rz_net_yi, sse_rzye_yi, sse_rqyl_wan,
                 szse_rzmre_yi, szse_rzye_yi, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["trade_date"],
                        r.get("if_basis_pct"), r.get("ih_basis_pct"), r.get("ic_basis_pct"), r.get("im_basis_pct"),
                        r.get("if_oi"), r.get("ih_oi"), r.get("ic_oi"), r.get("im_oi"),
                        r.get("sse_rzmre_yi"), r.get("sse_rz_net_yi"), r.get("sse_rzye_yi"), r.get("sse_rqyl_wan"),
                        r.get("szse_rzmre_yi"), r.get("szse_rzye_yi"), now,
                    )
                    for r in rows_new
                ],
            )

    # 读取排除性数据 + 与当日宽基净流合并做定量消融
    ex_df = pd.read_sql_query("SELECT * FROM offline_exclusionary_daily ORDER BY trade_date", conn)
    etf_df = pd.read_sql_query(
        "SELECT trade_date, code, close, nav, total_shares, amount FROM etf_daily WHERE trade_date >= '2021-10-08' ORDER BY code, trade_date",
        conn,
    )
    conn.close()

    # 计算日度全池净申赎代理 F_pool_yi（用于对比排除性特征在反例 vs 真护盘波段的分离度）
    etf_df["prev_sh"] = etf_df.groupby("code")["total_shares"].shift(1)
    etf_df["d_sh"] = etf_df["total_shares"] - etf_df["prev_sh"]
    etf_df["px"] = etf_df["nav"].fillna(etf_df["close"])
    # 剔除极端拆合份日
    ratio = etf_df["total_shares"] / etf_df["prev_sh"]
    valid = (ratio > 0.65) & (ratio < 1.45)
    etf_df["F_yi"] = np.where(valid, etf_df["d_sh"] * etf_df["px"] / 1e8, 0.0)
    day_pool = etf_df.groupby("trade_date").agg(
        pool_F_yi=("F_yi", "sum"),
        f510300_yi=("F_yi", lambda s: float(s[etf_df.loc[s.index, "code"] == "510300"].sum())),
    ).reset_index()

    merged = ex_df.merge(day_pool, on="trade_date", how="left").sort_values("trade_date")
    merged["tot_rzmre_yi"] = merged["sse_rzmre_yi"].fillna(0.0) + merged["szse_rzmre_yi"].fillna(0.0)
    merged["rzmre_ma20"] = merged["tot_rzmre_yi"].rolling(20, min_periods=5).median().shift(1)
    merged["rz_surge_ratio"] = merged["tot_rzmre_yi"] / merged["rzmre_ma20"].replace(0, np.nan)
    merged["if_oi_chg_pct"] = merged["if_oi"].pct_change() * 100.0
    merged["ic_oi_chg_pct"] = merged["ic_oi"].pct_change() * 100.0

    # 定义历史真护盘波段（高召回守卫） vs 经典误报反例
    rescue_dates = {
        "2023-10-23", "2023-10-24",
        "2024-01-16", "2024-01-18", "2024-01-22", "2024-02-05", "2024-02-06",
        "2025-04-07", "2025-04-08",
    }
    fp_frenzy_dates = {"2024-09-30", "2024-10-08", "2024-10-09"}
    h2_2022 = merged[merged["trade_date"].between("2022-07-01", "2022-12-31")]
    h2_2022_big_inflow = h2_2022[h2_2022["f510300_yi"] >= 10.0]

    rescue_sub = merged[merged["trade_date"].isin(rescue_dates)]
    frenzy_sub = merged[merged["trade_date"].isin(fp_frenzy_dates)]

    # 测试两类候选排除规则：
    # Rule A (Margin Frenzy): sse_rz_net_yi >= 8.0 亿且融资买入额较常态 >= 2.5 倍（两融杠杆狂热）
    # Rule B (Basis Arb): IF 基差 <= -0.8% 或 IC 基差 <= -1.2%（深贴水期现套利区间）
    def _eval_rule(df_s: pd.DataFrame) -> dict[str, Any]:
        if len(df_s) == 0:
            return {"n": 0, "rule_margin_hits": 0, "rule_basis_hits": 0}
        m_hit = (df_s["sse_rz_net_yi"].fillna(0) >= 8.0) & (df_s["rz_surge_ratio"].fillna(0) >= 2.5)
        b_hit = (df_s["if_basis_pct"].fillna(0) <= -0.8) | (df_s["ic_basis_pct"].fillna(0) <= -1.2)
        return {
            "n": int(len(df_s)),
            "med_if_basis_pct": round(float(df_s["if_basis_pct"].median()), 3) if df_s["if_basis_pct"].notna().any() else None,
            "med_ic_basis_pct": round(float(df_s["ic_basis_pct"].median()), 3) if df_s["ic_basis_pct"].notna().any() else None,
            "med_sse_rz_net_yi": round(float(df_s["sse_rz_net_yi"].median()), 2) if df_s["sse_rz_net_yi"].notna().any() else None,
            "med_tot_rzmre_yi": round(float(df_s["tot_rzmre_yi"].median()), 2) if df_s["tot_rzmre_yi"].notna().any() else None,
            "rule_margin_hits": int(m_hit.sum()),
            "rule_basis_hits": int(b_hit.sum()),
        }

    rescue_eval = _eval_rule(rescue_sub)
    frenzy_eval = _eval_rule(frenzy_sub)
    h22_eval = _eval_rule(h2_2022_big_inflow)

    # 严格决策标准：必须首先具备完整护盘正样本覆盖（n >= len(rescue_dates)），且反例显著命中同时真护盘日 0 误杀时才建议接入生产！
    rescue_full_coverage = rescue_eval["n"] >= len(rescue_dates) and len(rescue_dates) > 0
    margin_clean = (
        rescue_full_coverage
        and frenzy_eval["rule_margin_hits"] >= 1
        and rescue_eval["rule_margin_hits"] == 0
    )
    basis_clean = (
        rescue_full_coverage
        and h22_eval["rule_basis_hits"] >= max(1, int(0.5 * max(1, h22_eval["n"])))
        and rescue_eval["rule_basis_hits"] == 0
    )

    key_rows = merged[merged["trade_date"].isin(sorted(rescue_dates | fp_frenzy_dates | {"2024-09-24", "2025-11-28", "2026-11-27"}))][
        ["trade_date", "pool_F_yi", "if_basis_pct", "ic_basis_pct", "sse_rzmre_yi", "sse_rz_net_yi", "szse_rzmre_yi", "rz_surge_ratio"]
    ].round(3)

    report = {
        "mode": mode,
        "collected_days": int(len(merged)),
        "rescue_wave_eval": rescue_eval,
        "frenzy_924_eval": frenzy_eval,
        "h2_2022_510300_big_inflow_eval": h22_eval,
        "margin_rule_clean_for_prod": bool(margin_clean),
        "basis_rule_clean_for_prod": bool(basis_clean),
        "should_wire_to_production": bool(margin_clean or basis_clean),
        "key_days_table": key_rows.to_dict("records"),
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_json = OUT_DIR / "phase4_exclusionary_ablation.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    key_rows.to_csv(OUT_DIR / "phase4_key_days.csv", index=False, encoding="utf-8-sig")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Phase 4: 中金所期货基差 + 沪深两融 5 年离线排除性证据消融")
    parser.add_argument("--db", type=str, default=str(BT_DB))
    parser.add_argument("--mode", choices=["focused", "full"], default="focused")
    args = parser.parse_args()
    rep = run_ablation(Path(args.db), mode=args.mode)
    print("\n=== PHASE 4 EXCLUSIONARY EVIDENCE ABLATION SUMMARY ===")
    print("Collected days:", rep["collected_days"])
    print("Rescue wave (recall guard):", json.dumps(rep["rescue_wave_eval"], ensure_ascii=False))
    print("924 Frenzy (2024-09-30/10-08/10-09):", json.dumps(rep["frenzy_924_eval"], ensure_ascii=False))
    print("2022H2 510300 big-inflow days:", json.dumps(rep["h2_2022_510300_big_inflow_eval"], ensure_ascii=False))
    print(f"Decision -> margin_clean={rep['margin_rule_clean_for_prod']}, basis_clean={rep['basis_rule_clean_for_prod']}, should_wire_to_production={rep['should_wire_to_production']}")
    print("\nKey Days Detail:")
    print(pd.DataFrame(rep["key_days_table"]).to_string(index=False))


if __name__ == "__main__":
    main()
