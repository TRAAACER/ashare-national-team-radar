"""v4.6.1 复核：用最小合成反例检验 PIT 边界，绝不拟合历史参数。"""

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from src import sidecar_evidence as ev
from src.trading_calendar import (
    is_trading_day, load_holiday_calendar, next_trading_day, trading_days_between,
)

T = "2026-12-15"
PREV = "2026-12-14"
ASOF = datetime(2026, 12, 16, 16)
LATE = "2026-12-16T15:00:00.123456+08:00"


def _etf(code, day, shares=100e8):
    return {
        "code": code, "trade_date": day, "nav": 4, "close": 4, "split_factor": 1,
        "total_shares": shares, "share_source": "szse" if code.startswith("1") else "sse",
        "share_delta": 5e8, "flow_status": "ok",
        "shares_first_seen_at": f"{day}T20:00:00+08:00", "nav_first_seen_at": f"{day}T19:00:00+08:00",
    }


def _b1_inputs():
    days = trading_days_between("2026-08-01", T)[-61:]
    return {
        "etf_daily_rows": [
            _etf(c, d, 100e8 if d == PREV else 105e8)
            for c in ev.HS300_SIDECAR_CODES for d in [PREV, T]
        ],
        "benchmark_000300_rows": [
            {"trade_date": d, "volume": 1e10, "volume_unit": "sina_shares",
             "first_seen_at": f"{d}T15:10:00+08:00"} for d in days
        ],
        "asof": ASOF,
    }


def _entries(**kwargs):
    return ev.build_frozen_shadow_ledger_entries(
        hs300_series=kwargs.pop("hs300_series", {}), reduction_series={}, asof=ASOF, **kwargs
    )


def test_datetime_holiday_and_calendar_snapshot_isolation():
    assert not is_trading_day(datetime(2026, 10, 1, 12))
    assert next_trading_day(datetime(2026, 9, 30, 23)) == "2026-10-08"
    _, meta = load_holiday_calendar()
    meta["verified_years"].clear()
    assert load_holiday_calendar()[1]["verified_years"]


def test_frozen_hash_manifest_matches_source(tmp_path, monkeypatch):
    src = Path(ev.__file__).parent
    contents = {p.relative_to(src.parent).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in src.rglob("*.py")}
    source = ev.get_sidecar_code_manifest()
    assert "src/fetchers/shares.py" in source["files"]
    assert "config/policy_events_seed.yaml" in source["files"]
    monkeypatch.setattr(ev, "IS_FROZEN", True)
    monkeypatch.setattr(ev, "BUNDLE_DIR", tmp_path)
    target = tmp_path / "src" / "source_hashes.json"
    target.parent.mkdir()
    target.write_text(json.dumps(contents), encoding="utf-8")
    assert ev.get_sidecar_code_manifest() == source
    contents["src/db.py"] = "0" * 64
    target.write_text(json.dumps(contents), encoding="utf-8")
    assert ev.get_sidecar_code_hash() != source["code_hash"]
    target.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        ev.get_sidecar_code_manifest()


def test_floorrob_previous_volume_revision_and_subsecond_deadline():
    inputs = _b1_inputs()
    inputs["benchmark_000300_rows"][0]["last_revised_at"] = LATE
    assert ev.compute_hs300_sidecar_series(**inputs)[T]["has_input_revision"] is False
    rec = ev.compute_hs300_floorrob_sidecar_series(**inputs)[T]
    assert rec["data_ready_at"] == rec["last_revised_at"] == LATE
    entries = _entries(hs300_floorrob_series={T: rec})
    assert entries[0]["record_kind"] == "late_arrival"
    inputs["asof"] = datetime(2026, 12, 16, 15)
    assert ev.compute_hs300_floorrob_sidecar_series(**inputs)[T]["strict_replay_state"] == "WAIT"


def test_floorrob_missing_history_stamp_requires_registered_baseline():
    inputs = _b1_inputs()
    inputs["benchmark_000300_rows"][0]["first_seen_at"] = None
    assert not ev.compute_hs300_floorrob_sidecar_series(**inputs)[T]["timestamps_proven"]
    assert ev.compute_hs300_floorrob_sidecar_series(
        **inputs, pre_cutover_baseline_registered=True
    )[T]["timestamps_proven"]


