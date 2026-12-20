"""Phase 1~4 全量升级回归测试（覆盖每一项 P0/P1/P2 需求、边界条件与反例防退化）."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app as gjdjk_app
from scripts import eval_v4_5y
from scripts.parse_quarterly_reports_pdf import (
    check_conservation,
    normalize_chinese_years,
    parse_large_holders_from_text,
    parse_quarter_report_date,
)
from src import analyzer as prod_analyzer
from src.analyzer import (
    NationalTeamAnalyzer,
    compute_effective_pit_anchor,
    detect_split_factor,
    step_v4_dH,
    update_high_evidence_channel,
)
from src.config import get_control_etf_map, load_watchlist
from src.db import Database
from src.direction_engine import (
    compute_untruncated_control_residual,
    detect_new_channel_candidates,
    evaluate_direction_layer,
    resolve_active_official_events,
)
from src.fetchers.holdings_ann import (
    classify_announcement_category,
    classify_entity,
    dedup_feeder_notices_by_security,
    fetch_etf_holder_structure_one,
    fetch_etf_top_holders_one,
    load_policy_events_seed,
    parse_announcement_event,
)
from src.fetchers.market import (
    _fetch_etf_nav_lsjz,
    _parse_tail_metrics_from_klines,
    fetch_benchmark_daily,
)
from src.fetchers.shares import extract_out_of_pool_broad_base_movers, is_broad_base_etf_name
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
# 阶段 1：A5a 真 Bug 1&2 + 双时钟 + B2 + holdings_ann P0 + COMPLETE_NO_MATCH + 诚旸 + B10 + 季报 PDF 解析
# =========================================================================
def test_phase1_a5a_struct_only_does_not_lock_out_core_exit_and_wcap_and_dual_clocks() -> None:
    # 1. STRUCT_ONLY 下不得把原始 direct_inst 比例 (0.85) 传作 anchor_r_for_chan（防止 11/12 核退出锁死）
    ns = {"report_date": "2025-12-31", "published_at": "2026-03-31", "has_match_ab": True, "r_ab": 0.72}
    ss = {
        "report_date": "2026-06-30",
        "published_at": "2026-08-31",
        "direct_inst_yi": 42.5,
        "wide_inst_yi": 45.0,
        "total_shares_yi": 50.0,  # r_struct = 0.85 > 0.35!
        "inst_includes_internal": 0,
        "reconciled_ok": 1,
    }
    # 实名底牌距今 > 1 年（衰减后有效实名锚 < 0.35）
    info = compute_effective_pit_anchor(ns=ns, ss=ss, trade_date="2027-06-01", cap_w_by_struct=True)
    assert info["anchor_status"] == "STRUCT_ONLY"
    assert info["anchor_r_for_chan"] < 0.35, f"STRUCT_ONLY leaked high direct_inst ratio: {info['anchor_r_for_chan']}"
    # 双时钟独立追踪：named_age_days >> struct_age_days
    assert info["named_age_days"] is not None and info["struct_age_days"] is not None
    assert info["named_age_days"] > info["struct_age_days"] + 150

    # 验证高证据通道在连续 5 日低库存 (p_prev=0.10) 下成功退出，不再被 0.85 direct_inst 锁死
    in_ch, streak = True, 0
    for _ in range(5):
        in_ch, streak = update_high_evidence_channel(
            is_huijin_core=True,
            was_in_channel=in_ch,
            low_streak_prev=streak,
            p_prev=0.10,
            anchor_r=info["anchor_r_for_chan"],
        )
    assert in_ch is False and streak == 5

    # 2. V4_LOCKED_wcap：当 r_struct < r_ab 时，w_prior 必须被截顶至 r_struct
    ss_low = dict(ss, direct_inst_yi=10.0, wide_inst_yi=12.0, total_shares_yi=50.0)  # r_struct = 0.20
    info_cap = compute_effective_pit_anchor(ns=ns, ss=ss_low, trade_date="2026-09-01", cap_w_by_struct=True)
    assert info_cap["w_prior"] == pytest.approx(0.20)
    assert info_cap["anchor_r_for_chan"] <= 0.20


def test_phase1_b2_holdings_per_etf_hash_and_12core_coverage_and_partial_discard(tmp_path: Path) -> None:
    # 1. fetch_etf_top_holders_one 分页中途抛错必须弃用残缺快照（返回 []）
    cfg = load_watchlist()
    etf0 = cfg["etfs"][0]
    entities = cfg["national_team_entities"]
    fake_p1 = MagicMock(
        json=lambda: {
            "result": {
                "data": [
                    {
                        "REPORT_DATE": "2025-12-31 00:00:00",
                        "HOLDER_NAME": "中央汇金投资有限责任公司",
                        "HOLD_NUM": 1000.0,
                        "HOLD_RATIO": 50.0,
                        "HOLDER_RANK": 1,
                    }
                ]
                * 100
            }
        }
    )
    with patch("src.fetchers.holdings_ann.request_with_fallback", side_effect=[fake_p1, RuntimeError("page 2 timeout")]):
        res = fetch_etf_top_holders_one(etf0, entities, 4.0, max_periods=2)
    assert res == []

    # 2. fetch_etf_holder_structure_one: ex_sh is None -> reconciled_ok == -1；510310 发起式 0.56% 差 -> reconciled_ok == 1
    fake_cyrjg_html = (
        'var apidata={ content:"<table><tr><th>日期</th><th>机构</th><th>个人</th><th>内部</th><th>总份额</th></tr>'
        '<tr><td>2026-06-30</td><td>80.00%</td><td>20.00%</td><td>0.00%</td><td>100.56</td></tr></table>" };'
    )
    with patch("src.fetchers.holdings_ann.request_with_fallback", return_value=MagicMock(text=fake_cyrjg_html)):
        rows_unknown = fetch_etf_holder_structure_one("510310", exchange_shares_by_rd=None)
        assert len(rows_unknown) == 1 and rows_unknown[0]["reconciled_ok"] == -1

        # 交易所份额 100.00亿份 vs cyrjg 100.56亿份（+0.56% 发起式/在途差异）-> 容差通过 reconciled_ok == 1
        rows_ok = fetch_etf_holder_structure_one("510310", exchange_shares_by_rd={"2026-06-30": 100.0 * 1e8})
        assert len(rows_ok) == 1 and rows_ok[0]["reconciled_ok"] == 1

        # 严重偏离（+15%）-> reconciled_ok == 0
        rows_bad = fetch_etf_holder_structure_one("510310", exchange_shares_by_rd={"2026-06-30": 85.0 * 1e8})
        assert len(rows_bad) == 1 and rows_bad[0]["reconciled_ok"] == 0

    # 3. B2: 12 核未全覆盖 exp_rd 时仍需 3 天重试，且任一 ETF 同期内容修订即触发 changed=True
    db = Database(tmp_path / "b2.db")
    svc = SyncService(db)
    # 仅写入 1 只 ETF 的 2025-12-31（12 核尚未齐备）
    db.replace_holdings_raw_snapshots(
        [
            {
                "code": "510300",
                "etf_name": "沪深300ETF",
                "report_date": "2025-12-31",
                "holder_rank": 1,
                "holder_name": "中央汇金投资有限责任公司",
                "hold_shares": 100e8,
                "hold_ratio": 50.0,
                "entity_tier": "A_HUIJIN",
                "entity_label": "中央汇金投资",
                "published_at": "2026-03-31",
            }
        ]
    )
    db.upsert_holder_structure(
        [
            {
                "code": "510300",
                "report_date": "2025-12-31",
                "inst_pct": 80.0,
                "indiv_pct": 20.0,
                "internal_pct": 0.0,
                "total_shares_yi": 200.0,
                "inst_includes_internal": 0,
                "wide_inst_shares": 160e8,
                "direct_inst_shares": 160e8,
                "reconciled_ok": 1,
                "published_at": "2026-03-31",
            }
        ]
    )
    db.update_settings({"holdings_last_check_at": "2026-04-01 10:00:00"})
    # 2026-04-05（距上次检查 4 天 >=3），虽然 max_rd==exp_rd=="2025-12-31"，但因 12 核未全覆盖仍必须拉取！
    revised_top10 = [
        {
            "code": "510300",
            "etf_name": "沪深300ETF",
            "report_date": "2025-12-31",
            "holder_rank": 1,
            "holder_name": "中央汇金投资有限责任公司",
            "hold_shares": 105e8,  # 同期修订！
            "hold_ratio": 52.5,
            "entity_tier": "A_HUIJIN",
            "entity_label": "中央汇金投资",
            "published_at": "2026-03-31",
        }
    ]
    with (
        patch("src.sync_service.fetch_northbound_quarterly_events", return_value=[]),
        patch("src.sync_service.fetch_all_etf_top_holders", return_value=revised_top10),
        patch("src.sync_service.fetch_all_etf_holder_structure", return_value=[]),
        patch("src.sync_service.fetch_all_etf_jjgg_metadata", return_value=({}, [])),
        patch("src.sync_service.fetch_all_etf_gross_flows", return_value=[]),
    ):
        did_f, changed, _ = svc._sync_holdings_if_needed(
            now=datetime(2026, 4, 5, 22, 0),
            latest_market_date="2026-04-03",
            etfs=cfg["etfs"],
            entities_cfg=entities,
            settings=db.get_settings(),
            force=False,
        )
    assert did_f is True
    assert changed is True


def test_phase1_b10_zero_fork_and_complete_no_match_and_quarterly_pdf_parser() -> None:
    # B10: eval_v4_5y 必须直接复用 src.analyzer 核心函数（零拷贝分叉）
    assert eval_v4_5y.step_v4_dH is prod_analyzer.step_v4_dH
    assert eval_v4_5y.init_cold_start_inventory is prod_analyzer.init_cold_start_inventory
    assert eval_v4_5y.update_high_evidence_channel is prod_analyzer.update_high_evidence_channel
    assert eval_v4_5y.evaluate_v4_lamp5_counter_cyclical is prod_analyzer.evaluate_v4_lamp5_counter_cyclical
    assert eval_v4_5y.compute_v4_nt_confidence is prod_analyzer.compute_v4_nt_confidence

    # 诚旸新标签精确核验
    assert classify_entity("北京诚旸投资有限公司-诚旸私募")[:2] == (
        "B_CANDIDATE",
        "北京诚旸投资（诚通旗下平台·私募产品资金权属待核）",
    )

    # 季报解析：汉字年份规范化 + 守恒校验（通过 -> OK，破坏 -> PARSE_FAILED）
    assert normalize_chinese_years("二0二六年第一季度报告") == "2026年第一季度报告"
    assert parse_quarter_report_date("某宽基ETF二〇二五年第4季度报告") == "2025-12-31"
    assert parse_quarter_report_date("某宽基ETF二0二六年第1季度报告") == "2026-03-31"

    ok_c, _ = check_conservation(1000.0, 500.0, 200.0, 1300.0)
    bad_c, _ = check_conservation(1000.0, 500.0, 200.0, 9999.0)
    assert ok_c is True and bad_c is False

    sample_ok = """
    8.1 报告期内单一投资者持有基金份额比例达到或超过 20%的情况
    类别 序号 时间区间 期初份额 申购份额 赎回份额 持有份额 份额占比（%）
    机构 1 20251001-20251231; 10,000,000.00 2,000,000.00 - 12,000,000.00 35.12
    产品特有风险
    """
    parsed_ok = parse_large_holders_from_text(sample_ok)
    assert len(parsed_ok) == 1 and parsed_ok[0]["parse_status"] == "OK"
    assert parsed_ok[0]["closing_shares"] == pytest.approx(12_000_000.0)

    sample_bad = """
    8.1 报告期内单一投资者持有基金份额比例达到或超过 20%的情况
    类别 序号 时间区间 期初份额 申购份额 赎回份额 持有份额 份额占比（%）
    机构 1 20251001-20251231; 10,000,000.00 2,000,000.00 - 99,000,000.00 35.12
    产品特有风险
    """
    parsed_bad = parse_large_holders_from_text(sample_bad)
    assert len(parsed_bad) == 1 and parsed_bad[0]["parse_status"] == "PARSE_FAILED"


# =========================================================================
# 阶段 2：A4 官方主体事件结构化解析 + PIT 短窗 + B3 公告重发 + 联接去重 + Layer 2 方向引擎
# =========================================================================
def test_phase2_a4_official_events_structured_and_pit_window_and_b3_retry(tmp_path: Path) -> None:
    # 1. 2026-07-19 国新增持股票公告绝不可误判为 ETF 增持
    ev_stock = parse_announcement_event("中国国新旗下国新投资增持中央企业上市公司股票公告", matched_keyword="国新投资")
    assert ev_stock["asset_scope"] == "个股"
    assert ev_stock["is_executed_etf"] is False
    assert "ETF" not in classify_announcement_category("中国国新旗下国新投资增持中央企业上市公司股票公告")

    # 2. 已执行 ETF 增持事件精确识别
    ev_etf = parse_announcement_event("中央汇金公司公告：已扩大交易型开放式指数基金（ETF）增持范围，今日买入沪深300与中证1000ETF", matched_keyword="中央汇金")
    assert ev_etf["asset_scope"] == "ETF"
    assert ev_etf["action"] == "增持"
    assert ev_etf["stage"] == "已执行"
    assert ev_etf["is_executed_etf"] is True
    assert "000300" in ev_etf["target_indices"] and "000852" in ev_etf["target_indices"]

    # 3. 计划阶段 / 否定声明绝不触发已执行 ETF 激活
    ev_plan = parse_announcement_event("某机构拟于未来6个月计划增持宽基ETF", matched_keyword="诚通金控")
    assert ev_plan["is_executed_etf"] is False

    # 4. 严格 PIT 1~5 交易日短窗激活（第 0~4 交易日有效，第 5 交易日自动过期，前一日绝不前视）
    days = _biz_days(date(2024, 2, 1), 10)
    d_to_i = {d: i for i, d in enumerate(days)}
    seed_ev = [{"ann_id": "test1", "publish_date": days[2], "is_executed_etf": True, "action": "增持", "target_indices": ["000300"]}]
    assert resolve_active_official_events(days[1], days, d_to_i, seed_ev, window_trading_days=5) == []  # 零前视
    assert len(resolve_active_official_events(days[2], days, d_to_i, seed_ev, window_trading_days=5)) == 1
    assert len(resolve_active_official_events(days[6], days, d_to_i, seed_ev, window_trading_days=5)) == 1
    assert resolve_active_official_events(days[7], days, d_to_i, seed_ev, window_trading_days=5) == []  # 到期自动失效

    # 5. 静态政策种子可正常加载且覆盖核心历史节点
    seeds = load_policy_events_seed()
    seed_dates = {s["publish_date"] for s in seeds}
    assert {"2023-10-23", "2024-02-06", "2025-04-07", "2025-04-08"}.issubset(seed_dates)

    # 6. B3: 近 14 日 failed ANNOUNCEMENT Outbox 按通道幂等重试
    db = Database(tmp_path / "b3.db")
    svc = SyncService(db)
    settings = db.get_settings()
    settings["notify_win_toast"] = True
    settings["feishu_enabled"] = True
    settings["feishu_webhook"] = "https://open.feishu.cn/open-apis/bot/v2/hook/test"
    settings["notify_announcements"] = True
    # 模拟 win_toast 成功、feishu 失败的公告 Outbox 记录
    db.claim_notification_channel("ann:x1", "win_toast", "2026-11-25", "ANNOUNCEMENT", "官宣", "详情")
    db.complete_notification_channel("ann:x1", "win_toast", True, "", trade_date="2026-11-25", stage="ANNOUNCEMENT", title="官宣", body="详情")
    db.claim_notification_channel("ann:x1", "feishu", "2026-11-25", "ANNOUNCEMENT", "官宣", "详情")
    db.complete_notification_channel("ann:x1", "feishu", False, "timeout", trade_date="2026-11-25", stage="ANNOUNCEMENT", title="官宣", body="详情")

    retried_ch: list[list[str]] = []

    def _fake_disp(_st: Any, _t: str, _b: str, launch_url: str = "", extra: Any = None, channels: list[str] | None = None) -> dict[str, tuple[bool, str]]:
        retried_ch.append(list(channels or []))
        return {c: (True, "ok") for c in (channels or [])}

    with patch("src.sync_service.dispatch_notification", side_effect=_fake_disp):
        cnt = svc._retry_failed_announcement_outbox(settings, datetime(2026, 11, 27, 22, 0))
    assert cnt == 1
    assert retried_ch == [["feishu"]]  # 绝不重复发送已成功的 win_toast！
    assert db.is_channel_sent("ann:x1", "feishu") is True


def test_phase2_layer2_e_veto_only_and_new_channel_multi_issuer_guard_and_feeder_dedup() -> None:
    # 1. E < 0.15 散户混战底线否决阀触发 CONFLICT（且高 E 绝不给 QUIET 加分）
    dl_veto = evaluate_direction_layer(
        trade_date="2025-05-01",
        data_stage="VERIFIED",
        verdict_code="MODERATE_BUY",
        F_center_raw=40.0,
        F_min_raw=20.0,
        F_max_raw=60.0,
        T_m=20.0,
        T_s=50.0,
        core_rows=[],
        inv_map={},
        r_ff_info={"available": False, "r_ff_pct": None, "r_ff_yi": None},
        E_core=0.10,  # < 0.15 触发否决阀！
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[40.0],
        direct_cap_active=False,
        named_anchor_age_days=60,
    )
    assert dl_veto["evidence_tier"] == "CONFLICT"
    assert dl_veto["retail_churn_veto"] is True

    # 2. <5% 新通道三阶段分支：单只 ETF (588000 仅 1 家发行人) 绝不误触发；>=2 家不同发行人 + 低位波段共振才触发
    etf_map = {
        "588000": {"name": "华夏科创50ETF", "group": "KC50", "issuer": "华夏"},
        "588080": {"name": "易方达科创50ETF", "group": "KC50", "issuer": "易方达"},
    }
    pit_low = {"588000": {"w_prior": 0.005}, "588080": {"w_prior": 0.02}}
    row_single = [
        {
            "code": "588000", "flow_status": "ok", "_D_yi": 10.0, "_F_yi": 12.0,
            "_S_prev_yi": 200.0, "_a_t": 1.0, "_is_split": False, "_nav_eff": 1.2,
            "_exact_index": "000688", "amount": 30e8, "_amt_est": 0, "group_id": "KC50",
        }
    ]
    cands_single = detect_new_channel_candidates(
        day_rows=row_single, pit_info=pit_low, etf_map=etf_map, active_official_events=[],
        core_F_yi=100.0, core_cum5_yi=200.0, core_sync_buy=8, T_s=50.0, hs300_pos60_prev=25.0, clean_q_by_idx={},
    )
    assert cands_single == []

    row_two_issuers = row_single + [
        {
            "code": "588080", "flow_status": "ok", "_D_yi": 5.0, "_F_yi": 6.0,
            "_S_prev_yi": 100.0, "_a_t": 1.0, "_is_split": False, "_nav_eff": 1.2,
            "_exact_index": "000688", "amount": 15e8, "_amt_est": 0, "group_id": "KC50",
        }
    ]
    cands_two = detect_new_channel_candidates(
        day_rows=row_two_issuers, pit_info=pit_low, etf_map=etf_map, active_official_events=[],
        core_F_yi=100.0, core_cum5_yi=200.0, core_sync_buy=8, T_s=50.0, hs300_pos60_prev=25.0, clean_q_by_idx={},
    )
    assert len(cands_two) == 1 and cands_two[0]["issuer_count"] == 2

    # 3. 联接基金多份额（A/C 类）security[].stock 去重 + 基金投资金额解析
    deduped = dedup_feeder_notices_by_security(
        [
            {"art_code": "A1", "report_date": "2025-12-31", "stocks": ["000051", "007339"], "notice_content": "基金投资 12,345,678.90 元"},
            {"art_code": "A2", "report_date": "2025-12-31", "stocks": ["007339", "000051"], "notice_content": "基金投资 12,345,678.90 元"},
        ]
    )
    assert len(deduped) == 1 and deduped[0]["fund_investment_yuan"] == pytest.approx(12345678.90)


# =========================================================================
# 阶段 3：B1 / B4 / B5 / B6 / B7 / B8 / B9 / app.py / 池外雷达 / 完整 A_prev & 非 VERIFIED 重置 streak
# =========================================================================
def test_phase3_b1_benchmark_all_fail_and_beijing_staleness_and_b4_409_and_b5_lease(tmp_path: Path) -> None:
    db = Database(tmp_path / "p3.db")
    svc = SyncService(db)

    # B1: 全部基准拉取失败必须入 sync_runs(status='error')，绝不返回 skipped("已是最新")
    with patch("src.sync_service.fetch_benchmark_daily", side_effect=RuntimeError("network down")):
        res = svc.run_smart_sync(trigger="manual", force=False)
    assert res["status"] == "error"
    runs = db.get_recent_sync_runs(limit=1)
    assert runs and runs[0]["status"] == "error"

    # B1: 北京时间 + 工作日陈旧预警（最新日志距今 >= 3 个工作日 -> DATA_STALE_WARNING）
    db.publish_analysis_results(
        derived_rows=[],
        daily_logs=[
            {
                "trade_date": "2026-11-16",
                "data_stage": "VERIFIED",
                "sh_shares_ready": True,
                "sz_shares_ready": True,
                "verdict_code": "QUIET",
                "verdict_label": "未见显著可识别信号",
                "nt_confidence": 20.0,
                "lamps": [],
                "group_flows": [],
                "top_movers": [],
                "scale": {},
                "meta": {},
            }
        ],
    )
    health_stale = svc.evaluate_system_health(now=datetime(2026, 11, 20, 21, 0))
    assert health_stale["status"] == "warning"
    assert any(i["code"] == "DATA_STALE_WARNING" for i in health_stale["issues"])

    # B4: 同步/重算占用锁时修改标尺类设置 -> 返回 HTTP 409 Conflict 且不写入半截设置
    client = TestClient(create_app(db, svc))
    old_bs = db.get_settings()["scale_bs_pct"]
    with patch.object(svc, "is_busy", return_value=True):
        r409 = client.put("/api/settings", json={"scale_bs_pct": 0.70})
    assert r409.status_code == 409
    assert db.get_settings()["scale_bs_pct"] == old_bs

    # B5: publish_analysis_results 事务内校验租约归属（租约被他人抢占时拒绝覆盖发布）
    assert db.acquire_sync_lease("owner-A", ttl_seconds=300) is True
    with pytest.raises(RuntimeError, match="租约"):
        db.publish_analysis_results(derived_rows=[], daily_logs=[], lease_owner_id="owner-B")
    db.release_sync_lease("owner-A")


def test_phase3_b6_b7_b8_b9_market_tail_and_app_probe_and_radar() -> None:
    # B6: 600 行截断修复（请求 1250 日时新浪 JSON 仅返回 600 行不得直接提前返回，必须回落全历史接口拿到 1250 行）
    import pandas as pd

    dates_600 = [d.strftime("%Y-%m-%d") for d in pd.date_range("2024-06-01", periods=600, freq="B")]
    fake_sina_json = [{"day": d, "close": "3505.0", "volume": "1000000"} for d in dates_600]
    fake_1250 = pd.DataFrame(
        {
            "date": pd.date_range("2021-01-01", periods=1250, freq="B"),
            "open": 3500.0, "high": 3510.0, "low": 3490.0, "close": 3505.0, "volume": 1e9,
        }
    )
    with (
        patch("src.fetchers.market.request_with_fallback", return_value=MagicMock(json=lambda: fake_sina_json)),
        patch("akshare.index_zh_daily_sina", return_value=fake_1250),
    ):
        bm_rows = fetch_benchmark_daily("000300", "沪深300", "SH", days=1250)
    assert len(bm_rows) == 1250

    # B7: _fetch_etf_nav_lsjz 分页拉全请求窗口（多页拼接）
    p1 = {"Data": {"LSJZList": [{"FSRQ": "2026-11-27", "DWJZ": "4.0", "LJJZ": "4.0", "JZZZL": "0.5", "FHSP": ""}] * 100}, "TotalCount": 150}
    p2 = {"Data": {"LSJZList": [{"FSRQ": "2026-06-01", "DWJZ": "3.8", "LJJZ": "3.8", "JZZZL": "-0.2", "FHSP": ""}] * 50}, "TotalCount": 150}
    with patch("src.fetchers.market.request_with_fallback", side_effect=[MagicMock(json=lambda: p1), MagicMock(json=lambda: p2)]):
        nav_rows = _fetch_etf_nav_lsjz("510300", start_date="2026-01-01")
    assert len(nav_rows) >= 2  # 两页均已抓取

    # B8: _parse_tail_metrics_from_klines 去重时间戳并要求 1500 与完整 6 根尾盘 bar (1435..1500)
    # 腾讯 m5 K 线格式: [YYYYMMDDHHMM, open, close, high, low, vol_lots]
    base_bars = []
    cur_dt = datetime(2026, 11, 27, 9, 35)
    for _ in range(24):
        base_bars.append([cur_dt.strftime("%Y%m%d%H%M"), "4.0", "4.0", "4.01", "3.99", "10000"])
        cur_dt += timedelta(minutes=5)
    cur_dt = datetime(2026, 11, 27, 13, 5)
    for _ in range(24):
        base_bars.append([cur_dt.strftime("%Y%m%d%H%M"), "4.0", "4.0", "4.01", "3.99", "10000"])
        cur_dt += timedelta(minutes=5)
    # 完整 48 根 -> 通过，尾盘 6 根占比 6/48 = 0.125
    parsed_ok = _parse_tail_metrics_from_klines("510300", base_bars)
    assert len(parsed_ok) == 1
    assert parsed_ok[0]["tail_share"] == pytest.approx(6.0 / 48.0, abs=1e-4)
    # 同一天重复推送 1500 柱 -> 去重后成交额与占比不得翻倍
    parsed_dedup = _parse_tail_metrics_from_klines("510300", base_bars + [base_bars[-1], base_bars[-1]])
    assert len(parsed_dedup) == 1
    assert parsed_dedup[0]["tail_amount"] == parsed_ok[0]["tail_amount"]
    assert parsed_dedup[0]["tail_share"] == parsed_ok[0]["tail_share"]
    # 删掉 1500 但用重复 1455 凑满 49 根 -> 去重后缺 1500 必须被拒
    dup_no_1500 = [b for b in base_bars if not b[0].endswith("1500")] + [base_bars[-2], base_bars[-2]]
    assert _parse_tail_metrics_from_klines("510300", dup_no_1500) == []
    # 缺尾盘中间一根 1445（即使 1500 存在且满 47 根）-> 必须被拒
    missing_1445 = [b for b in base_bars if not b[0].endswith("1445")]
    assert _parse_tail_metrics_from_klines("510300", missing_1445) == []

    # B9: 腾讯抓取源源码不得包含 qfqday 回退
    market_src = Path("src/fetchers/market.py").read_text(encoding="utf-8")
    assert "qfqday" not in market_src

    # app.py 探活严格校验 GJDJK 专属标识
    mock_other = MagicMock(status_code=200, json=lambda: {"app_id": "OTHER_SERVICE"})
    mock_ok = MagicMock(status_code=200, json=lambda: {"app_id": "GJDJK"})
    with patch("app.requests.Session.get", return_value=mock_other):
        assert gjdjk_app._is_already_running(18688) is False
    with patch("app.requests.Session.get", return_value=mock_ok):
        assert gjdjk_app._is_already_running(18688) is True

    # 池外宽基雷达：全市场份额回包零额外请求旁路采集 -> 剔除行业/债/QDII/货币/已有跟踪标的/极端拆合份跳变
    from src.fetchers.shares import fetch_sse_shares_for_date

    assert is_broad_base_etf_name("沪深300增强ETF") is True
    assert is_broad_base_etf_name("中证半导体ETF") is False
    assert is_broad_base_etf_name("纳斯达克100ETF") is False
    assert is_broad_base_etf_name("黄金ETF") is False

    day1_payload = {
        "result": [
            {"SEC_CODE": "510300", "SEC_NAME": "沪深300ETF", "TOT_VOL": "1000000", "STAT_DATE": "2026-11-26"},
            {"SEC_CODE": "519999", "SEC_NAME": "某中证2000宽基ETF", "TOT_VOL": "200000", "STAT_DATE": "2026-11-26"},
            {"SEC_CODE": "519998", "SEC_NAME": "某A500拆分ETF", "TOT_VOL": "200000", "STAT_DATE": "2026-11-26"},
            {"SEC_CODE": "518888", "SEC_NAME": "黄金ETF", "TOT_VOL": "200000", "STAT_DATE": "2026-11-26"},
        ]
    }
    day2_payload = {
        "result": [
            {"SEC_CODE": "510300", "SEC_NAME": "沪深300ETF", "TOT_VOL": "1100000", "STAT_DATE": "2026-11-27"},
            {"SEC_CODE": "519999", "SEC_NAME": "某中证2000宽基ETF", "TOT_VOL": "250000", "STAT_DATE": "2026-11-27"},
            {"SEC_CODE": "519998", "SEC_NAME": "某A500拆分ETF", "TOT_VOL": "400000", "STAT_DATE": "2026-11-27"},
            {"SEC_CODE": "518888", "SEC_NAME": "黄金ETF", "TOT_VOL": "250000", "STAT_DATE": "2026-11-27"},
        ]
    }
    radar_sink: list[dict] = []
    with patch(
        "src.fetchers.shares.request_with_fallback",
        side_effect=[MagicMock(json=lambda: day1_payload), MagicMock(json=lambda: day2_payload)],
    ):
        r1 = fetch_sse_shares_for_date("2026-11-26", {"510300"}, radar_sink=radar_sink, radar_exclude_codes={"510300"})
        r2 = fetch_sse_shares_for_date("2026-11-27", {"510300"}, radar_sink=radar_sink, radar_exclude_codes={"510300"})
    assert len(r1) == 1 and len(r2) == 1
    # 510300(已在池内)与518888(黄金非宽基)均不得进入旁路
    assert {row["code"] for row in radar_sink} == {"519999", "519998"}
    # 提取大额宽基异动：519999 (+5亿份/+25%) 入选，519998 (+100%疑似1拆2) 被拆合份守卫剔除
    movers = extract_out_of_pool_broad_base_movers(radar_sink)
    assert [m["code"] for m in movers] == ["519999"]
    assert movers[0]["event_type"] == "OUT_OF_POOL_RADAR"
    assert movers[0]["payload"]["share_delta_yi"] == pytest.approx(5.0)


# =====================================================================
# 深度复核回归测试：覆盖本次独立审计发现并修复的 8 类真实缺陷
# =====================================================================
def test_review_jjgg_no_q2_q4_pit_leakage_on_periodic_reports(tmp_path):
    """
    回归测试（Bug 1）：
      1) JJGG 中 Q2 季报（7月披露）与 Q4 季报（次年1月披露）不得覆盖半年报（8月）与年报（次年3月）的 published_at；
      2) 仅 valid periodic (semiannual/annual) 披露日返回在 exact_pub_dates 中，季报与半年/年报用独立 ev_id 分开存储；
      3) “停牌股票估值/恢复大额申购”公告不得误入 HALT_SPLIT；
      4) _apply_jjgg_exact_pub_dates 严禁写入早于法定最早窗口的披露日。
    """
    from src.fetchers.holdings_ann import (
        extract_pub_dates_by_kind,
        fetch_etf_jjgg_metadata_one,
        is_valid_periodic_pub_date,
    )
    from src.sync_service import SyncService

    assert is_valid_periodic_pub_date("2024-06-30", "2024-07-19") is False
    assert is_valid_periodic_pub_date("2024-06-30", "2024-08-30") is True
    assert is_valid_periodic_pub_date("2024-12-31", "2025-01-22") is False
    assert is_valid_periodic_pub_date("2024-12-31", "2025-03-31") is True

    jjgg_type3_page1 = {
        "Data": [
            {"ID": "ART_Q2", "TITLE": "华泰柏瑞沪深300ETF2024年第2季度报告", "PUBLISHDATEDesc": "2024-07-19"},
            {"ID": "ART_H1", "TITLE": "华泰柏瑞沪深300ETF2024年中期报告", "PUBLISHDATEDesc": "2024-08-30"},
            {"ID": "ART_Q4", "TITLE": "华泰柏瑞沪深300ETF2024年第4季度报告", "PUBLISHDATEDesc": "2025-01-22"},
            {"ID": "ART_FY", "TITLE": "华泰柏瑞沪深300ETF2024年年度报告", "PUBLISHDATEDesc": "2025-03-29"},
        ]
    }
    jjgg_all_page1 = {
        "Data": [
            {"ID": "ART_VAL", "TITLE": "关于旗下基金持有的停牌股票估值方法调整的公告", "PUBLISHDATEDesc": "2024-05-10"},
            {"ID": "ART_HALT", "TITLE": "关于华泰柏瑞沪深300ETF停牌及份额合并的提示性公告", "PUBLISHDATEDesc": "2024-05-15"},
        ]
    }

    def fake_req(method, url, params=None, **kwargs):
        if params and str(params.get("type")) == "3":
            return MagicMock(json=lambda: jjgg_type3_page1)
        return MagicMock(json=lambda: jjgg_all_page1)

    with (
        patch("src.fetchers.holdings_ann.request_with_fallback", side_effect=fake_req),
        patch("src.fetchers.holdings_ann.fetch_np_cnotice_detail", return_value={}),
    ):
        periodic_pub, events = fetch_etf_jjgg_metadata_one("510300", resolve_cnotice=False)

    assert periodic_pub == {"2024-06-30": "2024-08-30", "2024-12-31": "2025-03-29"}
    rep_ev_ids = {e["event_id"] for e in events if e["event_type"] == "REPORT_PUB"}
    assert "jjgg_pub:510300:2024-06-30:quarter" in rep_ev_ids
    assert "jjgg_pub:510300:2024-06-30:semiannual" in rep_ev_ids
    assert "jjgg_pub:510300:2024-12-31:quarter" in rep_ev_ids
    assert "jjgg_pub:510300:2024-12-31:annual" in rep_ev_ids

    halt_events = [e for e in events if e["event_type"] == "HALT_SPLIT"]
    assert len(halt_events) == 1
    assert "份额合并" in halt_events[0]["title"]

    per_map, q_map = extract_pub_dates_by_kind(events)
    assert per_map["510300"]["2024-06-30"] == "2024-08-30"
    assert q_map["510300"]["2024-06-30"] == "2024-07-19"
    assert per_map["510300"]["2024-12-31"] == "2025-03-29"
    assert q_map["510300"]["2024-12-31"] == "2025-01-22"

    # 测试数据库层面 _apply_jjgg_exact_pub_dates 拒收非法早泄日期
    db = Database(tmp_path / "pit_guard.db")
    db.replace_holdings_raw_snapshots([
        {
            "code": "510300",
            "report_date": "2024-06-30",
            "published_at": "2024-08-31",
            "holder_name": "中央汇金投资有限责任公司",
            "holder_type": "TIER_A",
            "hold_shares": 1e10,
            "hold_ratio": 0.5,
            "rank": 1,
            "is_national_team": 1,
            "entity_name": "中央汇金",
            "fetched_at": "2026-01-01",
        }
    ])
    svc = SyncService(db)
    n_bad = svc._apply_jjgg_exact_pub_dates({"510300": {"2024-06-30": "2024-07-19"}})
    assert n_bad == 0
    with db.connect() as conn:
        assert conn.execute("SELECT published_at FROM etf_holdings_raw WHERE code='510300'").fetchone()[0] == "2024-08-31"
    n_ok = svc._apply_jjgg_exact_pub_dates({"510300": {"2024-06-30": "2024-08-30"}})
    assert n_ok == 1
    with db.connect() as conn:
        assert conn.execute("SELECT published_at FROM etf_holdings_raw WHERE code='510300'").fetchone()[0] == "2024-08-30"


def test_review_radar_sink_end_to_end_sync_and_api_dashboard(tmp_path):
    """
    回归测试（Bug 2）：
      端到端验证 SyncService.run_sync -> shares.fetch_sse_shares_for_dates(radar_sink=list) ->
      extract_out_of_pool_broad_base_movers -> etf_aux_events -> GET /api/dashboard
      完整链路无类型崩溃、剔除行业主题（如创业板算力ETF）、且前端字段 delta_shares_yi/rel_pct 非空。
    """
    from src.fetchers.shares import is_broad_base_etf_name

    assert is_broad_base_etf_name("创业板算力ETF华夏") is False
    assert is_broad_base_etf_name("中证A500ETF") is True

    db = Database(tmp_path / "radar_e2e.db")

    def fake_bm(code, name, market, days=1250):
        if code != "000300":
            return []
        return [
            {"code": "000300", "name": "沪深300", "trade_date": "2026-11-26", "close": 4000, "pct_chg": 0.0, "amount": 1e11},
            {"code": "000300", "name": "沪深300", "trade_date": "2026-11-27", "close": 4010, "pct_chg": 0.25, "amount": 1e11},
        ]

    def fake_sse_batch(dates, codes, *, radar_sink=None, radar_exclude_codes=None, **kwargs):
        assert isinstance(radar_sink, list), f"radar_sink must be list, got {type(radar_sink)}"
        for td in dates:
            if td == "2026-11-26":
                radar_sink.append({"trade_date": td, "code": "519999", "name": "中证A500增强ETF", "total_shares": 10e8, "exchange": "SH"})
                radar_sink.append({"trade_date": td, "code": "512050", "name": "中证A500ETF", "total_shares": 10e8, "exchange": "SH"})
                radar_sink.append({"trade_date": td, "code": "158041", "name": "创业板算力ETF华夏", "total_shares": 10e8, "exchange": "SZ"})
            elif td == "2026-11-27":
                radar_sink.append({"trade_date": td, "code": "519999", "name": "中证A500增强ETF", "total_shares": 12.5e8, "exchange": "SH"})
                radar_sink.append({"trade_date": td, "code": "512050", "name": "中证A500ETF", "total_shares": 12.5e8, "exchange": "SH"})
                radar_sink.append({"trade_date": td, "code": "158041", "name": "创业板算力ETF华夏", "total_shares": 12.5e8, "exchange": "SZ"})
        return []

    svc = SyncService(db)
    with (
        patch("src.sync_service.fetch_benchmark_daily", side_effect=fake_bm),
        patch("src.sync_service.fetch_all_etf_daily", return_value=[]),
        patch("src.sync_service.fetch_all_etf_nav", return_value=[]),
        patch("src.sync_service.fetch_all_tail_metrics", return_value=[]),
        patch("src.sync_service.fetch_sse_shares_for_dates", side_effect=fake_sse_batch),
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
        res = svc.run_smart_sync(trigger="manual", force=True)
    assert res["status"] == "ok"

    radar_rows = db.get_aux_events(event_type="OUT_OF_POOL_RADAR", limit=10)
    assert len(radar_rows) == 1
    assert radar_rows[0]["code"] == "519999"

    app = create_app(db, svc)
    client = TestClient(app)
    resp = client.get("/api/dashboard")
    assert resp.status_code == 200
    radar_obj = resp.json().get("out_of_pool_radar") or {}
    radar_api = radar_obj.get("items") or []
    assert len(radar_api) == 1
    assert radar_api[0]["code"] == "519999"
    assert radar_api[0]["delta_shares_yi"] == pytest.approx(2.5, abs=0.01)
    assert radar_api[0]["rel_pct"] == pytest.approx(25.0, abs=0.1)


def test_review_strict_zero_lookahead_split_halt_prefix_causality(tmp_path):
    """
    回归测试（Bug 3）：
      验证 analyzer 严禁窥视未来 d+1/d+2 的 split_adjusted 标志来事后豁免当日停牌；
      - 无因果 JJGG HALT_SPLIT 公告时，当日缺失核心 ETF 无论在前缀库还是完整库均严格判为 SHARES_PARTIAL（前缀==全量）；
      - 存在因果 JJGG HALT_SPLIT 公告（event_date <= d）时，前缀库与完整库一致因果豁免并判为 VERIFIED。
    """
    cfg = load_watchlist()
    core_codes = sorted(e["code"] for e in cfg["etfs"] if e.get("huijin_core"))
    halt_code = core_codes[0]
    days = ["2024-05-06", "2024-05-07", "2024-05-08", "2024-05-09"]

    def build_and_run(p: Path, *, include_future_day: bool, include_jjgg_halt: bool) -> dict[str, dict[str, Any]]:
        d = Database(p)
        use_days = days if include_future_day else days[:3]
        d.upsert_benchmark_rows([
            {"code": "000300", "name": "沪深300", "trade_date": td, "close": 3600, "pct_chg": 0.1, "amount": 1e11}
            for td in use_days
        ])
        daily_rows = []
        for td in use_days:
            for c in core_codes:
                if td == "2024-05-08" and c == halt_code:
                    continue  # 停牌日缺失份额与行情
                is_split_resume = (td == "2024-05-09" and c == halt_code)
                daily_rows.append({
                    "code": c,
                    "trade_date": td,
                    "open": 4.0 if not is_split_resume else 8.0,
                    "high": 4.02 if not is_split_resume else 8.04,
                    "low": 3.98 if not is_split_resume else 7.96,
                    "close": 4.0 if not is_split_resume else 8.0,
                    "nav": 4.0 if not is_split_resume else 8.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.0,
                    "pct_chg": 0.0,
                    "volume": 1e7,
                    "amount": 4e7,
                    "total_shares": 1e10 if not is_split_resume else 5e9,
                    "share_source": "sse",
                })
        d.upsert_etf_daily_rows(daily_rows)
        if include_jjgg_halt:
            d.upsert_aux_events([{
                "event_id": f"jjgg_halt:{halt_code}:2024-05-06",
                "code": halt_code,
                "event_type": "HALT_SPLIT",
                "event_date": "2024-05-06",
                "report_date": None,
                "title": "关于基金份额合并及停牌的提示性公告",
                "source": "eastmoney_jjgg",
                "payload": {},
                "fetched_at": "2026-01-01",
            }])
        NationalTeamAnalyzer(d).recompute_all()
        return {r["trade_date"]: r for r in d.get_daily_logs(limit=20)}

    # 情形 1：无 JJGG 公告，有未来复牌拆合份日 -> 严禁未来前视，前缀与全量必须严格一致为 SHARES_PARTIAL
    r_pref = build_and_run(tmp_path / "pref_no_jjgg.db", include_future_day=False, include_jjgg_halt=False)
    r_full = build_and_run(tmp_path / "full_no_jjgg.db", include_future_day=True, include_jjgg_halt=False)
    assert r_pref["2024-05-08"]["data_stage"] == "SHARES_PARTIAL"
    assert r_full["2024-05-08"]["data_stage"] == "SHARES_PARTIAL"

    # 情形 2：有因果 JJGG HALT_SPLIT（2024-05-06 发布）-> 前缀与全量一致豁免并判 VERIFIED
    r_pref2 = build_and_run(tmp_path / "pref_jjgg.db", include_future_day=False, include_jjgg_halt=True)
    r_full2 = build_and_run(tmp_path / "full_jjgg.db", include_future_day=True, include_jjgg_halt=True)
    assert r_pref2["2024-05-08"]["data_stage"] == "VERIFIED"
    assert r_full2["2024-05-08"]["data_stage"] == "VERIFIED"


def test_review_layer2_rff_freefloat_cny_window_prelim_clocks_and_scrapers(tmp_path):
    """
    回归测试（Bug 4 / 5 / 6 / 7 / 8）：
      1) compute_untruncated_control_residual 与 evaluate_direction_layer 按自由流通盘口径计算 r_ff_pct，
         消除高持仓比例救市日（p=0.75, D/S=+4%, q=+8%）的符号反转假 CONFLICT，同时保留真散户狂热（p=0.70, D/S=+1%, q=+15%）CONFLICT；
      2) resolve_active_official_events 正确跨越春节长假（2024-02-06 -> 2024-02-19/20 仍活跃，2024-02-21 过期，09-13 -> 09-30 稀疏断档被拦截）；
      3) MARKET_PRELIM 日双时钟（named_anchor_age_days / struct_anchor_age_days）不再为空；
      4) CSRC/CRHC 抓取器遇到无法解析日期条目时严格跳过，绝不伪造 datetime.now()；
      5) requirements-lock.txt 不含 UTF-8 BOM。
    """
    from src.fetchers.holdings_ann import fetch_crhc_events, fetch_csrc_events

    # 1a. 高持仓救市日：p=0.75, S=250亿份*4元=1000亿, D=+10亿份(+40亿, D/S=+4%), q=+8% -> 自由流通盘预期=+20亿 -> R_ff=+20亿 (+2.0%)，与买盘同向，绝不报 CONFLICT
    row_rescue = {
        "code": "510300",
        "flow_status": "ok",
        "_D_yi": 10.0,
        "_F_yi": 40.0,
        "_S_prev_yi": 250.0,
        "_nav_eff": 4.0,
        "_exact_index": "000300",
    }
    inv_rescue = {"510300": {"w_prior": 0.75, "_p_prev_for_ctl": 0.75, "_center_dF_raw": 30.0}}
    res_rescue = compute_untruncated_control_residual(
        day_rows=[row_rescue],
        inv_map=inv_rescue,
        q_by_idx={"000300": (0.08, 2, False)},
        style_base_by_style={},
    )
    assert res_rescue["available"] is True
    assert res_rescue["r_ff_yi"] == pytest.approx(20.0, abs=0.2)
    assert res_rescue["r_ff_pct"] == pytest.approx(2.0, abs=0.05)
    l2_rescue = evaluate_direction_layer(
        trade_date="2025-04-07",
        data_stage="VERIFIED",
        verdict_code="STRONG_BUY",
        F_center_raw=30.0,
        F_min_raw=20.0,
        F_max_raw=40.0,
        T_m=10.0,
        T_s=25.0,
        core_rows=[row_rescue],
        inv_map=inv_rescue,
        r_ff_info=res_rescue,
        E_core=0.60,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[30.0],
        direct_cap_active=False,
        named_anchor_age_days=90,
        hs300_pos60_prev=10.0,
        hs300_pct=-3.0,
    )
    assert l2_rescue["conflict_reasons"] == []
    assert l2_rescue["evidence_tier"] == "HIGH_EVIDENCE_CORE"

    # 1b. 散户狂热反号日：p=0.70, S=250亿份*4元=1000亿, D=+2.5亿份(+10亿, D/S=+1%), q=+15% -> 自由流通盘预期=+45亿 -> R_ff=-35亿 (-3.5%)，符号冲突
    row_frenzy = {
        "code": "510300",
        "flow_status": "ok",
        "_D_yi": 2.5,
        "_F_yi": 10.0,
        "_S_prev_yi": 250.0,
        "_nav_eff": 4.0,
        "_exact_index": "000300",
    }
    inv_frenzy = {"510300": {"w_prior": 0.70, "_p_prev_for_ctl": 0.70, "_center_dF_raw": 8.0}}
    res_frenzy = compute_untruncated_control_residual(
        day_rows=[row_frenzy],
        inv_map=inv_frenzy,
        q_by_idx={"000300": (0.15, 2, False)},
        style_base_by_style={},
    )
    assert res_frenzy["r_ff_yi"] < -30.0
    assert res_frenzy["r_ff_pct"] < -3.0
    l2_frenzy = evaluate_direction_layer(
        trade_date="2024-10-08",
        data_stage="VERIFIED",
        verdict_code="MODERATE_BUY",
        F_center_raw=8.0,
        F_min_raw=5.0,
        F_max_raw=12.0,
        T_m=5.0,
        T_s=15.0,
        core_rows=[row_frenzy],
        inv_map=inv_frenzy,
        r_ff_info=res_frenzy,
        E_core=0.35,
        active_official_events=[],
        new_channel_candidates=[],
        rolling_history=[8.0],
        direct_cap_active=False,
        named_anchor_age_days=90,
        hs300_pos60_prev=98.0,
        hs300_pct=5.9,
    )
    assert len(l2_frenzy["conflict_reasons"]) >= 1
    assert l2_frenzy["evidence_tier"] == "CONFLICT"

    # 2. 跨春节 5 个交易日窗口（2024-02-06 -> 2024-02-19/20 活跃，02-21 失效；稀疏日历 09-13 -> 09-30 相隔 17 自然日拦截）
    cny_dates = ["2024-02-05", "2024-02-06", "2024-02-07", "2024-02-08", "2024-02-19", "2024-02-20", "2024-02-21"]
    cny_idx = {d: i for i, d in enumerate(cny_dates)}
    ev_seed = [{
        "ann_id": "seed_20240206",
        "publish_date": "2024-02-06",
        "matched_keyword": "中央汇金",
        "asset_scope": "ETF",
        "action": "增持",
        "stage": "已执行",
        "target_indices": ["000300"],
        "is_executed_etf": True,
    }]
    assert len(resolve_active_official_events("2024-02-19", cny_dates, cny_idx, ev_seed, window_trading_days=5)) == 1
    assert len(resolve_active_official_events("2024-02-20", cny_dates, cny_idx, ev_seed, window_trading_days=5)) == 1
    assert len(resolve_active_official_events("2024-02-21", cny_dates, cny_idx, ev_seed, window_trading_days=5)) == 0
    sparse_dates = ["2024-09-13", "2024-09-24", "2024-09-30"]
    sparse_idx = {d: i for i, d in enumerate(sparse_dates)}
    ev_0913 = [{"ann_id": "seed_0913", "publish_date": "2024-09-13", "is_executed_etf": True, "action": "增持"}]
    assert len(resolve_active_official_events("2024-09-30", sparse_dates, sparse_idx, ev_0913, window_trading_days=5)) == 0

    # 3. MARKET_PRELIM 日双时钟必须填充（不再依赖 has_flow_rows）
    db = Database(tmp_path / "prelim_clocks.db")
    db.upsert_benchmark_rows([
        {"code": "000300", "name": "沪深300", "trade_date": "2025-05-06", "close": 3810, "pct_chg": 0.2, "amount": 1e11},
        {"code": "000300", "name": "沪深300", "trade_date": "2025-05-07", "close": 3820, "pct_chg": 0.26, "amount": 1e11},
    ])
    db.replace_holdings_raw_snapshots([{
        "code": "510300",
        "report_date": "2024-12-31",
        "published_at": "2025-03-31",
        "holder_name": "中央汇金投资有限责任公司",
        "holder_type": "TIER_A",
        "hold_shares": 1e10,
        "hold_ratio": 0.5,
        "rank": 1,
        "is_national_team": 1,
        "entity_name": "中央汇金",
        "fetched_at": "2026-01-01",
    }])
    db.upsert_holder_structure([{
        "code": "510300",
        "report_date": "2024-12-31",
        "published_at": "2025-03-31",
        "inst_ratio": 0.70,
        "indiv_ratio": 0.30,
        "internal_ratio": 0.0,
        "total_shares_yi": 200.0,
        "reconciled_ok": 1,
        "fetched_at": "2026-01-01",
    }])
    # 2025-05-06 有完整基准，2025-05-07 仅写行情不写份额（>=5 只 ETF 满足最小日门槛） -> 必然是 MARKET_PRELIM
    five_codes = ["510300", "510310", "510330", "159919", "510050"]
    prelim_etf_rows = []
    for c in five_codes:
        prelim_etf_rows.append({
            "code": c, "trade_date": "2025-05-06", "open": 4.0, "high": 4.02, "low": 3.98, "close": 4.0, "nav": 4.0,
            "pct_chg": 0.0, "volume": 1e7, "amount": 4e7, "total_shares": 1e10, "share_source": "sse",
        })
        prelim_etf_rows.append({
            "code": c, "trade_date": "2025-05-07", "open": 4.0, "high": 4.05, "low": 3.98, "close": 4.02, "nav": 4.02,
            "pct_chg": 0.5, "volume": 1e7, "amount": 4e7, "total_shares": None, "share_source": "",
        })
    db.upsert_etf_daily_rows(prelim_etf_rows)
    NationalTeamAnalyzer(db).recompute_all()
    logs = {r["trade_date"]: r for r in db.get_daily_logs(limit=20)}
    assert logs["2025-05-07"]["data_stage"] == "MARKET_PRELIM"
    meta_p = json.loads(logs["2025-05-07"].get("meta_json") or "{}") if isinstance(logs["2025-05-07"].get("meta_json"), str) else (logs["2025-05-07"].get("meta") or {})
    assert meta_p.get("named_anchor_age_days") is not None
    assert meta_p.get("struct_anchor_age_days") is not None

    # 4. CSRC / CRHC 抓取器遇到无日期链接时不得伪造今日日期
    fake_html_no_date = '<html><body><a href="/csrc/c100028/nodate.shtml">证监会支持中央汇金增持ETF</a></body></html>'
    mock_resp = MagicMock(content=fake_html_no_date.encode("utf-8"), text=fake_html_no_date)
    with patch("src.fetchers.holdings_ann.request_with_fallback", return_value=mock_resp):
        assert fetch_csrc_events() == []
        assert fetch_crhc_events() == []

    # 5. requirements-lock.txt 不含 UTF-8 BOM
    raw_lock = Path("requirements-lock.txt").read_bytes()
    assert not raw_lock.startswith(b"\xef\xbb\xbf")


# =====================================================================
# 二轮收口回归测试：覆盖 (a) HALT_SPLIT 停牌证券估值调整过滤、(b) server.py 细节修复、(c) 季报与联接解析增强
# =====================================================================
def test_round2_a_halt_split_excludes_valuation_adjustment_notices() -> None:
    """回归测试 (a)：HALT_SPLIT 严禁纳入「持有停牌证券估值调整」「估值方法」「停牌股票」等非本基金停牌公告."""
    from src.fetchers.holdings_ann import fetch_etf_jjgg_metadata_one

    jjgg_type3 = {"Data": []}
    jjgg_type0 = {
        "Data": [
            {"ID": "V1", "TITLE": "华泰柏瑞基金管理有限公司关于旗下基金持有停牌证券估值调整的提示性公告", "PUBLISHDATEDesc": "2025-06-04"},
            {"ID": "V2", "TITLE": "华泰柏瑞基金管理有限公司关于旗下基金持有停牌证券估值调整的提示性公告20260630", "PUBLISHDATEDesc": "2026-07-01"},
            {"ID": "V3", "TITLE": "关于旗下基金持有停牌股票的估值调整公告", "PUBLISHDATEDesc": "2025-09-05"},
            {"ID": "V4", "TITLE": "关于调整旗下基金持有的停牌证券估值方法的公告", "PUBLISHDATEDesc": "2025-12-25"},
            {"ID": "V5", "TITLE": "关于旗下基金持有停牌品种估值调整的提示性公告", "PUBLISHDATEDesc": "2026-01-26"},
            {"ID": "V6", "TITLE": "关于对旗下基金持有的停牌个股调整估值的提示性公告", "PUBLISHDATEDesc": "2026-02-10"},
            {"ID": "OK1", "TITLE": "易方达创业板交易型开放式指数证券投资基金持有人大会计票日停牌的提示性公告", "PUBLISHDATEDesc": "2021-02-08"},
            {"ID": "OK2", "TITLE": "关于华泰柏瑞沪深300ETF实施基金份额合并业务并停牌的公告", "PUBLISHDATEDesc": "2024-09-13"},
        ]
    }

    def fake_req(method: str, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
        if params and str(params.get("type")) == "3":
            return MagicMock(json=lambda: jjgg_type3)
        return MagicMock(json=lambda: jjgg_type0)

    with (
        patch("src.fetchers.holdings_ann.request_with_fallback", side_effect=fake_req),
        patch("src.fetchers.holdings_ann.fetch_np_cnotice_detail", return_value={}),
    ):
        _, events = fetch_etf_jjgg_metadata_one("510300", resolve_cnotice=False)

    halt_ids = sorted(e["event_id"] for e in events if e["event_type"] == "HALT_SPLIT")
    assert halt_ids == ["jjgg_halt:510300:OK1", "jjgg_halt:510300:OK2"]


def test_round2_b_server_gross_flows_same_period_and_settings_race_rollback(tmp_path: Path) -> None:
    """
    回归测试 (b)：
      1) /api/holdings 的 gross_flows_summary['covered_etfs'] 必须等于同报告期 len(gf_same_period)；
      2) PUT /api/settings 在 is_busy() 与 recompute_with_lock() 竞态窗口（mock busy / 真线程锁 / 真跨进程租约）下，
         必须保持原子不写入/完整回滚并返回 HTTP 409 Conflict；重算抛错时亦须回滚标尺设置并释放锁。
    """
    db = Database(tmp_path / "r2_server.db")
    # 1. 构造跨报告期的 etf_gross_flows（510300 最新为 2026-09-30，510310 停留在 2026-06-30）
    db.upsert_gross_flows(
        [
            {
                "code": "510300",
                "report_date": "2026-09-30",
                "period_creation_yi": 100.0,
                "period_redemption_yi": 80.0,
                "end_shares_yi": 900.0,
                "end_nav_yi": 3600.0,
                "nav_chg_pct": 2.5,
                "offset_ratio": 0.8,
                "reconciled_ok": 1,
                "published_at": "2026-10-27",
                "source": "eastmoney_gmbd",
            },
            {
                "code": "510310",
                "report_date": "2026-06-30",
                "period_creation_yi": 50.0,
                "period_redemption_yi": 40.0,
                "end_shares_yi": 600.0,
                "end_nav_yi": 2400.0,
                "nav_chg_pct": 1.2,
                "offset_ratio": 0.8,
                "reconciled_ok": 1,
                "published_at": "2026-07-21",
                "source": "eastmoney_gmbd",
            },
        ]
    )
    # 写入 1 条日志确保 scale_mutated 会触发历史重算
    db.publish_analysis_results(
        derived_rows=[],
        daily_logs=[
            {
                "trade_date": "2026-11-27",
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
                "meta": {},
            }
        ],
    )

    svc = SyncService(db)
    client = TestClient(create_app(db, svc))

    h = client.get("/api/holdings").json()
    gfs = h["gross_flows_summary"]
    assert gfs["latest_period"] == "2026-09-30"
    assert gfs["covered_etfs"] == 1
    assert gfs["valid_kc_count"] == 1
    assert gfs["total_purchase_yi"] == pytest.approx(100.0)
    assert gfs["total_redemption_yi"] == pytest.approx(80.0)

    old_settings = db.get_settings()
    old_bs = old_settings["scale_bs_pct"]
    old_summary = old_settings["notify_daily_summary"]

    # 2a. 竞态情形 1：is_busy() 返回 False，但 recompute_with_lock() 返回 busy -> 必须 409 且零配置污染
    with (
        patch.object(svc, "is_busy", return_value=False),
        patch.object(svc, "recompute_with_lock", return_value={"status": "busy", "message": "并发同步占用锁"}),
    ):
        r_mock_busy = client.put("/api/settings", json={"scale_bs_pct": 0.70, "notify_daily_summary": not old_summary})
    assert r_mock_busy.status_code == 409
    assert db.get_settings()["scale_bs_pct"] == pytest.approx(old_bs)
    assert db.get_settings()["notify_daily_summary"] == old_summary

    # 2b. 竞态情形 2：真实进程内线程锁已被抢占（绕过 is_busy 检查模拟窗口）-> 409 且原值完整保留
    assert svc._lock.acquire(blocking=False) is True
    try:
        with patch.object(svc, "is_busy", return_value=False):
            r_lock_busy = client.put("/api/settings", json={"scale_bs_pct": 0.70})
        assert r_lock_busy.status_code == 409
        assert db.get_settings()["scale_bs_pct"] == pytest.approx(old_bs)
    finally:
        svc._lock.release()

    # 2c. 竞态情形 3：真实跨进程 SQLite 租约被他人持有（绕过 is_busy 检查）-> 409 且原值完整保留
    assert db.acquire_sync_lease("other-worker-proc", ttl_seconds=300) is True
    try:
        with patch.object(svc, "is_busy", return_value=False):
            r_lease_busy = client.put("/api/settings", json={"scale_bs_pct": 0.70})
        assert r_lease_busy.status_code == 409
        assert db.get_settings()["scale_bs_pct"] == pytest.approx(old_bs)
    finally:
        db.release_sync_lease("other-worker-proc")

    # 2d. 重算途中异常 -> 返回 500、自动回滚标尺设置并释放锁
    with patch.object(svc.analyzer, "recompute_all", side_effect=RuntimeError("boom")):
        r_err = client.put("/api/settings", json={"scale_bs_pct": 0.70})
    assert r_err.status_code == 500
    assert db.get_settings()["scale_bs_pct"] == pytest.approx(old_bs)
    assert svc.is_busy() is False

    # 2e. 真实双线程 TOCTOU 并发防踩踏测试：
    #   - 请求 1 将 scale_bs_pct 改为 0.70 并正在持锁重算；
    #   - 请求 2（持陈旧快照 0.65 且绕过 is_busy 检查模拟竞态）被拒 409 时，严禁把 DB 回滚覆盖成 0.65！
    #   - 请求 3（非标尺修改，携带完整旧表单 scale_bs_pct=0.65 但仅改动 notify_daily_summary）严禁覆盖并发新标尺 0.70！
    import threading

    entered = threading.Event()
    allow_done = threading.Event()
    orig_rec = svc.analyzer.recompute_all

    def slow_recompute(*args: Any, **kwargs: Any) -> int:
        entered.set()
        allow_done.wait(timeout=5.0)
        return orig_rec(*args, **kwargs)

    req1_out: dict[str, Any] = {}

    def _run_req1() -> None:
        with patch.object(svc.analyzer, "recompute_all", side_effect=slow_recompute):
            r1 = client.put("/api/settings", json={"scale_bs_pct": 0.70})
            req1_out["status"] = r1.status_code

    t1 = threading.Thread(target=_run_req1)
    t1.start()
    assert entered.wait(timeout=3.0)
    assert db.get_settings()["scale_bs_pct"] == pytest.approx(0.70)

    orig_get_settings = db.get_settings
    call_cnt = {"n": 0}

    def stale_first_get() -> dict[str, Any]:
        call_cnt["n"] += 1
        s = orig_get_settings()
        if call_cnt["n"] == 1:
            return {**s, "scale_bs_pct": old_bs}
        return s

    with (
        patch.object(svc, "is_busy", return_value=False),
        patch.object(db, "get_settings", side_effect=stale_first_get),
    ):
        r2_race = client.put("/api/settings", json={"scale_bs_pct": 0.60})
    assert r2_race.status_code == 409
    assert db.get_settings()["scale_bs_pct"] == pytest.approx(0.70), "Rejected 409 request must NOT clobber active writer!"

    # 非标尺整表单保存（模拟旧前端表单含旧 scale_bs_pct=0.65，但仅变更 notify_daily_summary）不得回写覆盖 0.70
    call_cnt["n"] = 0
    with patch.object(db, "get_settings", side_effect=stale_first_get):
        r3_nonscale = client.put("/api/settings", json={"scale_bs_pct": old_bs, "notify_daily_summary": not old_summary})
    assert r3_nonscale.status_code == 200
    assert db.get_settings()["scale_bs_pct"] == pytest.approx(0.70)
    assert db.get_settings()["notify_daily_summary"] == (not old_summary)

    allow_done.set()
    t1.join(timeout=5.0)
    assert req1_out.get("status") == 200
    assert db.get_settings()["scale_bs_pct"] == pytest.approx(0.70)

    # 3. 遗留 B_CANDIDATE 短标签规范化：即使库中存旧标签「北京诚旸投资(观察)」，/api/holdings 仍须输出精确标签
    db.replace_holdings_raw_snapshots(
        [
            {
                "code": "510300",
                "etf_name": "沪深300ETF",
                "report_date": "2025-12-31",
                "holder_rank": 10,
                "holder_name": "北京诚旸投资有限公司-诚旸灵活配置私募证券投资基金",
                "holder_type": "私募基金",
                "hold_shares": 1e8,
                "hold_ratio": 0.2,
                "entity_tier": "B_CANDIDATE",
                "entity_label": "北京诚旸投资(观察)",
                "published_at": "2026-03-31",
            }
        ]
    )
    h_cand = client.get("/api/holdings").json()
    assert h_cand["candidate_holders"][0]["entity_label"] == "北京诚旸投资（诚通旗下平台·私募产品资金权属待核）"
    e300 = next(x for x in h_cand["dual_anchor_etfs"] if x["code"] == "510300")
    assert e300["holders_candidate"][0]["entity_label"] == "北京诚旸投资（诚通旗下平台·私募产品资金权属待核）"


def test_round2_c_quarterly_parser_all_fund_house_layouts_and_feeders() -> None:
    """回归测试 (c)：覆盖 8 家基金公司真实季报排版（粘连0/无空格机1/华夏至/广发三行折行/2026联接识别）与基金投资解析."""
    from scripts.parse_quarterly_reports_pdf import parse_feeder_fund_investment_amount

    # 1. 华泰柏瑞 2024Q1：赎回 0 与期末份额粘连 '    032,603,316,059.00'
    txt_510300_24q1 = """
