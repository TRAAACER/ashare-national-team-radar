"""
GJDJK v4.1.1 独立方向精确率对比回测与季频实名归属链构建工具：
  1. 构建 2021Q1–2025Q4 季报 >=20% 匿名大户 -> 半年报/年报实名持有人归属链（严格排除 2026Q1+ 与联接基金，
     区分 NT_UNIQUE_MATCH / NON_NT_UNIQUE_MATCH / AMBIGUOUS / UNMATCHED），落地 quarterly_identity_chain.csv；
  2. 在隔离临时副本上运行真实生产引擎 NationalTeamAnalyzer，在完全相同的 5 年 VERIFIED 交易日集合上横向对比：
       - v4.0 (无精选对照池，Layer 1 accounting_verdict)
       - v4.1.0_top_alerts (有精选对照池，但顶层 verdict_code 与告警仍由 Layer 1 控制)
       - v4.1.0_l2_meta (v4.1.0 旧版 Layer 2 direction_code，含 has_official 压 CONFLICT / 缺省 HIGH_EVIDENCE_CORE)
       - v4.1.1_unified (统一终判 final_direction 驱动 verdict_code / 告警 / 看板 / 导出)
  3. 同步输出：
       - 审计季频真值上的买卖精确率、召回率、拒判/冲突率、静默期误报率与季度累计份数 MAE；
       - 历史标杆事件与反例（救市波段召回、924 狂热日单边拦截、2022H2 零买静默期误报、2024-06-19 港股主题范围误背书、QUIET 误标高证据核心）；
       - 输出 data/v4_backtest_out/direction_accuracy_comparison.json 与 quarterly_identity_chain.csv。
"""

from __future__ import annotations

import argparse
import itertools
import json
import shutil
import sqlite3
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.analyzer import NationalTeamAnalyzer
from src.db import Database
from src.fetchers.holdings_ann import classify_entity, load_policy_events_seed

BT_DB = ROOT / "data" / "backtest_5y.db"
PROD_DB = ROOT / "data" / "gjdjk.db"
OUT_DIR = ROOT / "data" / "v4_backtest_out"

QUARTER_BOUNDS = {
    "03-31": ("01-01", "03-31"),
    "06-30": ("04-01", "06-30"),
    "09-30": ("07-01", "09-30"),
    "12-31": ("10-01", "12-31"),
}

PREV_QUARTER = {}
NEXT_QUARTER = {}
_all_qs: list[str] = []
for _y in range(2020, 2027):
    for _mm in ("03-31", "06-30", "09-30", "12-31"):
        _all_qs.append(f"{_y}-{_mm}")
for _i in range(len(_all_qs)):
    if _i > 0:
        PREV_QUARTER[_all_qs[_i]] = _all_qs[_i - 1]
    if _i + 1 < len(_all_qs):
        NEXT_QUARTER[_all_qs[_i]] = _all_qs[_i + 1]


def _quarter_start(rd: str) -> str:
    yr, mmdd = rd[:4], rd[5:10]
    s_mmdd = QUARTER_BOUNDS.get(mmdd, ("01-01", mmdd))[0]
    return f"{yr}-{s_mmdd}"


def _shares_close(a: float | None, b: float | None) -> bool:
    if a is None or b is None or a <= 0 or b <= 0:
        return False
    tol = max(2000.0, 0.001 * max(a, b))
    return abs(a - b) <= tol