@pytest.mark.parametrize("stamp", ["2026-12-15T14:59:59+08:00", "2026-12-15 16:00:00 BAD", "2026-12-16"])
def test_invalid_one_field_cannot_hide_behind_max(stamp):
    inputs = _b1_inputs()
    inputs["etf_daily_rows"][-1]["nav_first_seen_at"] = stamp
    rec = ev.compute_hs300_sidecar_series(**inputs)[T]
    assert not rec["timestamps_proven"]
    assert _entries(hs300_series={T: rec})[0]["state"] == "UNPROVEN_TIMESTAMP"


def test_candidate_dependency_outside_four_legs_and_non_session():
    inputs = _b1_inputs()
    rows = inputs["etf_daily_rows"]
    rows.extend([_etf("510050", PREV), dict(_etf("510050", T), last_revised_at=LATE, share_delta=50e8)])
    rows.extend(_etf(c, "2026-12-12") for c in ev.HS300_SIDECAR_CODES)
    out = ev.compute_hs300_sidecar_series(**inputs)
    assert "2026-12-12" not in out
    assert out[T]["data_ready_at"] == LATE
    rows[-6]["share_source"] = ""
    out = ev.compute_hs300_sidecar_series(**inputs)
    assert all(x["code"] != "510050" for x in out[T]["semiannual_large_buy_candidates"]["top_candidates"])


def test_due_missing_observation_audits_and_no_preview_payload():
    args = dict(hs300_series={}, hs300_rob_series={}, hs300_floorrob_series={},
                main_verdict_series={}, reduction_series={})
    args["hs300_series"][T] = {
        "strict_replay_state": "WAIT", "data_ready_at": LATE, "provisional_side": 1,
    }
    build = ev.build_frozen_shadow_ledger_entries
    assert build(**args, asof=datetime(2026, 12, 16, 14, 59)) == []
    rows = build(**args, asof=datetime(2026, 12, 16, 15))
    assert len({r["module_name"] for r in rows}) == 5
    assert all(r["trade_date"] == T and r["state"] == "INCOMPLETE" and r["record_kind"] == "prospective_audit"
               and "provisional_side" not in r["payload"] for r in rows)


def test_verified_stealth_clue_not_silently_omitted_and_prev_nav_required():
    args = dict(daily_logs=[{"trade_date": T, "verdict_code": "STEALTH_SELL_CLUE", "data_stage": "VERIFIED"}],
                etf_meta={"510300": {}}, etf_daily_rows=[_etf("510300", d) for d in [PREV, T]], asof=ASOF)
    rec = _entries(main_verdict_series=ev.build_main_verdict_series(**args))[0]
    assert rec["record_kind"] == "prospective_frozen" and rec["side"] == 0
    args["etf_daily_rows"][0]["nav_first_seen_at"] = None
    rec = _entries(main_verdict_series=ev.build_main_verdict_series(**args))[0]
    assert rec["state"] == "UNPROVEN_TIMESTAMP"


def _post():
    code = "510300"
    obs = "2026-09-30"
    days = ["2025-12-31", "2026-06-30", obs, "2026-10-23", "2026-10-26", "2026-10-27"]
    return dict(
        etf_meta={code: {"feeder_verified": True}}, trading_calendar=days,
        etf_daily_rows=[_etf(code, d, 40e8) for d in days[:3]],
        holdings_raw_rows=[dict(code=code, report_date=days[0], published_at="2026-03-31",
                                entity_tier="A_HUIJIN", pub_date_source="jjgg_exact", hold_shares=80e8)],
        gross_flows_rows=[dict(code=code, report_date=obs, published_at=days[3], end_shares_yi=40)],
        report_pub_events=[dict(code=code, event_date=obs, published_at=days[3], payload={"report_kind": "quarter"})],
        holder_structure_rows=[dict(code=code, report_date=obs, published_at=days[3], pub_date_source="jjgg_exact",
                                    reconciled_ok=1, indiv_pct=10, internal_pct=20, total_shares_yi=40,
                                    wide_inst_shares=36e8)],
        asof=datetime(2026, 10, 26, 10),
    )


def test_outside_pool_target_cannot_switch_daily_or_quarterly_anchor():
    args = _post()
    args["holdings_raw_rows"].append(dict(args["holdings_raw_rows"][0], code="999999",
                                         report_date="2026-06-30", published_at="2026-08-28"))
    day_args = {k: v for k, v in args.items() if k not in
                {"report_pub_events", "gross_flows_rows", "holder_structure_rows"}}
    day = ev.compute_reduction_lower_bound_series(**day_args)["2026-09-30"]
    post = ev.compute_reduction_bound_post_review(**args)[0]
    assert day["anchor_report_date"] == post["anchor_report_date"] == "2025-12-31"
    assert day["net_lb_10_yi"] == post["daily_net_lb_10_yi"]