单一投资者持有基金份额比例达到或超过 20%的情况
者 序号 份额比例      期初            申购      赎回    持有份额    份额占比
类      达到或者      份额            份额      份额                    （%）
别      超过 20%
机  1  20240116-6,247,371,001.0026,355,945,058.00    032,603,316,059.00    58.93
构      20240331;
产品特有风险
"""
    r1 = parse_large_holders_from_text(txt_510300_24q1)
    assert len(r1) == 1 and r1[0]["parse_status"] == "OK"
    assert r1[0]["opening_shares"] == pytest.approx(6_247_371_001.0)
    assert r1[0]["purchase_shares"] == pytest.approx(26_355_945_058.0)
    assert r1[0]["redemption_shares"] == pytest.approx(0.0)
    assert r1[0]["closing_shares"] == pytest.approx(32_603_316_059.0)
    assert r1[0]["closing_ratio_pct"] == pytest.approx(58.93)

    # 2. 华泰柏瑞 2022Q2：无空格 '机1' + 折行小数
    txt_510300_22q2 = """
单一投资者持有基金份额比例达到或超过 20%的情况
者序 持有基金份额比例达到或者超过 20%的时间区间    期初    申 赎  持有份额  份额
类号                                              份额    购 回              占比
别                                                          份 份            （%）
                                                            额 额
