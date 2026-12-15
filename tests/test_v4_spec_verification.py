"""GJDJK v4.0 锁定规格与独立 5 年离线回测库自动化检验套件。

- 纯数学/规则单元测试（实体去误报、PIT 乱序不漏报、cyrjg 联接口径、拆合份防分红误报、守恒单步与弱通道守卫）在任意环境（含 CI）均执行；
- 真实 5 年离线库审计、M0 原版基线对账、SQL 级截断前缀零前视测试与全模型消融验收在本地存在 data/backtest_5y.db 时全量执行（全程只读，绝不触碰生产库 data/gjdjk.db）。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts.build_backtest_5y import classify_cyrjg_structure
from scripts.eval_v4_5y import (
    BT_DB,
    EXACT_INDEX_MAP,
    OUT_DIR,
    V4_LOCKED_BASE_SPEC,
    _latest_pit_snap,
    classify_entity_clean,
    compute_v4_nt_confidence,
    detect_split_factor,
    evaluate_v4_lamp5_counter_cyclical,
    init_cold_start_inventory,
    load_data,
    simulate_models,
    step_v4_dH,
    update_high_evidence_channel,
)
from src.config import DB_PATH, load_watchlist

HAS_5Y_DB = BT_DB.exists()


def test_clean_entity_classifier_fixes_false_positives_and_captures_truncation() -> None:
    """确认移除“丰利”误匹配商业银行理财，杜绝“华智汇金”误匹配，并兼容东财超长截断与国新新格局."""
    assert classify_entity_clean("恒丰银行股份有限公司-恒裕金理财-丰利系列") == ("", "")
    assert classify_entity_clean("苏州工业园区华智汇金资产管理有限公司-苏华智7号科创50指数增强私募证券投资") == ("", "")
    assert classify_entity_clean("中国人寿保险股份有限公司") == ("", "")
    # 北京诚旸投资按审慎证据原则精确归入 B_CANDIDATE 独立观察层，绝不盲目并入 Tier A/B 主估算
    cy_tier, cy_lbl = classify_entity_clean("北京诚旸投资有限公司-诚旸灵活配置私募证券投资基金")
    assert cy_tier == "B_CANDIDATE"
    assert cy_tier not in ("A_HUIJIN", "B_POLICY")
    assert "北京诚旸" in cy_lbl

    assert classify_entity_clean("中央汇金投资有限责任公司")[0] == "A_HUIJIN"
    assert classify_entity_clean("中央汇金资产管理有限责任公司")[0] == "A_HUIJIN"
    assert classify_entity_clean("易方达基金-中央汇金资产管理有限责任公司-易方达基金-汇金资管单")[0] == "A_HUIJIN"
    assert classify_entity_clean("国新投资有限公司")[0] == "B_POLICY"
    assert classify_entity_clean("国新新格局(北京)私募证券基金管理有限公司-国新央企新发展格局私募证券投资基金")[0] == "B_POLICY"
    assert classify_entity_clean("北京诚通金控投资有限公司")[0] == "B_POLICY"
    assert classify_entity_clean("全国社保基金一一二组合")[0] == "C_LONGTERM"


def test_exact_index_map_covers_all_31_etfs_and_isolates_non_peers() -> None:
    """确认 31 只 ETF 精确跟踪指数全覆盖，且 510180 / 560070 / 560170 严禁跨指数复用对照."""
    cfg = load_watchlist()
    codes = {e["code"] for e in cfg["etfs"]}
    assert codes == set(EXACT_INDEX_MAP.keys())
    assert EXACT_INDEX_MAP["510180"] == "000010"
    assert EXACT_INDEX_MAP["510180"] != EXACT_INDEX_MAP["510050"]
    assert EXACT_INDEX_MAP["560070"] != EXACT_INDEX_MAP["560170"]
    assert EXACT_INDEX_MAP["560070"] != "000001"


def test_pit_resolver_handles_out_of_order_revisions_without_early_break() -> None:
    """验证 PIT 查询去掉 early break：即使旧报告修订晚于新报告发布，也不漏掉已公开的新报告."""
    snaps = [
        {"report_date": "2024-06-30", "published_at": "2024-08-31", "r_ab": 0.60},
        {"report_date": "2024-06-30", "published_at": "2025-05-01", "r_ab": 0.61},
        {"report_date": "2024-12-31", "published_at": "2025-03-31", "r_ab": 0.72},
    ]
    chosen = _latest_pit_snap(snaps, "2025-04-15")
    assert chosen is not None
    assert chosen["report_date"] == "2024-12-31"
    assert chosen["r_ab"] == 0.72


def test_cyrjg_classifier_handles_small_feeder_and_consistent_wide_direct() -> None:
    """验证 cyrjg 就近准则修复 510180 小比例联接误判，并保证 wide(含联接) 与 direct(剔联接) 跨标的一致."""
    # 510180 2026H1: inst+indiv == 100.00%, internal == 0.86% -> 必须判为 inst_includes_internal=1
    inc, wide, direct = classify_cyrjg_structure(96.63, 3.37, 0.86, 44.70)
    assert inc == 1
    assert abs(wide / 1e8 - 43.19) < 0.02
    assert abs(direct / 1e8 - 42.81) < 0.02

    # 510050 2026H1: inst+indiv+internal == 100.01% -> inc=0，且 wide 须加回 internal 达 24.94 亿份
    inc, wide, direct = classify_cyrjg_structure(31.79, 60.99, 7.23, 63.92)
    assert inc == 0
    assert abs(wide / 1e8 - 24.94) < 0.02
    assert abs(direct / 1e8 - 20.32) < 0.02

    # 159919 2026H1: inst+indiv == 100.00%, internal == 20.33% -> inc=1，direct=47.43 与原报 PDF 一致
    inc, wide, direct = classify_cyrjg_structure(88.68, 11.32, 20.33, 69.39)
    assert inc == 1
    assert abs(wide / 1e8 - 61.54) < 0.02
    assert abs(direct / 1e8 - 47.43) < 0.02


def test_split_detector_catches_small_splits_and_blocks_blank_fhsp_dividend() -> None:
    """验证精确折算因子可抓出无 fhsp 文本的中小比例折算，同时严防缺 fhsp 的 >5% 现金分红误报拆份."""
    # 159922 2024-12-02 真实大额分红（implied_a=1.0544 > 1.05，但 sh_ratio=1.012）：即使 fhsp 被清空也绝不误报！
    is_sp, a_t = detect_split_factor(
        p_nav=2.4663, nav=2.3739, nav_pct=0.0149, p_sh=52.207e8, sh=52.847e8, p_cl=2.46, cl=2.37, fhsp=""
    )
    assert not is_sp
    assert a_t == 1.0

    # 510100 2023-02-13 无 fhsp 标注的真实中小比例折算（implied_a=0.8425, sh_ratio=0.8487）：必须精确命中！
    is_sp, a_t = detect_split_factor(
        p_nav=1.1568, nav=1.3835, nav_pct=0.0076, p_sh=11.622e8, sh=9.864e8, p_cl=1.15, cl=1.38, fhsp=""
    )
    assert is_sp
    assert abs(a_t - 0.84249) < 0.001

    # 510310 2024-09-20 2合1 大折算
    is_sp, a_t = detect_split_factor(
        p_nav=1.5977, nav=3.2021, nav_pct=0.0016, p_sh=1218.64e8, sh=623.47e8, p_cl=1.60, cl=3.20, fhsp="拆分"
    )
    assert is_sp
    assert abs(a_t - 0.49975) < 0.001


def test_v4_single_step_conservation_weak_cap_and_pigeonhole_counterexample() -> None:
    """验证 V4_LOCKED 单步满足守恒界、弱通道赔率上限 2.5x，且不复现旧版鸽笼新低日强制卖出失真."""
    # 1. 弱通道（w_prior=0.005, p=0.005）即使高效率+大冲击，归因比例亦受 2.5x 上限约束（<= 1.25%！）
    dH_weak = step_v4_dH(
        D=-30.0, S_prev=300.0, S_now=270.0, H_prev=1.5, w_prior=0.005,
        q_ctl=None, n_ctl=0, eff_E=0.95, amt_est=0, pos_prev=0.90, z_ret=3.0, prem=0.0,
        spec=V4_LOCKED_BASE_SPEC,
    )
    assert -0.45 < dH_weak < 0.0  # <= ~1.25% of -30 = -0.375

    # 2. 极端大赎回守恒界：H_prev=10, S_prev=100, D=-80 -> S_now=20，dH 必须满足 -10 <= dH <= 0
    dH_ext = step_v4_dH(
        D=-80.0, S_prev=100.0, S_now=20.0, H_prev=10.0, w_prior=0.10,
        q_ctl=None, n_ctl=0, eff_E=0.80, amt_est=0, pos_prev=0.85, z_ret=2.0, prem=0.0,
        spec=V4_LOCKED_BASE_SPEC,
    )
    assert -10.0 <= dH_ext <= 0.0
    assert 0.0 <= 10.0 + dH_ext <= 20.0

    # 3. 无 NaN 容错：D=nan 必须返回 0.0 而非 nan
    assert step_v4_dH(
        D=float("nan"), S_prev=100.0, S_now=100.0, H_prev=50.0, w_prior=0.50,
        q_ctl=None, n_ctl=0, eff_E=float("nan"), amt_est=0, pos_prev=0.5, z_ret=0.0, prem=0.0,
        spec=V4_LOCKED_BASE_SPEC,
    ) == 0.0


def test_cold_start_broken_anchor_unit_conversion_and_bounds() -> None:
    """验证 §3.3 Step 2 断锚冷启动严格按 (direct_inst_shares/1e8)/total_shares_yi 换算比例，杜绝 1e8 单位失真."""
    # 510050 @ 2026-09-01: r_named=0.861, 2026-06-30 direct_inst_shares=20.32e8(份), total_shares_yi=63.92(亿份), S0=65.3(亿份)
    res_50 = init_cold_start_inventory(
        S_start_yi=65.3,
        r_named=0.861,
        direct_inst_shares=20.32e8,
        wide_inst_shares=24.94e8,
        struct_total_shares_yi=63.92,
        inst_includes_internal=0,
        reconciled_ok=1,
    )
    assert abs(res_50["r_struct"] - (20.32 / 63.92)) < 1e-4
    assert abs(res_50["r_0"] - (20.32 / 63.92)) < 1e-4
    assert 20.5 < res_50["H_0"] < 21.1  # 若漏除 1e8 会错误顶到 56.2 亿份！
    assert 0.0 <= res_50["L_0"] <= res_50["H_0"] <= res_50["U_0"] <= 65.3

    # 510300 @ 2026-09-01: r_named=0.828, direct_inst_shares=142.2e8, total_shares_yi=230.8, S0=230.0 -> ~141.7 亿份
    res_300 = init_cold_start_inventory(
        S_start_yi=230.0,
        r_named=0.828,
        direct_inst_shares=142.2e8,
        wide_inst_shares=150.0e8,
        struct_total_shares_yi=230.8,
        inst_includes_internal=1,
        reconciled_ok=1,
    )
    assert 141.0 < res_300["H_0"] < 142.5

    # inst_includes_internal == -1 或 reconciled_ok == 0 时保守回退 wide_inst_shares / 1e8 / total_shares_yi
    res_fb = init_cold_start_inventory(
        S_start_yi=65.3,
        r_named=0.861,
        direct_inst_shares=20.32e8,
        wide_inst_shares=24.94e8,
        struct_total_shares_yi=63.92,
        inst_includes_internal=-1,
        reconciled_ok=1,
    )
    assert abs(res_fb["r_struct"] - (24.94 / 63.92)) < 1e-4

    # 缺失 cyrjg 或 total_shares_yi <= 0 时安全退回 r_named，仍满足守恒界
    res_no_struct = init_cold_start_inventory(S_start_yi=100.0, r_named=0.50, struct_total_shares_yi=0.0)
    assert res_no_struct["r_struct"] == 1.0
    assert abs(res_no_struct["H_0"] - 50.0) < 1e-6

    # 边界 S_start_yi = 0 不除零
    res_zero = init_cold_start_inventory(S_start_yi=0.0, r_named=0.80)
    assert res_zero["H_0"] == 0.0 and res_zero["U_0"] == 0.0


def test_dynamic_high_evidence_channel_hysteresis() -> None:
    """验证 §3.2 #4 动态高证据核心通道 E_t^hi 的双阈值滞回、核心 5 日降权与拆合份不变性."""
    # 非核心标的：0.45 进，[0.35, 0.45) 保持前态，< 0.35 出
    in_ch, _ = update_high_evidence_channel(
        is_huijin_core=False, was_in_channel=False, low_streak_prev=0, p_prev=0.44, anchor_r=0.40
    )
    assert in_ch is False
    in_ch, _ = update_high_evidence_channel(
        is_huijin_core=False, was_in_channel=False, low_streak_prev=0, p_prev=0.45, anchor_r=0.40
    )
    assert in_ch is True
    in_ch, _ = update_high_evidence_channel(
        is_huijin_core=False, was_in_channel=True, low_streak_prev=0, p_prev=0.38, anchor_r=0.40
    )
    assert in_ch is True  # 滞回缓冲区保持成员不变
    in_ch, _ = update_high_evidence_channel(
        is_huijin_core=False, was_in_channel=True, low_streak_prev=0, p_prev=0.34, anchor_r=0.40
    )
    assert in_ch is False

    # 拆合份不变性：a_t = 0.5 折算后 (a_t * H)/(a_t * S) == H / S
    p_pre = 45.0 / 100.0
    p_adj = (0.5 * 45.0) / (0.5 * 100.0)
    assert abs(p_pre - p_adj) < 1e-12

    # 静态 huijin_core：仅连续 5 日同时满足 p < 0.25 且 anchor_r < 0.35 才降权
    in_ch, streak = True, 0
    for day in range(4):
        in_ch, streak = update_high_evidence_channel(
            is_huijin_core=True, was_in_channel=in_ch, low_streak_prev=streak, p_prev=0.20, anchor_r=0.30
        )
        assert in_ch is True and streak == day + 1
    # 若 PIT 锚点 >= 0.35 则重置计数不降权
    in_ch_hi_anc, streak_hi_anc = update_high_evidence_channel(
        is_huijin_core=True, was_in_channel=True, low_streak_prev=4, p_prev=0.20, anchor_r=0.40
    )
    assert in_ch_hi_anc is True and streak_hi_anc == 0
    # 第 5 日仍满足双低条件 -> 暂降
    in_ch, streak = update_high_evidence_channel(
        is_huijin_core=True, was_in_channel=True, low_streak_prev=4, p_prev=0.20, anchor_r=0.30
    )
    assert in_ch is False and streak == 5
    # 滞回缓冲：0.30 不恢复，>= 0.35 立即恢复
    in_ch, _ = update_high_evidence_channel(
        is_huijin_core=True, was_in_channel=False, low_streak_prev=5, p_prev=0.30, anchor_r=0.30
    )
    assert in_ch is False
    in_ch, streak = update_high_evidence_channel(
        is_huijin_core=True, was_in_channel=False, low_streak_prev=5, p_prev=0.35, anchor_r=0.30
    )
    assert in_ch is True and streak == 0