@pytest.mark.parametrize("table,field", [
    ("holdings_raw_rows", "first_seen_at"), ("gross_flows_rows", "last_revised_at"),
    ("report_pub_events", "first_seen_at"), ("etf_daily_rows", "last_revised_at"),
    ("holder_structure_rows", "last_revised_at"),
])
def test_post_review_all_dependencies_obey_intraday_asof(table, field):
    args = _post()
    args[table][0][field] = "2026-10-26T14:30:00+08:00"
    before = ev.compute_reduction_bound_post_review(**args)
    if table == "holder_structure_rows":
        assert before[0]["struct_direct_lb_yi"] is None
    else:
        assert before == []
    args["asof"] = datetime(2026, 10, 26, 14, 30)
    assert ev.compute_reduction_bound_post_review(**args)[0]["struct_direct_verified_etfs"] == 1


@pytest.mark.parametrize("flag,pct", [("false", 20), (True, 101), (True, -1), (True, 99)])
def test_invalid_feeder_inputs_revert_to_wide_bound(flag, pct):
    args = _post()
    args["etf_meta"]["510300"]["feeder_verified"] = flag
    args["holder_structure_rows"][0]["internal_pct"] = pct
    post = ev.compute_reduction_bound_post_review(**args)[0]
    assert post["struct_direct_verified_etfs"] == 0
    assert post["struct_direct_lb_yi"] == post["struct_inst_lb_yi"]


def test_b2_baseline_uses_publication_not_following_session_and_refuses_bad_revision():
    days = ["2025-12-31", PREV, T, "2026-12-16"]
    anchor = dict(code="510300", report_date=days[0], published_at=PREV, hold_shares=80e8,
                  entity_tier="A_HUIJIN", pub_date_source="jjgg_exact")
    args = dict(holdings_raw_rows=[anchor], etf_daily_rows=[_etf("510300", d) for d in days],
                trading_calendar=days, etf_meta={"510300": {}}, asof=ASOF, pre_cutover_baseline_registered=True)
    assert ev.compute_reduction_lower_bound_series(**args)[T]["timestamps_proven"]
    anchor["last_revised_at"] = "2026-12-16"
    assert not ev.compute_reduction_lower_bound_series(**args)[T]["timestamps_proven"]


def test_production_cutoff_ignores_stale_floor_in_payload():
    early = {T: dict(strict_replay_state="WATCH", side=1, earliest_next_close="2026-12-15T15:00:00+08:00",
                     data_ready_at="2026-12-15T16:00:00+08:00", timestamps_proven=True)}
    assert ev.build_frozen_shadow_ledger_entries(
        hs300_series=early, hs300_rob_series={}, hs300_floorrob_series={}, reduction_series={},
        main_verdict_series={}, asof=datetime(2026, 12, 16, 14, 59)
    ) == []


@pytest.mark.parametrize("observation,year", [("2027-12-31", 2028), ("2028-01-04", 2028), ("2029-01-02", 2029)])
def test_unverified_calendar_blocks_official_freeze_but_not_preview(observation, year):
    deadline = f"{next_trading_day(observation)}T15:00:00+08:00"
    rec = dict(strict_replay_state="WATCH", side=1, earliest_next_close=deadline,
               data_ready_at=f"{observation}T16:00:00+08:00", timestamps_proven=True)
    audit = ev.build_frozen_shadow_ledger_entries(
        hs300_series={observation: rec}, reduction_series={}, asof=datetime.fromisoformat(deadline)
    )[0]
    assert audit["record_kind"] == "prospective_audit" and audit["state"] == "UNPROVEN_TIMESTAMP"
    assert audit["payload"]["audit_reason"] == "calendar_unverified"
    assert audit["payload"]["unverified_calendar_years"] == [year]
    assert not audit["timestamps_proven"] and audit["side"] is None
    assert audit["earliest_next_close"] == deadline and rec["side"] == 1 and rec["timestamps_proven"]


