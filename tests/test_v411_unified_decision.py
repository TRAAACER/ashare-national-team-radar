"""v4.1.1 统一终判决策契约、数据管道修复与边界防退化综合测试（T01–T12）."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from scripts.parse_quarterly_reports_pdf import fetch_and_parse_quarterly_for_code, save_rows_to_db
from src.analyzer import NationalTeamAnalyzer
from src.config import load_watchlist
from src.db import Database
from src.direction_engine import (
    detect_new_channel_candidates,
    evaluate_direction_layer,
)
from src.fetchers.holdings_ann import load_policy_events_seed, parse_announcement_event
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


# =========================================================================
# T01 / T02 / T03 / T12：Layer 2 统一终判优先级、范围与方向匹配、跨宽基组同步、双向线索
# =========================================================================
def test_t01_conflict_strictly_overrides_official_and_new_channel() -> None:
    """T01: 官宣短窗与新通道候选绝不得覆盖 CONFLICT（杜绝 evidence_tier 与 direction_code 自相矛盾）."""
    ev_buy = [
        {
            "ann_id": "seed:test:buy",
            "publish_date": "2025-04-07",
            "entity": "中央汇金",
            "title": "中央汇金公司公告：已再次增持ETF",
            "action": "增持",
            "asset_scope": "ETF",
            "market_scope": "A_BROAD",
            "target_indices": ["000300"],
            "is_executed_etf": True,
        }
    ]
    nc = [
        {
            "exact_index": "000852",
            "group_id": "ZZ1000",
            "codes": ["512100", "159845"],
            "issuers": ["南方", "华夏"],
            "issuer_count": 2,
            "raw_flow_yi": 20.0,
            "est_new_channel_yi": 10.0,
            "eff_E": 0.35,
            "efficiency_unverified": False,
            "verified": True,
            "trigger_reason": "官宣ETF事件短窗",
        }
    ]
    res = evaluate_direction_layer(
        trade_date="2025-04-07",
        data_stage="VERIFIED",
        verdict_code="STRONG_BUY",
        F_center_raw=80.0,
        F_min_raw=50.0,
        F_max_raw=110.0,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": True, "r_ff_pct": -1.2, "r_ff_yi": -80.0, "n_indices": 2},
        E_core=0.12,
        active_official_events=ev_buy,
        new_channel_candidates=nc,
        rolling_history=[80.0],
        direct_cap_active=False,
        named_anchor_age_days=60,
        index_flows={"000300": {"net_flow_yi": 90.0, "nt_mid_yi": 60.0}},
    )
    assert res["evidence_tier"] == "CONFLICT"
    assert res["direction_code"] == "CONFLICT"
    assert res["decision"]["final_direction"] == "CONFLICT"
    assert res["decision"]["alert_kind"] == "conflict"
    assert len(res["official_events_active"]) == 1  # 仍保留作背景上下文


def test_t02_official_event_direction_and_market_scope_guards() -> None:
    """T02: 增持官宣绝不背书 STRONG_SELL；港股主题事件绝不在平静 A 股宽基日标 OFFICIAL_CONFIRMED."""
    ev_buy = [
        {
            "ann_id": "seed:2025-04-07:huijin_etf",
            "publish_date": "2025-04-07",
            "entity": "中央汇金",
            "title": "中央汇金公司公告：已再次增持ETF",
            "action": "增持",
            "asset_scope": "ETF",
            "market_scope": "A_BROAD",
            "target_indices": ["000300"],
            "is_executed_etf": True,
        }
    ]
    res_sell = evaluate_direction_layer(
        trade_date="2025-04-08",
        data_stage="VERIFIED",
        verdict_code="STRONG_SELL",
        F_center_raw=-90.0,
        F_min_raw=-120.0,
        F_max_raw=-60.0,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": True, "r_ff_pct": -1.1, "r_ff_yi": -70.0, "n_indices": 2},
        E_core=0.45,
        active_official_events=ev_buy,
        new_channel_candidates=[],
        rolling_history=[-90.0],
        direct_cap_active=False,
        named_anchor_age_days=60,
        index_flows={"000300": {"net_flow_yi": -100.0, "nt_mid_yi": -90.0}},
    )
    assert res_sell["official_scope_status"] == "unrelated"
    assert res_sell["evidence_tier"] != "OFFICIAL_CONFIRMED"
    assert res_sell["direction_code"] == "STRONG_SELL"

    ev_hk = [
        {
            "ann_id": "seed:2024-06-19:crhc_hk_soe_etf",
            "publish_date": "2024-06-19",
            "entity": "国新投资",
            "title": "中国国新旗下国新投资认购首发中证国新港股通央企红利ETF",
            "action": "增持",
            "asset_scope": "ETF",
            "market_scope": "HK_THEME",
            "target_indices": ["932039"],
            "is_executed_etf": True,
        }
    ]
    res_hk = evaluate_direction_layer(
        trade_date="2024-06-19",
        data_stage="VERIFIED",
        verdict_code="QUIET",
        F_center_raw=-0.9,
        F_min_raw=-2.0,
        F_max_raw=0.5,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": True, "r_ff_pct": 0.05, "r_ff_yi": 2.0, "n_indices": 2},
        E_core=0.25,
        active_official_events=ev_hk,
        new_channel_candidates=[],
        rolling_history=[-0.9],
        direct_cap_active=False,
        named_anchor_age_days=80,
        index_flows={"000300": {"net_flow_yi": -1.0, "nt_mid_yi": -0.5}},
    )
    assert res_hk["official_scope_status"] == "unrelated"
    assert res_hk["evidence_tier"] == "NO_SIGNAL"
    assert res_hk["direction_code"] == "QUIET"


def test_t03_no_default_high_evidence_on_quiet_prelim_or_unverified() -> None:
    """T03: QUIET -> NO_SIGNAL；MARKET_PRELIM / 缺锚无支撑 -> INSUFFICIENT_EVIDENCE（绝不默落 HIGH_EVIDENCE_CORE）."""
    res_quiet = evaluate_direction_layer(
        trade_date="2024-05-10",
        data_stage="VERIFIED",
        verdict_code="QUIET",
        F_center_raw=2.0,
        F_min_raw=1.0,
        F_max_raw=3.0,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": False, "r_ff_pct": None, "r_ff_yi": None},
        E_core=None,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[2.0],
        direct_cap_active=False,
        named_anchor_age_days=40,
    )
    assert res_quiet["evidence_tier"] == "NO_SIGNAL"

    res_prelim = evaluate_direction_layer(
        trade_date="2024-05-10",
        data_stage="MARKET_PRELIM",
        verdict_code="PRELIM_RESCUE",
        F_center_raw=None,
        F_min_raw=None,
        F_max_raw=None,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": False, "r_ff_pct": None, "r_ff_yi": None},
        E_core=None,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[],
        direct_cap_active=False,
        named_anchor_age_days=40,
    )
    assert res_prelim["evidence_tier"] == "INSUFFICIENT_EVIDENCE"

    # 缺实名锚（named_anchor_age_days=None）即便有正流入也绝不标 HIGH_EVIDENCE_CORE
    res_no_anc = evaluate_direction_layer(
        trade_date="2024-05-10",
        data_stage="VERIFIED",
        verdict_code="STRONG_BUY",
        F_center_raw=70.0,
        F_min_raw=50.0,
        F_max_raw=90.0,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": False, "r_ff_pct": None, "r_ff_yi": None},
        E_core=None,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[70.0],
        direct_cap_active=False,
        named_anchor_age_days=None,
    )
    assert res_no_anc["evidence_tier"] == "INSUFFICIENT_EVIDENCE"


def test_t04_new_channel_estimated_turnover_cannot_bypass_efficiency_gate() -> None:
    """T04: 估算降级成交额（eff_idx is None）严禁绕过波段效率门槛；官宣分支则标 efficiency_unverified 且不升级终判."""
    etf_map = {
        "588000": {"name": "华夏科创50ETF", "group": "KC50", "issuer": "华夏"},
        "588080": {"name": "易方达科创50ETF", "group": "KC50", "issuer": "易方达"},
    }
    pit_low = {"588000": {"w_prior": 0.005}, "588080": {"w_prior": 0.02}}
    est_rows = [
        {
            "code": "588000", "flow_status": "ok", "_D_yi": 10.0, "_F_yi": 12.0,
            "_S_prev_yi": 200.0, "_a_t": 1.0, "_is_split": False, "_nav_eff": 1.2,
            "_exact_index": "000688", "amount": 30e8, "_amt_est": 1, "group_id": "KC50",
        },
        {
            "code": "588080", "flow_status": "ok", "_D_yi": 5.0, "_F_yi": 6.0,
            "_S_prev_yi": 100.0, "_a_t": 1.0, "_is_split": False, "_nav_eff": 1.2,
            "_exact_index": "000688", "amount": 15e8, "_amt_est": 1, "group_id": "KC50",
        },
    ]
    # 无官宣事件时：波段分支严格要求真实 eff_idx >= 0.20，估算成交额直接拦截返回 []
    cands_wave = detect_new_channel_candidates(
        day_rows=est_rows, pit_info=pit_low, etf_map=etf_map, active_official_events=[],
        core_F_yi=100.0, core_cum5_yi=200.0, core_sync_buy=8, T_s=50.0, hs300_pos60_prev=25.0, clean_q_by_idx={},
    )
    assert cands_wave == []

    # 有官宣事件但缺真实成交额：仅留观察，efficiency_unverified=True，est_new_channel_yi=None，不触发 ANOMALY_NEW_CHANNEL
    ev_off = [{"action": "增持", "market_scope": "A_BROAD", "target_indices": ["000688"], "title": "增持科创ETF"}]
    cands_off = detect_new_channel_candidates(
        day_rows=est_rows, pit_info=pit_low, etf_map=etf_map, active_official_events=ev_off,
        core_F_yi=10.0, core_cum5_yi=20.0, core_sync_buy=2, T_s=50.0, hs300_pos60_prev=25.0, clean_q_by_idx={},
    )
    assert len(cands_off) == 1
    assert cands_off[0]["efficiency_unverified"] is True
    assert cands_off[0]["verified"] is False
    assert cands_off[0]["est_new_channel_yi"] is None

    dl = evaluate_direction_layer(
        trade_date="2025-04-07",
        data_stage="VERIFIED",
        verdict_code="QUIET",
        F_center_raw=5.0,
        F_min_raw=2.0,
        F_max_raw=8.0,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": False, "r_ff_pct": None, "r_ff_yi": None},
        E_core=None,
        active_official_events=[],
        new_channel_candidates=cands_off,
        rolling_history=[5.0],
        direct_cap_active=False,
        named_anchor_age_days=60,
    )
    assert dl["direction_code"] == "QUIET"
    assert dl["has_new_channel_anomaly"] is False


def test_t12_cross_group_dedup_sync_and_stealth_rff_clue() -> None:
    """T12: 3 只同属 HS300 单宽基组的温和流入被判 ISOLATED_FLOW；账面静默极端 R_ff 输出 STEALTH 轻线索."""
    hs300_rows = [
        {"code": c, "group_id": "HS300", "_F_yi": 10.0}
        for c in ("510300", "510310", "510330")
    ]
    inv_m = {c: {"_center_dF_raw": 9.0} for c in ("510300", "510310", "510330")}
    dl_iso = evaluate_direction_layer(
        trade_date="2024-05-10",
        data_stage="VERIFIED",
        verdict_code="MODERATE_BUY",
        F_center_raw=27.0,
        F_min_raw=20.0,
        F_max_raw=35.0,
        T_m=20.0,
        T_s=50.0,
        core_rows=hs300_rows,
        inv_map=inv_m,
        r_ff_info={"available": True, "r_ff_pct": 0.4, "r_ff_yi": 20.0, "n_indices": 1},
        E_core=0.35,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[27.0],
        direct_cap_active=False,
        named_anchor_age_days=60,
    )
    assert dl_iso["core_sync"]["buy_count"] == 3
    assert dl_iso["core_sync"]["buy_group_count"] == 1
    assert dl_iso["weak_core_sync"] is True
    assert dl_iso["direction_code"] == "ISOLATED_FLOW"
    assert dl_iso["decision"]["alert_kind"] == "none"

    dl_stealth = evaluate_direction_layer(
        trade_date="2024-05-15",
        data_stage="VERIFIED",
        verdict_code="QUIET",
        F_center_raw=-8.0,
        F_min_raw=-12.0,
        F_max_raw=-4.0,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": True, "r_ff_pct": -1.8, "r_ff_yi": -65.0, "n_indices": 3, "whole_index_surge": False},
        E_core=0.30,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[-8.0],
        rolling_r_ff_history=[-10.0, -20.0, -65.0],
        direct_cap_active=False,
        named_anchor_age_days=60,
    )
    assert dl_stealth["direction_code"] == "STEALTH_SELL_CLUE"
    assert dl_stealth["decision"]["alert_kind"] == "none"
    assert dl_stealth["multiscale"]["r_ff_cum5_yi"] == pytest.approx(-95.0)
    assert dl_stealth["multiscale"]["r_ff_neg_days_5"] == 3


# =========================================================================
# T05：真实 SyncService._dispatch_daily_alerts 告警载荷一致性验证
# =========================================================================
def test_t05_sync_service_alerts_governed_by_unified_decision(tmp_path: Path) -> None:
    """T05: CONFLICT 绝不发单边买卖弹窗；ANOMALY_NEW_CHANNEL 发独立候选提醒；ISOLATED_FLOW 静默拦截."""
    db = Database(tmp_path / "alerts.db")
    svc = SyncService(db)
    settings = db.get_settings()
    settings["notify_win_toast"] = True
    settings["notify_daily_summary"] = False

    def _make_log(d: str, v_code: str, v_lbl: str, mid: float, ev_tier: str, alert_kind: str) -> dict[str, Any]:
        return {
            "trade_date": d,
            "data_stage": "VERIFIED",
            "sh_shares_ready": True,
            "sz_shares_ready": True,
            "total_net_flow_yi": mid * 1.2,
            "nt_est_low_yi": mid * 0.7,
            "nt_est_mid_yi": mid,
            "nt_est_high_yi": mid * 1.3,
            "nt_confidence": 49.0 if v_code == "CONFLICT" else 75.0,
            "verdict_code": v_code,
            "verdict_label": v_lbl,
            "lamps": [],
            "group_flows": [],
            "top_movers": [],
            "scale": {"alert_flow_yi": 60.0, "T_s": 60.0, "T_m": 24.0},
            "meta": {
                "evidence_tier": ev_tier,
                "decision": {
                    "final_direction": v_code,
                    "final_direction_label": v_lbl,
                    "evidence_tier": ev_tier,
                    "alert_kind": alert_kind,
                },
                "direction_layer": {
                    "direction_code": v_code,
                    "direction_label": v_lbl,
                    "evidence_tier": ev_tier,
                    "alert_kind": alert_kind,
                },
            },
            "auto_summary": f"summary {d}",
        }

    db.publish_analysis_results(
        derived_rows=[],
        daily_logs=[
            _make_log("2024-10-08", "CONFLICT", "证据冲突 · 谨慎采信单边方向", 268.0, "CONFLICT", "conflict"),
            _make_log("2024-06-26", "ANOMALY_NEW_CHANNEL", "低基数新通道异动候选", 4.5, "NEW_CHANNEL_CANDIDATE", "candidate"),
            _make_log("2024-06-27", "ISOLATED_FLOW", "局部标的申赎 · 12核未同步共振", 28.0, "INSUFFICIENT_EVIDENCE", "none"),
        ],
    )

    captured: list[dict[str, Any]] = []

    def _fake_disp(_st: Any, title: str, body: str, launch_url: str = "", extra: Any = None, channels: list[str] | None = None) -> dict[str, tuple[bool, str]]:
        captured.append({"title": title, "body": body, "extra": extra})
        return {c: (True, "ok") for c in (channels or [])}

    with patch("src.sync_service.dispatch_notification", side_effect=_fake_disp):
        sent_c = svc._dispatch_daily_alerts(["2024-10-08"], settings)
        sent_nc = svc._dispatch_daily_alerts(["2024-06-26"], settings)
        sent_iso = svc._dispatch_daily_alerts(["2024-06-27"], settings)

    assert sent_c == ["2024-10-08"]
    assert "证据冲突" in captured[0]["title"]
    assert "强力入场" not in captured[0]["title"] and "净买入" not in captured[0]["title"]
    assert captured[0]["extra"]["verdict_code"] == "CONFLICT"
    assert db.is_channel_sent("2024-10-08:CONFLICT", "win_toast") is True

    assert sent_nc == ["2024-06-26"]
    assert "新通道异动候选" in captured[1]["title"]
    assert captured[1]["extra"]["verdict_code"] == "ANOMALY_NEW_CHANNEL"
    assert db.is_channel_sent("2024-06-26:NEW_CHANNEL", "win_toast") is True

    assert sent_iso == []
    assert len(captured) == 2


# =========================================================================
# T06：2025-04-07/08 种子纠偏、解析器计划词修复与 DB official_seed 迁移
# =========================================================================
def test_t06_seed_facts_parser_plan_hints_and_db_seed_migration(tmp_path: Path) -> None:
    """T06: 国新 800 亿 '将以...' 必判计划而非已执行；裸 '答记者问' 不误判已执行；旧库 official_seed 可原位纠偏并保留 notified."""
    ev_plan = parse_announcement_event(
        "中国国新旗下国新投资有限公司将以股票回购增持专项再贷款方式增持中央企业股票、科技创新类股票及ETF等，首批金额为800亿元",
        matched_keyword="国新投资",
    )
    assert ev_plan["stage"] == "计划"
    assert ev_plan["is_executed_etf"] is False

    ev_qa = parse_announcement_event("某机构有关负责人答记者问：回应市场关切", matched_keyword="中央汇金")
    assert ev_qa["stage"] != "已执行"
    assert ev_qa["is_executed_etf"] is False

    seeds = {s["ann_id"]: s for s in load_policy_events_seed()}
    assert "seed:2025-04-07:crhc_etf" in seeds
    assert seeds["seed:2025-04-07:crhc_etf"]["publish_date"] == "2025-04-07"
    assert seeds["seed:2025-04-07:crhc_etf"]["is_executed_etf"] is True
    assert "800亿元" not in seeds["seed:2025-04-07:crhc_etf"]["title"]

    assert "seed:2025-04-08:crhc_plan_800b" in seeds
    assert seeds["seed:2025-04-08:crhc_plan_800b"]["publish_date"] == "2025-04-08"
    assert seeds["seed:2025-04-08:crhc_plan_800b"]["stage"] == "计划"
    assert seeds["seed:2025-04-08:crhc_plan_800b"]["is_executed_etf"] is False
    assert seeds["seed:2025-04-08:crhc_plan_800b"]["target_indices"] == []

    # 测试旧库中已存在错误 seed 记录且已 notified=1 时，upsert_announcements 必须更新 publish_date/title/target_indices_json=[] 且保留 notified=1
    db = Database(tmp_path / "seed_mig.db")
    db.upsert_announcements(
        [
            {
                "ann_id": "seed:2025-04-08:crhc_plan_800b",
                "publish_date": "2025-04-07",
                "title": "旧错误标题",
                "org_name": "中国国新",
                "matched_keyword": "国新投资",
                "event_category": "ETF/基金增持",
                "source": "official_seed",
                "asset_scope": "ETF",
                "action": "增持",
                "stage": "已执行",
                "target_indices": ["000300"],
                "is_executed_etf": True,
                "url": "https://old.example/",
            }
        ]
    )
    db.mark_announcements_notified(["seed:2025-04-08:crhc_plan_800b"])

    db.upsert_announcements([seeds["seed:2025-04-08:crhc_plan_800b"]])
    got = {a["ann_id"]: a for a in db.get_announcements(limit=10)}["seed:2025-04-08:crhc_plan_800b"]
    assert got["publish_date"] == "2025-04-08"
    assert got["stage"] == "计划"
    assert got["is_executed_etf"] is False
    assert got["target_indices"] == []
    assert "800亿元" in got["title"]
    assert got["notified"] == 1


# =========================================================================
# T07 / T08 / T09 / T10：对照池严格相邻日、历史公告截断与日内抵消率、升级迁移门控、窄窗停牌
# =========================================================================
def test_t07_control_pool_strict_adjacent_trading_day_and_no_nav_1_fallback(tmp_path: Path) -> None:
    """T07: 对照 ETF 中间缺交易日严禁合并多日流量；缺 NAV 严禁回退 1.0."""
    db = Database(tmp_path / "ctl.db")
    cal = ["2025-05-06", "2025-05-07", "2025-05-08", "2025-05-09"]
    db.upsert_control_etf_daily(
        [
            # 159925：05-06 有数，缺 05-07，05-08 暴增 -> 05-08 不得产 q_j；05-09 与 05-08 相邻且有正 NAV -> 正常产 q_j
            {"trade_date": "2025-05-06", "code": "159925", "exact_index": "000300", "total_shares": 10e8, "nav": 2.0, "nav_pct_chg": 0.0},
            {"trade_date": "2025-05-08", "code": "159925", "exact_index": "000300", "total_shares": 12e8, "nav": 2.0, "nav_pct_chg": 0.0},
            {"trade_date": "2025-05-09", "code": "159925", "exact_index": "000300", "total_shares": 12.6e8, "nav": 2.0, "nav_pct_chg": 0.0},
            # 510360：相邻两日但前日 nav=None -> 严禁回退 p_nav=1.0
            {"trade_date": "2025-05-08", "code": "510360", "exact_index": "000300", "total_shares": 10e8, "nav": None, "nav_pct_chg": None},
            {"trade_date": "2025-05-09", "code": "510360", "exact_index": "000300", "total_shares": 10.5e8, "nav": 2.0, "nav_pct_chg": 0.0},
        ]
    )
    analyzer = NationalTeamAnalyzer(db)
    q_map = analyzer._load_control_pool_daily_q(trading_calendar=cal)
    assert ("2025-05-08", "000300") not in q_map
    assert ("2025-05-09", "000300") in q_map
    codes_09 = [x["code"] for x in q_map[("2025-05-09", "000300")]]
    assert codes_09 == ["159925"]
    assert q_map[("2025-05-09", "000300")][0]["q_j"] == pytest.approx(0.05, abs=1e-4)


def test_t08_server_history_announcement_pit_and_daily_offset_kc_and_export(tmp_path: Path) -> None:
    """T08: 历史视图 recent_announcements 严格截断至 as_of_date；导出含证据等级列；holdings 输出真实日内 K_c/C."""
    db = Database(tmp_path / "srv.db")
    db.upsert_announcements(load_policy_events_seed())
    # 写入 45 个 2025Q3 交易日（510300 每日 +1亿 / -1亿 交替，总净正申购 Σmax(D_t,0)=23亿，季度总申购 C=50亿 -> K_c=27亿, K_c/C=0.54）
    q3_days = _biz_days(date(2025, 7, 1), 45)
    etf_rows = []
    sh = 100.0e8
    for i, d in enumerate(q3_days):
        delta = 1.0e8 if i % 2 == 0 else -1.0e8
        sh += delta
        etf_rows.append(
            {
                "trade_date": d,
                "code": "510300",
                "name": "沪深300ETF",
                "exchange": "SH",
                "group_id": "HS300",
                "close": 4.0,
                "nav": 4.0,
                "total_shares": sh,
                "share_delta": delta,
                "flow_status": "ok",
            }
        )
    db.upsert_etf_daily_rows(etf_rows)
    with db.connect() as conn:
        for i, d in enumerate(q3_days):
            delta = 1.0e8 if i % 2 == 0 else -1.0e8
            conn.execute(
                "UPDATE etf_daily SET share_delta=?, flow_status='ok' WHERE trade_date=? AND code='510300'",
                (delta, d),
            )
    db.upsert_gross_flows(
        [
            {
                "code": "510300",
                "report_date": "2025-09-30",
                "period_creation_yi": 50.0,
                "period_redemption_yi": 49.0,
                "end_shares_yi": 101.0,
                "end_nav_yi": 404.0,
                "nav_chg_pct": 1.0,
                "offset_ratio": 0.98,
                "reconciled_ok": 1,
                "published_at": "2025-10-28",
                "source": "eastmoney_gmbd",
            }
        ]
    )
    db.publish_analysis_results(
        derived_rows=[],
        daily_logs=[
            {
                "trade_date": "2024-02-06",
                "data_stage": "VERIFIED",
                "sh_shares_ready": True,
                "sz_shares_ready": True,
                "verdict_code": "CONFLICT",
                "verdict_label": "证据冲突 · 谨慎采信单边方向",
                "nt_confidence": 45.0,
                "lamps": [],
                "group_flows": [],
                "top_movers": [],
                "scale": {},
                "meta": {
                    "accounting_verdict": "STRONG_BUY",
                    "evidence_tier": "CONFLICT",
                    "evidence_badge": {"label": "证据冲突"},
                },
            }
        ],
    )

    client = TestClient(create_app(db, SyncService(db)))
    dash = client.get("/api/dashboard?trade_date=2024-02-06").json()
    assert all(a["publish_date"] <= "2024-02-06" for a in dash["recent_announcements"])

    r_csv = client.get("/api/logs/export?fmt=csv&verdict=CONFLICT")
    assert r_csv.status_code == 200
    assert "证据等级" in r_csv.text and "原始账面口径" in r_csv.text and "STRONG_BUY" in r_csv.text

    h = client.get("/api/holdings").json()
    gfs = h["gross_flows_summary"]
    assert gfs["daily_offset_valid_etfs"] == 1
    # 45 days: 23 positive (+1亿 each) -> Σmax(D_t,0)=23 -> K_c = 50 - 23 = 27 -> 27/50 = 0.54
    assert gfs["aggregate_daily_offset_kc"] == pytest.approx(0.54, abs=1e-4)


def test_t09_v40_to_v41_upgrade_migration_does_not_skip_control_backfill(tmp_path: Path) -> None:
    """T09: 已有 15 个 VERIFIED 交易日但缺 control_etf_daily 的 v4.0 旧库，增量同步不得提前 skipped，必须触发对照池回填."""
    db = Database(tmp_path / "upgrade.db")
    days = _biz_days(date(2025, 1, 2), 15)
    db.upsert_benchmark_rows(
        [{"code": "000300", "name": "沪深300", "trade_date": d, "close": 4000.0, "pct_chg": 0.1} for d in days]
    )
    db.publish_analysis_results(
        derived_rows=[],
        daily_logs=[
            {
                "trade_date": d,
                "data_stage": "VERIFIED",
                "sh_shares_ready": True,
                "sz_shares_ready": True,
                "verdict_code": "QUIET",
                "verdict_label": "未见显著可识别信号",
                "nt_confidence": 10.0,
                "lamps": [],
                "group_flows": [],
                "top_movers": [],
                "scale": {},
                "meta": {"engine_revision": "v4.0"},
            }
            for d in days
        ],
    )
    svc = SyncService(db)
    sse_called = {"n": 0}

    def _fake_sse(dates: list[str], codes: set[str], **kwargs: Any) -> list[dict[str, Any]]:
        sse_called["n"] += 1
        return []

    with (
        patch("src.sync_service.fetch_benchmark_daily", return_value=[{"code": "000300", "name": "沪深300", "trade_date": d, "close": 4000.0, "pct_chg": 0.1} for d in days]),
        patch("src.sync_service.fetch_all_etf_daily", return_value=[]),
        patch("src.sync_service.fetch_all_etf_nav", return_value=[]),
        patch("src.sync_service.fetch_all_tail_metrics", return_value=[]),
        patch("src.sync_service.fetch_sse_shares_for_dates", side_effect=_fake_sse),
        patch("src.sync_service.fetch_szse_shares_range", return_value=[]),
        patch("src.sync_service.fetch_szse_latest_snapshot", return_value=[]),
        patch("src.sync_service.fetch_northbound_quarterly_events", return_value=[]),
        patch("src.sync_service.fetch_all_etf_top_holders", return_value=[]),
        patch("src.sync_service.fetch_all_etf_holder_structure", return_value=[]),
        patch("src.sync_service.fetch_csrc_events", return_value=[]),
        patch("src.sync_service.fetch_crhc_events", return_value=[]),
        patch("src.sync_service.fetch_cct_events", return_value=[]),
        patch("src.sync_service.fetch_cninfo_announcements", return_value=[]),
    ):
        res = svc.run_smart_sync(trigger="boot", force=False)
    assert res["status"] == "ok"  # 未被提前 skipped！
    assert sse_called["n"] >= 1


def test_t10_halt_split_narrow_window_and_resume_exclusion(tmp_path: Path) -> None:
    """T10: 纯复牌/恢复交易公告与超 3 交易日陈旧停牌公告不得豁免缺失核心 ETF."""
    cfg = load_watchlist()
    core_codes = sorted(e["code"] for e in cfg["etfs"] if e.get("huijin_core"))
    halt_code = core_codes[0]
    days = _biz_days(date(2024, 5, 6), 8)  # 8 trading days

    def _run(aux_ev: dict[str, Any]) -> str:
        db = Database(tmp_path / f"halt_{aux_ev['event_id'].replace(':', '_')}.db")
        db.upsert_benchmark_rows(
            [{"code": "000300", "name": "沪深300", "trade_date": td, "close": 3600.0, "pct_chg": 0.1} for td in days]
        )
        rows = []
        for td in days:
            for c in core_codes:
                if td == days[6] and c == halt_code:
                    continue
                rows.append(
                    {
                        "code": c, "trade_date": td, "open": 4.0, "high": 4.02, "low": 3.98, "close": 4.0,
                        "nav": 4.0, "acc_nav": 4.0, "nav_pct_chg": 0.0, "pct_chg": 0.0,
                        "volume": 1e7, "amount": 4e7, "total_shares": 1e10, "share_source": "sse",
                    }
                )
        db.upsert_etf_daily_rows(rows)
        db.upsert_aux_events([aux_ev])
        NationalTeamAnalyzer(db).recompute_all()
        return db.get_daily_log(days[6])["data_stage"]

    # 1. 纯恢复交易/复牌公告（不含停牌字样） -> 不豁免 -> SHARES_PARTIAL
    st_resume = _run(
        {
            "event_id": "resume1",
            "event_type": "HALT_SPLIT",
            "code": halt_code,
            "event_date": days[5],
            "published_at": days[5],
            "title": "关于基金份额合并结果及恢复交易的公告",
            "source": "eastmoney_jjgg",
        }
    )
    assert st_resume == "SHARES_PARTIAL"

    # 2. 距今 6 个交易日的陈旧停牌提示（>3 交易日窄窗）-> 不豁免 -> SHARES_PARTIAL
    st_stale = _run(
        {
            "event_id": "stale1",
            "event_type": "HALT_SPLIT",
            "code": halt_code,
            "event_date": days[0],
            "published_at": days[0],
            "title": "关于实施基金份额合并及停牌的提示性公告",
            "source": "eastmoney_jjgg",
        }
    )
    assert st_stale == "SHARES_PARTIAL"

    # 3. 1 个交易日前发布的停牌提示 -> 合法豁免 -> VERIFIED
    st_ok = _run(
        {
            "event_id": "ok1",
            "event_type": "HALT_SPLIT",
            "code": halt_code,
            "event_date": days[5],
            "published_at": days[5],
            "title": "关于实施基金份额合并及停牌的第二次提示性公告",
            "source": "eastmoney_jjgg",
        }
    )
    assert st_ok == "VERIFIED"


# =========================================================================
# T11：季报 PDF 通道 1 解析失败回退通道 2 & 原子分片写入不误删有效历史
# =========================================================================
def test_t11_quarterly_pdf_fallback_on_parse_fail_and_atomic_save(tmp_path: Path) -> None:
    """T11: 通道 1 PDF 解析为空/失败时绝不阻塞通道 2 东财回退；save_rows_to_db 绝不清空未抓取季度的既有 OK 历史."""
    # 1. 通道 1 下载到损坏/无表 PDF 时，必须回退通道 2 东财解析成功
    fake_session = MagicMock()
    fake_session.get.return_value = MagicMock(status_code=200, content=b"%PDF-1.4 broken")
    csrc_map = {
        "2025-03-31": {
            "upload_id": "U1",
            "published_at": "2025-04-22",
            "title": "2025年第1季度报告",
            "pdf_url": "http://eid.csrc.gov.cn/fake.pdf",
        }
    }
    jjgg_map = {
        "2025-03-31": {"ID": "AN_EM_1", "PUBLISHDATEDesc": "2025-04-22", "TITLE": "2025年第1季度报告"}
    }
    em_text = (
        "8.1 报告期内单一投资者持有基金份额比例达到或超过 20%的情况\n"
        "类别 序号 时间区间 期初份额 申购份额 赎回份额 持有份额 份额占比（%）\n"
        "机构 1 20250101-20250331; 10,000,000.00 5,000,000.00 - 15,000,000.00 40.00\n"
        "产品特有风险\n"
    )
    with (
        patch("scripts.parse_quarterly_reports_pdf._fetch_csrc_eid_quarter_reports", return_value=csrc_map),
        patch("scripts.parse_quarterly_reports_pdf._extract_pdf_tables_from_bytes", return_value=[]),
        patch("scripts.parse_quarterly_reports_pdf._fetch_jjgg_quarter_notices", return_value=jjgg_map),
        patch(
            "scripts.parse_quarterly_reports_pdf._fetch_cnotice_page",
            return_value={"notice_date": "2025-04-22", "page_size": 1, "notice_content": em_text, "attach_url": ""},
        ),
    ):
        rows = fetch_and_parse_quarterly_for_code("510300", session=fake_session, min_year=2025, max_year=2025, try_pdf=True)
    assert len(rows) == 1
    assert rows[0]["art_code"] == "AN_EM_1"
    assert rows[0]["parse_status"] == "OK"
    assert rows[0]["closing_shares"] == pytest.approx(15_000_000.0)

    # 2. save_rows_to_db 原子分片保护：已有 2024-12-31 OK 行，若后续仅传 2025-03-31 或空列表/失败行，绝不删除 2024-12-31！
    bt_db = tmp_path / "q_atomic.db"
    row_24q4 = {
        "code": "510300", "report_date": "2024-12-31", "seq": 1, "investor_type": "机构",
        "published_at": "2025-01-22", "art_code": "A1", "title": "2024Q4", "attach_url": "",
        "period_span": "20241001-20241231", "opening_shares": 1e9, "purchase_shares": 0.0,
        "redemption_shares": 0.0, "closing_shares": 1e9, "closing_ratio_pct": 50.0,
        "is_feeder": 0, "parse_status": "OK", "conservation_diff": 0.0, "parse_method": "pdf",
        "validation_eligible": 1,
    }
    save_rows_to_db(bt_db, ["510300"], [row_24q4], min_year=2021, max_year=2025)
    # 传入空列表模拟全网失败 -> 不得清空历史！
    save_rows_to_db(bt_db, ["510300"], [], min_year=2021, max_year=2025)
    # 仅传 2024-12-31 PARSE_FAILED 行 -> 保护既有 OK 历史！
    save_rows_to_db(bt_db, ["510300"], [{**row_24q4, "parse_status": "PARSE_FAILED"}], min_year=2021, max_year=2025)

    conn = sqlite3.connect(str(bt_db))
    got_rows = conn.execute("SELECT report_date, parse_status FROM etf_quarterly_large_holders WHERE code='510300'").fetchall()
    conn.close()
    assert got_rows == [("2024-12-31", "OK")]
