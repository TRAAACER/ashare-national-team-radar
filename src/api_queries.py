"""日志、导出和审计页的读模型。调用者在同一 SQLite 只读快照内消费完整结果。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from src.api_freeze import _parse_iso_bj
from src.db import Database
from src.sidecar_evidence import get_sidecar_code_manifest


def _normalize_optional_date(raw: str | None) -> tuple[str | None, bool]:
    """将可选日期入参规范化为 YYYY-MM-DD；空值或纯空白返回 (None, False)，非法格式返回 (None, True)."""
    s = (raw or "").strip()
    if not s:
        return None, False
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None, True
    return f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}", False


def log_filters(
    verdict: str, start: str | None, end: str | None, keyword: str | None,
    only_with_note: bool, cutoff: str | None,
) -> dict[str, Any] | None:
    """列表和导出共用日期、截止日和检索口径。非法范围按既有契约返回空集。"""
    start, invalid_start = _normalize_optional_date(start)
    end, invalid_end = _normalize_optional_date(end)
    if cutoff:
        end = min(end or cutoff, cutoff)
    if invalid_start or invalid_end or (start and end and start > end):
        return None
    return dict(
        verdict_filter=verdict, start_date=start, end_date=end,
        keyword=keyword or None, only_with_note=only_with_note,
    )


def export_rows(db: Database, filters: dict[str, Any] | None) -> Iterator[dict[str, Any]]:
    """同步消费只读快照中的单个游标。构造完导出后再释放连接，避免慢客户端下载长期占据 WAL。"""
    if filters is not None:
        yield from db.iter_log_exports(**filters)


def shadow_ledger_view(
    db: Database, module_name: str | None, record_kind: str | None,
    start_date: str | None, end_date: str | None, limit: int, now: datetime | None,
) -> dict[str, Any]:
    mod_val = module_name.strip() if isinstance(module_name, str) and module_name.strip() else None
    kind_val = record_kind.strip() if isinstance(record_kind, str) and record_kind.strip() else None
    start_norm, start_invalid = _normalize_optional_date(start_date if isinstance(start_date, str) else None)
    end_norm, end_invalid = _normalize_optional_date(end_date if isinstance(end_date, str) else None)
    invalid = start_invalid or end_invalid or (start_norm and end_norm and start_norm > end_norm)
    max_items = limit if isinstance(limit, int) else 200
    baseline = db.get_pre_cutover_baseline()
    if now is not None:
        # 先截断到实际入账时刻，再过滤和限量。计数与最近修订也必须使用同一时钟。

        def visible(value: Any) -> bool:
            stamp = _parse_iso_bj(value)
            return stamp is not None and stamp <= now

        entries = [
            r for r in db.get_shadow_ledger_entries(limit=None)
            if visible(r.get("recorded_at")) and r["trade_date"] <= now.date().isoformat()
        ]
        summary = {
            "total": len(entries),
            "counts_by_kind": dict(Counter(r["record_kind"] for r in entries)),
            "counts_by_module": dict(Counter(r["module_name"] for r in entries)),
        }
        items = [] if invalid else [
            r for r in entries
            if (not mod_val or mod_val == r["module_name"])
            and (not kind_val or kind_val == r["record_kind"])
            and (not start_norm or start_norm <= r["trade_date"])
            and (not end_norm or r["trade_date"] <= end_norm)
        ][:max_items]
        revisions = [r for r in db.get_input_revision_logs(limit=-1) if visible(r.get("observed_at"))]
        revision_count = len(revisions)
        if baseline and not visible(baseline.get("registered_at")):
            baseline = None
    else:
        items = [] if invalid else db.get_shadow_ledger_entries(
            module_name=mod_val, record_kind=kind_val, start_date=start_norm,
            end_date=end_norm, limit=max_items,
        )
        summary = db.get_shadow_ledger_summary()
        revisions = db.get_input_revision_logs(limit=20)
        revision_count = db.count_input_revision_logs()
    manifest = get_sidecar_code_manifest()
    return {
        "total": len(items),
        "ledger_total": summary["total"],
        "counts_by_kind": summary["counts_by_kind"],
        "counts_by_module": summary["counts_by_module"],
        "provenance_cutover_date": db.get_provenance_cutover_date(),
        "baseline_snapshot": baseline,
        "code_hash": manifest["code_hash"],
        "code_manifest": manifest,
        "revision_log_count": revision_count,
        "recent_revisions": revisions[:20],
        "items": items,
    }