def test_verified_2027_cross_year_freeze_and_provisional_audit_immutability(tmp_path):
    import sqlite3
    from unittest.mock import patch
    from src.db import Database
    from src.server import _apply_live_freeze_clock

    holidays, meta = load_holiday_calendar()
    verified = ev.verified_calendar_years(meta, holidays)
    assert {"2026", "2027"} <= verified
    assert 2027 not in meta["provisional_years"]
    assert 2028 in meta["provisional_years"] and "2028" not in verified

    # 2027 官方节假日关键跨日边界（含跨年）及 2028 端午（正五月初五 05-28 周日顺延 05-29，非闰五月 06-26/27）
    for obs_d, next_d in (
        ("2026-12-31", "2027-01-04"),
        ("2027-02-04", "2027-02-15"),
        ("2027-04-02", "2027-04-06"),
        ("2027-04-30", "2027-05-06"),
        ("2027-06-08", "2027-06-10"),
        ("2027-09-14", "2027-09-16"),
        ("2027-09-30", "2027-10-08"),
        ("2027-12-31", "2028-01-04"),
        ("2028-05-26", "2028-05-30"),
    ):
        assert next_trading_day(obs_d) == next_d
    assert is_trading_day("2028-06-26") and is_trading_day("2028-06-27")

    db = Database(tmp_path / "cross_year_cal.db")

    # 2026-12-31 -> 2027-01-04 与 2027-01-04 -> 2027-01-05 两端均已核验，可正式定格落账且 API 升格为 ELIGIBLE
    for obs, expected_next in (("2026-12-31", "2027-01-04"), ("2027-01-04", "2027-01-05")):
        deadline = f"{expected_next}T15:00:00+08:00"
        rec = dict(trade_date=obs, strict_replay_state="WATCH", side=1,
                   earliest_next_close=deadline, data_ready_at=f"{obs}T16:00:00+08:00",
                   timestamps_proven=True)
        entry = ev.build_frozen_shadow_ledger_entries(
            hs300_series={obs: rec}, reduction_series={}, asof=datetime.fromisoformat(deadline)
        )[0]
        assert entry["record_kind"] == "prospective_frozen" and entry["state"] == "WATCH"
        assert entry["side"] == 1 and entry["timestamps_proven"] is True
        assert db.append_shadow_ledger_entries([entry]) == 1
        stored = db.get_shadow_ledger_entries(start_date=obs, end_date=obs)
        assert len(stored) == 1 and stored[0]["record_kind"] == "prospective_frozen"
        api = _apply_live_freeze_clock(
            {"hs300_corroboration": rec}, datetime.fromisoformat(deadline),
            cutover_date="2026-12-15", trade_date=obs,
        )["hs300_corroboration"]
        assert api["freeze_status"] == "ELIGIBLE" and api["strict_replay_state"] == "WATCH"

    # 暂定年份 2028 只计审计；写入台账后即便后续核准也不改写/删除既有审计记录
    obs_prov = "2027-12-31"
    deadline_prov = "2028-01-04T15:00:00+08:00"
    rec_prov = dict(strict_replay_state="WATCH", side=1, earliest_next_close=deadline_prov,
                    data_ready_at=f"{obs_prov}T16:00:00+08:00", timestamps_proven=True)
    prov_audit = ev.build_frozen_shadow_ledger_entries(
        hs300_series={obs_prov: rec_prov}, reduction_series={}, asof=datetime.fromisoformat(deadline_prov)
    )
    assert len(prov_audit) == 1 and prov_audit[0]["record_kind"] == "prospective_audit"
    assert db.append_shadow_ledger_entries(prov_audit) == 1
    before_rows = db.get_shadow_ledger_entries(start_date=obs_prov, end_date=obs_prov)
    assert len(before_rows) == 1 and before_rows[0]["state"] == "UNPROVEN_TIMESTAMP"
    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute("UPDATE shadow_evidence_ledger SET state='WATCH' WHERE trade_date=?", (obs_prov,))
    with pytest.raises(sqlite3.IntegrityError):
        with db.connect() as conn:
            conn.execute("DELETE FROM shadow_evidence_ledger WHERE trade_date=?", (obs_prov,))
    assert db.get_shadow_ledger_entries(start_date=obs_prov, end_date=obs_prov) == before_rows

    # 模拟后续 2028 转正后重跑追加：原 prospective_audit 既有记录保持完全不变（仅只追加、永不覆写）
    approved_meta = {
        **meta,
        "verified_years": sorted(set(meta["verified_years"]) | {2028}),
        "provisional_years": [y for y in meta["provisional_years"] if y != 2028],
    }
    with (
        patch("src.sidecar_evidence.load_holiday_calendar", return_value=(holidays, approved_meta)),
        patch("src.trading_calendar.load_holiday_calendar", return_value=(holidays, approved_meta)),
    ):
        after_entries = ev.build_frozen_shadow_ledger_entries(
            hs300_series={obs_prov: rec_prov}, reduction_series={}, asof=datetime.fromisoformat(deadline_prov)
        )
        assert len(after_entries) == 1 and after_entries[0]["record_kind"] == "prospective_frozen"
        db.append_shadow_ledger_entries(after_entries)
    after_audit_rows = db.get_shadow_ledger_entries(
        start_date=obs_prov, end_date=obs_prov, record_kind="prospective_audit"
    )
    assert after_audit_rows == before_rows