def test_v4_direction_aware_nt_confidence_and_lamp5_decoupling() -> None:
    """验证 §3.5 灯 5 彻底去自耦合，以及方向感知 nt_confidence 在反向冲突、UNCERTAIN、零流与 PRELIM(na) 下的严格行为."""
    # 1. 灯 5 去自耦合：中位平盘日（pos60_prev=55%, market_pct=0.0%）即使估算大买 +500 亿也必须保持 neutral！
    l5_mid_huge = evaluate_v4_lamp5_counter_cyclical(
        pos60_prev_pct=55.0, market_pct=0.0, F_hat_yi=500.0, T_m=20.0
    )
    assert l5_mid_huge["state"] == "neutral" and l5_mid_huge["score"] == 24.0

    # 低位逆势托盘亮 buy；高位逢高降温亮 sell；极高位 >=85% 净买警示追涨（neutral 且降分 <= 25）
    l5_low_buy = evaluate_v4_lamp5_counter_cyclical(pos60_prev_pct=25.0, market_pct=-1.2, F_hat_yi=80.0, T_m=20.0)
    assert l5_low_buy["state"] == "buy" and l5_low_buy["score"] >= 74.0
    l5_hi_sell = evaluate_v4_lamp5_counter_cyclical(pos60_prev_pct=82.0, market_pct=0.9, F_hat_yi=-80.0, T_m=20.0)
    assert l5_hi_sell["state"] == "sell" and l5_hi_sell["score"] >= 72.0
    l5_chase = evaluate_v4_lamp5_counter_cyclical(pos60_prev_pct=90.0, market_pct=1.0, F_hat_yi=120.0, T_m=20.0)
    assert l5_chase["state"] == "neutral" and l5_chase["score"] <= 25.0

    # 2. 方向感知综合强度分：反向亮灯必须显式扣分，严禁把买灯与卖灯正向相加
    lamps_aligned = [
        {"id": "nt_flow_signal", "state": "buy", "score": 80.0},
        {"id": "inventory_evidence", "state": "buy", "score": 75.0},
        {"id": "control_residual", "state": "buy", "score": 80.0},
        {"id": "primary_efficiency", "state": "neutral", "score": 35.0},
        {"id": "counter_cyclical_context", "state": "neutral", "score": 24.0},
    ]
    lamps_conflict = [
        {"id": "nt_flow_signal", "state": "buy", "score": 80.0},
        {"id": "inventory_evidence", "state": "buy", "score": 75.0},
        {"id": "control_residual", "state": "sell", "score": 80.0},  # 反向冲突！
        {"id": "primary_efficiency", "state": "neutral", "score": 35.0},
        {"id": "counter_cyclical_context", "state": "neutral", "score": 24.0},
    ]
    sc_aligned = compute_v4_nt_confidence(lamps=lamps_aligned, F_hat_yi=50.0, verdict_code="MODERATE_BUY")
    sc_conflict = compute_v4_nt_confidence(lamps=lamps_conflict, F_hat_yi=50.0, verdict_code="MODERATE_BUY")
    assert sc_aligned == 63.9
    assert sc_conflict == 39.9  # 精确扣除 2 * 0.15 * 80 = 24.0 分！

    # 3. UNCERTAIN 硬封顶 <= 49.0（即便底分 > 49）
    sc_unc = compute_v4_nt_confidence(lamps=lamps_aligned, F_hat_yi=50.0, verdict_code="UNCERTAIN")
    assert sc_unc == 49.0

    # 4. 精确零流 F_hat == 0.0 -> d* = None，硬封顶 <= 45.0，且 neutral 项受 45 封顶约束
    lamps_zero = [
        {"id": "nt_flow_signal", "state": "neutral", "score": 20.0},
        {"id": "inventory_evidence", "state": "neutral", "score": 30.0},
        {"id": "control_residual", "state": "neutral", "score": 30.0},
        {"id": "primary_efficiency", "state": "neutral", "score": 60.0},  # 须截顶至 45
        {"id": "counter_cyclical_context", "state": "neutral", "score": 24.0},
    ]
    sc_zero = compute_v4_nt_confidence(lamps=lamps_zero, F_hat_yi=0.0, verdict_code="QUIET")
    assert sc_zero == round(0.35 * 20 + 0.20 * 30 + 0.15 * 30 + 0.15 * 45 + 0.15 * 24, 1) <= 45.0

    # 5. MARKET_PRELIM（灯 1/3/4 为 na）：na 贡献 0 且永不重归一化
    lamps_prelim = [
        {"id": "nt_flow_signal", "state": "na", "score": 0.0},
        {"id": "inventory_evidence", "state": "buy", "score": 80.0},
        {"id": "control_residual", "state": "na", "score": 0.0},
        {"id": "primary_efficiency", "state": "na", "score": 0.0},
        {"id": "counter_cyclical_context", "state": "buy", "score": 80.0},
    ]
    sc_prelim = compute_v4_nt_confidence(
        lamps=lamps_prelim, F_hat_yi=None, verdict_code="PRELIM_RESCUE", data_stage="MARKET_PRELIM", prelim_dir="buy"
    )
    assert sc_prelim == 28.0  # 0.20*80 + 0.15*80 = 28.0（绝不重归一化虚高至 80.0！）


