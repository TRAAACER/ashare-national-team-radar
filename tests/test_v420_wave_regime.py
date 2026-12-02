"""v4.2.0 严格因果多日波段状态机、隔日反向防抖与告警/导出契约回归测试."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.analyzer import NationalTeamAnalyzer
from src.db import Database
from src.direction_engine import WaveRegimeTracker, evaluate_direction_layer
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


def _eval_step(
    tracker: WaveRegimeTracker,
    *,
    trade_date: str,
    verdict_code: str,
    F_center: float,
    T_m: float = 25.0,
    T_s: float = 65.0,
    official_events: list[dict] | None = None,
    r_ff_yi_override: float | None = None,
) -> dict:
    f_min = F_center * 0.7 if F_center > 0 else F_center * 1.3
    f_max = F_center * 1.3 if F_center > 0 else F_center * 0.7
    r_ff_val = r_ff_yi_override if r_ff_yi_override is not None else F_center * 0.6
    wctx = tracker.snapshot_for_day(
        trade_date,
        F_center,
        T_m,
        T_s,
        F_min_raw=f_min,
        F_max_raw=f_max,
        r_ff_yi=r_ff_val,
    )
    # 模拟 4 只 12核跨组同步，排除 weak_core_sync 干扰，专注检验双速波段防抖逻辑
    core_rows = [
        {"code": f"C{i}", "group_id": f"G{i}", "_exact_index": f"IDX{i}", "_F_yi": F_center / 4.0}
        for i in range(4)
    ]
    inv_map = {f"C{i}": {"_center_dF_raw": F_center / 4.0} for i in range(4)}
    r_ff_pct = 0.8 if r_ff_val > 0 else -0.8
    res = evaluate_direction_layer(
        trade_date=trade_date,
        data_stage="VERIFIED",
        verdict_code=verdict_code,
        F_center_raw=F_center,
        F_min_raw=f_min,
        F_max_raw=f_max,
        T_m=T_m,
        T_s=T_s,
        core_rows=core_rows,
        inv_map=inv_map,
        r_ff_info={"available": True, "r_ff_pct": r_ff_pct, "r_ff_yi": r_ff_val, "n_indices": 2},
        E_core=0.42,
        active_official_events=official_events or [],
        new_channel_candidates=[],
        rolling_history=[F_center],
        direct_cap_active=False,
        named_anchor_age_days=50,
        index_flows={"000300": {"net_flow_yi": F_center, "nt_mid_yi": F_center}},
        wave_context=wctx,
    )
    tracker.commit_day(
        trade_date=trade_date,
        data_stage="VERIFIED",
        F_center_raw=F_center,
        T_m=T_m,
        T_s=T_s,
        final_direction=res["decision"]["final_direction"],
        wave_regime=res["wave_regime"],
        F_min_raw=f_min,
        F_max_raw=f_max,
        r_ff_yi=r_ff_val,
        has_conflict=bool(res.get("conflict_reasons")),
        conflict_reasons=res.get("conflict_reasons") or [],
        core_sync=res.get("core_sync") or {},
        day_slot=res.get("day_slot"),
    )
    return res


def test_v420_single_day_pullback_in_buy_wave_zero_next_day_flip() -> None:
    """增持波段内单日温和/中等流出不得隔日翻脸，应标 WAVE_PULLBACK 且 alert_kind='none'，次日恢复买入无缝延续."""
    tr = WaveRegimeTracker(cooldown_trading_days=5)
    days = _biz_days(date(2026, 11, 13), 7)

    # 先建立完整 5 日槽位的 BUY_WAVE（T_s=65, 2.5*T_s=162.5）
    _eval_step(tr, trade_date=days[0], verdict_code="QUIET", F_center=10.0)
    _eval_step(tr, trade_date=days[1], verdict_code="QUIET", F_center=10.0)
    _eval_step(tr, trade_date=days[2], verdict_code="QUIET", F_center=10.0)
    r1 = _eval_step(tr, trade_date=days[3], verdict_code="STRONG_BUY", F_center=180.0)
    r2 = _eval_step(tr, trade_date=days[4], verdict_code="STRONG_BUY", F_center=420.0)
    assert r1["direction_code"] == "STRONG_BUY"
    assert r2["direction_code"] == "STRONG_BUY"
    assert r2["wave_regime"]["regime_code"] == "BUY_WAVE"

    # Day 5: 类似 2026-11-24 的波段内单日反向脉冲 (-50亿) -> 必须拦为 WAVE_PULLBACK 且不误用“做市商库存回吐”措辞
    r3 = _eval_step(tr, trade_date=days[5], verdict_code="MODERATE_SELL", F_center=-50.0)
    assert r3["direction_code"] == "WAVE_PULLBACK"
    assert r3["decision"]["alert_kind"] == "none"
    assert r3["wave_regime"]["regime_code"] == "BUY_WAVE"
    assert r3["wave_regime"]["anti_whipsaw_applied"] is True
    assert "脉冲" in r3["direction_label"]
    assert "做市商库存回吐" not in r3["wave_regime"]["anti_whipsaw_reason"]

    # Day 6: 恢复强买 (+350亿) -> 直接确认 STRONG_BUY
    r4 = _eval_step(tr, trade_date=days[6], verdict_code="STRONG_BUY", F_center=350.0)
    assert r4["direction_code"] == "STRONG_BUY"
    assert r4["decision"]["alert_kind"] == "directional"
    assert r4["wave_regime"]["regime_code"] == "BUY_WAVE"


def test_v420_two_day_confirmed_wave_reversal() -> None:
    """5日波段内单日中等反向先标 WAVE_PULLBACK，待完整 5 日反向窗口独立达标后才确认波段反转."""
    tr = WaveRegimeTracker(cooldown_trading_days=5)
    days = _biz_days(date(2026, 11, 2), 11)

    # 先确立 5 日 BUY_WAVE
    for i in range(4):
        _eval_step(tr, trade_date=days[i], verdict_code="QUIET", F_center=10.0)
    r_enter = _eval_step(tr, trade_date=days[4], verdict_code="STRONG_BUY", F_center=180.0)
    assert r_enter["direction_code"] == "STRONG_BUY"
    assert r_enter["wave_regime"]["regime_code"] == "BUY_WAVE"

    # Day 5: 单日中等反向卖出 (-90亿, 未达 2*T_s=130) -> 拦为 WAVE_PULLBACK，5日波段不翻脸
    r1 = _eval_step(tr, trade_date=days[5], verdict_code="STRONG_SELL", F_center=-90.0)
    assert r1["direction_code"] == "WAVE_PULLBACK"
    assert r1["wave_regime"]["pending_reversal_dir"] == "sell"
    assert r1["wave_regime"]["regime_code"] == "BUY_WAVE"

    # Day 6~9: 连续反向卖出累计打穿 -2.5*65 = -162.5 亿 -> 完整反向 5 日窗口独立确认转卖！
    _eval_step(tr, trade_date=days[6], verdict_code="MODERATE_SELL", F_center=-60.0)
    _eval_step(tr, trade_date=days[7], verdict_code="MODERATE_SELL", F_center=-60.0)
    _eval_step(tr, trade_date=days[8], verdict_code="MODERATE_SELL", F_center=-60.0)
    r_rev = _eval_step(tr, trade_date=days[9], verdict_code="STRONG_SELL", F_center=-95.0)
    assert r_rev["direction_code"] == "STRONG_SELL"
    assert r_rev["decision"]["alert_kind"] == "directional"
    assert r_rev["wave_regime"]["regime_code"] == "SELL_WAVE"

    # Day 10: 转卖后隔日普通反抽 (+90亿, 未达急报线): 不得隔日翻脸，标 WAVE_PULLBACK 且不含“回吐”
    r3 = _eval_step(tr, trade_date=days[10], verdict_code="STRONG_BUY", F_center=90.0)
    assert r3["direction_code"] == "WAVE_PULLBACK"
    assert "回吐" not in r3["direction_label"]
    assert "反向" in r3["direction_label"]


def test_v420_official_event_immediate_override_zero_lag() -> None:
    """官宣已执行 ETF 事件匹配时，即使前一日刚确认减持，当日救市强买仍零延迟直接确认."""
    tr = WaveRegimeTracker(cooldown_trading_days=5)
    days = _biz_days(date(2025, 4, 3), 2)

    r0 = _eval_step(tr, trade_date=days[0], verdict_code="STRONG_SELL", F_center=-140.0)
    assert r0["direction_code"] == "STRONG_SELL"

    ev_buy = [
        {
            "ann_id": "seed:2025-04-07:huijin_etf",
            "publish_date": days[1],
            "entity": "中央汇金",
            "title": "中央汇金公司公告：已再次增持ETF",
            "action": "增持",
            "asset_scope": "ETF",
            "market_scope": "A_BROAD",
            "target_indices": ["000300"],
            "is_executed_etf": True,
        }
    ]
    r1 = _eval_step(tr, trade_date=days[1], verdict_code="STRONG_BUY", F_center=150.0, official_events=ev_buy)
    assert r1["direction_code"] == "STRONG_BUY"
    assert r1["evidence_tier"] == "OFFICIAL_CONFIRMED"
    assert r1["decision"]["alert_kind"] == "directional"


def test_v420_isolated_single_day_moderate_in_neutral_downgraded() -> None:
    """v4.4.0 三速门控：未满5日或未达5日主线(2.5*T_s)且未达急报线(2.0*T_s)的单日脉冲降级静默，完整5日达标后自动确认并弹窗."""
    tr = WaveRegimeTracker(cooldown_trading_days=5)
    days = _biz_days(date(2024, 11, 1), 6)

    # 预热前2日平静
    _eval_step(tr, trade_date=days[0], verdict_code="QUIET", F_center=0.0)
    _eval_step(tr, trade_date=days[1], verdict_code="QUIET", F_center=0.0)
    # Day 2: 单日 +45亿（<2*65=130），窗口仅3/5 -> 降级 ISOLATED_FLOW 静默
    r1 = _eval_step(tr, trade_date=days[2], verdict_code="MODERATE_BUY", F_center=45.0)
    assert r1["direction_code"] == "ISOLATED_FLOW"
    assert "NO_WEEKLY_WAVE_SUPPORT" in r1["reason_codes"]
    assert r1["decision"]["alert_kind"] == "none"

    # Day 3: 再买 +45亿，窗口 4/5 且累计 +90亿 < 162.5亿 -> 仍静默观察
    r2 = _eval_step(tr, trade_date=days[3], verdict_code="MODERATE_BUY", F_center=45.0)
    assert r2["direction_code"] == "ISOLATED_FLOW"
    assert r2["decision"]["alert_kind"] == "none"

    # Day 4: 完整第5日再买 +45亿，cum5=+135亿 仍低于 2.5*65=162.5亿 -> 仍静默过滤低噪
    r3 = _eval_step(tr, trade_date=days[4], verdict_code="MODERATE_BUY", F_center=45.0)
    assert r3["direction_code"] == "ISOLATED_FLOW"
    assert r3["decision"]["alert_kind"] == "none"

    # Day 5: 完整5日再买 +45亿，cum5=+180亿 >= 162.5亿 -> 5日主波段确立！确认 MODERATE_BUY 且 WAVE_ENTER 弹窗！
    r4 = _eval_step(tr, trade_date=days[5], verdict_code="MODERATE_BUY", F_center=45.0)
    assert r4["direction_code"] == "MODERATE_BUY"
    assert r4["wave_regime"]["regime_code"] == "BUY_WAVE"
    assert r4["wave_regime"]["wave_transition"] == "WAVE_ENTER"
    assert r4["wave_regime"]["trigger_mode"] == "WEEKLY_WAVE"
    assert r4["decision"]["alert_kind"] == "directional"
    assert r4["decision"]["alert_transition_eligible"] is True


def test_v420_sparse_gap_auto_reset() -> None:
    """日历断档 > 25 天时自动重置波段记忆并清空槽位历史，避免稀疏夹具跨月跨窗污染."""
    tr = WaveRegimeTracker(cooldown_trading_days=5)
    days_feb = _biz_days(date(2024, 2, 1), 5)
    for i in range(4):
        _eval_step(tr, trade_date=days_feb[i], verdict_code="QUIET", F_center=10.0)
    _eval_step(tr, trade_date=days_feb[4], verdict_code="STRONG_BUY", F_center=300.0)
    assert tr.regime_code == "BUY_WAVE"
    assert len(tr.slot_history) == 5

    # 跨越 60 天后出现单日极端强卖 (-140亿 >= 2.0*65)，不应被 2 个月前的增持波段拦截，且历史槽位必须已清空
    r_far = _eval_step(tr, trade_date="2024-04-15", verdict_code="STRONG_SELL", F_center=-140.0)
    assert r_far["direction_code"] == "STRONG_SELL"
    assert r_far["wave_regime"]["anti_whipsaw_applied"] is False
    assert r_far["wave_regime"]["window_5"]["valid_days"] == 1
    assert r_far["wave_regime"]["cum5_yi"] == -140.0


def test_v430_cum5_rff_conflict_blocks_weekly_wave_and_mon_fri_schedule() -> None:
    """v4.4.0: 近5日 R_ff 与累计净额严重反号时拦截5日主波段；Win11 计划任务严格使用周一至周五触发器."""
    tr = WaveRegimeTracker(cooldown_trading_days=5)
    days = _biz_days(date(2024, 10, 14), 5)
    # 完整5日累计 +200亿 >= 162.5亿，但前4日对照 R_ff 深度为负 (-160亿)，5日 R_ff 总体剧烈反号
    _eval_step(tr, trade_date=days[0], verdict_code="MODERATE_BUY", F_center=40.0, r_ff_yi_override=-40.0)
    _eval_step(tr, trade_date=days[1], verdict_code="MODERATE_BUY", F_center=40.0, r_ff_yi_override=-40.0)
    _eval_step(tr, trade_date=days[2], verdict_code="MODERATE_BUY", F_center=40.0, r_ff_yi_override=-40.0)
    _eval_step(tr, trade_date=days[3], verdict_code="MODERATE_BUY", F_center=40.0, r_ff_yi_override=-40.0)
    r5 = _eval_step(tr, trade_date=days[4], verdict_code="MODERATE_BUY", F_center=40.0, r_ff_yi_override=10.0)
    # cum5_rff = -150 <= -0.35*200 -> 5日对照冲突，绝不确认波段！
    assert r5["wave_regime"]["cum5_rff_conflict"] is True
    assert r5["wave_regime"]["window_5"]["status"] == "RFF_CONFLICT"
    assert r5["direction_code"] == "ISOLATED_FLOW"
    assert r5["decision"]["alert_kind"] == "none"

    # 验证 autostart.py 生成周一至周五触发器（而非含周末的 -Daily）
    from src import autostart

    captured_scripts: list[str] = []

    class _OkRes:
        returncode = 0
        stdout = "OK"
        stderr = ""

    def _fake_ps(script: str, timeout: float = 15.0) -> _OkRes:
        captured_scripts.append(script)
        return _OkRes()

    with patch("src.autostart._run_ps", side_effect=_fake_ps), patch("src.autostart.sys.platform", "win32"):
        ok, msg = autostart.set_autostart(True, "22:30")
    assert ok is True
    assert "周一至周五" in msg
    assert captured_scripts
    assert "-Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '22:30'" in captured_scripts[0]
    assert "-Daily" not in captured_scripts[0]


def test_v420_strict_sql_prefix_causality_with_wave_regime(tmp_path: Path) -> None:
    """SQL 前缀截断零泄露：开启 v4.2.0 波段状态机后，截断至 cutoff 日的终判与全量库完全一致."""
    days = _biz_days(date(2025, 1, 6), 14)
    # 构造 买波段 -> 单日回吐 -> 续买 -> 连续2日卖切换 的复杂因果序列
    flow_plan = [0.0, 0.0, 220.0, 250.0, -70.0, 210.0, 10.0, -90.0, -110.0, 40.0, 15.0, -10.0, 180.0, 200.0]

    core_codes = (
        "510300", "510310", "510330", "159919",
        "510050", "510180",
        "510500", "512500",
        "512100", "159845", "560010", "159629",
    )
    ex_map = {"159919": "SZ", "159845": "SZ", "159629": "SZ"}
    grp_map = {
        "510300": "HS300", "510310": "HS300", "510330": "HS300", "159919": "HS300",
        "510050": "SZ50", "510180": "SZ50", "510500": "ZZ500", "512500": "ZZ500",
        "512100": "ZZ1000", "159845": "ZZ1000", "560010": "ZZ1000", "159629": "ZZ1000",
    }

    def _seed_prefix(db_path: Path, n_days: int) -> Database:
        db = Database(db_path)
        db.replace_holdings_raw_snapshots(
            [
                {
                    "code": c,
                    "etf_name": c,
                    "report_date": "2024-12-31",
                    "holder_rank": 1,
                    "holder_name": "中央汇金投资有限责任公司",
                    "hold_shares": 120e8,
                    "hold_ratio": 60.0,
                    "entity_tier": "A_HUIJIN",
                    "entity_label": "中央汇金投资",
                    "published_at": "2025-01-01",
                }
                for c in core_codes
            ]
        )
        bm_rows = []
        etf_rows = []
        sh_state = {c: 200e8 for c in core_codes}
        for i in range(n_days):
            d = days[i]
            bm_rows.append({"trade_date": d, "code": "000300", "name": "沪深300", "close": 3800.0 + i * 5.0, "pct_chg": 0.1, "amount": 2e11})
            delta_each = (flow_plan[i] / 12.0) * 1e8 / 4.0  # nav=4.0
            for c, sh_prev in list(sh_state.items()):
                sh_new = sh_prev + delta_each
                sh_state[c] = sh_new
                etf_rows.append(
                    {
                        "trade_date": d,
                        "code": c,
                        "name": c,
                        "exchange": ex_map.get(c, "SH"),
                        "group_id": grp_map[c],
                        "open": 4.0,
                        "high": 4.05,
                        "low": 3.95,
                        "close": 4.0,
                        "pct_chg": 0.0,
                        "volume": 5e8,
                        "amount": 20e8,
                        "amount_is_estimated": 0,
                        "nav": 4.0,
                        "acc_nav": 4.0,
                        "nav_pct_chg": 0.0,
                        "total_shares": sh_new,
                        "share_source": "sse" if ex_map.get(c, "SH") == "SH" else "szse",
                    }
                )
        db.upsert_benchmark_rows(bm_rows)
        db.upsert_etf_daily_rows(etf_rows)
        NationalTeamAnalyzer(db).recompute_all()
        return db

    db_full = _seed_prefix(tmp_path / "full.db", len(days))
    cutoff_idx = 9
    db_pref = _seed_prefix(tmp_path / "pref.db", cutoff_idx)

    seen_pullback = False
    for d in days[1:cutoff_idx]:
        lf = db_full.get_daily_log(d)
        lp = db_pref.get_daily_log(d)
        assert lf is not None and lp is not None
        assert lf["data_stage"] == "VERIFIED"
        assert lf["verdict_code"] == lp["verdict_code"], f"Causality drift on {d}: {lf['verdict_code']} vs {lp['verdict_code']}"
        assert lf["nt_est_mid_yi"] == lp["nt_est_mid_yi"]
        assert (lf["meta"].get("wave_regime") or {}) == (lp["meta"].get("wave_regime") or {})
        if lf["verdict_code"] == "WAVE_PULLBACK":
            seen_pullback = True
    assert seen_pullback, "Expected at least one WAVE_PULLBACK day in synthetic causality test"


def test_v420_alert_dispatch_suppresses_wave_pullback_and_db_filters(tmp_path: Path) -> None:
    """WAVE_PULLBACK 不弹反向异动告警，ANOMALY 筛选不含 WAVE_PULLBACK，CSV/MD 导出包含波段状态."""
    db = Database(tmp_path / "alert_wave.db")
    db.upsert_daily_log(
        {
            "trade_date": "2026-11-24",
            "data_stage": "VERIFIED",
            "sh_shares_ready": True,
            "sz_shares_ready": True,
            "sh_index_close": 3400.0,
            "sh_index_pct": -0.4,
            "hs300_close": 3950.0,
            "hs300_pct": -0.5,
            "zz1000_pct": -0.3,
            "cyb_pct": -0.6,
            "total_net_flow_yi": -70.0,
            "gross_inflow_yi": 10.0,
            "gross_outflow_yi": 80.0,
            "nt_est_low_yi": -60.0,
            "nt_est_mid_yi": -48.9,
            "nt_est_high_yi": -35.0,
            "nt_confidence": 48.0,
            "verdict_code": "WAVE_PULLBACK",
            "verdict_label": "增持波段内单日回吐（未破护盘波段）",
            "rotation_desc": "",
            "lamps": [],
            "group_flows": [],
            "top_movers": [],
            "scale": {"alert_flow_yi": 40.0, "T_m": 30.0, "T_s": 80.0},
            "meta": {
                "engine_revision": "v4.2.0",
                "evidence_tier": "ANCHOR_AGED",
                "evidence_badge": {"code": "ANCHOR_AGED", "label": "锚老化降级", "tone": "aged"},
                "wave_regime": {
                    "regime_code": "BUY_WAVE",
                    "regime_label": "持续增持/护盘波段",
                    "regime_tone": "buy",
                    "regime_days": 6,
                    "cum5_yi": 1514.9,
                    "cum10_yi": 1624.4,
                    "cum20_yi": 2800.0,
                    "anti_whipsaw_applied": True,
                    "anti_whipsaw_reason": "近5日累计 +1514.9亿仍处增持护盘波段",
                },
                "decision": {
                    "accounting_verdict": "MODERATE_SELL",
                    "final_direction": "WAVE_PULLBACK",
                    "final_direction_label": "增持波段内单日回吐（未破护盘波段）",
                    "evidence_tier": "ANCHOR_AGED",
                    "alert_kind": "none",
                },
            },
            "auto_summary": "【持续增持/护盘波段 · 波段内回吐/待确认】单日回吐 -48.9亿。",
        }
    )

    svc = SyncService(db)
    settings = {**db.get_settings(), "notify_win_toast": True, "notify_daily_summary": False}
    with patch.object(svc, "_deliver_via_outbox", return_value=["win_toast"]) as mock_send:
        sent = svc._dispatch_daily_alerts(["2026-11-24"], settings)
        assert sent == []
        mock_send.assert_not_called()

    # ANOMALY 筛选不含 WAVE_PULLBACK，显式 WAVE_PULLBACK 筛选可精准命中
    assert db.count_daily_logs(verdict_filter="ANOMALY") == 0
    assert db.count_daily_logs(verdict_filter="WAVE_PULLBACK") == 1

    # 导出 CSV 与 Markdown 含波段状态与 v4.4.0 三速字段
    client = TestClient(create_app(db, svc))
    csv_r = client.get("/api/logs/export?fmt=csv")
    assert csv_r.status_code == 200
    assert "当前波段状态" in csv_r.text
    assert "近5日累计(亿)" in csv_r.text
    assert "近10日累计(亿)" in csv_r.text
    assert "持续增持/护盘波段" in csv_r.text

    md_r = client.get("/api/logs/export?fmt=markdown")
    assert md_r.status_code == 200
    assert "(v4.5.0)" in md_r.text
    assert "持续增持/护盘波段" in md_r.text