机1 20220401-20220425;20220517-20220527;2022053 2,423,958,60 0.0 0.0 2,423,958,60 22.
构                1-20220630;                        1.00  0  0        1.00  45
产品特有风险
"""
    r2 = parse_large_holders_from_text(txt_510300_22q2)
    assert len(r2) == 1 and r2[0]["parse_status"] == "OK"
    assert r2[0]["closing_shares"] == pytest.approx(2_423_958_601.0)
    assert r2[0]["closing_ratio_pct"] == pytest.approx(22.45)

    # 3. 华夏 510330 2026Q3：'300E  1  至' + 跨行拆字 'TF联\n接'
    txt_510330_26q3 = """
单一投资者持有基金份额比例达到或超过 20%的情况
投资者类  序  持有基                                                                    份额占
 别    号  金份额    期初份额        申购份额        赎回份额        持有份额      比
              间
华 夏      2026-0
沪深      7-01
300E  1  至      2,642,282,970.00    285,092,100.00  120,683,000.00  2,806,692,070.00  32.99%
TF联      2026-0
接          9-30
产品特有风险
"""
    r3 = parse_large_holders_from_text(txt_510330_26q3)
    assert len(r3) == 1 and r3[0]["parse_status"] == "OK" and r3[0]["is_feeder"] == 1
    assert r3[0]["closing_shares"] == pytest.approx(2_806_692_070.0)
    assert r3[0]["closing_ratio_pct"] == pytest.approx(32.99)

    # 4. 易方达 510310 2026Q3：窄列折行 + 联接全称跨 6 行
    txt_510310_26q3 = """