@pytest.mark.skipif(not HAS_5Y_DB, reason="Offline 5-year backtest DB not present in CI")
def test_backtest_5y_db_integrity_coverage_and_prod_reconciliation() -> None:
    """核验独立 5 年离线库完整性、100% 份额与 NAV 覆盖、同名持有人、cyrjg 零违约及与生产库双表零误差."""
    conn = sqlite3.connect(f"file:{BT_DB}?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        tot_rows, has_sh, has_nav = conn.execute(
            """
            SELECT COUNT(*),
                   SUM(CASE WHEN total_shares IS NOT NULL THEN 1 ELSE 0 END),
                   SUM(CASE WHEN nav IS NOT NULL THEN 1 ELSE 0 END)
            FROM etf_daily WHERE trade_date >= '2021-10-08'
            """
        ).fetchone()
        assert tot_rows >= 33000
        assert has_sh == tot_rows
        assert has_nav == tot_rows

        est_cnt = conn.execute("SELECT COUNT(*) FROM etf_daily WHERE amount_is_estimated = 1").fetchone()[0]
        assert est_cnt / tot_rows < 0.005

        # 588000 2025 年报 10/10 完整保留（含两笔同名中国人寿），且 etf_holdings_raw 总行数精确为 2,852
        hr_cnt = conn.execute("SELECT COUNT(*) FROM etf_holdings_raw").fetchone()[0]
        assert hr_cnt == 2852
        rows_588 = conn.execute(
            "SELECT holder_rank, holder_name, hold_shares FROM etf_holdings_raw WHERE code='588000' AND report_date='2025-12-31' ORDER BY holder_rank"
        ).fetchall()
        assert len(rows_588) == 10
        assert rows_588[0][1] == "中国人寿保险股份有限公司"
        assert rows_588[1][1] == "中国人寿保险股份有限公司"
        assert rows_588[0][2] > 1.6e9 and rows_588[1][2] > 4.8e8

        # 2026-06-30 持有人结构 31/31 全覆盖；510180 必须为 inc=1；全库 wide >= direct 且 0 未归类
        cnt_26 = conn.execute("SELECT COUNT(*) FROM etf_holder_structure WHERE report_date='2026-06-30'").fetchone()[0]
        assert cnt_26 == 31
        inc_510180 = conn.execute(
            "SELECT inst_includes_internal FROM etf_holder_structure WHERE code='510180' AND report_date='2026-06-30'"
        ).fetchone()[0]
        assert inc_510180 == 1
        bad_struct = conn.execute(
            "SELECT COUNT(*) FROM etf_holder_structure WHERE inst_includes_internal = -1 OR wide_inst_shares < direct_inst_shares - 1.0"
        ).fetchone()[0]
        assert bad_struct == 0

        # 2020-2025 全部实名 Tier A+B 持仓对 direct_inst_shares 0 违约
        hr_df = pd.read_sql_query("SELECT code, report_date, holder_name, hold_shares FROM etf_holdings_raw", conn)
        hr_df["tier"] = [classify_entity_clean(x)[0] for x in hr_df["holder_name"]]
        ab = hr_df[hr_df["tier"].isin(["A_HUIJIN", "B_POLICY"])].groupby(["code", "report_date"])["hold_shares"].sum().reset_index(name="H_ab")
        hs = pd.read_sql_query("SELECT code, report_date, direct_inst_shares FROM etf_holder_structure", conn)
        chk = hs.merge(ab, on=["code", "report_date"], how="inner")
        assert ((chk["H_ab"] - chk["direct_inst_shares"]) > 1e6).sum() == 0

        # 与生产库 ETF 与基准重叠日零偏差核验
        if DB_PATH.exists():
            conn.execute(f"ATTACH DATABASE '{DB_PATH}' AS prod")
            n_ov, max_cl_d, max_sh_d = conn.execute(
                """
                SELECT COUNT(*),
                       MAX(ABS(b.close - p.close)),
                       MAX(ABS(b.total_shares - p.total_shares))
                FROM etf_daily b
                JOIN prod.etf_daily p ON b.trade_date = p.trade_date AND b.code = p.code
                WHERE p.total_shares IS NOT NULL AND b.total_shares IS NOT NULL
                """
            ).fetchone()
            assert n_ov >= 7700
            assert max_cl_d == 0.0
            assert max_sh_d == 0.0

            bm_ov, bm_cl_d = conn.execute(
                """
                SELECT COUNT(*), MAX(ABS(b.close - p.close))
                FROM benchmark_daily b
                JOIN prod.benchmark_daily p ON b.trade_date = p.trade_date AND b.code = p.code
                """
            ).fetchone()
            assert bm_ov >= 2400
            assert bm_cl_d == 0.0
    finally:
        conn.close()