@pytest.mark.parametrize("unit,volume,variant,expected", [
    ("tencent_raw", 123456, "V", "UNIT_NOT_VERIFIED"),
    ("sina_shares", None, "rob", "MISSING_VOLUME"),
    ("sina_shares", 123456, "floorrob", "INSUFFICIENT_HISTORY"),
])
def test_b1_incomplete_late_benchmark_hidden_in_api_and_ledger(unit, volume, variant, expected):
    from src.server import _apply_live_freeze_clock

    arrival = "2026-12-17T09:00:00+08:00"
    bm = dict(trade_date=T, volume=volume, volume_unit=unit, first_seen_at=arrival)
    rec = ev.compute_hs300_sidecar_series(
        etf_daily_rows=[], benchmark_000300_rows=[bm], asof=ASOF, variant=variant
    )[T]
    assert rec["data_ready_at"] == arrival
    module = rec["module_name"]
    api = _apply_live_freeze_clock({module: rec}, ASOF.replace(tzinfo=ev.BEIJING_TZ))
    assert api[module]["strict_replay_state"] == "WAIT"
    assert "benchmark_volume" not in api[module]
    after = _apply_live_freeze_clock({module: rec}, datetime.fromisoformat(arrival))
    assert after[module]["strict_replay_state"] == expected
    series = {"hs300_series": {}, "hs300_rob_series": {}, "hs300_floorrob_series": {},
              "main_verdict_series": {}, "reduction_series": {}}
    series[{"V": "hs300_series", "rob": "hs300_rob_series", "floorrob": "hs300_floorrob_series"}[variant]][T] = rec
    audits = ev.build_frozen_shadow_ledger_entries(**series, asof=ASOF)
    audit = next(a for a in audits if a["module_name"] == module)
    assert audit["record_kind"] == "prospective_audit" and audit["state"] == "INCOMPLETE"
    assert "benchmark_volume" not in audit["payload"] and "123456" not in json.dumps(audit)


def test_late_close_delays_main_b1_and_b2_until_actual_arrival():
    arrival = "2026-12-17T09:00:00+08:00"
    args = _b1_inputs()
    args["etf_daily_rows"][-1]["first_seen_at"] = arrival
    assert ev.compute_hs300_sidecar_series(**args)[T]["data_ready_at"] == arrival
    main = dict(daily_logs=[dict(trade_date=T, data_stage="VERIFIED", verdict_code="QUIET")],
                etf_meta={"510330": {}}, etf_daily_rows=args["etf_daily_rows"])
    early = ev.build_main_verdict_series(**main, asof=ASOF)[T]
    assert early["data_ready_at"] == arrival and early["strict_replay_state"] == "WAIT"
    late = datetime.fromisoformat(arrival)
    verdicts = ev.build_main_verdict_series(**main, asof=late)
    rows = ev.build_frozen_shadow_ledger_entries(
        hs300_series={}, reduction_series={}, main_verdict_series=verdicts, asof=late
    )
    assert rows[0]["record_kind"] == "late_arrival"
    b2 = ev.compute_reduction_lower_bound_series(
        etf_daily_rows=[_etf("510330", "2025-12-31"), *args["etf_daily_rows"]],
        etf_meta=main["etf_meta"], trading_calendar=["2025-12-31", PREV, T, "2026-12-16"],
        holdings_raw_rows=[dict(code="510330", report_date="2025-12-31", published_at="2026-03-31",
                                entity_tier="A_HUIJIN", pub_date_source="jjgg_exact", hold_shares=80e8)],
        asof=ASOF, pre_cutover_baseline_registered=True,
    )[T]
    assert b2["data_ready_at"] == arrival and b2["strict_replay_state"] == "WAIT"