单一投资者持有基金份额比例达到或超过20%的情况
 投资者类别        持有基金份额比  期 初 份 申购份 赎 回 份  持有份  份额
              序号  例达到或者超过  额      额      额        额    占比
                    20%的时间区间
中国建设银行
股份有限公司
－易方达沪深        2026 年 07 月 01  4,219,99  2,524,8  1,332,35  5,412,4  44.98
300 交易型开  1  日~2026 年 09 月  3,487.00  38,900.  3,900.00  78,487.    %
放式指数发起            30 日                  00              00
式证券投资基
金联接基金
产品特有风险
"""
    r4 = parse_large_holders_from_text(txt_510310_26q3)
    assert len(r4) == 1 and r4[0]["parse_status"] == "OK" and r4[0]["is_feeder"] == 1
    assert r4[0]["closing_shares"] == pytest.approx(5_412_478_487.0)
    assert r4[0]["closing_ratio_pct"] == pytest.approx(44.98)

    # 5. 广发 560010 2025Q2（3行折行绝不再误产 55.0/32.21 脏行）+ 2026Q3 联接行
    txt_560010_25q2 = """
单一投资者持有基金份额比例达到或超过20%的情况
 类别    序号  比例达到或者  期初  申购份  赎回  持有份额  份额占比
                超过 20%的时  份额    额    份额
                    间区间
                20250401-2025  3,799,                3,799,915,1
