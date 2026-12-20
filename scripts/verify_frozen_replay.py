"""Read-only input, two isolated recomputations. Compare daily outputs as canonical JSON.
Run: python scripts/verify_frozen_replay.py --project ROOT --db SNAPSHOT --out NEW_DIR [--baseline DIR]
     [--asof ISO] [--expected-last-date YYYY-MM-DD] [--expected-days N]
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import csv
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from unittest.mock import patch

DEFAULT_ASOF = '2026-12-20T15:00:00+08:00'
DEFAULT_EXPECTED_LAST_DATE = '2026-12-18'
DEFAULT_EXPECTED_DAYS = 1249
_BEIJING_TZ = timezone(timedelta(hours=8))
ASOF = datetime.fromisoformat(DEFAULT_ASOF)
EXPECTED = {
    'main_verdict': 'fcd1fa0b43ec4e7e',
    'hs300_corroboration': '9875b9e9db958e59',
    'hs300_corroboration_rob': '66424bc30ad8d7ca',
    'hs300_corroboration_floorrob': 'fc7b469e113a5a43',
    'reduction_lower_bound': 'dc5b39bfd391b6ee',
}


def require(ok, detail):
    if not ok:
        raise RuntimeError(detail)


def digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def sha(file):
    with file.open('rb') as fp:
        return hashlib.file_digest(fp, 'sha256').hexdigest()


def _parse_asof(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_BEIJING_TZ)
    return dt.astimezone(_BEIJING_TZ)


def _make_replay_clock(asof_dt: datetime) -> type[datetime]:
    class ReplayClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return asof_dt.astimezone(tz) if tz else asof_dt.replace(tzinfo=None)

    return ReplayClock


class ReplayClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return ASOF.astimezone(tz) if tz else ASOF.replace(tzinfo=None)


def audit(path):
    con = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        info = {}
        for t in ('shadow_evidence_ledger', 'input_revision_log'):
            data = con.execute('SELECT * FROM ' + t + ' ORDER BY rowid').fetchall()
            info[t] = {'rows': len(data), 'sha256': digest(data)}
        items = con.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name IN ('shadow_evidence_ledger','input_revision_log') ORDER BY name"
        ).fetchall()
        info['triggers'] = [i[0] for i in items]
        info['trigger_hash'] = digest(items)
        return info
    finally:
        con.close()


def capture(
    db,
    analyzer,
    tag,
    out,
    meta,
    *,
    asof_dt: datetime = ASOF,
    expected_last_date: str = DEFAULT_EXPECTED_LAST_DATE,
    expected_days: int = DEFAULT_EXPECTED_DAYS,
):
    import src.sidecar_evidence as sc

    etf = db.get_all_etf_daily()
    bars = db.get_all_benchmarks('000300', limit=None)
    logs = db.get_daily_logs(limit=100000)
    days = sorted(x['trade_date'] for x in logs)
    require(bool(days) and len(days) == len(set(days)), 'Wrong snapshot or duplicate date coverage')
    if expected_days > 0:
        require(len(days) == expected_days, f'Wrong snapshot day count: {len(days)} != {expected_days}')
    if expected_last_date:
        require(days[-1] == expected_last_date, f'Wrong snapshot last date: {days[-1]} != {expected_last_date}')
    common = dict(
        etf_daily_rows=etf,
        etf_meta=analyzer.etf_map,
        asof=asof_dt,
        provenance_cutover_date=db.get_provenance_cutover_date(),
        pre_cutover_baseline_registered=db.get_pre_cutover_baseline() is not None,
    )
    require(common['provenance_cutover_date'] == '2026-12-15', 'PIT cutover differs')
    hs = dict(common, benchmark_000300_rows=bars)
    data = {
        'main_verdict': sc.build_main_verdict_series(daily_logs=logs, active_settings=db.get_settings(), **common),
        'hs300_corroboration': sc.compute_hs300_sidecar_series(**hs),
        'hs300_corroboration_rob': sc.compute_hs300_rob_sidecar_series(**hs),
        'hs300_corroboration_floorrob': sc.compute_hs300_floorrob_sidecar_series(**hs),
        'reduction_lower_bound': sc.compute_reduction_lower_bound_series(
            holdings_raw_rows=db.get_all_holdings_raw(), **common
        ),
    }
    records = sc.build_frozen_shadow_ledger_entries(
        main_verdict_series=data['main_verdict'],
        hs300_series=data['hs300_corroboration'],
        hs300_rob_series=data['hs300_corroboration_rob'],
        hs300_floorrob_series=data['hs300_corroboration_floorrob'],
        reduction_series=data['reduction_lower_bound'],
        recent_days=None,
        asof=asof_dt,
        provenance_cutover_date=common['provenance_cutover_date'],
    )
    # Code provenance must change with edited sources. Compare every other generated field.
    by_key = {(x['module_name'], x['trade_date']): {k: v for k, v in x.items() if k != 'code_hash'} for x in records}
    require(len(by_key) == len(records), 'duplicate candidate ledger entry')
    detail = {}
    with (out / (tag + '.csv')).open('w', encoding='utf8', newline='') as f:
        w = csv.writer(f)
        w.writerow([
            'module', 'trade_date', 'param_hash', 'strict_state', 'side',
            'full_payload_sha256', 'ledger_kind', 'candidate_ledger_sha256',
        ])
        for name, series in data.items():
            p = sc.get_sidecar_param_hash(name)
            require(p == EXPECTED[name], name + ' parameter drift')
            require(set(days) <= set(series), (name, 'missing production dates', sorted(set(days) - set(series))[:5]))
            detail[name] = {
                'param_hash': p,
                'production_dates': len(days),
                'all_dates': len(series),
                'full_series_sha256': digest(series),
                'states': dict(Counter(str(s.get('strict_replay_state')) for s in series.values())),
            }
            for d, x in sorted(series.items()):
                rec = by_key.get((name, d))
                w.writerow([
                    name, d, p, x.get('strict_replay_state'), x.get('side'),
                    digest(x), rec['record_kind'] if rec else '', digest(rec) if rec else '',
                ])
    meta[tag] = {
        'modules': detail,
        'first': days[0],
        'last': days[-1],
        'eligible_or_audit_rows': len(records),
        'ledger_sha256': digest(sorted(by_key.items())),
        'ledger_kinds': dict(Counter(x['record_kind'] for x in records)),
    }
    print(tag, [(k, len(v)) for k, v in data.items()], len(records), flush=True)
    return {x['trade_date']: (x['verdict_code'], x['nt_est_mid_yi'], x['data_stage']) for x in logs}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project', type=Path, default=Path(__file__).resolve().parents[1])
    p.add_argument('--db', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--baseline', type=Path)
    p.add_argument('--asof', type=str, default=DEFAULT_ASOF, help='Beijing replay clock ISO timestamp (default: %(default)s)')
    p.add_argument('--expected-last-date', type=str, default=DEFAULT_EXPECTED_LAST_DATE, help='Expected last trade_date in snapshot (default: %(default)s; pass empty string to skip)')
    p.add_argument('--expected-days', type=int, default=DEFAULT_EXPECTED_DAYS, help='Expected number of daily_logs rows (default: %(default)s; pass 0 to skip count check)')
    a = p.parse_args()
    if a.expected_days < 0:
        p.error('--expected-days must be >= 0')
    asof_dt = _parse_asof(a.asof)

    sys.path.insert(0, str(a.project.resolve()))
    from src.db import Database
    from src.analyzer import NationalTeamAnalyzer
    import src.sidecar_evidence as sc

    require(Path(sc.__file__).resolve().is_relative_to(a.project.resolve()), 'Wrong project loaded')
    require(
        not any(Path(str(a.db) + s).exists() and Path(str(a.db) + s).stat().st_size for s in ('-wal', '-journal')),
        'Use a quiescent snapshot',
    )
    out = a.out
    out.mkdir(parents=True, exist_ok=False)
    meta = {
        'db_sha256': sha(a.db),
        'asof': asof_dt.isoformat(),
        'expected_last_date': a.expected_last_date,
        'expected_days': a.expected_days,
        'code_hash': sc.get_sidecar_code_hash(),
    }
    replay_clock = _make_replay_clock(asof_dt)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        path = Path(directory) / 'copy.db'
        shutil.copyfile(a.db, path)
        meta['audit_before'] = audit(path)
        db = Database(path)
        analyzer = NationalTeamAnalyzer(db)
        frozen = capture(
            db, analyzer, 'stored', out, meta,
            asof_dt=asof_dt, expected_last_date=a.expected_last_date, expected_days=a.expected_days,
        )
        with patch('src.analyzer.datetime', replay_clock):
            meta['rebuilt_days'] = analyzer.recompute_all(min_log_date=min(frozen))
        replay = capture(
            db, analyzer, 'rebuilt', out, meta,
            asof_dt=asof_dt, expected_last_date=a.expected_last_date, expected_days=a.expected_days,
        )
        meta['audit_after'] = audit(path)
        require(meta['audit_before'] == meta['audit_after'], 'immutable audit digest changed')
        meta['stored_vs_rebuilt_direction_mid_stage_diff'] = sum(
            frozen.get(d) != replay.get(d) for d in frozen.keys() | replay.keys()
        )
    require(sha(a.db) == meta['db_sha256'], 'input changed')
    (out / 'metadata.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    if a.baseline:
        before = json.loads((a.baseline / 'metadata.json').read_text(encoding='utf8'))
        require(before['db_sha256'] == meta['db_sha256'] and before['asof'] == meta['asof'], 'input or asof mismatch')
        report = {}
        for tag in ('stored', 'rebuilt'):
            def keyed(file):
                with file.open(encoding='utf8') as stream:
                    return {(r['module'], r['trade_date']): r for r in csv.DictReader(stream)}

            left, right = keyed(a.baseline / (tag + '.csv')), keyed(out / (tag + '.csv'))
            keys = sorted(left.keys() | right.keys())
            changed = [k for k in keys if left.get(k) != right.get(k)]
            report[tag] = {
                name: {
                    'dates': sum(k[0] == name for k in keys),
                    'differences': sum(k[0] == name for k in changed),
                }
                for name in EXPECTED
            }
            print(tag, report[tag])
            if changed:
                (out / 'differences.json').write_text(json.dumps(changed), encoding='utf8')
            require(not changed and before[tag] == meta[tag], tag + ' drift')
        require(before['audit_before'] == meta['audit_after'], 'immutable audit differs between versions')
        (out / 'comparison.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf8')
    print('PASS', meta['code_hash'], meta['stored_vs_rebuilt_direction_mid_stage_diff'])


if __name__ == '__main__':
    main()