@pytest.mark.skipif(not (HAS_5Y_DB and DB_PATH.exists()), reason="Requires local 5y DB and prod DB")
def test_m0_baseline_reproduces_prod_daily_logs() -> None:
    """
    核验离线模型与生产库实盘结果的一致性：
      - 若生产库已升级至 v4.0：既核验 V4_LOCKED 复现生产库 5 年全量 daily_logs（>=1240日），
        又在存在 data/gjdjk_v311_backup.db 时完整复验 M0_v311 对原 v3.1.1 249 日实盘的精确复现；
      - 若生产库仍为 v3.1.1：直接核验 M0_v311 精确复现 249 日实盘。
    """
    data = load_data(BT_DB)
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        prod_logs = pd.read_sql_query(
            "SELECT trade_date, nt_est_mid_yi, meta_json, data_stage FROM daily_logs ORDER BY trade_date",
            conn,
        )
    finally:
        conn.close()

    last_meta_s = str(prod_logs["meta_json"].iloc[-1] or "")
    is_v4_prod = len(prod_logs) >= 1200 and '"estimator_version": "v4.0"' in last_meta_s
    is_v41_prod = len(prod_logs) >= 1200 and any(
        f'"estimator_version": "{p}' in last_meta_s for p in ("v4.1", "v4.2", "v4.3", "v4.4", "v4.5", "v4.6")
    )
    is_modern_prod = is_v4_prod or is_v41_prod

    # 1. 原 v3.1.1 249 日 M0_v311 精确复现核验（生产库本身或备份库）
    v311_backup = DB_PATH.parent / "gjdjk_v311_backup.db"
    m0_target_db = v311_backup if (is_modern_prod and v311_backup.exists()) else (None if is_modern_prod else DB_PATH)
    if m0_target_db is not None:
        m0 = simulate_models(data, model_filter={"M0_v311"})["M0_v311"]
        m0_day = m0.groupby("trade_date")["dF_yi"].sum().reset_index(name="m0_yi")
        c_old = sqlite3.connect(f"file:{m0_target_db}?mode=ro", uri=True)
        try:
            old_logs = pd.read_sql_query("SELECT trade_date, nt_est_mid_yi FROM daily_logs ORDER BY trade_date", c_old)
        finally:
            c_old.close()
        cmp = old_logs.merge(m0_day, on="trade_date", how="inner")
        assert len(cmp) == 249
        assert abs(cmp["m0_yi"].sum() - cmp["nt_est_mid_yi"].sum()) / abs(cmp["nt_est_mid_yi"].sum()) < 0.005
        h1 = cmp[(cmp["trade_date"] >= "2026-01-01") & (cmp["trade_date"] <= "2026-06-30")]
        assert abs(h1["m0_yi"].sum() - h1["nt_est_mid_yi"].sum()) / abs(h1["nt_est_mid_yi"].sum()) < 0.005
        d1127 = cmp[cmp["trade_date"] == "2026-11-27"].iloc[0]
        assert abs(d1127["m0_yi"] - d1127["nt_est_mid_yi"]) < 0.5

    # 2. 若生产库运行 v4.0，核验 V4_LOCKED 精确复现；若已升级至 v4.1（启用 V4_LOCKED_wcap + 17只精选对照池 + JJGG精确披露日），核验 5 年完备性与方向一致性
    if is_v4_prod:
        v4 = simulate_models(data, model_filter={"V4_LOCKED"})["V4_LOCKED"]
        v4_day = v4.groupby("trade_date")["dF_yi"].sum().reset_index(name="v4_yi")
        cmp4 = prod_logs.merge(v4_day, on="trade_date", how="inner")
        assert len(cmp4) >= 1240
        assert (cmp4["data_stage"] == "VERIFIED").all()
        post = cmp4[cmp4["trade_date"] >= "2022-04-01"]
        assert (post["v4_yi"] - post["nt_est_mid_yi"]).abs().max() < 0.5
        d1127 = cmp4[cmp4["trade_date"] == "2026-11-27"].iloc[0]
        assert abs(d1127["v4_yi"] - d1127["nt_est_mid_yi"]) < 0.2
    elif is_v41_prod:
        v4w = simulate_models(data, model_filter={"V4_LOCKED_wcap"})["V4_LOCKED_wcap"]
        v4_day = v4w.groupby("trade_date")["dF_yi"].sum().reset_index(name="v4_yi")
        cmp4 = prod_logs.merge(v4_day, on="trade_date", how="inner")
        assert len(cmp4) >= 1200
        assert (cmp4["data_stage"] == "VERIFIED").all()
        assert (prod_logs["data_stage"] == "VERIFIED").sum() >= 1245
        # v4.1 接入 17 只精选对照池与 JJGG 精确披露日，日频估算与离线 V4_LOCKED_wcap 保持极高相关性（r > 0.99）
        post = cmp4[(cmp4["trade_date"] >= "2022-04-01") & (cmp4["data_stage"] == "VERIFIED")]
        assert float(post["v4_yi"].corr(post["nt_est_mid_yi"])) > 0.99
        assert '"evidence_tier":' in last_meta_s and '"named_anchor_age_days":' in last_meta_s