机构      1        0630      915,1    -      -      55.00    32.21%
                                55.00


                20250401-2025  4,236,  2,513,4        6,749,915,0
          2        0630      425,8  89,182.    -      42.00    57.22%
                                60.00    00
产品特有风险
"""
    r5 = parse_large_holders_from_text(txt_560010_25q2)
    assert len(r5) == 2 and all(x["parse_status"] == "OK" for x in r5)
    assert r5[0]["closing_shares"] == pytest.approx(3_799_915_155.0)
    assert r5[0]["closing_ratio_pct"] == pytest.approx(32.21)
    assert r5[1]["closing_shares"] == pytest.approx(6_749_915_042.0)
    assert r5[1]["closing_ratio_pct"] == pytest.approx(57.22)

    txt_560010_26q3 = """
单一投资者持有基金份额比例达到或超过20%的情况
 类别    序号  比例达到或者  期初  申购份  赎回  持有份额  份额占比
                超过 20%的时  份额    额    份额
                    间区间
广发中          20260702-2026
证 1000          0712,20260714-
交易型          20260719,20260  356,9  202,41  146,4  412,845,032
开放式    1    722-20260729,2  02,03  9,600.0  76,60    .00      17.11%
指数证          0260806-20260  2.00    0    0.00
券投资          818,20260820-2
基金联            0260929
接基金
产品特有风险
"""
    r6 = parse_large_holders_from_text(txt_560010_26q3)
    assert len(r6) == 1 and r6[0]["parse_status"] == "OK" and r6[0]["is_feeder"] == 1
    assert r6[0]["closing_shares"] == pytest.approx(412_845_032.0)
    assert r6[0]["closing_ratio_pct"] == pytest.approx(17.11)

    # 6. 联接基金 §5.1 单行「基金投资」金额精准解析（不受正文“基金投资策略”干扰）
    txt_feeder_51 = """
