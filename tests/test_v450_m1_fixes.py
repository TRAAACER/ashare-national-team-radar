"""v4.5.0 Milestone M1 专项单元测试（覆盖 F1 反向波段路由 / F2 对照池僵尸降权 / F3 狂热库存隔离与 V4_LOCKED 兼容 / F4 入场防抖与 R_ff 一致性 / F5 灯5分支与 CNINFO 分页 HTTPS）."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.analyzer import (
    V45_PROD_SPEC,
    V4_LOCKED_BASE_SPEC,
    NationalTeamAnalyzer,
    _weighted_median,
    evaluate_v4_lamp5_counter_cyclical,
)
from src.config import load_watchlist
from src.db import Database
from src.direction_engine import WaveRegimeTracker, evaluate_direction_layer, evaluate_window_slots
from src.fetchers.holdings_ann import fetch_cninfo_announcements


def _biz_days(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def _run_l2_day(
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
    official_events: list[dict] | None = None,
) -> dict:
    if F_center is None or data_stage != "VERIFIED":
        f_min = f_max = None
        rff_val = None
        rff_info = {"available": False, "r_ff_pct": None, "r_ff_yi": None, "n_indices": 0}
        core_rows: list[dict] = []
        inv_map: dict = {}
    else:
        f_min = F_center * 0.7 if F_center > 0 else F_center * 1.3
        f_max = F_center * 1.3 if F_center > 0 else F_center * 0.7
        if r_ff_available:
            rff_val = r_ff_yi if r_ff_yi is not None else F_center * 0.6
            rff_pct = 0.8 if rff_val > 0 else (-0.8 if rff_val < 0 else 0.0)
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
        has_conflict=bool(res.get("conflict_reasons")),
        conflict_reasons=res.get("conflict_reasons") or [],
        core_sync=res.get("core_sync") or {},
        day_slot=res.get("day_slot"),
    )
    return res


# ==============================================================================
# F1: Layer 2 Opposite-Sign Wave Routing
# ==============================================================================


def test_f1_opposite_sign_days_in_active_wave_never_emit_buy_or_sell() -> None:
    """F1: BUY_WAVE 中温和反向(-0.6*T_m)标 WAVE_PULLBACK，微弱反向(-0.1*T_m)标 QUIET，ROTATION(WAVE_COOLING_WATCH)保留 ROTATION."""
    tr = WaveRegimeTracker()
    days = _biz_days(date(2026, 11, 2), 11)
    # 5 日建仓确立 BUY_WAVE (T_m=26, T_s=65, 2.5*T_s=162.5)
    for d in days[:5]:
        r = _run_l2_day(tr, trade_date=d, verdict_code="MODERATE_BUY", F_center=45.0)
    assert r["wave_regime"]["regime_code"] == "BUY_WAVE"

    # Day 5: -16.0 (-0.615*T_m, -T_m < cur_f < -0.45*T_m) -> WAVE_PULLBACK (绝不能标 STRONG_BUY/MODERATE_BUY)
    r_pb = _run_l2_day(tr, trade_date=days[5], verdict_code="QUIET", F_center=-16.0)
    assert r_pb["direction_code"] == "WAVE_PULLBACK"
    assert r_pb["decision"]["alert_kind"] == "none"
    assert r_pb["wave_regime"]["regime_code"] == "BUY_WAVE"
    assert "ANTI_WHIPSAW_WAVE_PULLBACK" in r_pb["reason_codes"]

    # Day 6: -2.5 (-0.096*T_m, |cur_f| < 0.45*T_m) -> QUIET (绝不能标 BUY)
    r_q = _run_l2_day(tr, trade_date=days[6], verdict_code="QUIET", F_center=-2.5)
    assert r_q["direction_code"] == "QUIET"
    assert r_q["decision"]["alert_kind"] == "none"
    assert r_q["wave_regime"]["regime_code"] == "BUY_WAVE"
    assert "WAVE_OPPOSITE_QUIET_DAY" in r_q["reason_codes"]

    # Day 7: 10日已达标(b10 > 3.5)但当日仅极小正流入 +3.0 (< 0.45*T_m) -> 不得升级 STRONG_BUY
    for d_k in days[7:10]:
        _run_l2_day(tr, trade_date=d_k, verdict_code="MODERATE_BUY", F_center=40.0)
    r_small_pos = _run_l2_day(tr, trade_date=days[10], verdict_code="QUIET", F_center=3.0)
    assert r_small_pos["direction_code"] == "MODERATE_BUY"

    # ROTATION 在 WAVE_COOLING_WATCH 期（2026-11-11 模式）必须保留 ROTATION，而非跌入 MODERATE_BUY
    tr_rot = WaveRegimeTracker()
    d_rot = _biz_days(date(2026, 11, 2), 7)
    for d in d_rot[:5]:
        _run_l2_day(tr_rot, trade_date=d, verdict_code="MODERATE_BUY", F_center=35.0)
    # Day 5: 仍处 BUY_WAVE 但降温 -> Day 6: 小幅反向 -11.0 且 Layer 1 verdict_code="ROTATION" -> WAVE_COOLING_WATCH
    _run_l2_day(tr_rot, trade_date=d_rot[5], verdict_code="QUIET", F_center=-25.0)
    r_rot = _run_l2_day(tr_rot, trade_date=d_rot[6], verdict_code="ROTATION", F_center=-11.0)
    assert r_rot["wave_regime"]["wave_transition"] == "WAVE_COOLING_WATCH"
    assert r_rot["direction_code"] == "ROTATION"


# ==============================================================================
# F2: Control Pool Causal Zombie-Zero Governance
# ==============================================================================


def test_f2_weighted_median_algebraic_balance_and_causal_z20() -> None:
    """F2: 验证 _weighted_median 的 0.35 代数区间 (1/3, 2/5) 兼顾抗异常值与抗僵尸稀释."""
    assert _weighted_median([]) is None
    assert _weighted_median([(1.0, 1.0), (3.0, 1.0)]) == pytest.approx(2.0)
    assert _weighted_median([(1.0, 1.0), (2.0, 1.0), (4.0, 1.0)]) == pytest.approx(2.0)

    # 2024-08-05 异常保护：1 只活跃暴冲 +16.43% (w=1.0) vs 3 只 0% 僵尸 (w=0.35*3=1.05 > 1.0) -> 保持 0.0
    pairs_aug5 = [(0.0, 0.35), (0.0, 0.35), (0.0, 0.35), (0.1643, 1.0)]
    assert _weighted_median(pairs_aug5) == pytest.approx(0.0)

    # 2023-02-07 抗僵尸稀释：2 只活跃大盘 (-4.71%, -4.49%, w=1.0*2=2.0) vs 5 只 0% 僵尸 (w=0.35*5=1.75 < 2.0)
    pairs_feb7 = [(-0.0471, 1.0), (-0.0449, 1.0)] + [(0.0, 0.35)] * 5
    assert _weighted_median(pairs_feb7) == pytest.approx(-0.0449)


def test_f2_load_control_pool_daily_q_strictly_causal_z20(tmp_path: Path) -> None:
    """F2: _load_control_pool_daily_q 计算严格因果 t-20..t-1 zero_rate_20d，小于 5 日前序默认为 0.0."""
    db = Database(tmp_path / "f2_z20.db")
    days = _biz_days(date(2025, 1, 2), 10)
    ctl_rows = []
    for idx, d in enumerate(days):
        # 510390 连续 0 流 (20亿规模, >=1.5亿)，最后一天突然出现大流出也不影响当日 z20 仅用 t-20..t-1
        sh = 10e8 if idx < 9 else 9.0e8
        ctl_rows.append(
            {
                "trade_date": d,
                "code": "510390",
                "name": "平安沪深300ETF",
                "exchange": "SH",
                "group_id": "HS300",
                "exact_index": "000300",
                "nav": 2.0,
                "total_shares": sh,
            }
        )
    db.upsert_control_etf_daily(ctl_rows)
    analyzer = NationalTeamAnalyzer(db)
    q_map = analyzer._load_control_pool_daily_q(trading_calendar=days)

    # Day 1..5 (< 5 prior flow obs) -> zero_rate_20d == 0.0
    for d in days[1:6]:
        recs = q_map[(d, "000300")]
        assert len(recs) == 1
        assert recs[0]["zero_rate_20d"] == pytest.approx(0.0)
    # Day 6..9 (>= 5 prior zero-flow obs) -> zero_rate_20d == 1.0 (包含 Day 9 当日大流出时仍为 1.0，零当日泄露!)
    for d in days[6:]:
        recs = q_map[(d, "000300")]
        assert recs[0]["zero_rate_20d"] == pytest.approx(1.0)
    assert q_map[(days[9], "000300")][0]["d_yi"] == pytest.approx(-1.0)


# ==============================================================================
# F3: V4_LOCKED vs v4.5 Frenzy Guard & Conservation Invariants
# ==============================================================================


def test_f3_v45_frenzy_guard_isolates_h_est_and_preserves_v4_locked_and_conservation(tmp_path: Path) -> None:
    """F3: 924 狂热日 v4.5 保持 CONFLICT + alert_kind='conflict' 且不吸收入库存，后续赎回优先消耗 r_hot；v4_locked 保持原样."""
    cfg = load_watchlist()
    hs300_etfs = [e for e in cfg["etfs"] if e["exact_index"] == "000300"]
    all_etfs = cfg["etfs"]
    # 25 日序列：前 20 日上涨铺出 pos60=100%，Day 21~22 暴涨狂热(对照+15%反超核心+4%)，Day 23~24 回吐(-3%)
    days = _biz_days(date(2024, 9, 2), 25)

    def _build_db(p: Path) -> Database:
        db = Database(p)
        bm_rows = []
        for idx, d in enumerate(days):
            if idx < 21:
                px = 3200.0 + idx * 15.0
                pct = 0.45
            elif idx == 21:
                px = 3750.0
                pct = 7.1
            elif idx == 22:
                px = 3980.0
                pct = 6.1
            else:
                px = 3900.0
                pct = -1.0
            for bm in cfg["benchmarks"]:
                bm_rows.append({"trade_date": d, "code": bm["code"], "name": bm["name"], "close": px, "pct_chg": pct})
        db.upsert_benchmark_rows(bm_rows)

        etf_rows = []
        for idx, d in enumerate(days):
            for e in all_etfs:
                code = e["code"]
                is_core_300 = code in ("510300", "510310", "510330", "159919")
                if idx < 21:
                    sh = 500e8 if is_core_300 else 50e8
                elif idx == 21:
                    # 狂热日：高控盘 300 申购 +12%，对照组暴冲 +22% 反超 -> whole_index_surge + RFF_SIGN_CONFLICT
                    sh = 560e8 if is_core_300 else 61e8
                elif idx == 22:
                    # 次日：高控盘继续 +6%，对照 +18% -> R_ff 严重负值 RFF_SIGN_CONFLICT
                    sh = 593.6e8 if is_core_300 else 72e8
                elif idx == 23:
                    # 狂热散户回吐赎回 -3%
                    sh = 575.8e8 if is_core_300 else 69.8e8
                else:
                    sh = 558.5e8 if is_core_300 else 67.7e8
                base_nav = 4.0 if is_core_300 else 1.0
                nav = base_nav * (1.06 if idx == 21 else (1.12 if idx >= 22 else 1.0))
                npct = 6.0 if idx in (21, 22) else 0.0
                etf_rows.append(
                    {
                        "trade_date": d,
                        "code": code,
                        "name": e["name"],
                        "exchange": e["exchange"],
                        "group_id": e["group"],
                        "close": nav,
                        "pct_chg": npct,
                        "amount": 100e8 if is_core_300 else 10e8,
                        "amount_is_estimated": 0,
                        "nav": nav,
                        "acc_nav": nav,
                        "nav_pct_chg": npct,
                        "total_shares": sh,
                    }
                )
        db.upsert_etf_daily_rows(etf_rows)

        ctl_rows = []
        for idx, d in enumerate(days):
            if idx < 21:
                sh_c = 20e8
            elif idx == 21:
                sh_c = 25e8  # +25% 散户狂热申购
            elif idx == 22:
                sh_c = 30e8  # +20%
            elif idx == 23:
                sh_c = 29.1e8
            else:
                sh_c = 28.2e8
            nav_c = 2.0 * (1.06 if idx == 21 else (1.12 if idx >= 22 else 1.0))
            npct_c = 6.0 if idx in (21, 22) else 0.0
            for c_code in ("159330", "159300"):
                ctl_rows.append(
                    {
                        "trade_date": d,
                        "code": c_code,
                        "name": c_code,
                        "exchange": "SH",
                        "group_id": "HS300",
                        "exact_index": "000300",
                        "nav": nav_c,
                        "nav_pct_chg": npct_c,
                        "total_shares": sh_c,
                    }
                )
        db.upsert_control_etf_daily(ctl_rows)

        db.replace_holdings_raw_snapshots(
            [
                {
                    "code": c,
                    "etf_name": c,
                    "report_date": "2024-06-30",
                    "holder_rank": 1,
                    "holder_name": "中央汇金投资有限责任公司",
                    "holder_type": "国有法人",
                    "hold_shares": 300e8,
                    "hold_ratio": 60.0,
                    "entity_tier": "A_HUIJIN",
                    "entity_label": "中央汇金投资",
                    "published_at": "2024-08-31",
                }
                for c in ("510300", "510310", "510330", "159919")
            ]
        )
        return db

    db_lock = _build_db(tmp_path / "f3_lock.db")
    db_v45 = _build_db(tmp_path / "f3_v45.db")
    assert V45_PROD_SPEC["frenzy_guard"] is True
    assert "frenzy_guard" not in V4_LOCKED_BASE_SPEC

    NationalTeamAnalyzer(db_lock).recompute_all(spec_mode="v4_locked")
    NationalTeamAnalyzer(db_v45).recompute_all(spec_mode="v4.5")

    # 1. 狂热日保留 CONFLICT 与 alert_kind='conflict'
    for fd in (days[21], days[22]):
        lg = db_v45.get_daily_log(fd)
        assert lg is not None
        assert lg["verdict_code"] == "CONFLICT"
        assert (lg["meta"]["decision"] or {}).get("alert_kind") == "conflict"

    # 2. v4.5 在狂热日不把散户涌入吸收到 H_est 中（h_est 明显低于 v4_locked），且物理守恒 0 <= L <= H <= U <= S 严格成立
    h_pre_v45 = db_v45.get_inventory_by_date(days[20])["510300"]["h_est_yi"]
    h_frenzy_v45 = db_v45.get_inventory_by_date(days[22])["510300"]["h_est_yi"]
    h_frenzy_lock = db_lock.get_inventory_by_date(days[22])["510300"]["h_est_yi"]
    assert h_frenzy_v45 <= h_pre_v45 + 1e-3
    assert h_frenzy_v45 < h_frenzy_lock - 5.0

    # 3. 次日散户回吐赎回时，v4.5 优先消耗 r_hot，避免像 v4_locked 一样产生假净流出
    log_u1_v45 = db_v45.get_daily_log(days[23])
    log_u1_lock = db_lock.get_daily_log(days[23])
    assert abs(float(log_u1_v45["nt_est_mid_yi"])) < abs(float(log_u1_lock["nt_est_mid_yi"]))

    with db_v45.connect() as conn:
        bad = conn.execute(
            """
            SELECT COUNT(*) FROM etf_inventory_daily i
            JOIN etf_daily d ON d.trade_date = i.trade_date AND d.code = i.code
            WHERE d.total_shares IS NOT NULL AND d.total_shares > 0
              AND (i.h_low_yi < -1e-4 OR i.h_est_yi < i.h_low_yi - 1e-4
                   OR i.h_high_yi < i.h_est_yi - 1e-4 OR i.h_high_yi > d.total_shares / 1e8 + 1e-3)
            """
        ).fetchone()[0]
    assert bad == 0


# ==============================================================================
# F4: Wave Entry Anti-Whipsaw & R_ff Sign Consistency
# ==============================================================================


def test_f4_phantom_wave_entries_blocked_and_rff_sign_consistency() -> None:
    """F4: 拦截 t-4 滑出假启动(2026-08-25)与弱尾部静默入场(2022-01-25)，以及负 R_ff 误标 HIGH_EVIDENCE_CORE."""
    # Case A: t-4 巨额流入占 90% cum5，剔除 t-4 后 b4_no_slot0 < 1.25 -> 禁止 WAVE_ENTER
    tr_a = WaveRegimeTracker()
    days_a = _biz_days(date(2026, 8, 19), 5)
    plan_a = [(195.7, "MODERATE_BUY"), (-38.9, "QUIET"), (-37.9, "QUIET"), (30.1, "QUIET"), (68.1, "MODERATE_BUY")]
    res_a = None
    for d, (f, vc) in zip(days_a, plan_a):
        res_a = _run_l2_day(tr_a, trade_date=d, verdict_code=vc, F_center=f, T_m=24.0, T_s=55.0)
    assert res_a is not None
    assert res_a["wave_regime"]["wave_transition"] == "NONE"
    assert res_a["wave_regime"]["regime_code"] == "NEUTRAL"
    assert res_a["direction_code"] == "ISOLATED_FLOW"

    # Case B: 弱尾部入场 (|cur_f| < 0.45*T_m) -> 禁止 WAVE_ENTER
    tr_b = WaveRegimeTracker()
    days_b = _biz_days(date(2024, 11, 8), 5)
    plan_b = [(-65.1, "MODERATE_SELL"), (-131.1, "STRONG_SELL"), (-72.3, "MODERATE_SELL"), (-27.4, "QUIET"), (-12.5, "QUIET")]
    res_b = None
    for d, (f, vc) in zip(days_b, plan_b):
        res_b = _run_l2_day(tr_b, trade_date=d, verdict_code=vc, F_center=f, T_m=43.8, T_s=109.5)
    assert res_b is not None
    assert res_b["wave_regime"]["wave_transition"] == "NONE"
    assert res_b["wave_regime"]["regime_code"] == "NEUTRAL"

    # Case C: rff_sufficient=True 且 rff_cum_yi < 0 时禁止 HIGH_EVIDENCE_CORE
    slots_neg_rff = [
        {
            "trade_date": d,
            "verified": True,
            "mid": 40.0,
            "low": 30.0,
            "high": 50.0,
            "T_m": 20.0,
            "T_s": 50.0,
            "r_ff_yi": -10.0,
            "has_conflict": False,
            "core_buy_groups": 3,
            "core_sync_buy": 4,
        }
        for d in _biz_days(date(2023, 12, 25), 5)
    ]
    w5 = evaluate_window_slots(slots_neg_rff, n_days=5, thr_mult=2.5, cur_T_s=50.0, cur_T_m=20.0)
    assert w5["rff_sufficient"] is True
    assert w5["rff_cum_yi"] == -50.0
    assert w5["status"] == "INSUFFICIENT_SUPPORT"
    assert w5["direction"] == "NEUTRAL"

    # Case D: 非轮动 1 日 EXTREME_BUY 闪报若 R_ff <= 0，不授予 HIGH_EVIDENCE_CORE
    tr_d = WaveRegimeTracker()
    r_flash = _run_l2_day(
        tr_d,
        trade_date="2026-06-08",
        verdict_code="STRONG_BUY",
        F_center=140.0,
        T_m=26.0,
        T_s=65.0,
        r_ff_yi=-5.0,
    )
    assert r_flash["direction_code"] == "STRONG_BUY"
    assert r_flash["evidence_tier"] == "INSUFFICIENT_EVIDENCE"


def test_f1_f4_strict_sql_prefix_causality() -> None:
    """F1+F4 因果守卫：截断至第 k 日与完整序列第 k 日判定 100% 一致."""
    days = _biz_days(date(2026, 8, 1), 10)
    plan = [
        (80.0, "STRONG_BUY", 50.0),
        (70.0, "STRONG_BUY", 40.0),
        (50.0, "MODERATE_BUY", 30.0),
        (45.0, "MODERATE_BUY", 25.0),
        (40.0, "MODERATE_BUY", 20.0),
        (-16.0, "QUIET", -10.0),
        (-3.0, "QUIET", -2.0),
        (90.0, "STRONG_BUY", 55.0),
        (-150.0, "STRONG_SELL", -90.0),
        (50.0, "MODERATE_BUY", 30.0),
    ]
    tr_full = WaveRegimeTracker()
    full_res = []
    for d, (f, vc, rff) in zip(days, plan):
        full_res.append(_run_l2_day(tr_full, trade_date=d, verdict_code=vc, F_center=f, r_ff_yi=rff))

    for k in (5, 6, 7, 8, 9):
        tr_pref = WaveRegimeTracker()
        pref_last = None
        for d, (f, vc, rff) in zip(days[: k + 1], plan[: k + 1]):
            pref_last = _run_l2_day(tr_pref, trade_date=d, verdict_code=vc, F_center=f, r_ff_yi=rff)
        assert pref_last is not None
        assert pref_last["direction_code"] == full_res[k]["direction_code"]
        assert pref_last["evidence_tier"] == full_res[k]["evidence_tier"]
        assert pref_last["wave_regime"] == full_res[k]["wave_regime"]


# ==============================================================================
# F5: Lamp 5 Branch Fix & CNINFO HTTPS Pagination
# ==============================================================================


def test_f5_lamp5_branches_never_mislabel_high_or_low() -> None:
    """F5: 验证 2026-11-30 (pos=23%, +1.26%, sell) 与 2025-09-04 (pos=91%, -1.2%, buy) 等全边界无矛盾标签."""
    # 2026-11-30 模式：低位反弹净流出，绝不能标“高位逢高降温”
    l_nov30 = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=23.0, market_pct=1.26, F_hat_yi=-150.0, T_m=30.0, data_stage="VERIFIED"
    )
    assert l_nov30["state"] == "neutral"
    assert "低位反弹净流出" in l_nov30["value_text"]
    assert "高位" not in l_nov30["value_text"]

    # 2025-09-04 / 2024-10-09 模式：极高位大跌净买入，优先警示追涨，绝不能标“低位逆势托盘”
    l_hi_drop = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=91.0, market_pct=-1.2, F_hat_yi=80.0, T_m=30.0, data_stage="VERIFIED"
    )
    assert l_hi_drop["state"] == "neutral"
    assert "极高位申购警惕追涨" in l_hi_drop["value_text"]
    assert "低位" not in l_hi_drop["value_text"]

    # 中位回调承接 (40 < pos < 75, pct <= -0.35, buy)
    l_pull = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=55.0, market_pct=-0.8, F_hat_yi=80.0, T_m=30.0, data_stage="VERIFIED"
    )
    assert l_pull["state"] == "buy"
    assert "回调逆势承接" in l_pull["value_text"]

    # 中位反弹减仓 (40 < pos < 75, pct >= 0.60, sell)
    l_reb = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=55.0, market_pct=0.9, F_hat_yi=-80.0, T_m=30.0, data_stage="VERIFIED"
    )
    assert l_reb["state"] == "sell"
    assert "反弹逢涨减仓" in l_reb["value_text"]

    # 中高位回调承接 (75 <= pos < 85, pct <= -0.35, buy)
    l_mid_hi = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=80.0, market_pct=-0.8, F_hat_yi=80.0, T_m=30.0, data_stage="VERIFIED"
    )
    assert l_mid_hi["state"] == "neutral"
    assert "中高位回调承接" in l_mid_hi["value_text"]

    # PRELIM 高位下跌放量绝不标“低位”
    l_prelim_hi = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=82.0, market_pct=-0.8, F_hat_yi=None, T_m=30.0, vol_ratio=1.5, data_stage="MARKET_PRELIM"
    )
    assert "低位" not in l_prelim_hi["value_text"]
    assert l_prelim_hi["state"] == "neutral"


def test_f5_cninfo_https_and_pagination_with_mocked_http() -> None:
    """F5: fetch_cninfo_announcements 使用 https:// 并按 pageNum=1..10, pageSize=50 分页抓全且去重."""
    seen_calls: list[tuple[str, int, int, str]] = []

    def _fake_req(method: str, url: str, params=None, headers=None, **_kwargs):
        page_num = int((params or {}).get("pageNum", 1))
        page_size = int((params or {}).get("pageSize", 25))
        q = str((params or {}).get("searchkey", ""))
        seen_calls.append((url, page_num, page_size, q))
        resp = MagicMock()
        if q == "中央汇金 增持" and page_num == 1:
            # 模拟满页 50 条（含 1 条有效 + 49 条无关噪声）且 hasMore=True，触发第 2 页拉取
            anns = [
                {
                    "announcementId": "ANN_PAGE1",
                    "announcementTitle": "中央汇金公司增持ETF公告",
                    "secName": "中央汇金",
                    "announcementTime": 1744000000000,
                    "adjunctUrl": "finalpage/2025-04-07/p1.PDF",
                }
            ] + [
                {
                    "announcementId": f"NOISE_{i}",
                    "announcementTitle": "某某银行理财产品公告",
                    "secName": "某某银行",
                    "announcementTime": 1744000000000,
                    "adjunctUrl": "",
                }
                for i in range(49)
            ]
            resp.json.return_value = {"announcements": anns, "hasMore": True, "totalAnnouncement": 51}
        elif q == "中央汇金 增持" and page_num == 2:
            resp.json.return_value = {
                "announcements": [
                    {
                        "announcementId": "ANN_PAGE2",
                        "announcementTitle": "中央汇金投资增持交易型开放式指数基金公告",
                        "secName": "中央汇金",
                        "announcementTime": 1743900000000,
                        "adjunctUrl": "finalpage/2025-04-06/p2.PDF",
                    }
                ],
                "hasMore": False,
                "totalAnnouncement": 51,
            }
        else:
            resp.json.return_value = {"announcements": [], "hasMore": False, "totalAnnouncement": 0}
        return resp

    with patch("src.fetchers.holdings_ann.request_with_fallback", side_effect=_fake_req):
        rows = fetch_cninfo_announcements(lookback_days=365)

    assert all(url.startswith("https://www.cninfo.com.cn/") for url, _, _, _ in seen_calls)
    assert all(ps == 50 for _, _, ps, _ in seen_calls)
    assert ("https://www.cninfo.com.cn/new/fulltextSearch/full", 2, 50, "中央汇金 增持") in seen_calls
    ids = {r["ann_id"] for r in rows}
    assert {"ANN_PAGE1", "ANN_PAGE2"} <= ids
    for r in rows:
        if r["url"]:
            assert r["url"].startswith("https://static.cninfo.com.cn/")
