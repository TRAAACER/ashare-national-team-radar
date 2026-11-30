"""v4.4.0 三速架构（1日急报 / 5日主判断 2.5*T_s / 10日中期确认 3.5*T_s）与审查修复全场景回归测试（覆盖 T01~T10 + 防左端滑出 + 状态变更去重）."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.db import Database
from src.direction_engine import (
    WaveRegimeTracker,
    evaluate_direction_layer,
    evaluate_window_slots,
)
from src.server import create_app
from src.sync_service import SyncService


def _biz_days(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def _run_day(
    tracker: WaveRegimeTracker,
    *,
    trade_date: str,
    verdict_code: str,
    F_center: float | None,
    T_m: float = 26.0,
    T_s: float = 65.0,
    data_stage: str = "VERIFIED",
    E_core: float | None = 0.42,
    r_ff_yi: float | None = None,
    r_ff_available: bool = True,
    scen_sums: dict[str, float] | None = None,
    f_min_override: float | None = None,
    f_max_override: float | None = None,
    official_events: list[dict] | None = None,
) -> dict:
    if F_center is None or data_stage != "VERIFIED":
        f_min = f_max = None
        rff_val = None
        rff_info = {"available": False, "r_ff_pct": None, "r_ff_yi": None, "n_indices": 0}
        core_rows: list[dict] = []
        inv_map: dict = {}
    else:
        f_min = (
            f_min_override
            if f_min_override is not None
            else (F_center * 0.7 if F_center > 0 else F_center * 1.3)
        )
        f_max = (
            f_max_override
            if f_max_override is not None
            else (F_center * 1.3 if F_center > 0 else F_center * 0.7)
        )
        if r_ff_available:
            rff_val = r_ff_yi if r_ff_yi is not None else F_center * 0.6
            rff_pct = 0.8 if rff_val >= 0 else -0.8
            rff_info = {"available": True, "r_ff_pct": rff_pct, "r_ff_yi": rff_val, "n_indices": 3}
        else:
            rff_val = None
            rff_info = {"available": False, "r_ff_pct": None, "r_ff_yi": None, "n_indices": 0}
        core_rows = [
            {"code": f"C{i}", "group_id": f"G{i}", "_exact_index": f"IDX{i}", "_F_yi": F_center / 4.0}
            for i in range(4)
        ]
        inv_map = {f"C{i}": {"_center_dF_raw": F_center / 4.0} for i in range(4)}

    wctx = tracker.snapshot_for_day(
        trade_date,
        F_center if data_stage == "VERIFIED" else None,
        T_m,
        T_s,
        F_min_raw=f_min,
        F_max_raw=f_max,
        r_ff_yi=rff_val,
        scen_sums=scen_sums,
    )
    res = evaluate_direction_layer(
        trade_date=trade_date,
        data_stage=data_stage,
        verdict_code=verdict_code,
        F_center_raw=F_center if data_stage == "VERIFIED" else None,
        F_min_raw=f_min,
        F_max_raw=f_max,
        T_m=T_m,
        T_s=T_s,
        core_rows=core_rows,
        inv_map=inv_map,
        r_ff_info=rff_info,
        E_core=E_core,
        active_official_events=official_events or [],
        new_channel_candidates=[],
        rolling_history=[F_center] if F_center is not None else [None],
        direct_cap_active=False,
        named_anchor_age_days=50,
        index_flows={"000300": {"net_flow_yi": F_center or 0.0, "nt_mid_yi": F_center or 0.0}},
        wave_context=wctx,
        scen_sums_raw=scen_sums,
    )
    tracker.commit_day(
        trade_date=trade_date,
        data_stage=data_stage,
        F_center_raw=F_center,
        T_m=T_m,
        T_s=T_s,
        final_direction=res["decision"]["final_direction"],
        wave_regime=res["wave_regime"],
        F_min_raw=f_min,
        F_max_raw=f_max,
        r_ff_yi=rff_val,
        scen_sums=scen_sums,
        has_conflict=bool(res.get("conflict_reasons")),
        conflict_reasons=res.get("conflict_reasons") or [],
        core_sync=res.get("core_sync") or {},
        day_slot=res.get("day_slot"),
    )
    return res


def test_t01_daily_quiet_does_not_block_independent_5d_main_wave() -> None:
    """T01: 5日累计独立达到 2.5*T_s(162.5亿) 且当日为 QUIET 同向小买(+20亿 < T_m=26亿)时，5日主判断应独立确认买入."""
    tr = WaveRegimeTracker()
    days = _biz_days(date(2026, 11, 2), 5)
    flows = [(55.0, "MODERATE_BUY"), (0.0, "QUIET"), (60.0, "MODERATE_BUY"), (35.0, "MODERATE_BUY"), (20.0, "QUIET")]
    out = None
    for d, (f, vc) in zip(days, flows):
        out = _run_day(tr, trade_date=d, verdict_code=vc, F_center=f)
    assert out is not None
    assert out["window_5"]["status"] == "CONFIRMED_BUY"
    assert out["window_5"]["cum_yi"] == 170.0
    assert out["direction_code"] == "MODERATE_BUY"
    assert out["wave_regime"]["regime_code"] == "BUY_WAVE"
    assert out["wave_regime"]["wave_transition"] == "WAVE_ENTER"
    assert out["decision"]["alert_kind"] == "directional"
    assert out["decision"]["alert_transition_eligible"] is True
    assert "WINDOW_5D_INDEPENDENT_CONFIRM" in out["reason_codes"]


def test_anti_rolloff_prevents_phantom_entry_on_opposite_day() -> None:
    """防左端滑出假触发：第 5 日仅因 t-5 大买滑出导致 B5 <= -2.5，但当日明明正流入(+15亿)时，严禁新启动 SELL_WAVE."""
    tr = WaveRegimeTracker()
    days = _biz_days(date(2026, 4, 8), 6)
    # Day 0 大买 +120（次后滑出），Day 1~4 连续小卖 -50,-50,-50,-40（含 Day 0 时 B5 仍未达 -2.5）
    _run_day(tr, trade_date=days[0], verdict_code="STRONG_BUY", F_center=120.0)
    _run_day(tr, trade_date=days[1], verdict_code="MODERATE_SELL", F_center=-50.0)
    _run_day(tr, trade_date=days[2], verdict_code="MODERATE_SELL", F_center=-50.0)
    _run_day(tr, trade_date=days[3], verdict_code="MODERATE_SELL", F_center=-50.0)
    _run_day(tr, trade_date=days[4], verdict_code="MODERATE_SELL", F_center=-40.0)
    # Day 5: Day 0(+120) 滑出，即使 Day 5 是正流入 +15亿，5日累计仍 = -175亿 <= -162.5亿；防滑出守卫必须禁止当日新起 SELL_WAVE！
    r5 = _run_day(tr, trade_date=days[5], verdict_code="QUIET", F_center=15.0)
    assert r5["window_5"]["cum_yi"] == -175.0
    assert r5["wave_regime"]["regime_code"] == "NEUTRAL"
    assert r5["direction_code"] == "QUIET"
    assert r5["decision"]["alert_kind"] == "none"


def test_t03_t08_fixed_calendar_slots_missing_day_and_sparse_gap_clear() -> None:
    """T03 & T08: 缺数日占据固定槽位绝不向前借老日；>25天长断档清空槽位历史，11月3日绝不流入11月30日窗口."""
    tr = WaveRegimeTracker()
    days = _biz_days(date(2026, 11, 2), 7)
    plan = [
        (100.0, "VERIFIED", "STRONG_BUY"),
        (10.0, "VERIFIED", "QUIET"),
        (None, "SHARES_PARTIAL", "SHARES_PARTIAL"),
        (10.0, "VERIFIED", "QUIET"),
        (None, "SHARES_PARTIAL", "SHARES_PARTIAL"),
        (10.0, "VERIFIED", "QUIET"),
        (10.0, "VERIFIED", "QUIET"),
    ]
    res = None
    for d, (f, stg, vc) in zip(days, plan):
        res = _run_day(tr, trade_date=d, verdict_code=vc, F_center=f, data_stage=stg)
    assert res is not None
    # 最近 5 个交易日槽位：[None, +10, None, +10, +10] -> 仅 3/5 有效，累计 +30（绝不是借来 +100 凑成 +140！）
    assert res["window_5"]["valid_days"] == 3
    assert res["window_5"]["is_complete"] is False
    assert res["window_5"]["status"] == "PARTIAL_WINDOW"
    assert res["window_5"]["cum_yi"] == 30.0

    # T08: 27 天断档（2026-11-03 +100亿 -> 2026-11-30 +30亿）不得把 11-03 混入 11-30 的 5 日窗口
    tr2 = WaveRegimeTracker()
    _run_day(tr2, trade_date="2026-11-03", verdict_code="STRONG_BUY", F_center=100.0)
    r_nov30 = _run_day(tr2, trade_date="2026-11-30", verdict_code="MODERATE_BUY", F_center=30.0)
    assert r_nov30["window_5"]["valid_days"] == 1
    assert r_nov30["window_5"]["cum_yi"] == 30.0
    assert r_nov30["direction_code"] == "ISOLATED_FLOW"


def test_t04_rff_missing_caps_evidence_tier_below_high_core() -> None:
    """T04: 5日 R_ff 全缺(0/5 < 4/5)时，rff_sufficient=False 且绝不授予 HIGH_EVIDENCE_CORE."""
    tr = WaveRegimeTracker()
    days = _biz_days(date(2026, 10, 12), 5)
    out = None
    for d in days:
        out = _run_day(
            tr,
            trade_date=d,
            verdict_code="MODERATE_BUY",
            F_center=40.0,
            r_ff_available=False,
        )
    assert out is not None
    assert out["window_5"]["rff_valid_days"] == 0
    assert out["window_5"]["rff_sufficient"] is False
    assert out["evidence_tier"] == "INSUFFICIENT_EVIDENCE"
    assert "RFF_COVERAGE_INSUFFICIENT" in out["reason_codes"]


def test_t05_historical_conflict_memory_blocks_subsequent_5d_confirmation() -> None:
    """T05: 第 2~4 日因 E=0.10 判 CONFLICT (+80×3)，第 5 日 E=0.42 (+30) 时历史冲突不得被遗忘而凑出确认波段."""
    tr = WaveRegimeTracker()
    days = _biz_days(date(2026, 9, 28), 5)
    _run_day(tr, trade_date=days[0], verdict_code="QUIET", F_center=0.0, E_core=0.42)
    for k in (1, 2, 3):
        rk = _run_day(tr, trade_date=days[k], verdict_code="STRONG_BUY", F_center=80.0, E_core=0.10)
        assert rk["direction_code"] == "CONFLICT"
    r5 = _run_day(tr, trade_date=days[4], verdict_code="MODERATE_BUY", F_center=30.0, E_core=0.42)
    assert r5["window_5"]["conflict_days"] == 3
    assert r5["window_5"]["conflict_blocked"] is True
    assert r5["window_5"]["status"] == "CONFLICT_BLOCKED"
    assert r5["wave_regime"]["regime_code"] == "NEUTRAL"
    assert r5["direction_code"] == "ISOLATED_FLOW"
    assert r5["decision"]["alert_kind"] == "none"


def test_t06_counter_wave_extreme_flash_fires_independent_event_without_flipping_5d_wave() -> None:
    """T06: 确认 5 日 BUY_WAVE 后单日出现 -150亿(>=2*65) 反向极端异动：5日波段不隔日翻脸，但独立 1 日急报必须触发不静默."""
    tr = WaveRegimeTracker()
    days = _biz_days(date(2026, 7, 13), 6)
    for d in days[:5]:
        _run_day(tr, trade_date=d, verdict_code="STRONG_BUY", F_center=100.0)
    assert tr.regime_code == "BUY_WAVE"

    # Day 5: 反向极端砸盘 -150亿（2.31*T_s）
    r6 = _run_day(tr, trade_date=days[5], verdict_code="STRONG_SELL", F_center=-150.0)
    assert r6["wave_regime"]["regime_code"] == "BUY_WAVE"
    assert r6["daily_event"]["active"] is True
    assert r6["daily_event"]["kind"] == "EXTREME_SELL"
    assert r6["daily_event"]["is_counter_wave"] is True
    assert r6["direction_code"] == "WAVE_PULLBACK"
    assert r6["decision"]["alert_kind"] == "flash_event"
    assert r6["decision"]["alert_transition_eligible"] is True
    assert r6["wave_regime"]["trend_phase"] == "REVERSAL_WATCH"


def test_t07_fixed_9_path_envelope_prevents_spurious_cross_zero() -> None:
    """T07: 同一 9 情景路径先累加再取极值保持全正，而逐日极值压力包络跨零."""
    # 直接使用复现的 9 条路径精确数值（Day1 买 + Day2 赎回 + 3 日 0）
    day1_scen = {
        "b05_s05": 4.576, "b05_s10": 4.576, "b05_s20": 4.576,
        "b10_s05": 8.751, "b10_s10": 8.751, "b10_s20": 8.751,
        "b20_s05": 16.093, "b20_s10": 16.093, "b20_s20": 16.093,
    }
    day2_scen = {
        "b05_s05": -1.044, "b05_s10": -2.046, "b05_s20": -3.931,
        "b10_s05": -2.001, "b10_s10": -3.848, "b10_s20": -7.146,
        "b20_s05": -3.692, "b20_s10": -6.876, "b20_s20": -12.090,
    }
    zero_scen = {k: 0.0 for k in day1_scen}
    slots = [
        {"trade_date": "2026-10-12", "verified": True, "mid": 8.751, "low": min(day1_scen.values()), "high": max(day1_scen.values()), "scen_sums": day1_scen, "T_m": 1.0, "T_s": 2.0, "r_ff_yi": 5.0, "has_conflict": False, "core_buy_groups": 2},
        {"trade_date": "2026-10-13", "verified": True, "mid": -3.848, "low": min(day2_scen.values()), "high": max(day2_scen.values()), "scen_sums": day2_scen, "T_m": 1.0, "T_s": 2.0, "r_ff_yi": -2.0, "has_conflict": False, "core_buy_groups": 0},
        {"trade_date": "2026-10-14", "verified": True, "mid": 0.0, "low": 0.0, "high": 0.0, "scen_sums": zero_scen, "T_m": 1.0, "T_s": 2.0, "r_ff_yi": 0.0, "has_conflict": False, "core_buy_groups": 0},
        {"trade_date": "2026-10-15", "verified": True, "mid": 0.0, "low": 0.0, "high": 0.0, "scen_sums": zero_scen, "T_m": 1.0, "T_s": 2.0, "r_ff_yi": 0.0, "has_conflict": False, "core_buy_groups": 0},
        {"trade_date": "2026-10-16", "verified": True, "mid": 0.0, "low": 0.0, "high": 0.0, "scen_sums": zero_scen, "T_m": 1.0, "T_s": 2.0, "r_ff_yi": 0.0, "has_conflict": False, "core_buy_groups": 0},
    ]
    w5 = evaluate_window_slots(slots, n_days=5, thr_mult=2.0, cur_T_s=2.0, cur_T_m=1.0)
    assert w5["envelope_mode"] == "FIXED_9_PATHS"
    assert w5["cum_low_yi"] > 0.0
    assert abs(w5["cum_low_yi"] - 0.6) <= 0.1
    assert abs(w5["cum_high_yi"] - 12.4) <= 0.1
    # 逐日极值压力包络确实跨零 (< 0)，但 9 路径主窗口包络严格为正
    assert w5["stress_low_yi"] < 0.0


def test_t02_t09_independent_10d_envelope_and_cooling_phase() -> None:
    """T02 & T09: 10日拥有独立情景包络校验（跨零不确认）；10日偏买而近5日回落时正确显示放缓降温，不冒充5日买入."""
    # Part 1 (T09): 前 5 日每日 +45 但情景下限 -10，后 5 日每日 +3 下限 +2 -> 10日累计下限 -40 跨零 -> 10日不得确认！
    tr1 = WaveRegimeTracker()
    days10 = _biz_days(date(2026, 5, 4), 10)
    r_last = None
    for idx, d in enumerate(days10):
        if idx < 5:
            r_last = _run_day(tr1, trade_date=d, verdict_code="QUIET", F_center=45.0, f_min_override=-10.0, f_max_override=100.0)
        else:
            r_last = _run_day(tr1, trade_date=d, verdict_code="QUIET", F_center=3.0, f_min_override=2.0, f_max_override=4.0)
    assert r_last is not None
    assert r_last["window_10"]["cum_yi"] == 240.0
    assert r_last["window_10"]["cum_low_yi"] < 0.0
    assert r_last["window_10"]["direction"] == "NEUTRAL"
    assert r_last["wave_regime"]["regime_code"] == "NEUTRAL"

    # Part 2 (T02): 连续 10 日稳健增持 +25 亿（5日=125 < 162.5，10日=250 >= 227.5）-> 5日中性、10日独立确认、趋势为 COOLING_BUY / 背景偏买
    tr2 = WaveRegimeTracker()
    r10 = None
    for d in days10:
        r10 = _run_day(tr2, trade_date=d, verdict_code="QUIET", F_center=25.0)
    assert r10 is not None
    assert r10["window_5"]["direction"] == "NEUTRAL"
    assert r10["window_10"]["direction"] == "BUY"
    assert r10["wave_regime"]["regime_code"] == "NEUTRAL"
    assert r10["wave_regime"]["trend_phase"] == "COOLING_BUY"


def test_t10_episode_transition_alert_dedup_and_daily_repeat_toggle(tmp_path: Path) -> None:
    """T10: 连续 10 日增持波段在默认模式下仅于 WAVE_ENTER 与 TREND_CONFIRMED_10D 弹窗，同状态日静默；开启每日续弹开关后恢复逐日提醒."""
    db = Database(tmp_path / "ep_dedup.db")
    svc = SyncService(db)
    tr = WaveRegimeTracker()
    days = _biz_days(date(2026, 10, 8), 10)
    stored_dates: list[str] = []
    for d in days:
        res = _run_day(tr, trade_date=d, verdict_code="MODERATE_BUY", F_center=40.0)
        db.upsert_daily_log(
            {
                "trade_date": d,
                "data_stage": "VERIFIED",
                "sh_shares_ready": True,
                "sz_shares_ready": True,
                "sh_index_close": 3400.0,
                "sh_index_pct": 0.2,
                "hs300_close": 4000.0,
                "hs300_pct": 0.3,
                "zz1000_pct": 0.1,
                "cyb_pct": 0.2,
                "total_net_flow_yi": 60.0,
                "gross_inflow_yi": 70.0,
                "gross_outflow_yi": 10.0,
                "nt_est_low_yi": 28.0,
                "nt_est_mid_yi": 40.0,
                "nt_est_high_yi": 52.0,
                "nt_confidence": 75.0,
                "verdict_code": res["decision"]["final_direction"],
                "verdict_label": res["decision"]["final_direction_label"],
                "rotation_desc": "",
                "lamps": [],
                "group_flows": [],
                "top_movers": [],
                "scale": {"alert_flow_yi": 65.0, "T_m": 26.0, "T_s": 65.0},
                "meta": {
                    "engine_revision": "v4.4.0",
                    "decision": res["decision"],
                    "wave_regime": res["wave_regime"],
                    "window_5": res["window_5"],
                    "window_10": res["window_10"],
                    "daily_event": res["daily_event"],
                    "evidence_tier": res["evidence_tier"],
                    "evidence_badge": res["evidence_badge"],
                    "episode_id": res["decision"]["episode_id"],
                    "wave_transition": res["decision"]["wave_transition"],
                    "alert_transition_eligible": res["decision"]["alert_transition_eligible"],
                },
                "auto_summary": f"{d} 自动复盘摘要",
            }
        )
        stored_dates.append(d)

    # 默认模式 notify_wave_daily_repeat=False：逐日模拟晚间巡检，应只在第 5 日(WAVE_ENTER)与第 10 日(TREND_CONFIRMED_10D)触发 2 次！
    settings_default = {**db.get_settings(), "notify_win_toast": True, "notify_daily_summary": False, "notify_wave_daily_repeat": False}
    fired_keys: list[str] = []

    def _capture_outbox(*, dedup_keys, **_kwargs):
        for dk, _, _ in dedup_keys:
            fired_keys.append(dk)
        return ["win_toast"]

    with patch.object(svc, "_deliver_via_outbox", side_effect=_capture_outbox):
        for d in stored_dates:
            svc._dispatch_daily_alerts([d], settings_default)

    assert len(fired_keys) == 2, f"Expected exactly 2 transition alerts (WAVE_ENTER + TREND_CONFIRMED_10D), got {fired_keys}"
    assert fired_keys[0].endswith(":WAVE_ENTER")
    assert fired_keys[1].endswith(":TREND_CONFIRMED_10D")

    # 开启 notify_wave_daily_repeat=True：从第 5 日到第 10 日共 6 个波段确认日都会发按日提醒
    settings_repeat = {**settings_default, "notify_wave_daily_repeat": True}
    repeat_keys: list[str] = []

    def _capture_repeat(*, dedup_keys, **_kwargs):
        for dk, _, _ in dedup_keys:
            repeat_keys.append(dk)
        return ["win_toast"]

    with patch.object(svc, "_deliver_via_outbox", side_effect=_capture_repeat):
        for d in stored_dates:
            svc._dispatch_daily_alerts([d], settings_repeat)
    assert len(repeat_keys) == 6

    # 验证设置接口支持持久化切换 notify_wave_daily_repeat
    client = TestClient(create_app(db, svc))
    r_put = client.put("/api/settings", json={"notify_wave_daily_repeat": True})
    assert r_put.status_code == 200
    assert r_put.json()["settings"]["notify_wave_daily_repeat"] is True


def test_recent_control_pool_coverage_check(tmp_path: Path) -> None:
    """对照补齐检查不仅看全库历史总天数，更校验近 10 个交易日实时对照覆盖."""
    db = Database(tmp_path / "ctl_cov.db")
    old_days = _biz_days(date(2024, 1, 2), 25)
    db.upsert_control_etf_daily(
        [
            {"trade_date": d, "code": "510390", "exact_index": "000300", "total_shares": 1e8, "nav": 1.0, "share_source": "sse"}
            for d in old_days
        ]
    )
    recent_10 = _biz_days(date(2026, 11, 16), 10)
    stats = db.get_control_pool_coverage_stats(recent_dates=recent_10)
    assert stats["control_days"] == 25
    assert stats["recent_control_days"] == 0
