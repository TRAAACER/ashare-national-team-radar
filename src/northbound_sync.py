"""季度持仓合并策略。缺失不是零，明确的冲突会使历史证据失效。"""

from __future__ import annotations

from typing import Any

DUAL = {"hkex_sh", "sse"}


def complete(rows: list[dict], etfs: list[dict]) -> bool:
    good = set()
    for r in rows:
        p = r.get("payload") or {}
        code = r.get("code") or ""
        required = DUAL if code.startswith("5") else {"hkex_sz"}
        if (p.get("source_agreement") is True and set(p.get("sources") or []) == required
                and type(p.get("shares")) is int and p["shares"] >= 0):
            good.add(code)
    return bool(good) and all(e["code"] in good for e in etfs)


def merge_batch(existing: list[dict], batch: list[dict], quarter: str) -> list[dict[str, Any]]:
    """仅对显式冲突置失效。冲突需新的双源一致记录才能解除，单源不得覆盖双源。"""
    prior = {r["code"]: r for r in existing}
    invalid = dict(getattr(batch, "conflicts", {}))
    incoming = {e["code"]: e for e in batch}
    if len(incoming) != len(batch):
        raise ValueError("北向批次代码重复")
    edits = []
    for code, ev in incoming.items():
        if ev["event_date"] != quarter or ev["event_id"] != f"nb_qtr:{code}:{quarter}":
            raise ValueError("北向批次季度或身份不符")
        if code in invalid:
            continue
        old = prior.get(code)
        if old:
            p, prev = ev["payload"], old["payload"]
            if code.startswith("5") and set(p["sources"]) != DUAL:
                if prev.get("source_agreement") is False:
                    continue
                if prev.get("shares") != p.get("shares") and prev.get("sources") != p.get("sources"):
                    invalid[code] = {"observed_shares": p["shares"], "sources": p["sources"]}
                    continue
                if set(prev.get("sources") or []) == DUAL:
                    continue
            if prev == p and (ev["published_at"] == old["published_at"]
                              or p.get("published_at_rule") == "observed_until_calendar_verified"):
                continue
        edits.append(ev)
    for code, detail in invalid.items():
        if code not in prior:
            continue
        old = prior[code]
        prev = old["payload"]
        if prev.get("source_agreement") is False:
            continue
        edits.append({
            **{k: old[k] for k in ("event_id", "event_type", "event_date", "source", "code", "published_at")},
            "title": f"{code} 北向季度名义持有（来源冲突已失效）",
            "payload": dict(prev, source_agreement=False, conflict_invalidated=True, conflict=detail),
        })
    return edits