@pytest.mark.skipif(not HAS_5Y_DB, reason="Offline 5-year backtest DB not present in CI")
def test_v4_5y_physical_invariants_sql_prefix_causality_and_9_scenario_envelope(tmp_path: Path) -> None:
    """验证 V4_LOCKED（含 weak_cap）物理守恒 0 违约、SQL 级截断前缀严格零前视、以及真实 9 情景包络检验."""
    full_data = load_data(BT_DB)
    full_v4 = simulate_models(full_data, model_filter={"V4_LOCKED"})["V4_LOCKED"]

    # 1. 全 5 年 33,547 个标的日严格满足 0 <= L <= H <= U <= S
    s_panel = full_data["panel_df"][["trade_date", "code", "S_yi"]]
    chk = full_v4.merge(s_panel, on=["trade_date", "code"], how="left")
    valid = chk[chk["H_yi"].notna() & chk["S_yi"].notna()]
    assert len(valid) >= 33000
    tol = 1e-6
    assert (
        (valid["L_yi"] < -tol)
        | (valid["H_yi"] < valid["L_yi"] - tol)
        | (valid["U_yi"] < valid["H_yi"] - tol)
        | (valid["U_yi"] > valid["S_yi"] + tol)
    ).sum() == 0

    # 2. SQL 级截断前缀零前视检验（覆盖 2025-06-30 与 2026-06-30 两个关键节点）
    for cutoff in ("2025-06-30", "2026-06-30"):
        tdb = tmp_path / f"trunc_{cutoff}.db"
        shutil.copyfile(BT_DB, tdb)
        conn = sqlite3.connect(str(tdb))
        try:
            conn.execute("DELETE FROM benchmark_daily WHERE trade_date > ?", (cutoff,))
            conn.execute("DELETE FROM etf_daily WHERE trade_date > ?", (cutoff,))
            conn.execute("DELETE FROM etf_holdings_raw WHERE published_at > ?", (cutoff,))
            conn.execute("DELETE FROM etf_holder_structure WHERE published_at > ?", (cutoff,))
            conn.execute("DELETE FROM etf_gross_flows WHERE published_at > ?", (cutoff,))
            conn.commit()
        finally:
            conn.close()

        tv4 = simulate_models(load_data(tdb), model_filter={"V4_LOCKED"})["V4_LOCKED"]
        fv4 = full_v4[full_v4["trade_date"] <= cutoff]
        m = fv4.merge(tv4, on=["trade_date", "code"], suffixes=("_f", "_t"))
        assert len(m) == len(fv4) == len(tv4)
        assert float((m["dF_yi_f"] - m["dF_yi_t"]).abs().max()) == 0.0
        assert float((m["H_yi_f"] - m["H_yi_t"]).abs().max()) == 0.0

    # 3. 验证已生成的 9 情景包络严格宽于 2 情景对角线近似，且全部 21 条库存路径（含 M3 留一法对照）0 违约
    summary = json.loads((OUT_DIR / "eval_summary_5y.json").read_text(encoding="utf-8"))
    assert len(summary["invariant_audit"]) == 21
    assert "V4_LOCKED_no_ctl" in summary["invariant_audit"]
    assert all(v == 0 for v in summary["invariant_audit"].values())
    env = summary["state_machine"]["envelope_stats"]
    assert env["cross_zero_days_9scen"] > env["cross_zero_days_2scen_diag"]
    assert env["median_width_9scen_yi"] > env["median_width_2scen_diag_yi"]
    assert env["max_width_gain_yi"] > 50.0