def build_quarterly_identity_chain(bt_db_path: Path = BT_DB) -> pd.DataFrame:
    """
    构建 2021Q1–2025Q4 季报 >=20% 匿名机构行与半年报/年报实名持有人归属链：
      - 严格仅使用 validation_eligible=1 且 report_date <= '2025-12-31'（绝不触碰 2026Q1+ 与联接行）；
      - 在 06-30 / 12-31 边界支持精确单账户匹配与同前缀主体合并匹配（如平安人寿多账户合并）；
      - 在 03-31 / 09-30 季报通过期初前向桥接（含季内折算因子）与期末后向桥接（对接下季期初）迭代传递并做闭合一致性校验；
      - 唯一匹配才标 NT_UNIQUE_MATCH / NON_NT_UNIQUE_MATCH，冲突或歧义标 AMBIGUOUS，未闭合标 UNMATCHED。
    """
    conn = sqlite3.connect(f"file:{bt_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # 1. 加载半年报/年报实名 Top-10 并用统一白名单分类（同时保留 published_at 供 label_release 归属延迟追踪）
    named_by_cr: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute(
        "SELECT code, report_date, published_at, holder_rank, holder_name, hold_shares, hold_ratio FROM etf_holdings_raw"
    ).fetchall():
        sh = float(r["hold_shares"] or 0.0)
        if sh <= 0:
            continue
        tier, label, _ = classify_entity(str(r["holder_name"] or ""))
        tier_class = "NT" if tier in ("A_HUIJIN", "B_POLICY") else "NON_NT"
        named_by_cr[(r["code"], r["report_date"])].append(
            {
                "holder_name": str(r["holder_name"] or ""),
                "parent_prefix": str(r["holder_name"] or "").split("-")[0].split("－")[0].strip(),
                "hold_shares": sh,
                "published_at": str(r["published_at"] or r["report_date"])[:10],
                "entity_tier": tier or "NON_NT",
                "entity_label": label or str(r["holder_name"] or "")[:24],
                "tier_class": tier_class,
            }
        )

    # 2. 检测每个 (code, quarter) 的季内折算总因子（用于跨折算桥接，如 510310 2024-09-20 2合1）
    q_split_factor: dict[tuple[str, str], float] = {}
    if True:
        # 从生产库读取已核实的 split_factor（若无则默认为 1.0）
        if PROD_DB.exists():
            pconn = sqlite3.connect(f"file:{PROD_DB}?mode=ro", uri=True)
            for c, td, sf in pconn.execute(
                "SELECT code, trade_date, split_factor FROM etf_daily WHERE flow_status = 'split_adjusted' AND split_factor IS NOT NULL AND ABS(split_factor - 1.0) > 0.01"
            ).fetchall():
                yr = td[:4]
                mm = int(td[5:7])
                q_rd = f"{yr}-03-31" if mm <= 3 else (f"{yr}-06-30" if mm <= 6 else (f"{yr}-09-30" if mm <= 9 else f"{yr}-12-31"))
                q_split_factor[(c, q_rd)] = q_split_factor.get((c, q_rd), 1.0) * float(sf)
            pconn.close()

    # 3. 加载全部 validation_eligible=1 且 <= 2025-12-31 的季报大额机构行
    q_rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT code, report_date, seq, investor_type, published_at,
                   opening_shares, purchase_shares, redemption_shares, closing_shares, closing_ratio_pct
            FROM etf_quarterly_large_holders
            WHERE validation_eligible = 1 AND parse_status = 'OK'
              AND is_feeder = 0 AND report_date <= '2025-12-31'
            ORDER BY code, report_date, seq
            """
        ).fetchall()
    ]
    conn.close()

    def _match_against_named(code: str, rd: str, target_shares: float | None) -> tuple[str, str, str, str]:
        """返回 (status, tier_class, label, anchor_pub_date)，status in {'UNIQUE','AMBIGUOUS','NONE'}."""
        if target_shares is None or target_shares <= 0:
            return "NONE", "", "", ""
        holders = named_by_cr.get((code, rd), [])
        if not holders:
            return "NONE", "", "", ""

        # (a) 单一实名账户精确匹配
        hits = [h for h in holders if _shares_close(target_shares, h["hold_shares"])]
        if len(hits) == 1:
            return "UNIQUE", hits[0]["tier_class"], hits[0]["entity_label"], hits[0]["published_at"]
        if len(hits) > 1:
            classes = {h["tier_class"] for h in hits}
            if len(classes) == 1:
                return "UNIQUE", hits[0]["tier_class"], hits[0]["entity_label"], max(h["published_at"] for h in hits)
            return "AMBIGUOUS", "", "多主体同份额冲突", ""

        # (b) 同前缀主体多账户合并匹配（如中国平安人寿自有+分红、中国人寿多产品等）
        by_parent: dict[tuple[str, str], float] = defaultdict(float)
        parent_lbl: dict[tuple[str, str], str] = {}
        parent_pub: dict[tuple[str, str], str] = {}
        for h in holders:
            key = (h["parent_prefix"], h["tier_class"])
            by_parent[key] += h["hold_shares"]
            parent_lbl[key] = h["entity_label"]
            parent_pub[key] = max(parent_pub.get(key, ""), h["published_at"])
        ghits = [(k, v) for k, v in by_parent.items() if _shares_close(target_shares, v)]
        if len(ghits) == 1:
            k = ghits[0][0]
            return "UNIQUE", k[1], f"{parent_lbl[k]}(合并账户)", parent_pub.get(k, rd)
        if len(ghits) > 1:
            classes = {k[0][1] for k in ghits}
            if len(classes) == 1:
                k = ghits[0][0]
                return "UNIQUE", k[1], f"{parent_lbl[k]}(合并账户)", parent_pub.get(k, rd)
            return "AMBIGUOUS", "", "多合并主体份额冲突", ""

        # (c) 同一 ETF 多个 NT 主体合并（如汇金投资 + 汇金资管极少数合并披露）
        nt_holders = [h for h in holders if h["tier_class"] == "NT"]
        nt_sum = sum(h["hold_shares"] for h in nt_holders)
        if nt_sum > 0 and _shares_close(target_shares, nt_sum):
            return "UNIQUE", "NT", "国家队主体(合并)", max(h["published_at"] for h in nt_holders)
        return "NONE", "", "", ""

    # 组织索引
    records: list[dict[str, Any]] = []
    by_cr_idx: dict[tuple[str, str], list[int]] = defaultdict(list)
    for idx, r in enumerate(q_rows):
        rec = {
            **r,
            "match_status": "UNMATCHED",
            "tier_class": "",
            "matched_entity": "",
            "match_method": "",
            "label_release": "",
            "split_factor_in_q": q_split_factor.get((r["code"], r["report_date"]), 1.0),
        }
        records.append(rec)
        by_cr_idx[(r["code"], r["report_date"])].append(idx)

    # Pass 1: 直接在半年报/年报边界（06-30 / 12-31）对 closing_shares 实名锚定，并对 03-31/09-30 用 prev_rd (12-31/06-30) 锚定 opening_shares
    for rec in records:
        c, rd = rec["code"], rec["report_date"]
        sf = rec["split_factor_in_q"]
        rec_pub = str(rec.get("published_at") or rd)[:10]
        votes: list[tuple[str, str, str, str]] = []  # (tier_class, label, method, release_dt)

        # 1a. 期末匹配当期半年报/年报
        if rd[5:10] in ("06-30", "12-31"):
            st, tc, lbl, apub = _match_against_named(c, rd, rec["closing_shares"])
            if st == "UNIQUE":
                votes.append((tc, lbl, f"direct_close@{rd}", max(rec_pub, apub or rd)))
            elif st == "AMBIGUOUS":
                rec["match_status"] = "AMBIGUOUS"
                rec["match_method"] = f"ambiguous_close@{rd}"
                continue

        # 1b. 期初匹配上一期半年报/年报（如 Q1 期初 -> prev FY；Q3 期初 -> H1；含季内折算调整）
        prev_rd = PREV_QUARTER.get(rd)
        if prev_rd and prev_rd[5:10] in ("06-30", "12-31") and (rec["opening_shares"] or 0.0) > 0:
            st_o, tc_o, lbl_o, apub_o = _match_against_named(c, prev_rd, rec["opening_shares"])
            if st_o == "NONE" and abs(sf - 1.0) > 0.01:
                st_o, tc_o, lbl_o, apub_o = _match_against_named(c, prev_rd, rec["opening_shares"] / sf)
            if st_o == "UNIQUE":
                votes.append((tc_o, lbl_o, f"direct_open@{prev_rd}", max(rec_pub, apub_o or prev_rd)))
            elif st_o == "AMBIGUOUS":
                rec["match_status"] = "AMBIGUOUS"
                rec["match_method"] = f"ambiguous_open@{prev_rd}"
                continue

        if votes:
            tcs = {v[0] for v in votes}
            if len(tcs) == 1:
                rec["tier_class"] = votes[0][0]
                rec["matched_entity"] = votes[0][1]
                rec["match_status"] = "NT_UNIQUE_MATCH" if votes[0][0] == "NT" else "NON_NT_UNIQUE_MATCH"
                rec["match_method"] = "+".join(v[2] for v in votes)
                rec["label_release"] = min(v[3] for v in votes)
            else:
                rec["match_status"] = "AMBIGUOUS"
                rec["match_method"] = "open_close_tier_conflict"

    # Pass 1b (A6): 半年报/年报边界 1-to-2 精确整数子集合并闭合（覆盖如 510330 2024Q1 双分账户与中央汇金投资精确闭合）
    subset_conflicts: set[int] = set()

    def _subsets_1_2(items: list[int]) -> list[tuple[int, ...]]:
        return [s for n in (1, 2) for s in itertools.combinations(items, n)]

    def _mark_nt_subset(ids: tuple[int, ...], rel_dt: str, method: str, entity: str) -> bool:
        changed_any = False
        for idx_i in ids:
            if idx_i in subset_conflicts:
                continue
            r_i = records[idx_i]
            if r_i["match_status"] == "NON_NT_UNIQUE_MATCH":
                continue
            if r_i["match_status"] == "NT_UNIQUE_MATCH":
                if rel_dt and (not r_i["label_release"] or rel_dt < r_i["label_release"]):
                    r_i["label_release"] = rel_dt
                    changed_any = True
                continue
            r_i["tier_class"] = "NT"
            r_i["matched_entity"] = entity
            r_i["match_status"] = "NT_UNIQUE_MATCH"
            r_i["match_method"] = method
            r_i["label_release"] = rel_dt
            changed_any = True
        return changed_any

    for (c, rd), ids in by_cr_idx.items():
        prev_rd = PREV_QUARTER.get(rd)
        boundary_pairs: list[tuple[str, str]] = []
        if prev_rd and prev_rd[5:10] in ("06-30", "12-31"):
            boundary_pairs.append((prev_rd, "opening_shares"))
        if rd[5:10] in ("06-30", "12-31"):
            boundary_pairs.append((rd, "closing_shares"))
        for b_rd, col in boundary_pairs:
            ref_holders = named_by_cr.get((c, b_rd), [])
            if not ref_holders:
                continue
            for sub in _subsets_1_2(ids):
                vals = [float(records[i][col] or 0.0) for i in sub]
                if not vals or min(vals) <= 0.0:
                    continue
                tot_int = round(sum(vals))
                exact_hits = [h for h in ref_holders if round(h["hold_shares"]) == tot_int]
                if not exact_hits:
                    continue
                if len(exact_hits) != 1 or exact_hits[0]["tier_class"] != "NT":
                    if len(sub) > 1 or records[sub[0]]["match_status"] == "UNMATCHED":
                        subset_conflicts.update(sub)
                    continue
                hit = exact_hits[0]
                rel_dt = max(
                    [hit["published_at"]]
                    + [str(records[i].get("published_at") or rd)[:10] for i in sub]
                )
                _mark_nt_subset(sub, rel_dt, f"subset_{col}@{b_rd}:x{len(sub)}", hit["entity_label"])

    # Pass 2 (A6 增强): 跨季度前向/后向链式传递（含单行桥接 + 1->2 / 2->1 精确整数子集桥接，严禁 2->2）
    for _pass in range(len(records) + 1):
        changed = False
        # 2a. 保留原单行传递（兼容含季内折算及 NON_NT 传递；尊重 Pass 1b 子集冲突隔离）
        for i, rec in enumerate(records):
            if rec["match_status"] != "UNMATCHED" or i in subset_conflicts:
                continue
            c, rd = rec["code"], rec["report_date"]
            rec_pub = str(rec.get("published_at") or rd)[:10]
            votes_p: list[tuple[str, str, str, str]] = []

            nxt_rd = NEXT_QUARTER.get(rd)
            if nxt_rd and (c, nxt_rd) in by_cr_idx:
                nxt_hits = []
                for j in by_cr_idx[(c, nxt_rd)]:
                    nr = records[j]
                    if nr["match_status"] not in ("NT_UNIQUE_MATCH", "NON_NT_UNIQUE_MATCH"):
                        continue
                    sf_n = nr["split_factor_in_q"]
                    if _shares_close(rec["closing_shares"], nr["opening_shares"]) or (
                        abs(sf_n - 1.0) > 0.01 and _shares_close(rec["closing_shares"] * sf_n, nr["opening_shares"])
                    ):
                        nxt_hits.append(nr)
                if len(nxt_hits) == 1:
                    rel_n = max(rec_pub, nxt_hits[0].get("label_release") or str(nxt_hits[0].get("published_at") or nxt_rd)[:10])
                    votes_p.append((nxt_hits[0]["tier_class"], nxt_hits[0]["matched_entity"], f"back_bridge@{nxt_rd}", rel_n))
                elif len(nxt_hits) > 1 and len({h["tier_class"] for h in nxt_hits}) == 1:
                    rel_n = max(rec_pub, min(h.get("label_release") or nxt_rd for h in nxt_hits))
                    votes_p.append((nxt_hits[0]["tier_class"], nxt_hits[0]["matched_entity"], f"back_bridge@{nxt_rd}", rel_n))

            prv_rd = PREV_QUARTER.get(rd)
            if prv_rd and (c, prv_rd) in by_cr_idx and (rec["opening_shares"] or 0.0) > 0:
                prv_hits = []
                sf_cur = rec["split_factor_in_q"]
                for j in by_cr_idx[(c, prv_rd)]:
                    pr = records[j]
                    if pr["match_status"] not in ("NT_UNIQUE_MATCH", "NON_NT_UNIQUE_MATCH"):
                        continue
                    if _shares_close(rec["opening_shares"], pr["closing_shares"]) or (
                        abs(sf_cur - 1.0) > 0.01 and _shares_close(rec["opening_shares"], pr["closing_shares"] * sf_cur)
                    ):
                        prv_hits.append(pr)
                if len(prv_hits) == 1:
                    rel_p = max(rec_pub, prv_hits[0].get("label_release") or str(prv_hits[0].get("published_at") or prv_rd)[:10])
                    votes_p.append((prv_hits[0]["tier_class"], prv_hits[0]["matched_entity"], f"fwd_bridge@{prv_rd}", rel_p))
                elif len(prv_hits) > 1 and len({h["tier_class"] for h in prv_hits}) == 1:
                    rel_p = max(rec_pub, min(h.get("label_release") or prv_rd for h in prv_hits))
                    votes_p.append((prv_hits[0]["tier_class"], prv_hits[0]["matched_entity"], f"fwd_bridge@{prv_rd}", rel_p))

            if votes_p:
                tcs = {v[0] for v in votes_p}
                if len(tcs) == 1:
                    rec["tier_class"] = votes_p[0][0]
                    rec["matched_entity"] = votes_p[0][1]
                    rec["match_status"] = "NT_UNIQUE_MATCH" if votes_p[0][0] == "NT" else "NON_NT_UNIQUE_MATCH"
                    rec["match_method"] = "+".join(v[2] for v in votes_p)
                    rec["label_release"] = min(v[3] for v in votes_p)
                    changed = True
                else:
                    rec["match_status"] = "AMBIGUOUS"
                    rec["match_method"] = "bridge_tier_conflict"
                    changed = True

        # 2b. A6 精确整数 1->2 / 2->1 跨季子集桥接（允许合并或拆分账户精确守恒传播，禁止 2->2）
        for (c, rd), ids in by_cr_idx.items():
            prv_rd = PREV_QUARTER.get(rd)
            if not prv_rd or (c, prv_rd) not in by_cr_idx:
                continue
            left_ids = by_cr_idx[(c, prv_rd)]
            for left in _subsets_1_2(left_ids):
                for right in _subsets_1_2(ids):
                    if len(left) == 2 and len(right) == 2:
                        continue
                    x_vals = [float(records[i]["closing_shares"] or 0.0) for i in left]
                    z_vals = [float(records[i]["opening_shares"] or 0.0) for i in right]
                    if min(x_vals + z_vals) <= 0.0 or round(sum(x_vals)) != round(sum(z_vals)):
                        continue
                    for origin, target, anchor_rd in ((left, right, prv_rd), (right, left, rd)):
                        if all(records[i]["match_status"] == "NT_UNIQUE_MATCH" for i in origin):
                            if any(j in subset_conflicts or records[j]["match_status"] == "NON_NT_UNIQUE_MATCH" for j in target):
                                continue
                            rel_dt = max(
                                [records[i]["label_release"] or str(records[i].get("published_at") or anchor_rd)[:10] for i in origin]
                                + [str(records[j].get("published_at") or records[j]["report_date"])[:10] for j in target]
                            )
                            ent_lbl = records[origin[0]]["matched_entity"] or "国家队主体"
                            if _mark_nt_subset(target, rel_dt, f"bridge@{anchor_rd}:{len(origin)}->{len(target)}", ent_lbl):
                                changed = True

        if not changed:
            break

    # 计算显式活跃分类（BUY_ONLY / SELL_ONLY / BOTH / ZERO_REPORTED / SPLIT_EXCLUDE）与归属延迟天数
    for rec in records:
        has_sp = abs(float(rec["split_factor_in_q"]) - 1.0) > 0.01
        pu = float(rec.get("purchase_shares") or 0.0)
        re_v = float(rec.get("redemption_shares") or 0.0)
        if has_sp:
            act_cls = "SPLIT_EXCLUDE"
        elif pu > 0.0 and re_v > 0.0:
            act_cls = "BOTH"
        elif pu > 0.0:
            act_cls = "BUY_ONLY"
        elif re_v > 0.0:
            act_cls = "SELL_ONLY"
        else:
            act_cls = "ZERO_REPORTED"
        rec["has_split_in_q"] = has_sp
        rec["activity_class"] = act_cls
        pub_s = str(rec.get("published_at") or "")[:10]
        rel_s = str(rec.get("label_release") or "")[:10]
        if len(pub_s) == 10 and len(rel_s) == 10:
            try:
                rec["extra_lag_days"] = (datetime.strptime(rel_s, "%Y-%m-%d") - datetime.strptime(pub_s, "%Y-%m-%d")).days
            except Exception:
                rec["extra_lag_days"] = None
        else:
            rec["extra_lag_days"] = None

    df = pd.DataFrame(records)
    if not df.empty:
        df["net_shares_yi"] = ((df["closing_shares"].fillna(0.0) - df["opening_shares"].fillna(0.0)) / 1e8).round(4)
        df["purchase_yi"] = (df["purchase_shares"].fillna(0.0) / 1e8).round(4)
        df["redemption_yi"] = (df["redemption_shares"].fillna(0.0) / 1e8).round(4)
    return df


def build_quarter_etf_labels(chain_df: pd.DataFrame) -> pd.DataFrame:
    """
    A6: 将季报身份归属链按 (code, report_date) 汇总为严格事后 ETF-季度真值表：
      - 输出 available_after（所含账户最晚 label_release）与 activity_class（BUY_ONLY/SELL_ONLY/BOTH/ZERO_REPORTED/SPLIT_EXCLUDE）；
      - 含折算季度（SPLIT_EXCLUDE）将 net_shares_yi 置 NaN，避免把折算残差误判为真实交易。
    """
    if chain_df.empty:
        return pd.DataFrame()
    nt = chain_df[chain_df["match_status"] == "NT_UNIQUE_MATCH"].copy()
    if nt.empty:
        return pd.DataFrame()
    rows: list[dict[str, Any]] = []
    for (code, rd), grp in nt.groupby(["code", "report_date"]):
        has_sp = bool(grp["has_split_in_q"].any()) if "has_split_in_q" in grp.columns else False
        pu_sum = float(grp["purchase_yi"].sum())
        re_sum = float(grp["redemption_yi"].sum())
        net_sum = float("nan") if has_sp else round(float(grp["net_shares_yi"].sum()), 4)
        if has_sp:
            act = "SPLIT_EXCLUDE"
        elif pu_sum > 0.0 and re_sum > 0.0:
            act = "BOTH"
        elif pu_sum > 0.0:
            act = "BUY_ONLY"
        elif re_sum > 0.0:
            act = "SELL_ONLY"
        else:
            act = "ZERO_REPORTED"
        rel_vals = [str(x) for x in grp.get("label_release", []) if str(x)]
        rows.append(
            {
                "code": str(code),
                "report_date": str(rd),
                "matched_rows": int(len(grp)),
                "available_after": max(rel_vals) if rel_vals else "",
                "has_split_in_q": has_sp,
                "activity_class": act,
                "purchase_yi": round(pu_sum, 4),
                "redemption_yi": round(re_sum, 4),
                "net_shares_yi": net_sum,
            }
        )
    return pd.DataFrame(rows).sort_values(["report_date", "code"]).reset_index(drop=True)


def build_510310_2024q3_supplement(
    bt_db_path: Path = BT_DB,
    official_split_factor: str = "0.49977589",
) -> dict[str, Any]:
    """
    A6 可选只读补充报告：按 2024-09-13 易方达沪深300ETF 合并公告官方比例（0.49977589，上进位）
    核验 510310 2024Q3 两条 PARSE_FAILED 记录；仅作为独立补充节输出，绝不篡改主指标口径。
    """
    if not bt_db_path.exists():
        return {"available": False, "rows": []}
    ratio = Decimal(official_split_factor)
    conn = sqlite3.connect(f"file:{bt_db_path}?mode=ro", uri=True)
    try:
        q3 = conn.execute(
            """
            SELECT seq, opening_shares, purchase_shares, redemption_shares, closing_shares, published_at
            FROM etf_quarterly_large_holders
            WHERE code = '510310' AND report_date = '2024-09-30' AND parse_status = 'PARSE_FAILED'
            ORDER BY seq
            """
        ).fetchall()
        if not q3:
            return {"available": False, "rows": []}
        out_rows: list[dict[str, Any]] = []
        for seq, op, pu, re_v, cl, q3_pub in q3:
            if any(v is None for v in (op, pu, re_v, cl)):
                continue
            op_i, pu_i, re_i, cl_i = int(round(op)), int(round(pu)), int(round(re_v)), int(round(cl))
            h1_match = conn.execute(
                "SELECT holder_name FROM etf_holdings_raw WHERE code='510310' AND report_date='2024-06-30' AND ROUND(hold_shares)=?",
                (op_i,),
            ).fetchall()
            fy_match = conn.execute(
                "SELECT holder_name FROM etf_holdings_raw WHERE code='510310' AND report_date='2024-12-31' AND ROUND(hold_shares)=?",
                (cl_i,),
            ).fetchall()
            entity = h1_match[0][0] if (len(h1_match) == 1 and len(fy_match) == 1 and h1_match[0][0] == fy_match[0][0]) else ""
            ceil_open = int((Decimal(op_i) * ratio).to_integral_value(rounding=ROUND_CEILING))
            delta_end_units = cl_i - ceil_open
            rescaled_err = float(Decimal(cl_i) - Decimal(op_i + pu_i - re_i) * ratio)
            out_rows.append(
                {
                    "code": "510310",
                    "report_date": "2024-09-30",
                    "seq": int(seq),
                    "entity": entity,
                    "opening_shares": op_i,
                    "purchase_reported": pu_i,
                    "redemption_reported": re_i,
                    "closing_shares": cl_i,
                    "official_split_factor": official_split_factor,
                    "delta_end_units_shares": delta_end_units,
                    "delta_end_units_yi": round(delta_end_units / 1e8, 4),
                    "rescaled_conservation_diff": round(rescaled_err, 4),
                    "q3_published_at": str(q3_pub or "2024-10-25")[:10],
                    "annual_crosscheck_published_at": "2025-03-31",
                }
            )
    finally:
        conn.close()
    total_yi = round(sum(r["delta_end_units_shares"] for r in out_rows) / 1e8, 4)
    return {
        "available": bool(out_rows),
        "readonly_supplement": True,
        "code": "510310",
        "report_date": "2024-09-30",
        "official_split_factor": official_split_factor,
        "total_delta_end_units_yi": total_yi,
        "rows": out_rows,
    }


def _simulate_v410_old_l2_direction(log: dict[str, Any]) -> tuple[str, str]:
    """
    从同一天完整特征精确复现 v4.1.0 旧版 Layer 2 优先级（用于对比 v4.1.1 修复的增量收益）：
      - v4.1.0 旧逻辑 1: has_official = len(active_official_events) > 0 无视范围/方向并盖过 CONFLICT；
      - v4.1.0 旧逻辑 2: else 分支默认 evidence_tier = 'HIGH_EVIDENCE_CORE'（含 QUIET 与非 VERIFIED）；
      - v4.1.0 旧逻辑 3: has_new_channel 排在 conflict_reasons 之前。
    """
    stage = log.get("data_stage", "")
    meta = log.get("meta") or {}
    dl = meta.get("direction_layer") or {}
    acc_v = str(meta.get("accounting_verdict") or log.get("verdict_code") or "QUIET")
    active_off = dl.get("official_events_active") or []
    conflicts = dl.get("conflict_reasons") or []
    nc_list = dl.get("new_channel_candidates") or []
    anchor_aged = bool(meta.get("direct_inst_cap_active") or ((meta.get("named_anchor_age_days") or 0) > 200))
    core_sync = dl.get("core_sync") or {}
    nt_mid = log.get("nt_est_mid_yi")
    T_s = float((log.get("scale") or {}).get("T_s") or 50.0)
    dom_sync = int(core_sync.get("buy_count") or 0) if (nt_mid or 0) > 0 else int(core_sync.get("sell_count") or 0)
    weak_sync_old = bool(nt_mid is not None and abs(nt_mid) >= float((log.get("scale") or {}).get("T_m") or 20.0) and dom_sync <= 2 and abs(nt_mid) < 2.0 * T_s)

    has_off = len(active_off) > 0
    has_nc = len(nc_list) > 0

    if has_off:
        ev_old = "OFFICIAL_CONFIRMED"
    elif conflicts:
        ev_old = "CONFLICT"
    elif has_nc:
        ev_old = "NEW_CHANNEL_CANDIDATE"
    elif anchor_aged:
        ev_old = "ANCHOR_AGED"
    else:
        ev_old = "HIGH_EVIDENCE_CORE"

    if stage != "VERIFIED":
        dir_old = acc_v
    elif has_nc and acc_v in ("QUIET", "MODERATE_BUY"):
        dir_old = "ANOMALY_NEW_CHANNEL"
    elif conflicts and not has_off:
        dir_old = "CONFLICT"
    elif weak_sync_old and acc_v in ("MODERATE_BUY", "MODERATE_SELL") and not has_off:
        dir_old = "ISOLATED_FLOW"
    else:
        dir_old = acc_v
    return dir_old, ev_old


def load_quarterly_pred_dh(db_obj: Database) -> dict[tuple[str, str], float]:
    """A5: 提取各标的季度累计预测份数变化，严格使用跨拆合份递推 V(t) = a(t)*V(t-1) + dH(t)."""
    out_dh: dict[tuple[str, str], float] = defaultdict(float)
    with db_obj.connect() as c_db:
        for td_s, code, dh_yi, sf in c_db.execute(
            """
            SELECT i.trade_date, i.code, i.nt_dH_yi, COALESCE(d.split_factor, 1.0) AS sf
            FROM etf_inventory_daily i
            LEFT JOIN etf_daily d ON d.trade_date = i.trade_date AND d.code = i.code
            WHERE i.nt_dH_yi IS NOT NULL
            ORDER BY i.code ASC, i.trade_date ASC
            """
        ).fetchall():
            yr, mm = td_s[:4], int(td_s[5:7])
            q_rd = f"{yr}-03-31" if mm <= 3 else (f"{yr}-06-30" if mm <= 6 else (f"{yr}-09-30" if mm <= 9 else f"{yr}-12-31"))
            sf_val = float(sf) if (sf is not None and float(sf) > 0.0) else 1.0
            out_dh[(code, q_rd)] = out_dh[(code, q_rd)] * sf_val + float(dh_yi)
    return out_dh


def run_comparison(include_510310_supplement: bool = True) -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    chain_df = build_quarterly_identity_chain(BT_DB)
    chain_csv = OUT_DIR / "quarterly_identity_chain.csv"
    chain_df.to_csv(chain_csv, index=False, encoding="utf-8-sig")

    chain_stats = chain_df["match_status"].value_counts().to_dict() if not chain_df.empty else {}

    # 聚合审计季频 NT 真值（按季度 & 按 ETF-季度；A6 严格剔除 SPLIT_EXCLUDE 折算残差行，避免把折算残差误作真实申购）
    nt_chain = chain_df[chain_df["match_status"] == "NT_UNIQUE_MATCH"].copy() if not chain_df.empty else pd.DataFrame()
    nt_eval = (
        nt_chain[~nt_chain["has_split_in_q"].fillna(False).astype(bool)].copy()
        if (not nt_chain.empty and "has_split_in_q" in nt_chain.columns)
        else nt_chain
    )
    q_nt_truth: dict[str, dict[str, Any]] = {}
    etf_q_nt_truth: dict[tuple[str, str], float] = {}
    if not nt_eval.empty:
        for (c, rd), grp in nt_eval.groupby(["code", "report_date"]):
            etf_q_nt_truth[(str(c), str(rd))] = float(grp["net_shares_yi"].sum())
        for rd, grp in nt_eval.groupby("report_date"):
            net_sh = float(grp["net_shares_yi"].sum())
            purch = float(grp["purchase_yi"].sum())
            redemp = float(grp["redemption_yi"].sum())
            q_nt_truth[str(rd)] = {
                "report_date": str(rd),
                "matched_rows": int(len(grp)),
                "matched_etfs": int(grp["code"].nunique()),
                "net_shares_yi": round(net_sh, 2),
                "purchase_yi": round(purch, 2),
                "redemption_yi": round(redemp, 2),
                "label": "BUY" if net_sh >= 5.0 else ("SELL" if net_sh <= -5.0 else "FLAT"),
            }

    # 在隔离临时副本上跑真实 NationalTeamAnalyzer：
    #   Copy 1: 纯 v4.0 基线（清空 control_etf_daily，使用 Layer 1 accounting_verdict）
    #   Copy 2: 完整 v4.1.1（enable_wave_regime=False，精确复现 v4.1.1 统一终判）
    #   Copy 3: 完整 v4.2.0（enable_wave_regime=True，严格因果多日波段状态机 + 防隔日翻脸）
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        db_v40_path = td_p / "v40.db"
        db_v411_path = td_p / "v411.db"
        db_v420_path = td_p / "v420.db"
        shutil.copy2(PROD_DB, db_v40_path)
        shutil.copy2(PROD_DB, db_v411_path)
        shutil.copy2(PROD_DB, db_v420_path)

        # Copy 1: 清空精选对照池以复现纯 v4.0 对照基线
        conn40 = sqlite3.connect(str(db_v40_path))
        conn40.execute("DELETE FROM control_etf_daily")
        conn40.commit()
        conn40.close()
        db40 = Database(db_v40_path)
        NationalTeamAnalyzer(db40).recompute_all(enable_wave_regime=False)
        logs_v40 = {x["trade_date"]: x for x in db40.get_daily_logs(limit=2000) if x["data_stage"] == "VERIFIED"}

        # Copy 2: 精确复现 v4.1.1（无波段状态机）
        db411 = Database(db_v411_path)
        db411.upsert_announcements(load_policy_events_seed())
        NationalTeamAnalyzer(db411).recompute_all(enable_wave_regime=False)
        logs_v411 = {x["trade_date"]: x for x in db411.get_daily_logs(limit=2000) if x["data_stage"] == "VERIFIED"}

        # Copy 3: 完整 v4.4.0（启用严格因果 1/5/10 三速引擎：1日急报 + 5日主判断 2.5*T_s + 10日中期确认 3.5*T_s）
        db440 = Database(db_v420_path)
        db440.upsert_announcements(load_policy_events_seed())
        NationalTeamAnalyzer(db440).recompute_all(enable_wave_regime=True)
        logs_v440 = {x["trade_date"]: x for x in db440.get_daily_logs(limit=2000) if x["data_stage"] == "VERIFIED"}

        pred_dh_v40 = load_quarterly_pred_dh(db40)
        pred_dh_v411 = load_quarterly_pred_dh(db411)

    common_dates = sorted(set(logs_v40.keys()) & set(logs_v411.keys()) & set(logs_v440.keys()))

    # 对齐五条完全等覆盖序列
    series: dict[str, dict[str, dict[str, Any]]] = {
        "v4.0_baseline": {},
        "v4.1.0_top_alerts": {},
        "v4.1.0_l2_meta": {},
        "v4.1.1_unified": {},
        "v4.4.0_tri_speed": {},
    }
    for d in common_dates:
        l40 = logs_v40[d]
        m40 = l40.get("meta") or {}
        l411 = logs_v411[d]
        m411 = l411.get("meta") or {}
        dec411 = m411.get("decision") or {}
        l440 = logs_v440[d]
        m440 = l440.get("meta") or {}
        dec440 = m440.get("decision") or {}
        d_old, ev_old = _simulate_v410_old_l2_direction(l411)

        series["v4.0_baseline"][d] = {
            "dir": str(m40.get("accounting_verdict") or l40["verdict_code"]),
            "tier": "N/A",
            "nt_mid": l40.get("nt_est_mid_yi"),
            "alert_trans": str(m40.get("accounting_verdict") or l40["verdict_code"]) in ("STRONG_BUY", "STRONG_SELL"),
            "daily_event_dir": "NEUTRAL",
        }
        series["v4.1.0_top_alerts"][d] = {
            "dir": str(m411.get("accounting_verdict") or l411["verdict_code"]),
            "tier": ev_old,
            "nt_mid": l411.get("nt_est_mid_yi"),
            "alert_trans": str(m411.get("accounting_verdict") or l411["verdict_code"]) in ("STRONG_BUY", "STRONG_SELL"),
            "daily_event_dir": "NEUTRAL",
        }
        series["v4.1.0_l2_meta"][d] = {
            "dir": d_old,
            "tier": ev_old,
            "nt_mid": l411.get("nt_est_mid_yi"),
            "alert_trans": d_old in ("STRONG_BUY", "STRONG_SELL"),
            "daily_event_dir": "NEUTRAL",
        }
        series["v4.1.1_unified"][d] = {
            "dir": str(l411["verdict_code"]),
            "tier": str(dec411.get("evidence_tier") or m411.get("evidence_tier") or ""),
            "nt_mid": l411.get("nt_est_mid_yi"),
            "alert_trans": str(dec411.get("alert_kind") or "") == "directional",
            "daily_event_dir": "NEUTRAL",
        }
        de440 = dec440.get("daily_event") or m440.get("daily_event") or {}
        series["v4.4.0_tri_speed"][d] = {
            "dir": str(l440["verdict_code"]),
            "tier": str(dec440.get("evidence_tier") or m440.get("evidence_tier") or ""),
            "nt_mid": l440.get("nt_est_mid_yi"),
            "alert_trans": bool(dec440.get("alert_transition_eligible", False)),
            "daily_event_dir": str(de440.get("direction") or "NEUTRAL") if de440.get("active") else "NEUTRAL",
        }

    # 辅助：把日期映射到所属季度 (仅覆盖 2021Q4..2025Q4 有完整季报真值的日期)
    def _date_to_q(d_s: str) -> str:
        yr, mm = d_s[:4], int(d_s[5:7])
        return f"{yr}-03-31" if mm <= 3 else (f"{yr}-06-30" if mm <= 6 else (f"{yr}-09-30" if mm <= 9 else f"{yr}-12-31"))

    # 严格零动作审计季度（purchase == 0 且 redemption == 0）
    strict_zero_qs = {
        rd for rd, info in q_nt_truth.items()
        if float(info.get("purchase_yi") or 0.0) == 0.0 and float(info.get("redemption_yi") or 0.0) == 0.0
    }

    # 外部固定独立历史事件（不依赖任何待比较模型的金额门槛筛选！）
    fixed_external_events = [
        ("2023_10_huijin", "2023-10-23", "2023-10-31", "BUY"),
        ("2024_01_rescue", "2024-01-16", "2024-02-08", "BUY"),
        ("2024_07_rescue", "2024-07-17", "2024-07-26", "BUY"),
        ("2025_04_tariff", "2025-04-07", "2025-04-15", "BUY"),
        ("2026_01_sell", "2026-01-15", "2026-01-30", "SELL"),
        ("2026_10_buy_turn", "2026-10-09", "2026-10-23", "BUY"),
    ]

    # 模型回归标杆窗口（明确注明为历史回归压力集，而非独立无偏标签）
    rescue_landmark_dates = [
        d for d in common_dates
        if (
            ("2024-01-16" <= d <= "2024-02-08" and (logs_v411[d].get("nt_est_mid_yi") or 0.0) >= 25.0)
            or ("2024-07-17" <= d <= "2024-07-19" and (logs_v411[d].get("nt_est_mid_yi") or 0.0) >= 25.0)
            or ("2025-04-07" <= d <= "2025-04-09" and (logs_v411[d].get("nt_est_mid_yi") or 0.0) >= 25.0)
        )
    ]
    frenzy_924_dates = [d for d in ("2024-09-30", "2024-10-08") if d in logs_v411]
    h2_2022_dates = [d for d in common_dates if "2022-07-01" <= d <= "2022-12-31"]
    audited_q_dates = [d for d in common_dates if _date_to_q(d) in q_nt_truth and "2021-10-01" <= d <= "2025-12-31"]
    zero_q_dates = [d for d in audited_q_dates if _date_to_q(d) in strict_zero_qs]
    date_to_pos = {d: i for i, d in enumerate(common_dates)}

    buy_codes = {"STRONG_BUY", "MODERATE_BUY"}
    sell_codes = {"STRONG_SELL", "MODERATE_SELL"}

    metrics_by_ver: dict[str, dict[str, Any]] = {}
    for ver, smap in series.items():
        all_buy = [d for d in common_dates if smap[d]["dir"] in buy_codes]
        all_sell = [d for d in common_dates if smap[d]["dir"] in sell_codes]
        all_rot = [d for d in common_dates if smap[d]["dir"] == "ROTATION"]
        all_conf = [d for d in common_dates if smap[d]["dir"] in ("CONFLICT", "UNCERTAIN")]
        all_iso = [d for d in common_dates if smap[d]["dir"] == "ISOLATED_FLOW"]
        all_pb = [d for d in common_dates if smap[d]["dir"] == "WAVE_PULLBACK"]
        all_nc = [d for d in common_dates if smap[d]["dir"] == "ANOMALY_NEW_CHANNEL"]
        trans_alerts = sum(1 for d in common_dates if smap[d].get("alert_trans"))

        # 非重叠波段（Episode）聚类（同方向间隔 <= 3 个交易日归为同一独立波段，杜绝重叠窗口膨胀样本量）
        episodes: list[dict[str, Any]] = []
        for idx_d, d in enumerate(common_dates):
            vc = smap[d]["dir"]
            cur_d = 1 if vc in buy_codes else (-1 if vc in sell_codes else 0)
            if cur_d == 0:
                continue
            if episodes and episodes[-1]["dir"] == cur_d and idx_d - episodes[-1]["end_idx"] <= 3:
                episodes[-1]["end_idx"] = idx_d
                episodes[-1]["dates"].append(d)
            else:
                episodes.append({"dir": cur_d, "start_idx": idx_d, "end_idx": idx_d, "start_date": d, "dates": [d]})

        # 隔日反向翻转与短窗（<=3日 / <=5日）买/卖翻脸审计
        flip_1d = 0
        flip_3d = 0
        flip_5d = 0
        last_dir = 0
        last_dir_idx = -999
        for idx_d, d in enumerate(common_dates):
            vc = smap[d]["dir"]
            cur_d = 1 if vc in buy_codes else (-1 if vc in sell_codes else 0)
            if cur_d != 0:
                if last_dir != 0 and cur_d == -last_dir:
                    gap = idx_d - last_dir_idx
                    if gap == 1:
                        flip_1d += 1
                    if gap <= 3:
                        flip_3d += 1
                    if gap <= 5:
                        flip_5d += 1
                last_dir = cur_d
                last_dir_idx = idx_d

        # 关键背景期逆向信号统计
        false_sell_21_25 = sum(1 for d in common_dates if d <= "2025-12-31" and smap[d]["dir"] in sell_codes)
        false_buy_26h1 = sum(1 for d in common_dates if "2026-01-01" <= d <= "2026-06-30" and smap[d]["dir"] in buy_codes)
        false_sell_26_oct_nov = sum(1 for d in common_dates if "2026-10-01" <= d <= "2026-11-30" and smap[d]["dir"] in sell_codes)
        nov24_verdict = smap.get("2026-11-24", {}).get("dir", "N/A")

        # 严格零动作季度（9个已审计零买卖季）误报天数与非重叠误报波段数
        zero_q_fp_days = sum(1 for d in zero_q_dates if smap[d]["dir"] in (buy_codes | sell_codes))
        zero_q_fp_eps = sum(1 for ep in episodes if _date_to_q(ep["start_date"]) in strict_zero_qs)

        # 季频方向一致代理精确率（按日 & 按非重叠波段分开报告，明确区分于 5 日真实真值）
        q_buy_days = [d for d in audited_q_dates if smap[d]["dir"] in buy_codes]
        q_buy_in_true_buy_q = [d for d in q_buy_days if q_nt_truth[_date_to_q(d)]["label"] == "BUY"]
        q_buy_in_flat_q = [d for d in q_buy_days if q_nt_truth[_date_to_q(d)]["label"] == "FLAT"]
        buy_prec_q = round(len(q_buy_in_true_buy_q) / len(q_buy_days) * 100.0, 2) if q_buy_days else None

        aud_buy_eps = [
            ep for ep in episodes
            if ep["dir"] == 1 and "2021-10-01" <= ep["start_date"] <= "2025-12-31" and _date_to_q(ep["start_date"]) in q_nt_truth
        ]
        aud_buy_eps_true = [ep for ep in aud_buy_eps if q_nt_truth[_date_to_q(ep["start_date"])]["label"] == "BUY"]
        ep_buy_proxy_pct = round(len(aud_buy_eps_true) / len(aud_buy_eps) * 100.0, 2) if aud_buy_eps else None

        # 外部固定独立事件首次检出延迟（交易日数；支持主方向或 1 日独立急报命中）
        ext_latencies: dict[str, int | None] = {}
        ext_hits = 0
        for ev_key, s_d, e_d, want in fixed_external_events:
            si = next((i for i, dt in enumerate(common_dates) if dt >= s_d), None)
            ei = max((i for i, dt in enumerate(common_dates) if dt <= e_d), default=None)
            hit_lat: int | None = None
            if si is not None and ei is not None and si <= ei:
                for k in range(si, ei + 1):
                    rec_k = smap[common_dates[k]]
                    matched_dir = (rec_k["dir"] in buy_codes) if want == "BUY" else (rec_k["dir"] in sell_codes)
                    matched_de = rec_k.get("daily_event_dir") == want
                    if matched_dir or matched_de:
                        hit_lat = k - si
                        break
            ext_latencies[ev_key] = hit_lat
            if hit_lat is not None:
                ext_hits += 1

        # 强护盘标杆回归集命中
        rescue_hits = [d for d in rescue_landmark_dates if smap[d]["dir"] in buy_codes]
        rescue_recall = round(len(rescue_hits) / len(rescue_landmark_dates) * 100.0, 2) if rescue_landmark_dates else None

        # 924 狂热日单边 BUY 拦截（越低越优，0 = 100% 拦截）
        frenzy_false_buys = [d for d in frenzy_924_dates if smap[d]["dir"] in buy_codes]
        frenzy_intercept_rate = round((len(frenzy_924_dates) - len(frenzy_false_buys)) / max(1, len(frenzy_924_dates)) * 100.0, 1)

        # 2022H2 零买静默期误报 BUY 天数
        h22_false_buys = [d for d in h2_2022_dates if smap[d]["dir"] in buy_codes]

        # 证据等级卫生审计
        quiet_false_high = sum(
            1 for d in common_dates if smap[d]["dir"] == "QUIET" and smap[d]["tier"] == "HIGH_EVIDENCE_CORE"
        )
        quiet_official_cnt = sum(
            1 for d in common_dates if smap[d]["dir"] == "QUIET" and smap[d]["tier"] == "OFFICIAL_CONFIRMED"
        )
        hk_0619_tier = smap.get("2024-06-19", {}).get("tier", "N/A")

        metrics_by_ver[ver] = {
            "total_verified_days": len(common_dates),
            "buy_days": len(all_buy),
            "sell_days": len(all_sell),
            "non_overlap_episodes": len(episodes),
            "transition_alert_days": trans_alerts,
            "rotation_days": len(all_rot),
            "conflict_or_uncertain_days": len(all_conf),
            "isolated_filtered_days": len(all_iso),
            "wave_pullback_days": len(all_pb),
            "new_channel_candidate_days": len(all_nc),
            "next_day_direct_flips": flip_1d,
            "within_3d_flips": flip_3d,
            "within_5d_flips": flip_5d,
            "zero_action_q_fp_days": zero_q_fp_days,
            "zero_action_q_fp_episodes": zero_q_fp_eps,
            "false_sell_2021_2025": false_sell_21_25,
            "false_buy_2026h1": false_buy_26h1,
            "false_sell_2026_oct_nov": false_sell_26_oct_nov,
            "nov24_2026_verdict": nov24_verdict,
            "audited_q_buy_days": len(q_buy_days),
            "audited_q_buy_in_true_buy_q": len(q_buy_in_true_buy_q),
            "audited_q_buy_in_flat_q_fp": len(q_buy_in_flat_q),
            "quarterly_buy_consistency_proxy_pct": buy_prec_q,
            "audited_q_buy_precision_pct": buy_prec_q,
            "audited_q_buy_episodes": len(aud_buy_eps),
            "audited_q_buy_episode_proxy_pct": ep_buy_proxy_pct,
            "fixed_external_events_hit": f"{ext_hits}/{len(fixed_external_events)}",
            "fixed_event_latencies_td": ext_latencies,
            "rescue_landmark_total": len(rescue_landmark_dates),
            "rescue_landmark_hits": len(rescue_hits),
            "rescue_recall_pct": rescue_recall,
            "frenzy_924_false_buys": len(frenzy_false_buys),
            "frenzy_924_intercept_pct": frenzy_intercept_rate,
            "h2_2022_false_buy_days": len(h22_false_buys),
            "quiet_mislabeled_high_evidence_days": quiet_false_high,
            "quiet_mislabeled_official_days": quiet_official_cnt,
            "hk_2024_06_19_tier": hk_0619_tier,
        }

    # 季度累计 ETF 份数 MAE 对比（v4.0 无精选对照池 vs v4.1.1 精选对照池，严格仅评估 >=2022Q1 完整季度）
    q_eval_pairs = [
        (c, rd, true_dh)
        for (c, rd), true_dh in sorted(etf_q_nt_truth.items())
        if rd >= "2022-03-31" and rd <= "2025-12-31" and (c, rd) in pred_dh_v411
    ]
    abs_err_40 = [abs(pred_dh_v40.get((c, rd), 0.0) - t) for c, rd, t in q_eval_pairs]
    abs_err_411 = [abs(pred_dh_v411.get((c, rd), 0.0) - t) for c, rd, t in q_eval_pairs]
    active_pairs = [(c, rd, t) for c, rd, t in q_eval_pairs if abs(t) >= 1.0]
    sign_ok_40 = sum(1 for c, rd, t in active_pairs if pred_dh_v40.get((c, rd), 0.0) * t > 0)
    sign_ok_411 = sum(1 for c, rd, t in active_pairs if pred_dh_v411.get((c, rd), 0.0) * t > 0)

    quarterly_share_eval = {
        "audited_etf_quarters_n": len(q_eval_pairs),
        "active_etf_quarters_n": len(active_pairs),
        "v4_0_mae_yi_shares": round(sum(abs_err_40) / max(1, len(abs_err_40)), 3),
        "v4_1_1_mae_yi_shares": round(sum(abs_err_411) / max(1, len(abs_err_411)), 3),
        "v4_0_active_sign_acc_pct": round(sign_ok_40 / max(1, len(active_pairs)) * 100.0, 2),
        "v4_1_1_active_sign_acc_pct": round(sign_ok_411 / max(1, len(active_pairs)) * 100.0, 2),
    }

    q_etf_labels_df = build_quarter_etf_labels(chain_df)
    supplement_510310 = build_510310_2024q3_supplement(BT_DB) if include_510310_supplement else {"available": False, "readonly_supplement": True, "skipped_by_flag": True, "rows": []}
    report = {
        "common_verified_days": len(common_dates),
        "date_range": [common_dates[0], common_dates[-1]] if common_dates else [],
        "quarterly_identity_chain_counts": chain_stats,
        "quarterly_etf_activity_counts": (
            q_etf_labels_df["activity_class"].value_counts().to_dict() if not q_etf_labels_df.empty else {}
        ),
        "quarterly_nt_ground_truth": list(q_nt_truth.values()),
        "quarterly_share_mae_eval": quarterly_share_eval,
        "direction_comparison": metrics_by_ver,
        "supplement_510310_2024q3": supplement_510310,
    }
    out_json = OUT_DIR / "direction_accuracy_comparison.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


# ==============================================================================
# v4.6.1 P1-3: 前瞻盲测预登记协议离线评估辅助函数（严格只读，不改变既有回测输出）
# 对应 docs/PROSPECTIVE_EVAL_PROTOCOL.md（GPT Section 3 预登记治理口径）
# ==============================================================================


def compute_one_sided_95_precision_lb(n_all_hits: int) -> float | None:
    """连续 n 次独立阶段全命中时的单侧 95% 精确率下界：0.05 ** (1 / n)."""
    if n_all_hits <= 0:
        return None
    return round(0.05 ** (1.0 / float(n_all_hits)), 6)


def compute_manski_precision_bounds(
    t_supported: int,
    f_refuted: int,
    u_unknown: int,
) -> dict[str, Any]:
    """
    计算含未知标签时的 Manski 识别边界（分母为 0 记为 None 不可评）：
      - identified_precision = T / (T + F)
      - identification_coverage = (T + F) / N
      - manski_lower = T / N
      - manski_upper = (T + U) / N
    """
    t = max(0, int(t_supported))
    f = max(0, int(f_refuted))
    u = max(0, int(u_unknown))
    n = t + f + u
    tf = t + f
    return {
        "T": t,
        "F": f,
        "U": u,
        "N": n,
        "identified_precision": round(t / tf, 6) if tf > 0 else None,
        "identification_coverage": round(tf / n, 6) if n > 0 else None,
        "manski_lower": round(t / n, 6) if n > 0 else None,
        "manski_upper": round((t + u) / n, 6) if n > 0 else None,
    }


def is_verifiable_quiet_interval(
    low_yi: float | None,
    high_yi: float | None,
    band_yi: float = 20.0,
) -> bool:
    """仅当客观净变动区间 [low_yi, high_yi] 整体严格落在 (-band_yi, +band_yi) 内时，方可标注可验证静默."""
    if low_yi is None or high_yi is None:
        return False
    lo = float(low_yi)
    hi = float(high_yi)
    if lo > hi:
        return False
    return lo > -abs(float(band_yi)) and hi < abs(float(band_yi))


def deduplicate_event_clusters(
    events: list[dict[str, Any]],
    *,
    gap_days: int = 5,
) -> list[dict[str, Any]]:
    """
    对前瞻信号事件做事件簇去重：
      - 共享相同 policy_action_id、共享同一 (anchor_report_date, side) 重叠窗口、
        或同方向 A 股交易日间隔 <= gap_days（基于 config/a_share_holidays.yaml 精确交易日计数）的事件合并为同一事件簇；
      - 注：间隔 > 5 个交易日仅用于告警去重，不自动证明统计独立性（仍需按政策周期复核）。
    """
    if not events:
        return []
    from src.trading_calendar import load_holiday_calendar, trading_days_between

    holidays, _ = load_holiday_calendar()
    ordered = sorted(
        (ev for ev in events if len(str(ev.get("trade_date") or "")) >= 10),
        key=lambda ev: (str(ev["trade_date"]), str(ev.get("code") or "")),
    )
    # 同一条记录可同时连接一条政策、一个锚窗口和前一个同向交易日。
    # 只找首个命中会遗失稍后出现的 action_id，或把桥接两簇的事件重复计数。
    parent = list(range(len(ordered)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(i: int, j: int) -> None:
        left, right = root(i), root(j)
        parent[max(left, right)] = min(left, right)

    action_rows: dict[str, int] = {}
    previous: dict[Any, int] = {}
    windows: dict[tuple[Any, str], list[tuple[str, str, int]]] = defaultdict(list)
    for i, ev in enumerate(ordered):
        td = str(ev["trade_date"])[:10]
        side = ev.get("side")
        action_id = str(ev.get("policy_action_id") or "").strip()
        anchor = str(ev.get("anchor_report_date") or "").strip()
        if action_id:
            join(i, action_rows.setdefault(action_id, i))
        if anchor:
            start = str(ev.get("window_start") or anchor)[:10]
            end = str(ev.get("window_end") or td)[:10]
            if start > end:
                raise ValueError("Invalid evidence window")
            group = windows[side, anchor]
            for left, right, j in group:
                if start <= right and left <= end:
                    join(i, j)
            group.append((start, end, i))
        if side in previous:
            j = previous[side]
            last = str(ordered[j]["trade_date"])[:10]
            days = trading_days_between(last, td, holidays=holidays)
            gap = len(days) - 1 if days else (datetime.fromisoformat(td) - datetime.fromisoformat(last)).days
            if gap <= gap_days:
                join(i, j)
        previous[side] = i

    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for i, ev in enumerate(ordered):
        groups[root(i)].append(ev)
    clusters = []
    for group in groups.values():
        clusters.append({
            "cluster_id": len(clusters) + 1, "start_date": str(group[0]["trade_date"])[:10],
            "end_date": str(group[-1]["trade_date"])[:10], "side": group[0].get("side"),
            "policy_action_id": next((str(ev["policy_action_id"]).strip() for ev in group if ev.get("policy_action_id")), ""),
            "anchor_report_date": str(group[0].get("anchor_report_date") or "").strip(),
            "event_count": len(group), "events": group,
        })
    return clusters


def evaluate_prospective_promotion_gates(
    candidate_metrics: dict[str, Any],
    baseline_metrics: dict[str, Any],
) -> dict[str, Any]:
    """
    按预登记协议检验候选模型相对基线的升级门控：
      1. 独立样本里程碑（>= 10 次全面替换评审起点，另标 1/3/5/10 阶段）；
      2. 精确率点增益 >= +5pp；
      3. 事件簇配对精确率差值置信下界 > 0；
      4. 召回率差值置信下界 >= -5pp；
      5. 首报延迟中位数增量 <= +1 交易日；
      6. Manski 识别下界不可被未知项逆转（candidate.manski_lower > baseline.manski_upper，缺任一边界则不通过）。
    """
    def number(values: dict[str, Any], key: str, low=None, high=None) -> Decimal | None:
        try:
            value = Decimal(str(values.get(key)))
        except ArithmeticError:
            return None
        if not value.is_finite() or (low is not None and value < low) or (high is not None and value > high):
            return None
        return value

    c_prec = number(candidate_metrics, "precision", 0, 1)
    b_prec = number(baseline_metrics, "precision", 0, 1)
    gain = c_prec - b_prec if c_prec is not None and b_prec is not None else None
    prec_gain = float(gain) if gain is not None else None
    paired_ci_lo = number(candidate_metrics, "paired_precision_diff_ci_low", -1, 1)
    recall_ci_lo = number(candidate_metrics, "recall_diff_ci_low", -1, 1)
    delay_delta = number(candidate_metrics, "median_delay_delta_days")
    count = number(candidate_metrics, "independent_clusters", 0)
    n_clusters = int(count) if count is not None and count == count.to_integral_value() else 0
    c_manski_lo = number(candidate_metrics, "manski_lower", 0, 1)
    b_manski_hi = number(baseline_metrics, "manski_upper", 0, 1)

    checks = {
        "min_10_clusters": n_clusters >= 10,
        "precision_gain_ge_5pp": gain is not None and gain >= Decimal("0.05"),
        "paired_ci_low_gt_0": paired_ci_lo is not None and paired_ci_lo > 0,
        "recall_diff_ci_low_ge_minus_5pp": recall_ci_lo is not None and recall_ci_lo >= Decimal("-0.05"),
        "median_delay_delta_le_1d": delay_delta is not None and delay_delta <= 1,
        "manski_no_reversal": c_manski_lo is not None and b_manski_hi is not None and c_manski_lo > b_manski_hi,
    }
    if n_clusters >= 10:
        milestone = "FULL_REPLACEMENT_REVIEW_READY"
    elif n_clusters >= 5:
        milestone = "LIMITED_UPGRADE_REVIEW"
    elif n_clusters >= 3:
        milestone = "RESEARCH_POSTMORTEM"
    elif n_clusters >= 1:
        milestone = "FUNCTIONAL_CHECK"
    else:
        milestone = "PRE_START"

    return {
        "milestone": milestone,
        "independent_clusters": n_clusters,
        "one_sided_95_precision_lb_if_all_hit": compute_one_sided_95_precision_lb(n_clusters),
        "precision_gain": prec_gain,
        "checks": checks,
        "passed_all_gates": all(checks.values()),
    }


def summarize_prospective_ledger(
    db_path: Path = PROD_DB,
    *,
    cutover_date: str = "2026-12-15",
) -> dict[str, Any]:
    """只读读取本地库 shadow_evidence_ledger，汇总历史回放与正式前瞻台账进度."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(shadow_evidence_ledger)").fetchall()}
        has_kind = "record_kind" in cols
        if has_kind:
            rows = [dict(r) for r in conn.execute("SELECT * FROM shadow_evidence_ledger ORDER BY trade_date ASC, module_name ASC").fetchall()]
        else:
            rows = [
                {**dict(r), "record_kind": "historical_replay", "timestamps_proven": 0}
                for r in conn.execute("SELECT * FROM shadow_evidence_ledger ORDER BY trade_date ASC, module_name ASC").fetchall()
            ]
    finally:
        conn.close()

    by_kind: dict[str, int] = defaultdict(int)
    prospective_by_module: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        rk = str(r.get("record_kind") or "")
        by_kind[rk] += 1
        td = str(r.get("trade_date") or "")
        if td >= cutover_date and rk in {"prospective_frozen", "prospective_audit", "revision_audit", "late_arrival"}:
            prospective_by_module[str(r.get("module_name") or "")][rk] += 1

    return {
        "cutover_date": cutover_date,
        "total_rows": len(rows),
        "counts_by_kind": dict(by_kind),
        "prospective_by_module": {k: dict(v) for k, v in prospective_by_module.items()},
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="GJDJK 独立方向精确率对比回测与季频实名归属链构建工具")
    parser.add_argument(
        "--include-510310-supplement",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="是否单独输出 510310 2024Q3 折算只读补充核验节（绝不篡改主指标口径）",
    )
    args = parser.parse_args(argv)
    rep = run_comparison(include_510310_supplement=bool(args.include_510310_supplement))
    print("=== 1. Quarterly Named-to-Anonymous Identity Chain (2021Q1–2025Q4, validation_eligible=1) ===")
    print("Status counts:", rep["quarterly_identity_chain_counts"])
    print("Activity counts:", rep["quarterly_etf_activity_counts"])
    print("\nAudited Quarterly NT Ground Truth (matched core ETFs, SPLIT_EXCLUDE filtered):")
    print(pd.DataFrame(rep["quarterly_nt_ground_truth"]).to_string(index=False))

    print("\n=== 2. Quarterly Cumulative Share MAE & Sign Accuracy (v4.0 vs v4.1.1) ===")
    print(json.dumps(rep["quarterly_share_mae_eval"], ensure_ascii=False, indent=2))

    print("\n=== 3. End-to-End Production Replay: v4.0 vs v4.1.0 vs v4.1.1 vs v4.4.0 (Tri-Speed) ===")
    df_cmp = pd.DataFrame(rep["direction_comparison"]).T
    print(df_cmp.to_string())

    if args.include_510310_supplement and rep.get("supplement_510310_2024q3", {}).get("available"):
        print("\n=== 4. Read-Only Supplement: 510310 2024Q3 Official Split Crosscheck (Primary Metric Unchanged) ===")
        print(json.dumps(rep["supplement_510310_2024q3"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
