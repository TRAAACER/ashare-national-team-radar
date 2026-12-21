"""季度持仓合并策略。缺失不是零，明确的冲突会使历史证据失效。"""

from __future__ import annotations

from typing import Any

from src.fetchers.northbound import northbound_published_date

DUAL = {"hkex_sh", "sse"}


def _semantic_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """仅比较影响核算语义的北向字段，避免纯说明字段（如 published_at_rule）改名触发伪修订。"""
    return {
        "quarter_end": payload.get("quarter_end"),
        "shares": payload.get("shares"),
        "nominee": payload.get("nominee", "HKSCC_NOMINEES"),
        "sources": sorted(payload.get("sources") or []),
        "source_agreement": payload.get("source_agreement"),
        "conflict_invalidated": bool(payload.get("conflict_invalidated", False)),
        "conflict": payload.get("conflict"),
    }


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
    """仅对显式冲突置失效（含首次即冲突持久化）。冲突需新的双源一致记录才能解除，单源不得覆盖双源。"""
    prior = {r["code"]: r for r in existing}
    invalid = dict(getattr(batch, "conflicts", {}))
    incoming = {e["code"]: e for e in batch}
    if len(incoming) != len(batch):
        raise ValueError("北向批次代码重复")
    floor_pub = northbound_published_date(quarter)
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
            unverified_obs = p.get("published_at_rule") == "observed_until_calendar_verified"
            if _semantic_payload(prev) == _semantic_payload(p) and (
                ev["published_at"] == old["published_at"] or unverified_obs
            ):
                continue
            # 未核实官方披露日的季度：补齐第二源、更正份额或冲突恢复时，保留首次观察到的有效披露日下限，
            # 防止把 published_at 推迟到 first_seen_at 之后导致记录自相矛盾失格；
            # 第二源实际到达时刻由 db.upsert_aux_events 写入 last_revised_at 严格门控，绝不倒填至首日。
            if unverified_obs:
                old_pub = str(old.get("published_at") or "")
                if len(old_pub) == 10 and old_pub >= floor_pub and old_pub < str(ev["published_at"]):
                    ev = {**ev, "published_at": old_pub, "payload": dict(p)}
                    if (
                        prev.get("source_agreement") is True
                        and prev.get("shares") == p.get("shares")
                        and set(prev.get("sources") or []) < set(p.get("sources") or [])
                    ):
                        ev["payload"]["corroborated_at"] = str(incoming[code]["published_at"])
        edits.append(ev)
    for code, detail in invalid.items():
        old = prior.get(code)
        if old is not None:
            prev = old["payload"]
            if prev.get("source_agreement") is False:
                continue
            edits.append({
                **{k: old[k] for k in ("event_id", "event_type", "event_date", "source", "code", "published_at")},
                "title": f"{code} 北向季度名义持有（来源冲突已失效）",
                "payload": dict(prev, source_agreement=False, conflict_invalidated=True, conflict=detail),
            })
        else:
            pub = getattr(batch, "conflict_published_at", None) or floor_pub
            edits.append({
                "event_id": f"nb_qtr:{code}:{quarter}",
                "event_type": "NORTHBOUND_QUARTERLY",
                "code": code,
                "event_date": quarter,
                "published_at": pub,
                "title": f"{code} 北向季度名义持有（来源冲突已失效）",
                "payload": {
                    "quarter_end": quarter,
                    "nominee": "HKSCC_NOMINEES",
                    "source_agreement": False,
                    "conflict_invalidated": True,
                    "conflict": detail,
                },
                "source": "sse_hkex_northbound",
            })
    return edits