@pytest.mark.skipif(not HAS_5Y_DB, reason="Offline 5-year backtest DB not present in CI")
def test_v4_5y_splits_and_ablation_artifacts_verify_spec_claims() -> None:
    """核验 15 次真实拆合份检测无误报，以及已生成的 5 年消融报告满足所有 v4.0 锁定验收门槛."""
    data = load_data(BT_DB)
    splits = {(sp["code"], sp["trade_date"]) for sp in data["splits_log"]}
    assert len(splits) == 15
    for must_have in [
        ("510100", "2023-02-13"),
        ("159845", "2023-02-28"),
        ("159629", "2023-06-08"),
        ("159633", "2023-07-07"),
        ("510310", "2024-09-20"),
        ("512100", "2022-09-05"),
    ]:
        assert must_have in splits

    for must_not in [
        ("588000", "2024-09-30"),
        ("159915", "2024-10-08"),
        ("588050", "2026-11-27"),
        ("159922", "2024-12-02"),  # 真实 >5% 大额分红绝不误报
    ]:
        assert must_not not in splits

    summary_path = OUT_DIR / "eval_summary_5y.json"
    assert summary_path.exists()
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    by_m = {r["model"]: r for r in summary["model_summary"]}

    v4 = by_m["V4_LOCKED"]
    v4_no_ctl = by_m["V4_LOCKED_no_ctl"]
    m0 = by_m["M0_v311"]
    m4 = by_m["M4_inv_recon"]
    m5g = by_m["M5_gpt"]

    # 5 年双边实名 MAE 显著优于真实 M0、M4 和 GPT 单边卖出 M5_gpt（且 IS 2022-2024 与 OOS 2025 双优）
    assert v4["held_MAE_F_yi"] < m0["held_MAE_F_yi"] * 0.92
    assert v4["held_MAE_F_yi"] < m4["held_MAE_F_yi"] * 0.85
    assert v4["held_MAE_F_yi"] < m5g["held_MAE_F_yi"] * 0.80
    assert v4["IS_22_24_HeldAbsErr_yi"] < m4["IS_22_24_HeldAbsErr_yi"] * 0.80
    assert v4["OOS_25_HeldAbsErr_yi"] < m4["OOS_25_HeldAbsErr_yi"]
    assert v4["OOS_25_HeldAbsErr_yi"] < m0["OOS_25_HeldAbsErr_yi"] * 0.75

    # M3 同精确指数对照留一法消融：V4_LOCKED (use_ctl=True) 在 MAE、样本内、2025 样本外、2025 下界与 2026H1 四维全面优于 V4_LOCKED_no_ctl
    assert v4["held_MAE_F_yi"] < v4_no_ctl["held_MAE_F_yi"]
    assert v4["all_MAE_F_yi"] < v4_no_ctl["all_MAE_F_yi"]
    assert v4["IS_22_24_HeldAbsErr_yi"] < v4_no_ctl["IS_22_24_HeldAbsErr_yi"]
    assert v4["OOS_25_HeldAbsErr_yi"] < v4_no_ctl["OOS_25_HeldAbsErr_yi"] - 100.0
    assert v4["LB25_CoreViol_yi"] < v4_no_ctl["LB25_CoreViol_yi"] - 20.0
    assert v4["H1_26_CoreWideViol_yi"] < v4_no_ctl["H1_26_CoreWideViol_yi"]
    assert v4["H1_26_CoreDirectViol_yi"] < v4_no_ctl["H1_26_CoreDirectViol_yi"]
    assert v4["H1_26_CoreDirectCnt"] < v4_no_ctl["H1_26_CoreDirectCnt"]

    # 2025 年末下界对称校验：V4_LOCKED 严格优于偏空 M5_gpt
    assert v4["LB25_CoreViol_yi"] < m5g["LB25_CoreViol_yi"] - 10.0

    # 2026H1 跨标的一致宽/剔联接双上界违约较 M4 下降 >= 80%
    assert v4["H1_26_CoreWideViol_yi"] < m4["H1_26_CoreWideViol_yi"] * 0.25
    assert v4["H1_26_CoreDirectViol_yi"] < m4["H1_26_CoreDirectViol_yi"] * 0.20

    # 零匹配误归因大幅收敛
    assert abs(v4["A500_25NovDec_yi"]) < 20.0
    assert abs(v4["588000_1127_yi"]) <= 0.25
    assert v4["zero_both_AbsSum_yi"] < 40.0

    # 第 4 维信号灯（严格对称无偏配对检验）：HI45 与真 5 年全跨度 HI20 均显著 > 50%，收盘溢价 < 50%
    hi45_all = next(r for r in summary["feature_tests"]["paired_table"] if r["regime"] == "ALL_2024_2026_HI45")
    assert hi45_all["eff_win"] >= 58.0
    assert hi45_all["dir_prem_win"] < 50.0
    for reg in summary["feature_tests"]["paired_table"]:
        assert reg["eff_win"] > 55.0

    hi20_all = next(r for r in summary["feature_tests"]["paired_table_full_5y"] if r["regime"] == "ALL_5Y_HI20")
    assert hi20_all["n_days"] >= 1200
    assert hi20_all["eff_win"] >= 58.0
    assert hi20_all["dir_prem_win"] < 50.0


