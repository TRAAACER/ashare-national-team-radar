"""日行情写入的字段首见与修订审计。只归并原始输入，不计算策略或资金流。"""

from __future__ import annotations

import sqlite3
from typing import Any

Revision = tuple[str, str, str, str, str | None, str | None, str]


def _vals_differ(old: Any, new: Any, eps: float = 1e-9) -> bool:
    """比较两个非空核心字段是否发生实质修订（忽略 None->val 首次到达与极小浮点误差）."""
    if old is None or new is None:
        return False
    if isinstance(old, (int, float)) and not isinstance(old, bool) and isinstance(new, (int, float)) and not isinstance(new, bool):
        return abs(float(old) - float(new)) > eps
    return str(old).strip() != str(new).strip()


def _val_to_log_str(val: Any) -> str | None:
    if val is None:
        return None
    return str(val)


def load_etf_snapshot(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    start: str,
    end: str,
    *,
    patch: bool,
) -> dict[tuple[str, str], dict[str, Any]]:
    """按本次写入代码和日期读取，避免单品补抓也载入全池历史。"""
    codes = sorted({str(row["code"]) for row in rows})
    query = """
        SELECT trade_date, code, close, pct_chg, volume, nav, nav_pct_chg,
               tail_amount, tail_share, tail_ratio, total_shares, share_source, fhsp,
               first_seen_at, shares_first_seen_at, nav_first_seen_at, last_revised_at
        FROM etf_daily WHERE trade_date BETWEEN ? AND ?
    """
    if patch:
        query += " AND close > 0"
    snapshot = {}
    for i in range(0, len(codes), 500):
        chunk = codes[i:i + 500]
        placeholders = ",".join("?" for _ in chunk)
        sql = query + f" AND code IN ({placeholders})"
        for row in conn.execute(sql, (start, end, *chunk)):
            snapshot[row["trade_date"], row["code"]] = dict(row)
    return snapshot


def resolve_share_source(old: dict[str, Any], row: dict[str, Any]) -> str | None:
    """来源必须与份额配对。单独的 NAV/行情补丁不能改来源，未知来源的新数值不能继承已核验标签。"""
    current = row.get("total_shares")
    if current is None:
        return old.get("share_source")
    if row.get("share_source") is not None:
        return str(row["share_source"])
    if old.get("total_shares") == current:
        return old.get("share_source")
    return ""


def merge_etf_input(
    previous: dict[str, Any] | None,
    row: dict[str, Any],
    observed_at: str,
    can_stamp: bool,
    revisions: list[Revision],
    *,
    patch: bool,
) -> dict[str, Any]:
    """SQL COALESCE 写入与批内二次写入共享同一份快照，保留原始到达时间。"""
    old = previous or {}
    merged = old.copy()
    source = "patch_etf_daily_rows" if patch else "upsert_etf_daily_rows"
    rec_key = f"{str(row['trade_date'])[:10]}:{row['code']}"
    fields = ("nav", "nav_pct_chg", "total_shares", "share_source", "fhsp",
              "tail_amount", "tail_share", "tail_ratio")
    if not patch:
        fields += ("close", "pct_chg", "volume")
    for field in fields:
        value = resolve_share_source(old, row) if field == "share_source" else row.get(field)
        if value is None:
            continue
        merged[field] = value
        before = old.get(field)
        # 有旧份额的未知来源升格为可核验来源时，也须在升格当刻重新检查可用性。
        if field == "share_source" and old.get("total_shares") is not None:
            before = before or ""
        if _vals_differ(before, value):
            revisions.append((
                observed_at, "etf_daily", rec_key, field,
                _val_to_log_str(old.get(field)), _val_to_log_str(value), source,
            ))
            merged["last_revised_at"] = observed_at

    for field, stamp in (("close", "first_seen_at"), ("total_shares", "shares_first_seen_at"),
                         ("nav", "nav_first_seen_at")):
        if old.get(stamp) is not None or merged.get(field) is None:
            continue
        explicit = str(row.get(stamp) or "").strip()
        if explicit:
            merged[stamp] = explicit
        elif old.get(field) is None and can_stamp:
            merged[stamp] = observed_at
    return merged
