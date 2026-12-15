"""Compare two trusted unpacked GJDJK v4.6.1 trees. Only temporary DB copies are opened for writing."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ASOF = datetime(2026, 12, 15, 16, tzinfo=timezone(timedelta(hours=8)))
FIRST = "2021-10-22"
LAST = "2026-12-14"
MAIN = ("data_stage", "verdict_code", "verdict_label", "nt_confidence", "nt_est_low_yi",
        "nt_est_mid_yi", "nt_est_high_yi", "total_net_flow_yi")
PARTS = ("main", "V", "rob", "floorrob", "B2", "inventory", "daily_payload")


class ReplayTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return ASOF.astimezone(tz) if tz is not None else ASOF.replace(tzinfo=None)


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(obj):
    return sha256(canonical(obj).encode()).hexdigest()


def file_hash(path):
    with path.open("rb") as stream:
        return sha256(stream.read()).hexdigest()


def capture(root, target):
    if target.exists() or target.suffix != ".json":
        raise ValueError("Use a new .json path for a replay snapshot.")
    sys.path.insert(0, str(root))
    from src.analyzer import NationalTeamAnalyzer
    from src.db import Database
    from src.sidecar_evidence import compute_reduction_bound_post_review

    path = root / "data/gjdjk.db"
    if Path(str(path) + "-wal").exists() and Path(str(path) + "-wal").stat().st_size:
        raise ValueError("Use the closed, archived v4.6.1 snapshot, without a pending WAL.")
    with tempfile.TemporaryDirectory() as directory:
        clone = Path(directory) / "gjdjk.db"
        shutil.copyfile(path, clone)
        fingerprint = file_hash(clone)
        db = Database(clone)
        engine = NationalTeamAnalyzer(db)
        with db.connect() as conn:
            # Force regeneration. Neither immutable table is cleared, even on this copy.
            conn.execute("DELETE FROM daily_logs")
            conn.execute("DELETE FROM etf_inventory_daily")
        with patch("src.analyzer.datetime", ReplayTime):
            published = engine.recompute_all(min_log_date=FIRST)
        post = compute_reduction_bound_post_review(
            etf_daily_rows=db.get_all_etf_daily(), holdings_raw_rows=db.get_all_holdings_raw(),
            gross_flows_rows=db.get_all_gross_flows(), holder_structure_rows=db.get_all_holder_structure(),
            report_pub_events=db.get_aux_events("REPORT_PUB", limit=5000), etf_meta=engine.etf_map,
            asof=ASOF, provenance_cutover_date=db.get_provenance_cutover_date())
        inventory = {}
        with db.connect() as conn:
            for row in conn.execute("SELECT * FROM etf_inventory_daily ORDER BY trade_date, code"):
                inventory.setdefault(row["trade_date"], {})[row["code"]] = dict(row)
            days = {}
            for row in conn.execute("SELECT * FROM daily_logs ORDER BY trade_date"):
                payload = {k: json.loads(row[k]) if k.endswith("_json") and row[k] else row[k]
                           for k in row.keys() if k not in {"updated_at", "user_note", "user_tags"}}
                side = payload["meta_json"].pop("sidecar_evidence")
                day = row["trade_date"]
                days[day] = dict(main={k: row[k] for k in MAIN},
                                 V=side["hs300_corroboration"], rob=side["hs300_corroboration_rob"],
                                 floorrob=side["hs300_corroboration_floorrob"], B2=side["reduction_lower_bound"],
                                 inventory=inventory.pop(day, {}), daily_payload=payload)
        if (len(days), min(days), max(days), len(post)) != (1249, FIRST, LAST, 16) or not published:
            raise ValueError((len(days), min(days), max(days), len(post), published))
        if any(not any(day[key] for day in days.values()) for key in PARTS):
            raise ValueError("An entire series is empty.")
        if file_hash(path) != fingerprint:
            raise ValueError("Source snapshot changed during replay.")
        print("published", published, "post", len(post), "inventory outside log dates", len(inventory), flush=True)
        target.write_text(canonical(dict(db_sha256=fingerprint, asof=ASOF.isoformat(), days=days, post=post,
                                         other_inventory=inventory)), encoding="utf-8")


def changed(before, after, path=""):
    if canonical(before) == canonical(after):
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for k in sorted(set(before) | set(after)):
            key = f"{path}.{k}" if path else k
            if k not in before or k not in after:
                yield key, canonical(before[k]) if k in before else "<absent>", canonical(after[k]) if k in after else "<absent>"
            else:
                yield from changed(before[k], after[k], key)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for i, (a, b) in enumerate(zip(before, after)):
            yield from changed(a, b, f"{path}[{i}]")
    else:
        yield path, canonical(before), canonical(after)


def compare(a, b, out):
    before, after = (json.loads(p.read_text(encoding="utf-8")) for p in (a, b))
    if before.get("asof", ASOF.isoformat()) != after.get("asof", ASOF.isoformat()):
        raise ValueError("Replay clocks differ.")
    if before["db_sha256"] != after["db_sha256"] or before["days"].keys() != after["days"].keys():
        raise ValueError("Snapshots or log dates differ.")
    out.mkdir(exist_ok=True, parents=True)
    differences, daily, quarters = [], [], []
    counts = dict.fromkeys(PARTS, 0)
    for date, old in before["days"].items():
        new = after["days"][date]
        line = [date, *new["main"].values()]
        for key in PARTS:
            x, y = old[key], new[key]
            hx, hy = digest(x), digest(y)
            line.extend((hx, hy))
            if hx != hy:
                counts[key] += 1
                differences.extend((date, key, *change) for change in changed(x, y))
        daily.append(line)
    for i, (x, y) in enumerate(zip(before["post"], after["post"], strict=True)):
        key = x.get("quarter_end", x.get("report_date", i))
        quarters.append([key, digest(x), digest(y), canonical(x), canonical(y)])
        differences.extend((key, "post", *change) for change in changed(x, y))
    differences.extend(("outside_log", "inventory", *change)
                       for change in changed(before["other_inventory"], after["other_inventory"]))
    for name, columns, rows in (
        ("daily", ["trade_date", *sorted(MAIN), *(k+"_"+s for k in PARTS for s in ("before", "after"))], daily),
        ("quarters", ["report_date", "before", "after", "before_json", "after_json"], quarters),
        ("diff", ["date", "module", "field", "before", "after"], differences)):
        with (out / ("refactor_" + name + ".csv")).open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(columns)
            writer.writerows(rows)
    summary = dict(asof=after.get("asof", ASOF.isoformat()), db_sha256=before["db_sha256"], days=len(daily), quarters=len(quarters),
                   inventory_rows=sum(len(d["inventory"]) for d in after["days"].values()),
                   warmup_inventory_rows=sum(len(v) for v in after["other_inventory"].values()),
                   warmup_days=len(after["other_inventory"]),
                   days_changed=counts, quarters_changed=sum(q[1] != q[2] for q in quarters),
                   fields_changed=len(differences))
    (out / "refactor_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(summary)
    return int(bool(differences))


def main():
    global ASOF
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--capture", action="store_true", help="tree snapshot.json (private intermediate)")
    mode.add_argument("--compare", action="store_true", help="before.json after.json")
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--out", type=Path, default=Path("refactor_check"))
    parser.add_argument("--preview", action="store_true", help="Use the archive day 2026-12-14 at 23:59 Beijing time")
    args = parser.parse_args()
    if args.preview:
        ASOF = ASOF.replace(day=14, hour=23, minute=59)
    if args.capture:
        capture(args.before.resolve(), args.after.resolve())
        return 0
    if args.compare:
        return compare(args.before, args.after, args.out)
    with tempfile.TemporaryDirectory() as directory:
        files = [Path(directory) / name for name in ("old.json", "new.json")]
        for project, dest in zip((args.before, args.after), files):
            subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--capture",
                            str(project.resolve()), str(dest), *(["--preview"] if args.preview else [])], cwd=project, check=True)
        return compare(*files, args.out)


if __name__ == "__main__":
    sys.exit(main())