@pytest.mark.skipif(not HAS_5Y_DB, reason="Offline 5-year backtest DB not present in CI")
def test_v4_spec_doc_numbers_and_locked_contracts_consistency() -> None:
    """守卫 docs/GJDJK_v4.0_SPEC.md 关键表行数、M3 留一法实证指标与 6 项锁定契约与真实库/归档完全一致."""
    spec_path = Path(__file__).resolve().parent.parent / "docs" / "GJDJK_v4.0_SPEC.md"
    assert spec_path.exists()
    spec_text = spec_path.read_text(encoding="utf-8")

    # 1. 离线库精确行数与规格书一致性守卫（杜绝 2,863 类笔误）
    conn = sqlite3.connect(f"file:{BT_DB}?mode=ro", uri=True)
    try:
        counts = {
            "benchmark_daily": conn.execute("SELECT COUNT(*) FROM benchmark_daily").fetchone()[0],
            "etf_daily": conn.execute("SELECT COUNT(*) FROM etf_daily").fetchone()[0],
            "etf_daily_shares": conn.execute("SELECT COUNT(*) FROM etf_daily WHERE total_shares IS NOT NULL").fetchone()[0],
            "etf_holdings_raw": conn.execute("SELECT COUNT(*) FROM etf_holdings_raw").fetchone()[0],
            "etf_holder_structure": conn.execute("SELECT COUNT(*) FROM etf_holder_structure").fetchone()[0],
            "etf_gross_flows": conn.execute("SELECT COUNT(*) FROM etf_gross_flows").fetchone()[0],
            "announcements": conn.execute("SELECT COUNT(*) FROM announcements").fetchone()[0],
        }
    finally:
        conn.close()

    assert counts["etf_holdings_raw"] == 2852
    assert "2,863" not in spec_text
    for key, val in counts.items():
        formatted = f"{val:,}" if val >= 1000 else str(val)
        assert f"`{formatted}`" in spec_text, f"Spec doc missing exact count `{formatted}` for {key}"

    # 2. M3 留一法消融指标与库存路径总数一致性守卫
    summary = json.loads((OUT_DIR / "eval_summary_5y.json").read_text(encoding="utf-8"))
    by_m = {r["model"]: r for r in summary["model_summary"]}
    v4 = by_m["V4_LOCKED"]
    v4_no_ctl = by_m["V4_LOCKED_no_ctl"]
    for num_str in [
        f"{v4['held_MAE_F_yi']:.2f}",
        f"{v4['OOS_25_HeldAbsErr_yi']:.1f}",
        f"{v4['LB25_CoreViol_yi']:.2f}",
        f"{v4['H1_26_CoreDirectViol_yi']:.2f}",
        f"{v4_no_ctl['held_MAE_F_yi']:.2f}",
        f"{v4_no_ctl['OOS_25_HeldAbsErr_yi']:.1f}",
        f"{v4_no_ctl['LB25_CoreViol_yi']:.2f}",
        f"{v4_no_ctl['H1_26_CoreDirectViol_yi']:.2f}",
        f"全部 {len(summary['invariant_audit'])} 条库存路径",
    ]:
        assert num_str in spec_text, f"Spec doc missing verified ablation figure: {num_str}"

    # 3. 锁定规格关键契约条款与已核验数值存在性检查（防回退与笔误复发）
    for forbidden_token in [
        "≥44根",
        "41.59",
        "961.5",
        "direct_inst_shares / total_shares_yi",
        "中性 50",
        "方向须与",
    ]:
        assert forbidden_token not in spec_text, f"Spec doc contains stale/contradictory token: {forbidden_token}"

    for required_token in [
        "V4_LOCKED_no_ctl",
        "bars >= 47 and min_hhmm <= '0935' and max_hhmm >= '1455'",
        "方向感知综合强度分",
        "000010",
        "cold_start_broken_anchor",
        "1250",
        "1300",
        "max_periods=12",
        "dataZoom",
        "api_export_logs",
        "0.65%",
        "push2his.eastmoney.com",
        "RemoteDisconnected",
        "py_mini_racer",
        "B_CANDIDATE",
        "北京诚旸投资",
        "(direct_inst_shares / 1e8) / total_shares_yi",
        "sync_service.py",
        "pageSize",
        "45.66",
        "40.66",
        "970.9",
    ]:
        assert required_token in spec_text, f"Spec doc missing locked contract token: {required_token}"
