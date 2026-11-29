"""
GJDJK v4.0 生产级单元、集成与全链路解截断自动化验收测试（Step 4）。

覆盖《GJDJK v4.0 统一量化算法与系统重构锁定规格书》§4 Step 4 全部生产验收项，
直接针对 src/ 生产代码与 scripts/migrate_v4_5y.py 进行严格验证（零外网依赖）。
"""
from __future__ import annotations

import shutil
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.analyzer import (
    NationalTeamAnalyzer,
    compute_v4_nt_confidence,
    detect_split_factor,
    evaluate_v4_lamp5_counter_cyclical,
    init_cold_start_inventory,
    resolve_pit_snap,
)
from src.config import load_watchlist
from src.db import Database
from src.fetchers.holdings_ann import (
    classify_announcement_category,
    classify_cyrjg_structure,
    classify_entity,
)
from src.fetchers.market import _parse_tail_metrics_from_klines, fetch_etf_daily_one
from src.server import create_app
from src.sync_service import SyncService

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKTEST_5Y_DB = PROJECT_ROOT / "data" / "backtest_5y.db"


def _biz_days(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


# =========================================================================
# 1. 白名单清洁分类 & B_CANDIDATE 隔离 & 同名持有人零丢失
# =========================================================================
def test_prod_clean_entity_whitelist_and_candidate_separation() -> None:
    assert classify_entity("中央汇金投资有限责任公司")[:2] == ("A_HUIJIN", "中央汇金投资")
    assert classify_entity("中央汇金资产管理有限责任公司")[0] == "A_HUIJIN"
    assert classify_entity("国新投资有限公司")[0] == "B_POLICY"
    assert classify_entity("北京诚通金控投资有限公司")[0] == "B_POLICY"
    assert classify_entity("北京诚旸投资有限公司-诚旸1号私募证券投资基金")[:2] == (
        "B_CANDIDATE",
        "北京诚旸投资（诚通旗下平台·私募产品资金权属待核）",
    )
    assert classify_entity("全国社保基金一一四组合")[0] == "C_LONGTERM"

    # 历史误召回全部归零（真实汇金资管计划必命中，裸词丰利/华智汇金/中国人寿/中证金融资管归零）
    assert classify_entity("易方达基金-中央汇金资产管理有限责任公司-丰利单一资产管理计划")[0] == "A_HUIJIN"
    assert classify_entity("易方达基金-汇金资管单一资产管理计划")[0] == "A_HUIJIN"
    assert classify_entity("某民营丰利1号私募证券投资基金")[0] == ""
    assert classify_entity("某华智汇金私募股权基金")[0] == ""
    assert classify_entity("中国人寿保险股份有限公司")[0] == ""
    # 中证金融资产管理计划属于 B_POLICY 证金系（按规格书 §3.1 白名单）
    assert classify_entity("中证金融资产管理计划")[0] == "B_POLICY"


def test_prod_duplicate_holder_names_zero_loss(tmp_path: Path) -> None:
    db = Database(tmp_path / "dup.db")
    # 588000 同报告期两条同名「中国人寿保险股份有限公司」分列第 1、第 2
    rows = [
        {
            "code": "588000",
            "etf_name": "华夏科创50ETF",
            "report_date": "2025-12-31",
            "holder_rank": 1,
            "holder_name": "中国人寿保险股份有限公司",
            "holder_type": "保险公司",
            "hold_shares": 1_500_000_000.0,
            "hold_ratio": 2.10,
            "entity_tier": "",
            "entity_label": "",
            "published_at": "2026-03-31",
        },
        {
            "code": "588000",
            "etf_name": "华夏科创50ETF",
            "report_date": "2025-12-31",
            "holder_rank": 2,
            "holder_name": "中国人寿保险股份有限公司",
            "holder_type": "保险公司",
            "hold_shares": 900_000_000.0,
            "hold_ratio": 1.26,
            "entity_tier": "",
            "entity_label": "",
            "published_at": "2026-03-31",
        },
        {
            "code": "588000",
            "etf_name": "华夏科创50ETF",
            "report_date": "2025-12-31",
            "holder_rank": 3,
            "holder_name": "北京诚旸投资有限公司-诚旸私募基金",
            "holder_type": "私募",
            "hold_shares": 600_000_000.0,
            "hold_ratio": 0.84,
            "entity_tier": "B_CANDIDATE",
            "entity_label": "北京诚旸投资(观察)",
            "published_at": "2026-03-31",
        },
    ]
    n = db.replace_holdings_raw_snapshots(rows)
    assert n == 3
    got = db.get_latest_holdings_raw()
    assert len(got) == 3
    chinalife = [r for r in got if r["holder_name"] == "中国人寿保险股份有限公司"]
    assert len(chinalife) == 2
    assert sum(r["hold_shares"] for r in chinalife) == pytest.approx(2_400_000_000.0)


# =========================================================================
# 2. 减持公告分类修复 & cyrjg 结构 & 精确拆合份 & PIT 无 early break
# =========================================================================
def test_prod_announcement_reduction_not_mislabeled() -> None:
    assert classify_announcement_category("关于中央汇金投资有限责任公司拟减持部分ETF及股份的提示性公告") == "减持/退出动态"
    assert classify_announcement_category("国新投资完成减持计划暨权益变动公告") == "减持/退出动态"
    assert classify_announcement_category("关于中央汇金增持交易型开放式指数基金(ETF)的公告") == "ETF/基金增持"
    assert classify_announcement_category("中央汇金关于增持银行股份的公告") == "公开增持/表态"


def test_prod_cyrjg_small_feeder_and_wide_ge_direct() -> None:
    # 510180 类小联接计入机构（inst + indiv ≈ 100%, internal > 0.2%）
    inc, wide, direct = classify_cyrjg_structure(
        inst_pct=82.2, indiv_pct=17.8, internal_pct=0.55, tot_yi=100.0
    )
    assert inc == 1
    assert wide is not None and direct is not None
    assert wide >= direct
    assert wide == pytest.approx(82.2e8, rel=1e-4)
    assert direct == pytest.approx(81.65e8, rel=1e-4)

    # 510300 类联接单独列示（inst + indiv + internal ≈ 100%）
    inc2, wide2, direct2 = classify_cyrjg_structure(
        inst_pct=67.9, indiv_pct=22.4, internal_pct=9.7, tot_yi=1000.0
    )
    assert inc2 == 0
    assert wide2 is not None and direct2 is not None
    assert wide2 >= direct2
    assert direct2 == pytest.approx(679.0e8, rel=1e-4)
    assert wide2 == pytest.approx(776.0e8, rel=1e-4)


def test_prod_split_detector_exact_nav_and_dividend_guard() -> None:
    # 小比例 1.2x 拆份（NAV 跌 ~16.7%，nav_pct=0.0，份额增 +20%）
    is_sp, k, status = detect_split_factor(
        p_nav=1.20,
        nav=1.00,
        nav_pct=0.0,
        p_sh=10e8,
        sh=12e8,
        p_cl=1.20,
        cl=1.00,
        fhsp="",
    )
    assert is_sp is True
    assert status == "split_adjusted"
    assert k == pytest.approx(1.20, rel=1e-3)

    # 空白 fhsp + >5% 现金分红（单位净值除息跌 7%，但份额未增 +0.2%，绝不误判为拆份！）
    is_sp_div, k_div, status_div = detect_split_factor(
        p_nav=1.00,
        nav=0.93,
        nav_pct=0.002,
        p_sh=10e8,
        sh=10.02e8,
        p_cl=1.00,
        cl=0.93,
        fhsp="",
    )
    assert is_sp_div is False
    assert k_div == 1.0
    assert status_div == "ok"


def test_prod_pit_resolver_out_of_order_no_break() -> None:
    snaps = [
        {"report_date": "2024-12-31", "published_at": "2025-03-31", "ratio": 0.40},
        {"report_date": "2025-06-30", "published_at": "2025-09-05", "ratio": 0.55},
        {"report_date": "2025-12-31", "published_at": "2026-03-28", "ratio": 0.70},
        # 乱序插在末尾的一条更早披露修订
        {"report_date": "2025-06-30", "published_at": "2025-08-29", "ratio": 0.58},
    ]
    # 2025-09-01 时 2025-06-30 的 08-29 版本已公开，不能被 09-05 条目提前 break 截断
    got = resolve_pit_snap(snaps, "2025-09-01")
    assert got is not None
    assert got["report_date"] == "2025-06-30"
    assert got["ratio"] == pytest.approx(0.58)
    # 2026-04-01 时应返回最新 report_date 2025-12-31
    got2 = resolve_pit_snap(snaps, "2026-04-01")
    assert got2 is not None
    assert got2["report_date"] == "2025-12-31"


# =========================================================================
# 3. 断锚冷启动比例截顶（严守 shares/1e8 单位换算）& meta.cold_start_broken_anchor
# =========================================================================
def test_prod_cold_start_broken_anchor_unit_conversion_and_flag(tmp_path: Path) -> None:
    # 单元测试 init_cold_start_inventory 单位换算与边界
    # 假设 2025-12-31 实名比例 0.80，2026-06-30 cyrjg direct_inst_shares = 20亿份（2e9 份），
    # 报告期总份额 50 亿份 -> direct_inst_pct = (2e9/1e8)/50 = 0.40，截顶 r_0 = min(0.80, 0.40) = 0.40
    res = init_cold_start_inventory(
        S_start_yi=50.0,
        r_named=0.80,
        direct_inst_shares=2_000_000_000.0,
        wide_inst_shares=2_500_000_000.0,
        struct_total_shares_yi=50.0,
        inst_includes_internal=0,
        reconciled_ok=1,
    )
    assert res["r_struct"] == pytest.approx(0.40, rel=1e-4)
    assert res["r_0"] == pytest.approx(0.40, rel=1e-4)
    assert 0.0 <= res["L_0"] <= res["H_0"] <= res["U_0"] <= 50.0
    assert res["H_0"] == pytest.approx(20.0, rel=1e-4)

    # 端到端集成：在空库上仅导入 2026-09-01..2026-09-08（晚于 2025-12-31 实名与 2026-06-30 cyrjg）
    db = Database(tmp_path / "cold.db")
    cfg = load_watchlist()
    days = _biz_days(date(2026, 9, 1), 6)
    bm_rows = [
        {"code": bm["code"], "name": bm["name"], "trade_date": d, "close": 4000.0, "pct_chg": 0.1}
        for bm in cfg["benchmarks"]
        for d in days
    ]
    db.upsert_benchmark_rows(bm_rows)

    etf_rows = []
    for e in cfg["etfs"]:
        for i, d in enumerate(days):
            sh = (100.0 + i * 0.5) * 1e8
            etf_rows.append(
                {
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "trade_date": d,
                    "open": 4.0,
                    "close": 4.0,
                    "high": 4.05,
                    "low": 3.95,
                    "volume": 5e7,
                    "amount": 20e8,
                    "amount_is_estimated": 0,
                    "pct_chg": 0.1,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.1,
                    "total_shares": sh,
                }
            )
    db.upsert_etf_daily_rows(etf_rows)

    # 2025-12-31 实名 80%，2026-06-30 cyrjg direct_inst_shares 仅 20亿份 (2e9)，总份额 100 亿份
    db.replace_holdings_raw_snapshots(
        [
            {
                "code": "510300",
                "etf_name": "华泰柏瑞沪深300ETF",
                "report_date": "2025-12-31",
                "holder_rank": 1,
                "holder_name": "中央汇金投资有限责任公司",
                "holder_type": "国有法人",
                "hold_shares": 80e8,
                "hold_ratio": 80.0,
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
                "report_date": "2026-06-30",
                "published_at": "2026-08-31",
                "inst_pct": 20.0,
                "indiv_pct": 80.0,
                "internal_pct": 0.0,
                "total_shares_yi": 100.0,
                "inst_includes_internal": 0,
                "wide_inst_shares": 20e8,
                "direct_inst_shares": 20e8,
                "reconciled_ok": 1,
            }
        ]
    )

    analyzer = NationalTeamAnalyzer(db)
    analyzer.recompute_all()
    latest = db.get_latest_daily_log()
    assert latest is not None
    assert latest["meta"]["cold_start_broken_anchor"] is True
    inv = db.get_latest_inventory_by_code()["510300"]
    assert inv["anchor_status"] == "STRUCT_ONLY"
    # 绝不能因未除 1e8 导致上限失真（20 亿份左右 + 5天微幅流入）
    assert inv["h_est_yi"] <= 25.0
    assert 0.0 <= inv["h_low_yi"] <= inv["h_est_yi"] <= inv["h_high_yi"] <= 105.0


# =========================================================================
# 4. 真实 9 情景跨零 -> UNCERTAIN + nt_confidence <= 49；灯5无自耦合 & 方向扣分
# =========================================================================
def test_prod_9_scenario_cross_zero_outputs_uncertain_and_caps_confidence(tmp_path: Path) -> None:
    db = Database(tmp_path / "uncertain.db")
    cfg = load_watchlist()
    days = _biz_days(date(2025, 1, 2), 25)
    bm_rows = [
        {"code": bm["code"], "name": bm["name"], "trade_date": d, "close": 4000.0, "pct_chg": 0.0}
        for bm in cfg["benchmarks"]
        for d in days
    ]
    db.upsert_benchmark_rows(bm_rows)

    # 构造两只汇金持仓 ETF：一只净申购 +64 亿、一只净赎回 -56 亿；
    # 9 情景 (m_buy=2.0, m_sell=0.5) 与 (m_buy=0.5, m_sell=2.0) 对冲时，区间严格跨零！
    raw_snaps = [
        {
            "code": "510300",
            "etf_name": "华泰柏瑞沪深300ETF",
            "report_date": "2024-12-31",
            "holder_rank": 1,
            "holder_name": "中央汇金投资有限责任公司",
            "holder_type": "国有法人",
            "hold_shares": 250e8,
            "hold_ratio": 50.0,
            "entity_tier": "A_HUIJIN",
            "entity_label": "中央汇金投资",
            "published_at": "2024-12-31",
        },
        {
            "code": "510310",
            "etf_name": "易方达沪深300ETF",
            "report_date": "2024-12-31",
            "holder_rank": 1,
            "holder_name": "中央汇金投资有限责任公司",
            "holder_type": "国有法人",
            "hold_shares": 250e8,
            "hold_ratio": 50.0,
            "entity_tier": "A_HUIJIN",
            "entity_label": "中央汇金投资",
            "published_at": "2024-12-31",
        },
    ]
    db.replace_holdings_raw_snapshots(raw_snaps)

    etf_rows = []
    for e in cfg["etfs"]:
        code = e["code"]
        base_sh = 500.0 * 1e8 if code in ("510300", "510310") else 10.0 * 1e8
        for idx, d in enumerate(days):
            sh = base_sh
            amt = 50e8 if code in ("510300", "510310") else 5e8
            if idx == len(days) - 1:
                if code == "510300":
                    sh = 537.5 * 1e8  # +150 亿净申购（大额低效率 E=0.10）
                    amt = 1500e8
                elif code == "510310":
                    sh = 468.0 * 1e8  # -128 亿净赎回（大额低效率 E=0.10）
                    amt = 1280e8
            etf_rows.append(
                {
                    "code": code,
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "trade_date": d,
                    "open": 4.0,
                    "close": 4.0,
                    "high": 4.04,
                    "low": 3.96,
                    "volume": 5e7,
                    "amount": amt,
                    "amount_is_estimated": 0,
                    "pct_chg": 0.0,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.0,
                    "total_shares": sh,
                }
            )
    db.upsert_etf_daily_rows(etf_rows)

    analyzer = NationalTeamAnalyzer(db)
    analyzer.recompute_all()
    last = db.get_daily_log(days[-1])
    assert last is not None
    assert last["data_stage"] == "VERIFIED"
    assert last["nt_est_low_yi"] < 0.0 < last["nt_est_high_yi"]
    assert last["verdict_code"] == "UNCERTAIN"
    assert last["nt_confidence"] <= 49.0


def test_prod_lamp5_decoupled_and_direction_aware_confidence_deduction() -> None:
    # 中位平盘日（pos=55%，涨跌 +0.1%），即便国家队估算 +350 亿，灯 5 绝不自耦合亮买灯
    lamp5 = evaluate_v4_lamp5_counter_cyclical(
        data_stage="VERIFIED",
        pos60_prev_pct=55.0,
        market_pct=0.10,
        vol_ratio=2.50,
        F_hat_yi=350.0,
        T_m=30.0,
    )
    assert lamp5["state"] == "neutral"
    assert lamp5["score"] == pytest.approx(24.0)

    # 极高位 >=85% 净买显式降分至 20
    lamp5_hi = evaluate_v4_lamp5_counter_cyclical(
        data_stage="VERIFIED",
        pos60_prev_pct=90.0,
        market_pct=0.50,
        vol_ratio=1.50,
        F_hat_yi=120.0,
        T_m=30.0,
    )
    assert lamp5_hi["state"] == "neutral"
    assert lamp5_hi["score"] == pytest.approx(20.0)

    # 方向感知综合分：灯 3 反向亮 sell 必须显式扣分，灯 4 为 na 绝不重归一化
    lamps_aligned = [
        {"id": "nt_flow_signal", "state": "buy", "score": 80.0},
        {"id": "inventory_evidence", "state": "buy", "score": 80.0},
        {"id": "control_residual", "state": "buy", "score": 80.0},
        {"id": "primary_efficiency", "state": "na", "score": 0.0},
        {"id": "counter_cyclical_context", "state": "neutral", "score": 24.0},
    ]
    lamps_conflict = [
        {"id": "nt_flow_signal", "state": "buy", "score": 80.0},
        {"id": "inventory_evidence", "state": "buy", "score": 80.0},
        {"id": "control_residual", "state": "sell", "score": 80.0},
        {"id": "primary_efficiency", "state": "na", "score": 0.0},
        {"id": "counter_cyclical_context", "state": "neutral", "score": 24.0},
    ]
    s_aligned = compute_v4_nt_confidence(lamps=lamps_aligned, F_hat_yi=150.0, verdict_code="STRONG_BUY")
    s_conflict = compute_v4_nt_confidence(lamps=lamps_conflict, F_hat_yi=150.0, verdict_code="STRONG_BUY")
    # 0.35*80 + 0.20*80 + 0.15*80 + 0 + 0.15*24 = 59.6（未重归一！）
    assert s_aligned == pytest.approx(59.6, abs=0.1)
    # 反向扣分：+0.15*80 变为 -0.15*80，整整差 24.0 分！
    assert s_conflict == pytest.approx(35.6, abs=0.1)


# =========================================================================
# 5. 尾盘严格门槛 & 12 核 tail_badge（0% 权重、不受非核心巨无霸稀释）
# =========================================================================
def test_prod_tail_parser_tight_gate_and_12core_tail_badge(tmp_path: Path) -> None:
    # 截断首日（缺开盘，仅 45 根从 09:45 开始）必须被拒绝
    trunc_klines = [
        [f"20261118{h:02d}{m:02d}", "4.0", "4.0", "4.0", "4.0", "1000"]
        for h, m in (
            [(9, m) for m in range(45, 60, 5)]
            + [(10, m) for m in range(0, 60, 5)]
            + [(11, m) for m in range(0, 35, 5)]
            + [(13, m) for m in range(5, 60, 5)]
            + [(14, m) for m in range(0, 60, 5)]
            + [(15, 0)]
        )
    ]
    assert _parse_tail_metrics_from_klines("510300", trunc_klines) == []

    # 完整日（48 根 09:35..15:00）通过
    full_klines = [
        [f"20261126{h:02d}{m:02d}", "4.0", "4.0", "4.0", "4.0", "1000"]
        for h, m in (
            [(9, m) for m in range(35, 60, 5)]
            + [(10, m) for m in range(0, 60, 5)]
            + [(11, m) for m in range(0, 35, 5)]
            + [(13, m) for m in range(5, 60, 5)]
            + [(14, m) for m in range(0, 60, 5)]
            + [(15, 0)]
        )
    ]
    parsed = _parse_tail_metrics_from_klines("510300", full_klines)
    assert len(parsed) == 1
    assert parsed[0]["trade_date"] == "2026-11-26"

    # 验证 12 核金额加权 tail_badge 不被非核心 ETF 巨量稀释，且 0% 权重不影响 nt_confidence
    db = Database(tmp_path / "tail12.db")
    cfg = load_watchlist()
    days = _biz_days(date(2025, 2, 3), 22)
    bm_rows = [
        {"code": bm["code"], "name": bm["name"], "trade_date": d, "close": 4000.0, "pct_chg": 0.1}
        for bm in cfg["benchmarks"]
        for d in days
    ]
    db.upsert_benchmark_rows(bm_rows)

    def _run_with_tail(core_tail_ratio: float, noncore_tail_ratio: float) -> dict:
        etf_rows = []
        for e in cfg["etfs"]:
            is_core = bool(e.get("huijin_core"))
            for idx, d in enumerate(days):
                amt = 10e8 if is_core else 200e8  # 非核心成交额是核心 20 倍
                tr = (core_tail_ratio if is_core else noncore_tail_ratio) if idx == len(days) - 1 else None
                ta = (amt * tr) if tr is not None else None
                etf_rows.append(
                    {
                        "code": e["code"],
                        "name": e["name"],
                        "exchange": e["exchange"],
                        "group_id": e["group"],
                        "trade_date": d,
                        "open": 4.0,
                        "close": 4.0,
                        "high": 4.02,
                        "low": 3.98,
                        "volume": 2e7,
                        "amount": amt,
                        "amount_is_estimated": 0,
                        "pct_chg": 0.1,
                        "nav": 4.0,
                        "acc_nav": 4.0,
                        "nav_pct_chg": 0.1,
                        "total_shares": 100e8,
                        "tail_amount": ta,
                        "tail_share": tr,
                        "tail_ratio": 2.0 if (tr is not None and tr >= 0.25) else (1.0 if tr is not None else None),
                    }
                )
        db.upsert_etf_daily_rows(etf_rows)
        NationalTeamAnalyzer(db).recompute_all()
        return db.get_daily_log(days[-1])

    log_active = _run_with_tail(core_tail_ratio=0.31, noncore_tail_ratio=0.05)
    log_quiet = _run_with_tail(core_tail_ratio=0.10, noncore_tail_ratio=0.05)
    tb = log_active["meta"]["tail_badge"]
    assert tb["available"] is True
    assert tb["active"] is True
    assert tb["tail_share_pct"] == pytest.approx(31.0, abs=0.5)
    assert tb["core_count"] == 12
    # 0% 权重：有无尾盘脉冲，主分 nt_confidence 绝对相等！
    assert log_active["nt_confidence"] == log_quiet["nt_confidence"]


# =========================================================================
# 6. 零 V8 故障安全降级（不崩溃、Lamp 4 标 na、不重归一化）
# =========================================================================
def test_prod_zero_v8_graceful_fallback_no_crash(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import src.fetchers.market as mkt

    def _boom(*args, **kwargs):
        raise RuntimeError("V8 MiniRacer DLL load failed")

    monkeypatch.setattr(mkt, "_fetch_etf_daily_sina_real", _boom)
    monkeypatch.setattr(mkt, "_fetch_etf_daily_eastmoney_push2his", lambda *a, **kw: [])
    monkeypatch.setattr(
        mkt,
        "_fetch_etf_daily_sina_json",
        lambda etf, days=320: [
            {
                "code": etf["code"],
                "name": etf["name"],
                "exchange": etf["exchange"],
                "group_id": etf["group"],
                "trade_date": "2026-11-27",
                "open": 4.0,
                "high": 4.1,
                "low": 3.95,
                "close": 4.05,
                "volume": 1_000_000.0,
                "amount": 4_050_000.0,
                "amount_is_estimated": 1,
                "pct_chg": 1.25,
            }
        ],
    )

    rows = fetch_etf_daily_one({"code": "510300", "name": "300ETF", "exchange": "SH", "group": "HS300"}, days=60)
    assert len(rows) == 1
    assert rows[0]["amount_is_estimated"] == 1

    # 进一步验证全估算成交额输入到 NationalTeamAnalyzer 时：eff_ratio=None，灯 4=na，不崩溃不重归一
    db = Database(tmp_path / "est_only.db")
    cfg = load_watchlist()
    days = _biz_days(date(2025, 3, 3), 22)
    db.upsert_benchmark_rows(
        [
            {"code": bm["code"], "name": bm["name"], "trade_date": d, "close": 4000.0, "pct_chg": 0.0}
            for bm in cfg["benchmarks"]
            for d in days
        ]
    )
    db.upsert_etf_daily_rows(
        [
            {
                "code": e["code"],
                "name": e["name"],
                "exchange": e["exchange"],
                "group_id": e["group"],
                "trade_date": d,
                "open": 4.0,
                "close": 4.0,
                "high": 4.0,
                "low": 4.0,
                "volume": 1e7,
                "amount": 4e8,
                "amount_is_estimated": 1,  # 全部降级为估算额
                "pct_chg": 0.0,
                "nav": 4.0,
                "acc_nav": 4.0,
                "nav_pct_chg": 0.0,
                "total_shares": (100.0 + (2.0 if idx == len(days) - 1 else 0.0)) * 1e8,
            }
            for e in cfg["etfs"]
            for idx, d in enumerate(days)
        ]
    )
    NationalTeamAnalyzer(db).recompute_all()
    last_log = db.get_daily_log(days[-1])
    assert last_log is not None
    lamp4 = next(l for l in last_log["lamps"] if l["id"] == "primary_efficiency")
    assert lamp4["state"] == "na"
    assert lamp4["score"] == 0.0
    etf_last = db.get_etf_daily_by_date(days[-1])
    assert all(r["eff_ratio"] is None for r in etf_last)


# =========================================================================
# 7. 旧库 backfill_days=250 一次性自动升 1250 + 尊重后续手动修改
# =========================================================================
def test_prod_legacy_backfill_days_250_one_time_upgrade_and_manual_override(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # 模拟旧版 v3.1.1 库：app_settings 里已有 backfill_days=250，无 _v4_backfill_migrated 标记
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO app_settings (key, value_json, updated_at) VALUES ('backfill_days', '250', '2026-01-01')")
    conn.commit()
    conn.close()

    db = Database(db_path)
    s = db.get_settings()
    assert s["backfill_days"] == 1250
    assert "_v4_backfill_migrated" not in s

    # 用户手动改回 250 后，再次初始化 Database 必须完全尊重用户选择 250
    db.update_settings({"backfill_days": 250})
    db2 = Database(db_path)
    assert db2.get_settings()["backfill_days"] == 250


# =========================================================================
# 8. SQL 级截断前缀因果测试（max_diff == 0.0）+ API 5年解截断 + 双锚底牌
# =========================================================================
def test_prod_sql_prefix_causality_and_api_5y_untruncation(tmp_path: Path) -> None:
    # 构造 560 个交易日（>500 以验证导出不再在 500 行静默截断，同时验证分页与因果零泄露）
    cfg = load_watchlist()
    days = _biz_days(date(2024, 1, 2), 560)

    def _seed(db_obj: Database, cut_days: list[str]) -> None:
        db_obj.upsert_benchmark_rows(
            [
                {
                    "code": bm["code"],
                    "name": bm["name"],
                    "trade_date": d,
                    "close": 3800.0 + (i % 40) * 5.0,
                    "pct_chg": 0.2 if (i % 3) else -0.3,
                }
                for bm in cfg["benchmarks"]
                for i, d in enumerate(cut_days)
            ]
        )
        # 实名底牌 + 观察候选 B_CANDIDATE + cyrjg
        snaps = [
            {
                "code": "510300",
                "etf_name": "华泰柏瑞沪深300ETF",
                "report_date": "2023-12-31",
                "holder_rank": 1,
                "holder_name": "中央汇金投资有限责任公司",
                "holder_type": "国有法人",
                "hold_shares": 65e8,
                "hold_ratio": 65.0,
                "entity_tier": "A_HUIJIN",
                "entity_label": "中央汇金投资",
                "published_at": "2024-03-29",
            },
            {
                "code": "588000",
                "etf_name": "华夏科创50ETF",
                "report_date": "2023-12-31",
                "holder_rank": 1,
                "holder_name": "北京诚旸投资有限公司-诚旸私募基金",
                "holder_type": "私募",
                "hold_shares": 10e8,
                "hold_ratio": 5.0,
                "entity_tier": "B_CANDIDATE",
                "entity_label": "北京诚旸投资(观察)",
                "published_at": "2024-03-29",
            },
        ]
        if cut_days[-1] >= "2025-04-01":
            snaps.append(
                {
                    "code": "510300",
                    "etf_name": "华泰柏瑞沪深300ETF",
                    "report_date": "2024-12-31",
                    "holder_rank": 1,
                    "holder_name": "中央汇金投资有限责任公司",
                    "holder_type": "国有法人",
                    "hold_shares": 72e8,
                    "hold_ratio": 72.0,
                    "entity_tier": "A_HUIJIN",
                    "entity_label": "中央汇金投资",
                    "published_at": "2025-03-31",
                }
            )
        db_obj.replace_holdings_raw_snapshots(snaps)
        db_obj.upsert_holder_structure(
            [
                {
                    "code": "510300",
                    "report_date": "2024-06-30",
                    "published_at": "2024-08-31",
                    "inst_pct": 75.0,
                    "indiv_pct": 20.0,
                    "internal_pct": 5.0,
                    "total_shares_yi": 100.0,
                    "inst_includes_internal": 0,
                    "wide_inst_shares": 80e8,
                    "direct_inst_shares": 75e8,
                    "reconciled_ok": 1,
                }
            ]
        )

        etf_rows = []
        for e in cfg["etfs"]:
            code = e["code"]
            sh = 100.0 * 1e8
            for i, d in enumerate(cut_days):
                if code == "510300" and i > 0 and i % 15 == 0:
                    sh += 2.0e8
                elif code == "510300" and i > 0 and i % 23 == 0:
                    sh -= 1.5e8
                etf_rows.append(
                    {
                        "code": code,
                        "name": e["name"],
                        "exchange": e["exchange"],
                        "group_id": e["group"],
                        "trade_date": d,
                        "open": 4.0,
                        "close": 4.0 + (i % 10) * 0.02,
                        "high": 4.05 + (i % 10) * 0.02,
                        "low": 3.95 + (i % 10) * 0.02,
                        "volume": 5e7,
                        "amount": 20e8,
                        "amount_is_estimated": 0,
                        "pct_chg": 0.2 if (i % 3) else -0.3,
                        "nav": 4.0 + (i % 10) * 0.02,
                        "acc_nav": 4.0 + (i % 10) * 0.02,
                        "nav_pct_chg": 0.2 if (i % 3) else -0.3,
                        "total_shares": sh,
                    }
                )
        db_obj.upsert_etf_daily_rows(etf_rows)

    # SQL 级截断前缀因果检验：前 300 天库 vs 完整 560 天库
    db_full = Database(tmp_path / "full.db")
    db_prefix = Database(tmp_path / "prefix.db")
    _seed(db_full, days)
    _seed(db_prefix, days[:300])

    NationalTeamAnalyzer(db_full).recompute_all()
    NationalTeamAnalyzer(db_prefix).recompute_all()

    logs_full = {x["trade_date"]: x for x in db_full.get_daily_logs(limit=1500)}
    logs_pref = {x["trade_date"]: x for x in db_prefix.get_daily_logs(limit=1500)}
    max_diff = 0.0
    for d in days[:300]:
        lf, lp = logs_full[d], logs_pref[d]
        assert lf["verdict_code"] == lp["verdict_code"], f"verdict mismatch on {d}"
        assert lf["nt_confidence"] == lp["nt_confidence"], f"conf mismatch on {d}"
        if lf["nt_est_mid_yi"] is not None:
            max_diff = max(max_diff, abs(lf["nt_est_mid_yi"] - lp["nt_est_mid_yi"]))
    assert max_diff == 0.0

    # 写入个人复盘笔记后测试全套 5 年 API 契约与设置重算
    note_day = days[50]
    db_full.update_user_note(note_day, "测试5年重要拐点复盘", "重要拐点,验证")

    sync_svc = SyncService(db_full)
    app = create_app(db_full, sync_svc)
    client = TestClient(app)

    # 1) /api/dashboard?days=1250 不被截断
    r_dash = client.get("/api/dashboard?days=1250")
    assert r_dash.status_code == 200
    dj = r_dash.json()
    assert len(dj["trend"]) == 560
    assert len(dj["available_dates"]) == 560
    assert "d1250" in dj["window_stats"]

    # 2) /api/logs 分页与过滤后真实 total
    r_p1 = client.get("/api/logs?limit=100&offset=0")
    assert r_p1.status_code == 200
    p1 = r_p1.json()
    assert p1["total"] == 560
    assert len(p1["items"]) == 100
    assert p1["has_more"] is True

    r_p6 = client.get("/api/logs?limit=100&offset=500")
    p6 = r_p6.json()
    assert p6["total"] == 560
    assert len(p6["items"]) == 60
    assert p6["has_more"] is False

    # 3) /api/logs/export 导出 CSV & Markdown 不再在 500 行截断！
    r_csv = client.get("/api/logs/export?fmt=csv")
    assert r_csv.status_code == 200
    csv_lines = [ln for ln in r_csv.text.splitlines() if ln.strip()]
    assert len(csv_lines) == 561  # 1 表头 + 560 条日志

    r_md = client.get("/api/logs/export?fmt=markdown")
    assert r_md.status_code == 200
    assert "导出条数：560 条" in r_md.text

    # 4) /api/holdings 双锚底牌 + B_CANDIDATE 独立不计入 total_nt_value_yi
    r_hold = client.get("/api/holdings")
    assert r_hold.status_code == 200
    hj = r_hold.json()
    assert len(hj["dual_anchor_etfs"]) == 31
    assert len(hj["candidate_holders"]) == 1
    assert hj["candidate_holders"][0]["code"] == "588000"
    assert hj["covered_etfs"] == 1  # 仅 510300 计入 A+B，588000 B_CANDIDATE 不并入！
    assert hj["by_tier_summary"]["B_CANDIDATE"] > 0

    # 5) /api/settings 支持 backfill_days=1300 与 scale_bs_pct=0.70 并自动重算且 0 丢失 user_notes
    r_set = client.put("/api/settings", json={"backfill_days": 1300, "scale_bs_pct": 0.70})
    assert r_set.status_code == 200
    sj = r_set.json()
    assert sj["settings"]["backfill_days"] == 1300
    assert sj["settings"]["scale_bs_pct"] == pytest.approx(0.70)
    assert sj["settings"]["current_scale"]["b_s_pct"] == pytest.approx(0.70)
    # 个人复盘笔记 100% 保留
    note_after = db_full.get_daily_log(note_day)
    assert note_after is not None
    assert note_after["user_note"] == "测试5年重要拐点复盘"
    assert note_after["user_tags"] == "重要拐点,验证"


# =========================================================================
# 9. 实盘 5 年迁移工具用户笔记 100% 零丢失测试（在临时副本上运行，不触碰正式库）
# =========================================================================
@pytest.mark.skipif(not BACKTEST_5Y_DB.exists(), reason="data/backtest_5y.db not present")
def test_prod_migrate_script_preserves_user_notes_on_temp_copy(tmp_path: Path) -> None:
    from scripts.migrate_v4_5y import migrate_db_to_v4_5y

    prod_db = PROJECT_ROOT / "data" / "gjdjk.db"
    if not prod_db.exists():
        pytest.skip("data/gjdjk.db not present")

    copy_db = tmp_path / "gjdjk_copy.db"
    shutil.copy2(prod_db, copy_db)

    # 在副本上先注入 2 条用户复盘笔记（含既有日 + 历史日）
    db_pre = Database(copy_db)
    db_pre.update_user_note("2026-11-27", "大买护盘确认", "重要拐点,强护盘")
    db_pre.update_user_note("2026-04-20", "高位降温减持", "高位降温")

    summary = migrate_db_to_v4_5y(
        target_db_path=copy_db,
        source_bt_db_path=BACKTEST_5Y_DB,
        fetch_missing_000010=False,  # 离线纯本地单测，不依赖外网
        recompute=True,
    )
    assert summary["recomputed_days"] >= 1240
    assert summary["integrity_check"] == "ok"
    assert summary["post_user_notes_count"] == summary["pre_user_notes_count"] >= 2

    db_post = Database(copy_db)
    # 检查全库 0 守恒违约
    with db_post.connect() as conn:
        viol = conn.execute(
            """
            SELECT COUNT(*) FROM etf_inventory_daily i
            JOIN etf_daily e ON e.trade_date = i.trade_date AND e.code = i.code
            WHERE e.total_shares IS NOT NULL
              AND (i.h_low_yi < -1e-4 OR i.h_low_yi > i.h_est_yi + 1e-4
                   OR i.h_est_yi > i.h_high_yi + 1e-4
                   OR i.h_high_yi > (e.total_shares / 1e8) + 1e-4)
            """
        ).fetchone()[0]
    assert viol == 0

    n1 = db_post.get_daily_log("2026-11-27")
    n2 = db_post.get_daily_log("2026-04-20")
    assert n1 is not None and n1["user_note"] == "大买护盘确认" and n1["user_tags"] == "重要拐点,强护盘"
    assert n2 is not None and n2["user_note"] == "高位降温减持" and n2["user_tags"] == "高位降温"


# =========================================================================
# 10. 关键生产边界回归测试（防周末幽灵行/停牌降级、PRELIM A_prev、缺份额断档、真实成交额防降级、分页边界、周末 cyrjg 对账）
# =========================================================================
def test_prod_patch_etf_daily_blocks_weekend_nav_and_halt_phantom_rows(tmp_path: Path) -> None:
    """验证 patch_etf_daily_rows 绝不为周末净值日/停牌日插入 close=NULL 幽灵行，且 analyzer 对历史遗留幽灵行免疫."""
    db = Database(tmp_path / "phantom.db")
    cfg = load_watchlist()
    days = _biz_days(date(2024, 6, 24), 5)  # 2024-06-24 ~ 2024-06-28（2024-06-30 为周日）
    db.upsert_benchmark_rows(
        [
            {"code": bm["code"], "name": bm["name"], "trade_date": d, "close": 3500.0, "pct_chg": 0.1}
            for bm in cfg["benchmarks"]
            for d in days
        ]
    )
    etf_rows = []
    for e in cfg["etfs"]:
        for idx, d in enumerate(days):
            # 模拟 512100 在 2024-06-26 全天停牌（无 OHLCV 行），次日复牌
            if e["code"] == "512100" and d == "2024-06-26":
                continue
            etf_rows.append(
                {
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "trade_date": d,
                    "open": 3.5,
                    "high": 3.55,
                    "low": 3.48,
                    "close": 3.52,
                    "pct_chg": 0.2,
                    "volume": 5e7,
                    "amount": 17.6e8,
                    "amount_is_estimated": 0,
                    "total_shares": (100.0 + idx * 0.2) * 1e8,
                }
            )
    db.upsert_etf_daily_rows(etf_rows)

    # 模拟 pingzhongdata 返回周末 2024-06-30 NAV + 停牌日 2024-06-26 512100 NAV + 正常日 NAV
    nav_patch = [
        {"trade_date": "2024-06-30", "code": e["code"], "nav": 3.52, "acc_nav": 3.52, "nav_pct_chg": 0.0, "fhsp": ""}
        for e in cfg["etfs"]
    ] + [
        {"trade_date": "2024-06-26", "code": "512100", "nav": 3.52, "acc_nav": 3.52, "nav_pct_chg": 0.0, "fhsp": ""},
        {"trade_date": "2024-06-28", "code": "510300", "nav": 3.53, "acc_nav": 3.53, "nav_pct_chg": 0.3, "fhsp": ""},
    ]
    db.patch_etf_daily_rows(nav_patch)

    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM etf_daily WHERE close IS NULL OR close <= 0").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM etf_daily WHERE trade_date = '2024-06-30'").fetchone()[0] == 0
        nav_28 = conn.execute("SELECT nav FROM etf_daily WHERE trade_date='2024-06-28' AND code='510300'").fetchone()[0]
        assert nav_28 == pytest.approx(3.53)

    # 未提供官方 JJGG 停牌公告时，不再仅凭未来 d < last_d 盲目豁免核心池缺失 -> 严格降级 SHARES_PARTIAL
    NationalTeamAnalyzer(db).recompute_all(min_log_date=days[1])
    assert db.get_daily_log("2024-06-30") is None
    log_no_ann = db.get_daily_log("2024-06-26")
    assert log_no_ann is not None and log_no_ann["data_stage"] == "SHARES_PARTIAL"

    # 接入严格因果 JJGG 官方停牌公告（published_at <= 2024-06-26）后，合法停牌豁免并升格 VERIFIED
    db.upsert_aux_events(
        [
            {
                "event_id": "jjgg_halt:512100:2024-06-25",
                "event_type": "HALT_SPLIT",
                "code": "512100",
                "event_date": "2024-06-26",
                "published_at": "2024-06-25",
                "title": "关于中证1000ETF因持有人大会停牌公告",
                "source": "eastmoney_jjgg",
            }
        ]
    )
    NationalTeamAnalyzer(db).recompute_all(min_log_date=days[1])
    log_halt = db.get_daily_log("2024-06-26")
    assert log_halt is not None and log_halt["data_stage"] == "VERIFIED"

    # 纵深防御：即使外部脏写注入了周日 close=NULL 幽灵行，analyzer 亦绝不生成周日日志或降级停牌日
    db.upsert_etf_daily_rows(
        [{"trade_date": "2024-06-30", "code": e["code"], "nav": 3.52} for e in cfg["etfs"]]
        + [{"trade_date": "2024-06-26", "code": "512100", "nav": 3.52}]
    )
    NationalTeamAnalyzer(db).recompute_all(min_log_date=days[1])
    assert db.get_daily_log("2024-06-30") is None
    assert db.get_daily_log("2024-06-26")["data_stage"] == "VERIFIED"


def test_prod_prelim_partial_preserve_aum_prev_and_missing_share_gap_guard(tmp_path: Path) -> None:
    """验证 MARKET_PRELIM / SHARES_PARTIAL 精确保留前日 A_prev 标尺，且中间交易日缺份额时次日标 gap 不合并两天流量."""
    db = Database(tmp_path / "prelim_gap.db")
    cfg = load_watchlist()
    days = _biz_days(date(2025, 5, 5), 6)
    db.upsert_benchmark_rows(
        [
            {"code": bm["code"], "name": bm["name"], "trade_date": d, "close": 4000.0, "pct_chg": -0.6}
            for bm in cfg["benchmarks"]
            for d in days
        ]
    )
    rows = []
    for e in cfg["etfs"]:
        for i, d in enumerate(days):
            sh: float | None = (100.0 + i * 2.0) * 1e8
            # 1) days[-1] 为 MARKET_PRELIM（全池尚无当日份额）
            if i == len(days) - 1:
                sh = None
            # 2) days[2] 模拟 510300 有行情但缺失份额，days[3] 恢复份额 -> days[3] 必须标 gap 且流量为 NULL
            elif e["code"] == "510300" and i == 2:
                sh = None
            rows.append(
                {
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "trade_date": d,
                    "open": 4.0,
                    "high": 4.05,
                    "low": 3.95,
                    "close": 4.0,
                    "pct_chg": -0.6,
                    "volume": 5e7,
                    "amount": 20e8,
                    "amount_is_estimated": 0,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": -0.6,
                    "total_shares": sh,
                }
            )
    db.upsert_etf_daily_rows(rows)

    analyzer = NationalTeamAnalyzer(db)
    analyzer.recompute_all()

    # 1) 验证缺份额交易日次日不合并两天流量
    r_miss = {r["code"]: r for r in db.get_etf_daily_by_date(days[2])}["510300"]
    r_after = {r["code"]: r for r in db.get_etf_daily_by_date(days[3])}["510300"]
    assert r_miss["flow_status"] == "missing_shares"
    assert r_after["flow_status"] == "gap"
    assert r_after["share_delta"] is None
    assert r_after["net_flow_yi"] is None

    # 2) 验证 MARKET_PRELIM 当日 A_prev 仍准确按前一日 31 只全池计算（~13,392 亿，绝非 0.0）
    log_prelim = db.get_daily_log(days[-1])
    assert log_prelim is not None
    assert log_prelim["data_stage"] == "MARKET_PRELIM"
    assert log_prelim["scale"]["aum_prev_yi"] > 10000.0
    assert log_prelim["scale"]["T_s"] < 120.0
    assert analyzer.get_current_scale()["aum_prev_yi"] > 10000.0


def test_prod_real_turnover_protected_and_manual_alert_flow_recomputes(tmp_path: Path) -> None:
    """验证 upsert_etf_daily_rows 绝不用估算额覆盖真实成交额，且手动模式修改 alert_flow_yi 触发重算与标尺刷新."""
    db = Database(tmp_path / "prot.db")
    cfg = load_watchlist()
    days = _biz_days(date(2025, 6, 2), 4)
    db.upsert_benchmark_rows(
        [
            {"code": bm["code"], "name": bm["name"], "trade_date": d, "close": 4000.0, "pct_chg": 0.1}
            for bm in cfg["benchmarks"]
            for d in days
        ]
    )
    db.upsert_etf_daily_rows(
        [
            {
                "code": e["code"],
                "name": e["name"],
                "exchange": e["exchange"],
                "group_id": e["group"],
                "trade_date": d,
                "open": 4.0,
                "high": 4.05,
                "low": 3.95,
                "close": 4.0,
                "pct_chg": 0.1,
                "volume": 5e7,
                "amount": 20_000_000_000.0,
                "amount_is_estimated": 0,
                "nav": 4.0,
                "acc_nav": 4.0,
                "nav_pct_chg": 0.1,
                "total_shares": 100e8,
            }
            for e in cfg["etfs"]
            for d in days
        ]
    )

    # 模拟瞬时降级至新浪 JSON/腾讯（amount_is_estimated=1，同成交量）：必须保留既有真实成交额与 0 标记！
    db.upsert_etf_daily_rows(
        [
            {
                "code": "510300",
                "trade_date": days[-1],
                "open": 4.0,
                "high": 4.05,
                "low": 3.95,
                "close": 4.0,
                "volume": 5e7,
                "amount": 20_400_000_000.0,
                "amount_is_estimated": 1,
            }
        ]
    )
    row = {r["code"]: r for r in db.get_etf_daily_by_date(days[-1])}["510300"]
    assert row["amount_is_estimated"] == 0
    assert row["amount"] == pytest.approx(20_000_000_000.0)

    # 验证手动模式修改 alert_flow_yi 自动重算并刷新 current_scale
    NationalTeamAnalyzer(db).recompute_all()
    svc = SyncService(db)
    client = TestClient(create_app(db, svc))
    r1 = client.put("/api/settings", json={"auto_calibrate_thresholds": False, "alert_flow_yi": 150.0})
    assert r1.status_code == 200
    assert r1.json()["settings"]["current_scale"]["T_s"] == pytest.approx(150.0)

    r2 = client.put("/api/settings", json={"alert_flow_yi": 95.0})
    assert r2.status_code == 200
    j2 = r2.json()
    assert j2["recompute_message"] != ""
    assert j2["settings"]["current_scale"]["T_s"] == pytest.approx(95.0)
    assert j2["settings"]["current_scale"]["alert_flow_yi"] == pytest.approx(95.0)


def test_prod_top10_pagination_boundary_and_cyrjg_weekend_reconciliation(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证第 max_periods 期跨页时不提前截断，且 cyrjg 周末报告期自动与 <=rd 最近交易日份额对账."""
    from src.fetchers import holdings_ann as ha

    # 构造 12 个报告期：前 11 期每期 9 条共 99 条，第 12 期第 1 条落在第 1 页末尾，第 2~10 条落在第 2 页！
    periods = [f"{yr}-{mm}" for yr in range(2025, 2019, -1) for mm in ("12-31", "06-30")][:12]
    page1_data = []
    for p_idx, rd in enumerate(periods[:11]):
        for rk in range(1, 10):
            page1_data.append({"REPORT_DATE": f"{rd} 00:00:00", "HOLDER_RANK": rk, "ORG_NAME": f"机构{p_idx}_{rk}", "HOLD_SHARE": 1e8, "HOLD_SHARE_RATIO": 1.0})
    page1_data.append({"REPORT_DATE": f"{periods[11]} 00:00:00", "HOLDER_RANK": 1, "ORG_NAME": "机构11_1", "HOLD_SHARE": 1e8, "HOLD_SHARE_RATIO": 1.0})
    assert len(page1_data) == 100

    page2_data = [
        {"REPORT_DATE": f"{periods[11]} 00:00:00", "HOLDER_RANK": rk, "ORG_NAME": f"机构11_{rk}", "HOLD_SHARE": 1e8, "HOLD_SHARE_RATIO": 1.0}
        for rk in range(2, 11)
    ]

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload
            self.text = payload if isinstance(payload, str) else ""

        def json(self):
            return self._payload

    pages_requested: list[str] = []

    def fake_req(method, url, params=None, **kwargs):
        if "RPT_F10_FUND_HOLDERTOP10" in str((params or {}).get("reportName", "")):
            pn = str((params or {}).get("pageNumber", "1"))
            pages_requested.append(pn)
            return _FakeResp({"result": {"data": page1_data if pn == "1" else page2_data}})
        # cyrjg HTML with Sunday 2024-06-30 (matches 2024-06-28=100亿份) and Sunday 2023-12-31 (mismatches 2023-12-29=100亿份)
        html_txt = (
            "<table>"
            "<tr><td>2024-06-30</td><td>80.00%</td><td>20.00%</td><td>0.00%</td><td>100.02</td></tr>"
            "<tr><td>2023-12-31</td><td>80.00%</td><td>20.00%</td><td>0.00%</td><td>125.00</td></tr>"
            "</table>"
        )
        return _FakeResp(html_txt)

    monkeypatch.setattr(ha, "request_with_fallback", fake_req)

    top_rows = ha.fetch_etf_top_holders_one(
        {"code": "510300", "name": "300ETF"},
        entities_cfg=None,
        max_periods=12,
        min_rd="2020-01-01",
    )
    assert pages_requested == ["1", "2"]
    p12_rows = [r for r in top_rows if r["report_date"] == periods[11]]
    assert len(p12_rows) == 10

    cyrjg_rows = ha.fetch_etf_holder_structure_one(
        "510300",
        min_rd="2020-01-01",
        exchange_shares_by_rd={"2024-06-28": 100.0e8, "2023-12-29": 100.0e8},
    )
    by_rd = {r["report_date"]: r for r in cyrjg_rows}
    assert by_rd["2024-06-30"]["reconciled_ok"] == 1
    assert by_rd["2023-12-31"]["reconciled_ok"] == 0