4.4 报告期内基金投资策略和运作分析
本基金跟踪上证50指数，基金投资于上证50目标ETF。
5.1 报告期末基金资产组合情况
  1    权益投资                                      4,849.00                  0.00
  2    基金投资                              1,343,246,637.97                  89.61
"""
    assert parse_feeder_fund_investment_amount(txt_feeder_51) == pytest.approx(1_343_246_637.97)
    dedup_prose = dedup_feeder_notices_by_security(
        [{"art_code": "F1", "report_date": "2026-09-30", "stocks": ["001051", "005733"], "notice_content": txt_feeder_51}]
    )
    assert len(dedup_prose) == 1 and dedup_prose[0]["fund_investment_yuan"] == pytest.approx(1_343_246_637.97)

    # 7. pdfplumber 表格解析器回归：
    #   7a) 华泰柏瑞 ['个人', '-', '-', ...] 占位行不得拼出 '1-' 崩溃；
    #   7b) 华夏 510330 跨页拆字 ['华夏', '1', '2022-07-', ...] + ['沪深300ETF联接', '', '01至2022-09-30', ...] 必须合并并识别 is_feeder=1！
    from scripts.parse_quarterly_reports_pdf import _parse_rows_from_pdf_tables

    tb_510300_dash = [
        ["投资者类别", "报告期内持有基金份额变化情况", "", "", "", "", "报告期末持有基金情况", ""],
        ["", "序号", "持有基金份额比例达到或者超过20%的时间区间", "期初份额", "申购份额", "赎回份额", "持有份额", "份额占比"],
        ["机构", "1", "20210101-20210331;", "2,423,958,601.00", "0.00", "0.00", "2,423,958,601.00", "29.81%"],
        ["个人", "-", "-", "-", "-", "-", "-", "-"],
        ["产品特有风险", "", "", "", "", "", "", ""],
    ]
    r_dash = _parse_rows_from_pdf_tables([tb_510300_dash])
    assert len(r_dash) == 1
    assert r_dash[0]["seq"] == 1 and r_dash[0]["investor_type"] == "机构" and r_dash[0]["parse_status"] == "OK"
    assert r_dash[0]["closing_shares"] == pytest.approx(2_423_958_601.0)

    tb_510330_split = [
        ["投资者类别", "报告期内持有基金份额变化情况", "", "", "", "", "报告期末持有基金情况", ""],
        ["", "序号", "持有基金份额比例达到或者超过20%的时间区间", "期初份额", "申购份额", "赎回份额", "持有份额", "份额占比"],
        ["机构", "1", "2022-07-01至2022-09-30", "1,790,942,652.00", "-", "-", "1,790,942,652.00", "33.87%"],
        ["华夏", "1", "2022-07-", "2,139,572,491.", "71,700,000.", "11,500,000.", "2,199,772,491.", "41.60"],
        ["沪深300ETF联接", "", "01至2022-09-30", "00", "00", "00", "00", "%"],
        ["产品特有风险", "", "", "", "", "", "", ""],
    ]
    r_split = _parse_rows_from_pdf_tables([tb_510330_split])
    assert len(r_split) == 2
    assert r_split[0]["investor_type"] == "机构" and r_split[0]["is_feeder"] == 0
    assert r_split[1]["investor_type"] == "华夏沪深300ETF联接" and r_split[1]["is_feeder"] == 1
    assert r_split[1]["period_span"] == "2022-07-01至2022-09-30"
    assert r_split[1]["closing_shares"] == pytest.approx(2_199_772_491.0)
    assert r_split[1]["closing_ratio_pct"] == pytest.approx(41.60)
    assert r_split[1]["parse_status"] == "OK"


