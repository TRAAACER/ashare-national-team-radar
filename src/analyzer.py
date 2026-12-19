"""GJDJK v4.0 统一量化核心分析引擎（V4_LOCKED）：
1. 精确官方 NAV 拆合份与净流估值（叠加份额方向交叉确认，0 分红/暴涨误报，缺 NAV 时启发式隔离）
2. 严格 PIT（无 early break）双锚点解析（实名 Tier A+B Top-10 + 后实名 cyrjg 直接机构上界）与披露日重放修订（不计入当日交易）
3. 断锚冷启动安全比例截顶初始化（严格 (direct_inst_shares/1e8)/total_shares_yi 单位换算，杜绝 1e8 失真）
4. 守恒库存递推（0 <= L_t <= H_t <= U_t <= S_t）+ 同精确指数对照残差 + 对称真实成交效率/流冲击/双向逆周期调制 + 弱通道 2.5x 赔率守卫（彻底删除旧版鸽笼与零匹配回退）
5. 真实 9 条联合情景路径 (m_buy, m_sell) in {0.5, 1.0, 2.0}^2 + M4 诊断对照留档
6. 无内生性 t-1 AUM 稳健 MAD 双锚标尺（默认 b_s=0.65%/b_m=0.26%，支持 0.60%/0.65%/0.70% 档位）与统一状态机（含 UNCERTAIN 跨零拒判）
7. 带滞回缓冲的动态高证据核心通道 E_t^hi + 固定权重永不重归一化 5 维信号灯（灯 5 去自耦合 + 方向感知 nt_confidence 反向扣分）+ 独立 12 核 tail_badge
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from datetime import datetime
from statistics import median
from typing import Any

from src.config import get_control_etf_map, get_etf_map, get_group_map, load_watchlist
from src.db import Database
from src.direction_engine import (
    INDEX_STYLE_MAP,
    WaveRegimeTracker,
    compute_untruncated_control_residual,
    detect_new_channel_candidates,
    infer_event_market_scope,
    resolve_active_official_events,
)
from src.sidecar_evidence import (
    BEIJING_TZ,
    SIDECAR_VERSION,
    compute_hs300_floorrob_sidecar_series,
    compute_hs300_rob_sidecar_series,
    compute_hs300_sidecar_series,
    compute_reduction_lower_bound_series,
)

from src.analysis_inputs import AnalysisInputs
from src.analysis_reporting import AnalysisReporting
# 原入口继续导出已有常量与函数，研究脚本和测试无需调整导入。
from src.analysis_primitives import (
    V4_LOCKED_BASE_SPEC,
    V45_PROD_SPEC,
    M4_DIAG_SPEC,
    SCENARIO_GRID_9,
    V4_LAMP_WEIGHTS,
    _clamp,
    _is_finite,
    _days_between,
    _signed_days,
    _sample_std,
    _weighted_median,
    _odds,
    _describe_volume_ratio,
    detect_split_factor,
    resolve_pit_snap,
    extract_struct_ratio,
    compute_effective_pit_anchor,
    init_cold_start_inventory,
    step_v4_dH,
    update_high_evidence_channel,
    _compute_adaptive_thresholds,
    evaluate_v4_lamp5_counter_cyclical,
    compute_v4_nt_confidence,
    _compute_causal_series_features,
)


class NationalTeamAnalyzer(AnalysisInputs, AnalysisReporting):
    def __init__(self, db: Database) -> None:
        self.db = db
        self.cfg = load_watchlist()
        self.etf_map = get_etf_map()
        self.control_etf_map = get_control_etf_map()
        self.group_map = get_group_map()
        self.thresholds = self.cfg.get("thresholds", {})
        # 严格 12 只静态汇金宽基核心池（用于 VERIFIED 完备性硬门控与 12 核 tail_badge 口径）
        self.huijin_core_codes: set[str] = {
            c for c, m in self.etf_map.items() if bool(m.get("huijin_core"))
        }
        self.exact_index_map: dict[str, str] = {
            c: str(m.get("exact_index") or self.group_map.get(m.get("group", ""), {}).get("benchmark") or "000300")
            for c, m in self.etf_map.items()
        }
        # v4.6.0 官方公告精确拆合份比例（严格 PIT：仅当 published_at <= trade_date 时生效）
        self.official_split_factors: dict[tuple[str, str], dict[str, Any]] = {}
        for item in self.cfg.get("official_split_factors", []):
            c_sp = str(item.get("code") or "").strip()
            td_sp = str(item.get("trade_date") or "").strip()
            sf_sp = item.get("split_factor")
            pub_sp = str(item.get("published_at") or td_sp).strip()
            if c_sp and td_sp and _is_finite(sf_sp) and float(sf_sp) > 0:
                self.official_split_factors[(c_sp, td_sp)] = {
                    "split_factor": float(sf_sp),
                    "published_at": pub_sp,
                    "source": str(item.get("source") or ""),
                }
        self.latest_scale: dict[str, Any] = {}

    def recompute_all(
        self,
        target_dates: set[str] | None = None,
        min_log_date: str | None = None,
        lease_owner_id: str | None = None,
        enable_wave_regime: bool = True,
        spec_mode: str = "v4.6",
    ) -> int:
        """
        v4.6 全量严格因果重算引擎（兼容 spec_mode='v4_locked' / 'v4.5'）：
          1) 预加载交易日历与 PIT 停牌/拆合公告映射；
          2) Step 1：官方 PIT 折算比例优先 + 精确 NAV 拆合份先于跨日缺口隔离 + 停牌复牌豁免(gap_halt_resume) + 20日中位量比 + 5日尾盘基线 + 真实成交效率；
          3) Step 2 & 3 & 4：单趟因果按日期正序推进（PIT 上市/断锚 + F2 对照池治理 + 9情景库存守恒 + F3 狂热隔离 + Layer 2 三速引擎）；
          4) 只读附挂 B1/B2 独立交叉验证副核（零回灌主库存/方向/告警）；
          5) 单次原子短事务发布 etf_daily 派生列 + etf_inventory_daily + daily_logs（100% 保护 user_notes）。
        """
        raw_rows = self.db.get_all_etf_daily()
        if not raw_rows:
            return 0

        # 预构建交易日历与 PIT 停牌/折算映射（供 Step 1 跨交易日缺口隔离与停牌复牌豁免使用）
        raw_valid_dates = {
            r["trade_date"]
            for r in raw_rows
            if _is_finite(r.get("close")) and float(r["close"]) > 0
        }
        bm_000300_rows = self.db.get_all_benchmarks("000300", limit=None)
        bm_cal_dates = [
            r["trade_date"]
            for r in bm_000300_rows
            if _is_finite(r.get("close")) and float(r["close"]) > 0
        ]
        trading_calendar = sorted(raw_valid_dates | set(bm_cal_dates))
        cal_date_to_idx = {d: i for i, d in enumerate(trading_calendar)}
        halt_split_map = self._load_pit_halt_split_map()

        def _trading_day_gap(d1: str, d2: str) -> int:
            if d1 in cal_date_to_idx and d2 in cal_date_to_idx:
                return cal_date_to_idx[d2] - cal_date_to_idx[d1]
            i1 = bisect.bisect_left(trading_calendar, d1)
            i2 = bisect.bisect_left(trading_calendar, d2)
            return i2 - i1

        def _is_pit_halted(code_h: str, target_d: str) -> bool:
            for pub_d, eff_d, exp_d in halt_split_map.get(code_h, ()):
                if pub_d > target_d:
                    continue
                if exp_d is not None:
                    if exp_d == target_d:
                        return True
                else:
                    if eff_d == target_d or (
                        0 <= _trading_day_gap(pub_d, target_d) <= 3
                        and 0 <= _signed_days(pub_d, target_d) <= 7
                    ):
                        return True
            return False

        by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in raw_rows:
            by_code[r["code"]].append(r)

        derived_updates: list[dict[str, Any]] = []
        enriched_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
        row_idx: dict[tuple[str, str], dict[str, Any]] = {}
        earliest_code_date: dict[str, str] = {}
        latest_code_date: dict[str, str] = {}
        first_share_dates: list[str] = []
        main_zero20: dict[tuple[str, str], float] = {}

        # === Step 1: 精确拆合份、净流、20日中位量比、5日尾盘基线、真实成交效率 ===
        for code, series in by_code.items():
            series.sort(key=lambda x: x["trade_date"])
            amt_window: list[float] = []
            tail_amt_window: list[float] = []
            zero_flow_hist_m: list[int] = []
            prev_share_row: dict[str, Any] | None = None
            prev_trading_had_missing_shares = False
            prev_close_val: float | None = None

            for row in series:
                d = row["trade_date"]
                close = float(row["close"]) if _is_finite(row.get("close")) and float(row["close"]) > 0 else 0.0
                if close <= 0:
                    # 忽略任何无有效收盘价的幽灵行（如周末净值/停牌残留），避免伪造交易日日志或破坏停牌豁免
                    continue
                if code not in earliest_code_date:
                    earliest_code_date[code] = d
                latest_code_date[code] = d

                nav = float(row["nav"]) if _is_finite(row.get("nav")) and float(row["nav"]) > 0 else close
                nav_pct = float(row["nav_pct_chg"]) / 100.0 if _is_finite(row.get("nav_pct_chg")) else None
                fhsp = str(row.get("fhsp") or "")

                pct_chg = row.get("pct_chg")
                if not _is_finite(pct_chg) and prev_close_val and prev_close_val > 0 and close > 0:
                    pct_chg = round((close - prev_close_val) / prev_close_val * 100.0, 3)
                    row["pct_chg"] = pct_chg
                if close > 0:
                    prev_close_val = close

                amt = float(row["amount"]) if _is_finite(row.get("amount")) else 0.0
                amt_est = int(row.get("amount_is_estimated") or 0)
                if len(amt_window) >= 5:
                    med20 = float(median(amt_window[-20:]))
                    amt_ratio = (amt / med20) if med20 > 0 else 1.0
                else:
                    med20 = amt if amt > 0 else None
                    amt_ratio = 1.0 if amt > 0 else None
                if amt > 0:
                    amt_window.append(amt)

                # DB 持久化的近 5 个完整日尾盘基线
                tail_amt = row.get("tail_amount")
                tail_share = row.get("tail_share")
                tail_ma5: float | None = None
                tail_ratio: float | None = row.get("tail_ratio") if _is_finite(row.get("tail_ratio")) else None
                if _is_finite(tail_amt) and _is_finite(tail_share) and float(tail_amt) >= 0:
                    t_amt_f = float(tail_amt)
                    if len(tail_amt_window) >= 2:
                        base_t = sum(tail_amt_window[-5:]) / len(tail_amt_window[-5:])
                        tail_ma5 = round(base_t, 2) if base_t > 0 else None
                        tail_ratio = round(t_amt_f / base_t, 3) if base_t > 0 else None
                    elif tail_ratio and tail_ratio > 0 and t_amt_f > 0:
                        tail_ma5 = round(t_amt_f / tail_ratio, 2)
                    else:
                        tail_ma5 = None
                        tail_ratio = None
                    if t_amt_f > 0:
                        tail_amt_window.append(t_amt_f)
                else:
                    tail_ma5 = None
                    tail_ratio = None

                total_shares = float(row["total_shares"]) if _is_finite(row.get("total_shares")) and float(row["total_shares"]) > 0 else None
                share_delta: float | None = None
                net_flow_yi: float | None = None
                D_yi: float | None = None
                F_yi: float | None = None
                S_prev_yi: float | None = None
                aum_prev_yi: float | None = None
                split_factor = 1.0
                is_split = False
                flow_status = "missing_shares"

                # A_prev = S_{t-1} * P_{t-1} 严格依赖前一日数据，即使当日尚未公布份额（MARKET_PRELIM / SHARES_PARTIAL）也应精确计算
                gap_days_prev: int | None = None
                p_sh = 0.0
                p_cl = close
                p_nav = close
                if prev_share_row is not None:
                    gap_days_prev = _days_between(prev_share_row["trade_date"], d)
                    p_sh = float(prev_share_row["total_shares"])
                    p_cl = float(prev_share_row["close"]) if _is_finite(prev_share_row.get("close")) and float(prev_share_row["close"]) > 0 else close
                    p_nav = float(prev_share_row["nav"]) if _is_finite(prev_share_row.get("nav")) and float(prev_share_row["nav"]) > 0 else p_cl
                    if gap_days_prev <= 12 and not prev_trading_had_missing_shares:
                        S_prev_yi = p_sh / 1e8
                        aum_prev_yi = S_prev_yi * p_nav if p_nav > 0 else None

                if total_shares is not None:
                    first_share_dates.append(d)
                    if prev_share_row is None:
                        flow_status = "missing_prev"
                    elif gap_days_prev is not None and gap_days_prev > 12:
                        flow_status = "gap_too_large"
                    elif prev_trading_had_missing_shares:
                        # 前一交易日有行情但缺失官方份额：严禁将跨多日份额差额合并冒充单日流量，标 gap 且单日流量置 NULL
                        flow_status = "gap"
                    else:
                        # A5: 优先采纳已公开的官方公告精确折算比例（严格 PIT 且经份额同向跳变交叉确认）；
                        # A4 关键顺序：必须先于 elapsed_td > 1 缺口隔离执行拆合份判定，避免拆合停牌复牌日被误标 gap！
                        off_sp = self.official_split_factors.get((code, d))
                        use_official_sp = False
                        if off_sp is not None and off_sp["published_at"] <= d and p_sh > 0 and total_shares > 0:
                            off_a = float(off_sp["split_factor"])
                            sh_ratio_chk = total_shares / p_sh
                            if (sh_ratio_chk - 1.0) * (off_a - 1.0) > 0.0 and abs(sh_ratio_chk / off_a - 1.0) < abs(sh_ratio_chk - 1.0):
                                is_sp, a_t, sp_status = True, off_a, "split_adjusted"
                                use_official_sp = True
                        if not use_official_sp:
                            is_sp, a_t, sp_status = detect_split_factor(
                                p_nav=p_nav,
                                nav=nav,
                                nav_pct=nav_pct,
                                p_sh=p_sh,
                                sh=total_shares,
                                p_cl=p_cl,
                                cl=close,
                                fhsp=fhsp,
                            )
                        is_split = is_sp
                        split_factor = a_t
                        if sp_status == "split_adjusted":
                            adj_prev_sh = a_t * p_sh
                            share_delta = total_shares - adj_prev_sh
                            D_yi = share_delta / 1e8
                            if nav > 0:
                                F_yi = D_yi * nav
                                net_flow_yi = round(F_yi, 3)
                                flow_status = "split_adjusted"
                            else:
                                share_delta = D_yi = None
                                flow_status = "missing_price"
                        elif sp_status == "split":
                            # 缺官方 NAV 复权涨跌幅的启发式折算：隔离当日流量置 NULL
                            flow_status = "split"
                            share_delta = None
                            D_yi = None
                            F_yi = None
                            net_flow_yi = None
                        else:
                            # A4: 非拆合份行若跨过 >=1 个全市场交易日（如持有人大会停牌复牌），隔离多日合并流量置 NULL
                            p_ci = cal_date_to_idx.get(prev_share_row["trade_date"])
                            c_ci = cal_date_to_idx.get(d)
                            if p_ci is not None and c_ci is not None and (c_ci - p_ci) > 1:
                                missed_tds = trading_calendar[p_ci + 1 : c_ci]
                                if missed_tds and all(_is_pit_halted(code, md) for md in missed_tds):
                                    flow_status = "gap_halt_resume"
                                else:
                                    flow_status = "gap"
                                share_delta = None
                                D_yi = None
                                F_yi = None
                                net_flow_yi = None
                            elif nav > 0:
                                share_delta = total_shares - p_sh
                                D_yi = share_delta / 1e8
                                F_yi = D_yi * nav
                                net_flow_yi = round(F_yi, 3)
                                flow_status = "ok"
                            else:
                                flow_status = "missing_price"

                    prev_share_row = {"trade_date": d, "total_shares": total_shares, "close": close, "nav": nav}
                    prev_trading_had_missing_shares = False
                else:
                    if prev_share_row is not None:
                        prev_trading_had_missing_shares = True

                if flow_status in ("ok", "split_adjusted") and D_yi is not None:
                    z20_m = (
                        sum(zero_flow_hist_m[-20:]) / len(zero_flow_hist_m[-20:])
                        if len(zero_flow_hist_m) >= 5
                        else 0.0
                    )
                    main_zero20[(code, d)] = z20_m
                    zero_flow_hist_m.append(1 if abs(float(D_yi)) < 1e-4 else 0)

                eff_ratio: float | None = None
                if F_yi is not None and amt > 0 and amt_est == 0:
                    eff_ratio = round(abs(F_yi) * 1e8 / amt, 6)

                row["amount_ma20"] = round(med20, 2) if med20 is not None else None
                row["amount_ratio"] = round(amt_ratio, 3) if amt_ratio is not None else None
                row["share_delta"] = round(share_delta, 2) if share_delta is not None else None
                row["net_flow_yi"] = net_flow_yi
                row["flow_status"] = flow_status
                row["split_factor"] = round(split_factor, 8)
                row["eff_ratio"] = eff_ratio
                row["tail_ma5"] = tail_ma5
                row["tail_ratio"] = tail_ratio
                # 内部高精度未舍入字段供 V4_LOCKED 引擎使用
                row["_nav_eff"] = nav
                row["_S_yi"] = total_shares / 1e8 if total_shares is not None else None
                row["_S_prev_yi"] = S_prev_yi
                row["_aum_prev_yi"] = aum_prev_yi
                row["_D_yi"] = D_yi
                row["_F_yi"] = F_yi
                row["_a_t"] = split_factor
                row["_is_split"] = is_split
                row["_amt_est"] = amt_est
                row["_exact_index"] = self.exact_index_map.get(code, "000300")

                derived_updates.append(
                    {
                        "trade_date": d,
                        "code": code,
                        "pct_chg": row.get("pct_chg"),
                        "amount_ma20": row["amount_ma20"],
                        "amount_ratio": row["amount_ratio"],
                        "share_delta": row["share_delta"],
                        "net_flow_yi": row["net_flow_yi"],
                        "flow_status": row["flow_status"],
                        "split_factor": row["split_factor"],
                        "eff_ratio": row["eff_ratio"],
                        "tail_ma5": row["tail_ma5"],
                        "tail_ratio": row["tail_ratio"],
                    }
                )
                enriched_by_date[d].append(row)
                row_idx[(code, d)] = row

        # === 构建严格因果基准特征 + ETF 自身复权 NAV 回退 ===
        bm_by_date, bm_feat, etf_self_feat = self._compute_all_causal_benchmarks(by_code)

        def _get_etf_market_feat(code: str, d: str) -> dict[str, float]:
            ex_idx = self.exact_index_map.get(code, "")
            if ex_idx and (ex_idx, d) in bm_feat:
                return bm_feat[(ex_idx, d)]
            # 560070/560170 或 000010 不可得时严禁跨指数借用，回退 ETF 自身复权 NAV 序列
            if (code, d) in etf_self_feat:
                return etf_self_feat[(code, d)]
            return {"close": 0.0, "ret": 0.0, "pos_prev": 0.5, "sigma20_prev": 0.012}

        # === 加载双锚点时间线 ===
        all_holdings_raw_rows = self.db.get_all_holdings_raw()
        if all_holdings_raw_rows:
            named_snaps = self.db.get_holdings_raw_timeline(first_trade_map=earliest_code_date)
        else:
            named_snaps = self.db.get_holdings_timeline()
        struct_snaps = self.db.get_holder_structure_timeline()

        # 本地首个有效份额日（断锚状态 cold_start_broken_anchor 移入逐日循环按 PIT published_at <= d 严格计算）
        d_first_share = min(first_share_dates) if first_share_dates else ""

        settings = self.db.get_settings()
        auto_calibrate = bool(settings.get("auto_calibrate_thresholds", True))
        b_s_pct = float(settings.get("scale_bs_pct", 0.65))
        manual_alert_flow = float(settings.get("alert_flow_yi", 150.0))

        dates_sorted = sorted(enriched_by_date.keys())
        date_to_idx = {d: i for i, d in enumerate(dates_sorted)}
        global_first_date = dates_sorted[0] if dates_sorted else ""
        full_universe_mode = len(earliest_code_date) >= 15

        # 加载精选对照池流率（严格相邻交易日）以及官方主体事件（严格 PIT 零前视）
        control_pool_q = self._load_control_pool_daily_q(trading_calendar=trading_calendar)
        all_pit_announcements = self._load_all_pit_announcements()

        # === Step 2, 3 & 4: 单趟全因果按日期正序推进（9联合情景 + M4 + 对照池治理 + 狂热防护 + Layer 2 三速引擎）===
        base_spec = V4_LOCKED_BASE_SPEC if spec_mode == "v4_locked" else V45_PROD_SPEC
        use_f2_gov = bool(base_spec.get("f2_zombie_governance"))
        use_unclamped_ctl = bool(base_spec.get("unclamped_ctl"))
        use_frenzy_guard = bool(base_spec.get("frenzy_guard"))

        all_paths: dict[str, dict[str, Any]] = {}
        for mb, ms in SCENARIO_GRID_9:
            key = f"b{int(round(mb * 10)):02d}_s{int(round(ms * 10)):02d}"
            all_paths[key] = dict(base_spec, m_buy=mb, m_sell=ms)
        all_paths["M4"] = dict(M4_DIAG_SPEC)
        center_key = "b10_s10"
        grid_keys = [f"b{int(round(mb * 10)):02d}_s{int(round(ms * 10)):02d}" for mb, ms in SCENARIO_GRID_9]

        path_states: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in all_paths}
        ctl_cache: dict[tuple[str, str], tuple[float | None, int, float]] = {}
        day_pit_info: dict[str, dict[str, dict[str, Any]]] = {}
        day_q_by_idx: dict[str, dict[str, tuple[float | None, int, bool]]] = {}
        day_style_base: dict[str, dict[str, float | None]] = {}
        day_etf_inv: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        inventory_rows_to_write: list[dict[str, Any]] = []
        frenzy_dates: set[str] = set()

        # 动态高证据核心通道 E_t^hi 状态（仅依 center 路径严格因果更新）
        hi_channel_state: dict[str, tuple[bool, int]] = {
            c: (c in self.huijin_core_codes, 0) for c in self.etf_map
        }
        day_hi_channel: dict[str, set[str]] = {}

        hist_nt_ratios: list[float] = []
        rolling_F_slots: list[float | None] = []
        rolling_core_F_slots: list[float | None] = []
        rolling_r_ff_slots: list[float | None] = []
        wave_tracker = WaveRegimeTracker(
            cooldown_trading_days=5,
            weekly_wave_mult=2.5,
            confirm_10d_mult=3.5,
            flash_mult=2.0,
        )
        last_valid_aum_by_code: dict[str, tuple[str, float]] = {}
        buy_streak = 0
        sell_streak = 0
        daily_logs_all: dict[str, dict[str, Any]] = {}
        prev_processed_date: str | None = None

        for d in dates_sorted:
            day_rows = enriched_by_date[d]
            # A1: 严格 PIT 断锚冷启动判定（仅读 published_at <= d，兼容遗留快照缺 is_std）与 PIT 汇金实名核心计数
            pit_std_rds = [
                s["report_date"]
                for c, lst in named_snaps.items()
                for s in lst
                if (s.get("published_at") or s["report_date"]) <= d
                and (s.get("is_std", True) or c in self.huijin_core_codes)
            ]
            if not pit_std_rds:
                pit_std_rds = [
                    s["report_date"]
                    for lst in named_snaps.values()
                    for s in lst
                    if (s.get("published_at") or s["report_date"]) <= d
                ]
            max_named_rd_pit = max(pit_std_rds) if pit_std_rds else ""
            cold_start_broken_anchor = bool(
                d_first_share and d_first_share <= d and max_named_rd_pit and d_first_share > max_named_rd_pit
            )
            pit_named_a_core_count = sum(
                1
                for snaps in named_snaps.values()
                if any(
                    (s.get("published_at") or s["report_date"]) <= d
                    and float(s.get("H_a_yi") or s.get("huijin_ratio") or 0.0) > 0.0
                    for s in snaps
                )
            )
            pit_info: dict[str, dict[str, Any]] = {}
            for r in day_rows:
                code = r["code"]
                ns = resolve_pit_snap(named_snaps.get(code, []), d)
                ss = resolve_pit_snap(struct_snaps.get(code, []), d)
                pit_info[code] = compute_effective_pit_anchor(
                    ns=ns,
                    ss=ss,
                    trade_date=d,
                    w_zero=base_spec["w_zero"],
                    cap_w_by_struct=True,
                )
            day_pit_info[d] = pit_info

            # 更新当日动态高证据核心通道 E_t^hi（严格使用 t-1 滞后库存占比 p_prev + 修复后的受限衰减实名锚）
            e_hi_today: set[str] = set()
            center_state_map = path_states[center_key]
            for r in day_rows:
                code = r["code"]
                cst = center_state_map.get(code)
                if cst is not None and cst["S_last"] > 0:
                    p_prev_chan = _clamp(cst["H"] / cst["S_last"], 0.0, 1.0)
                else:
                    p_prev_chan = pit_info[code]["r_ab"] if pit_info[code]["has_match_ab"] else 0.0
                was_in, prev_streak = hi_channel_state.get(code, (code in self.huijin_core_codes, 0))
                new_in, new_streak = update_high_evidence_channel(
                    is_huijin_core=self._is_huijin_core(code),
                    was_in_channel=was_in,
                    low_streak_prev=prev_streak,
                    p_prev=p_prev_chan,
                    anchor_r=pit_info[code]["anchor_r_for_chan"],
                )
                hi_channel_state[code] = (new_in, new_streak)
                if new_in:
                    e_hi_today.add(code)
            day_hi_channel[d] = e_hi_today

            # 整理当日主池同精确指数行（严格依 t-1 PIT 持仓与外生官方事件筛选对照，杜绝按当日正流入 D_t>0 剔除对照带来的单边选择偏差）
            by_idx: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in day_rows:
                if (
                    r["flow_status"] in ("ok", "split_adjusted")
                    and _is_finite(r["_S_prev_yi"])
                    and float(r["_S_prev_yi"]) > 0
                    and _is_finite(r["_D_yi"])
                ):
                    by_idx[r["_exact_index"]].append(r)

            # 仅当短窗内存在外生已执行官方 ETF 事件明确覆盖某低锚指数（且属于 A 股宽基/央企，不含港股）时，排除该指数主池低锚标的防止新通道污染对照
            pit_ev_today = resolve_active_official_events(
                trade_date=d,
                dates_sorted=dates_sorted,
                date_to_idx=date_to_idx,
                announcements=all_pit_announcements,
                window_trading_days=5,
            )
            exog_nc_target_indices: set[str] = set()
            for ev_p in pit_ev_today:
                if ev_p.get("action", "增持") != "增持":
                    continue
                if infer_event_market_scope(ev_p) == "HK_THEME":
                    continue
                for tidx in (ev_p.get("target_indices") or []):
                    exog_nc_target_indices.add(str(tidx))
            excluded_nc_controls: set[str] = {
                r["code"]
                for r in day_rows
                if r["_exact_index"] in exog_nc_target_indices and pit_info[r["code"]]["w_prior"] < 0.05
            }

            hs300_bm_d = bm_by_date.get(d, {}).get("000300") or {}
            hs300_pct_d = float(hs300_bm_d["pct_chg"]) if _is_finite(hs300_bm_d.get("pct_chg")) else 0.0
            hs300_pos60_d = bm_feat.get(("000300", d), {"pos_prev": 0.5})["pos_prev"] * 100.0

            # 整理当日精选对照池（区分纯净标的与商业险资大户污染标的）及宽基风格基线
            style_q_clean: dict[str, list[tuple[float, float]]] = defaultdict(list)
            q_by_idx_d: dict[str, tuple[float | None, int, bool]] = {}
            all_indices_today = set(by_idx.keys()) | {
                ex for (td_c, ex) in control_pool_q.keys() if td_c == d
            }
            for ex_idx in all_indices_today:
                clean_peers_w: list[tuple[float, float]] = []
                risky_peers_w: list[tuple[float, float]] = []
                for pr in by_idx.get(ex_idx, []):
                    pc = pr["code"]
                    if pc in excluded_nc_controls:
                        continue
                    p_info = pit_info[pc]
                    p_hist = p_info["r_ab"] if p_info["has_match_ab"] else 0.0
                    aum_p = float(pr["_aum_prev_yi"]) if _is_finite(pr["_aum_prev_yi"]) else 0.0
                    if p_hist <= 0.15 and aum_p >= 3.0:
                        sp_peer = float(pr["_S_prev_yi"]) * float(pr["_a_t"]) if pr["_is_split"] else float(pr["_S_prev_yi"])
                        if sp_peer > 0:
                            denom = max(0.5, 1.0 - p_hist)
                            d_yi_p = float(pr["_D_yi"])
                            q_j = _clamp((d_yi_p / sp_peer) / denom, -0.50, 0.50)
                            if use_f2_gov:
                                z20_p = main_zero20.get((pc, d), 0.0)
                                is_zz_p = abs(d_yi_p) < 1e-4 and (z20_p > 0.50 or aum_p < 5.0)
                                w_p = 0.35 if is_zz_p else 1.0
                            else:
                                w_p = 1.0
                            clean_peers_w.append((q_j, w_p))
                for cr in control_pool_q.get((d, ex_idx), []):
                    q_l2 = cr.get("q_j_unclamped", cr["q_j"])
                    if use_f2_gov:
                        d_yi_c = float(cr.get("d_yi", 0.0))
                        z20_c = float(cr.get("zero_rate_20d", 0.0))
                        aum_c = float(cr.get("aum_prev_yi", 0.0))
                        is_zz_c = abs(d_yi_c) < 1e-4 and (z20_c > 0.50 or aum_c < 5.0)
                        w_c = 0.35 if is_zz_c else 1.0
                    else:
                        w_c = 1.0
                    if cr["insurer_risk"]:
                        risky_peers_w.append((q_l2, w_c))
                    else:
                        clean_peers_w.append((q_l2, w_c))
                use_peers_w = clean_peers_w if clean_peers_w else risky_peers_w
                if use_f2_gov:
                    q_idx_val = _weighted_median(use_peers_w) if use_peers_w else None
                else:
                    q_idx_val = float(median([v for v, _ in use_peers_w])) if use_peers_w else None

                hi_rel = [
                    float(pr["_D_yi"]) / (float(pr["_S_prev_yi"]) * float(pr["_a_t"]) if pr["_is_split"] else float(pr["_S_prev_yi"]))
                    for pr in by_idx.get(ex_idx, [])
                    if pit_info[pr["code"]]["w_prior"] >= 0.20
                    and (float(pr["_S_prev_yi"]) * float(pr["_a_t"]) if pr["_is_split"] else float(pr["_S_prev_yi"])) > 0
                ]
                whole_surge = bool(
                    q_idx_val is not None
                    and hi_rel
                    and abs(q_idx_val) >= 0.025
                    and (q_idx_val * float(median(hi_rel))) > 0
                    and abs(float(median(hi_rel))) >= 0.025
                )
                q_by_idx_d[ex_idx] = (q_idx_val, len(use_peers_w), whole_surge)
                if clean_peers_w:
                    st_k = INDEX_STYLE_MAP.get(ex_idx, "broad")
                    style_q_clean[st_k].extend(clean_peers_w)

            day_q_by_idx[d] = q_by_idx_d
            if use_f2_gov:
                day_style_base[d] = {
                    st_k: _weighted_median(vals) if vals else None
                    for st_k, vals in style_q_clean.items()
                }
            else:
                day_style_base[d] = {
                    st_k: float(median([v for v, _ in vals])) if vals else None
                    for st_k, vals in style_q_clean.items()
                }

            # 为每只 ETF 构建去自身同精确指数对照 q_ctl（融合主池低控盘 + 精选对照池）
            for r in day_rows:
                code = r["code"]
                ex_idx = r["_exact_index"]
                clean_peers_ew: list[tuple[float, float]] = []
                risky_peers_ew: list[tuple[float, float]] = []
                q_bound = 0.50 if use_unclamped_ctl else 0.10
                for pr in by_idx.get(ex_idx, []):
                    pc = pr["code"]
                    if pc == code or pc in excluded_nc_controls:
                        continue
                    p_info = pit_info[pc]
                    p_hist = p_info["r_ab"] if p_info["has_match_ab"] else 0.0
                    aum_p = float(pr["_aum_prev_yi"]) if _is_finite(pr["_aum_prev_yi"]) else 0.0
                    if p_hist <= 0.15 and aum_p >= 3.0:
                        sp_peer = float(pr["_S_prev_yi"]) * float(pr["_a_t"]) if pr["_is_split"] else float(pr["_S_prev_yi"])
                        if sp_peer > 0:
                            denom = max(0.5, 1.0 - p_hist)
                            d_yi_p = float(pr["_D_yi"])
                            q_j = _clamp((d_yi_p / sp_peer) / denom, -q_bound, q_bound)
                            if use_f2_gov:
                                z20_p = main_zero20.get((pc, d), 0.0)
                                is_zz_p = abs(d_yi_p) < 1e-4 and (z20_p > 0.50 or aum_p < 5.0)
                                w_p = 0.35 if is_zz_p else 1.0
                            else:
                                w_p = 1.0
                            clean_peers_ew.append((q_j, w_p))
                for cr in control_pool_q.get((d, ex_idx), []):
                    q_c_val = cr.get("q_j_unclamped", cr["q_j"]) if use_unclamped_ctl else cr["q_j"]
                    if use_f2_gov:
                        d_yi_c = float(cr.get("d_yi", 0.0))
                        z20_c = float(cr.get("zero_rate_20d", 0.0))
                        aum_c = float(cr.get("aum_prev_yi", 0.0))
                        is_zz_c = abs(d_yi_c) < 1e-4 and (z20_c > 0.50 or aum_c < 5.0)
                        w_c = 0.35 if is_zz_c else 1.0
                    else:
                        w_c = 1.0
                    if cr["insurer_risk"]:
                        risky_peers_ew.append((q_c_val, w_c))
                    else:
                        clean_peers_ew.append((q_c_val, w_c))
                peers_ew = clean_peers_ew if clean_peers_ew else risky_peers_ew
                if use_f2_gov:
                    q_ctl = _weighted_median(peers_ew) if peers_ew else None
                else:
                    q_ctl = float(median([v for v, _ in peers_ew])) if peers_ew else None
                _, _, idx_surge = q_by_idx_d.get(ex_idx, (None, 0, False))
                if use_unclamped_ctl:
                    ctl_dw = 0.50 if (idx_surge and hs300_pos60_d < 75.0 and hs300_pct_d < 3.0) else 1.0
                else:
                    ctl_dw = 0.50 if idx_surge else 1.0
                ctl_cache[(d, code)] = (q_ctl, len(peers_ew), ctl_dw)

            # 逐 ETF 在 10 条路径（9 联合情景 + M4 诊断）上推进守恒状态（先算今日候选步，再做狂热因果门控并提交状态）
            pending_commits: list[dict[str, Any]] = []
            for r in day_rows:
                code = r["code"]
                S_now_raw = r["_S_yi"]
                info = pit_info[code]
                ns = info["ns"]
                ss = info["ss"]
                w_prior = info["w_prior"]

                if not _is_finite(S_now_raw) or float(S_now_raw) <= 0:
                    continue
                S_now = float(S_now_raw)
                a_t = float(r["_a_t"])
                is_sp = bool(r["_is_split"])
                D_raw = r["_D_yi"]
                S_prev_raw = r["_S_prev_yi"]
                nav_eff = float(r["_nav_eff"])
                q_c, n_c, ctl_dw = ctl_cache.get((d, code), (None, 0, 1.0))
                bf = _get_etf_market_feat(code, d)
                z_r = bf["ret"] / bf["sigma20_prev"]

                scen_dF_map: dict[str, float] = {}
                center_rec: dict[str, Any] = {}
                center_p_prev = 0.0
                m4_dF = 0.0
                path_tentatives: dict[str, dict[str, Any]] = {}

                for pkey, spec in all_paths.items():
                    st_map = path_states[pkey]
                    st = st_map.get(code)
                    rev_yi = 0.0
                    p_prev_step = 0.0
                    has_valid_flow = False
                    D_f_val = 0.0

                    if st is None:
                        is_exact_rd = bool(ns and info["has_match_ab"] and ns["report_date"] == d)
                        exact_h = float(ns["H_ab_yi"]) if (ns and _is_finite(ns.get("H_ab_yi"))) else (
                            float(ns["nt_shares"]) / 1e8 if (ns and _is_finite(ns.get("nt_shares"))) else None
                        )
                        ss_for_init = ss if (ss and (not ns or ss["report_date"] >= ns["report_date"])) else None
                        init_res = init_cold_start_inventory(
                            S_start_yi=S_now,
                            r_named=w_prior,
                            direct_inst_shares=ss_for_init.get("direct_inst_shares") if ss_for_init else None,
                            wide_inst_shares=ss_for_init.get("wide_inst_shares") if ss_for_init else None,
                            struct_total_shares_yi=ss_for_init.get("total_shares_yi") if ss_for_init else None,
                            inst_includes_internal=int(ss_for_init.get("inst_includes_internal", -1)) if ss_for_init else -1,
                            reconciled_ok=int(ss_for_init.get("reconciled_ok", 1)) if ss_for_init else 1,
                            exact_named_H_yi=exact_h,
                            is_exact_named_date=is_exact_rd,
                        )
                        H0, L0, U0 = init_res["H_0"], init_res["L_0"], init_res["U_0"]
                        p_prev_step = _clamp(H0 / S_now, 0.0, 1.0) if S_now > 0 else 0.0
                        st = {
                            "H": H0,
                            "L": L0,
                            "U": U0,
                            "S_last": S_now,
                            "r_hot": 0.0,
                            "last_named_rd": ns["report_date"] if ns else "",
                            "last_struct_rd": ss["report_date"] if ss else "",
                            "H_hist": {d: (H0, L0, U0)},
                            "dates_seen": [d],
                        }
                        st_map[code] = st
                        dH_step = 0.0
                        dF_step = 0.0
                        path_tentatives[pkey] = {
                            "is_cold": True,
                            "H_tent": H0,
                            "L_tent": L0,
                            "U_tent": U0,
                            "has_valid_flow": False,
                            "D_f": 0.0,
                            "dH_step": 0.0,
                            "dF_step": 0.0,
                            "rev_yi": 0.0,
                        }
                    else:
                        if is_sp and a_t > 0:
                            st["H"] *= a_t
                            st["L"] *= a_t
                            st["U"] *= a_t
                            st["S_last"] *= a_t
                            st["r_hot"] = float(st.get("r_hot", 0.0)) * a_t

                        # 披露日重放状态修订（不计入当日交易，不回写过去每日预测）
                        if spec.get("use_recon"):
                            need_replay_rd: str | None = None
                            anchor_bounds: tuple[float, float] | None = None
                            is_complete_no_match_replay = False

                            if ns and ns["report_date"] > st["last_named_rd"]:
                                st["last_named_rd"] = ns["report_date"]
                                if ns["report_date"] >= st["dates_seen"][0]:
                                    need_replay_rd = ns["report_date"]
                                    if info["has_match_ab"]:
                                        h_ab = float(ns["H_ab_yi"]) if _is_finite(ns.get("H_ab_yi")) else float(ns.get("nt_shares", 0.0)) / 1e8
                                        anchor_bounds = (h_ab, h_ab)
                                    elif ns.get("status") == "COMPLETE_NO_MATCH" and _is_finite(ns.get("h10_yi")):
                                        anchor_bounds = (0.0, float(ns["h10_yi"]))
                                        is_complete_no_match_replay = True

                            if ss and ss["report_date"] > st["last_struct_rd"]:
                                st["last_struct_rd"] = ss["report_date"]
                                if (not ns or ss["report_date"] > ns["report_date"]) and ss["report_date"] >= st["dates_seen"][0]:
                                    use_dir = (
                                        ss.get("inst_includes_internal") in (0, 1)
                                        and int(ss.get("reconciled_ok", 1)) == 1
                                        and _is_finite(ss.get("direct_inst_yi"))
                                    )
                                    cap_u = float(ss["direct_inst_yi"]) if use_dir else (
                                        float(ss["wide_inst_yi"]) if _is_finite(ss.get("wide_inst_yi")) else None
                                    )
                                    if cap_u is not None:
                                        need_replay_rd = ss["report_date"]
                                        anchor_bounds = (0.0, cap_u)
                                        is_complete_no_match_replay = False

                            if need_replay_rd is not None and anchor_bounds is not None:
                                cand_dates = [dt for dt in st["dates_seen"] if dt <= need_replay_rd]
                                if cand_dates:
                                    anc_d = cand_dates[-1]
                                    H_old_anc, _, _ = st["H_hist"][anc_d]
                                    S_anc = float(row_idx[(code, anc_d)]["_S_yi"])
                                    Lb = _clamp(anchor_bounds[0], 0.0, S_anc)
                                    Ub = _clamp(anchor_bounds[1], Lb, S_anc)
                                    H_rep = _clamp(H_old_anc, Lb, Ub)
                                    L_rep = Lb
                                    rep_hot = 0.0
                                    ss_same = next(
                                        (
                                            x for x in struct_snaps.get(code, [])
                                            if x["report_date"] == need_replay_rd and x["published_at"] <= d
                                        ),
                                        None,
                                    )
                                    if is_complete_no_match_replay and ns and _is_finite(ns.get("h10_yi")):
                                        u_cap_list = [S_anc, 2.5 * float(ns["h10_yi"])]
                                        if ss_same and _is_finite(ss_same.get("wide_inst_yi")):
                                            u_cap_list.append(float(ss_same["wide_inst_yi"]))
                                        U_rep = _clamp(min(u_cap_list), H_rep, S_anc)
                                    elif ns and ns["report_date"] == need_replay_rd and info["has_match_ab"]:
                                        U_rep = (
                                            _clamp(float(ss_same["wide_inst_yi"]), Lb, S_anc)
                                            if (ss_same and _is_finite(ss_same.get("wide_inst_yi")))
                                            else S_anc
                                        )
                                    else:
                                        U_rep = Ub

                                    anc_idx = st["dates_seen"].index(anc_d)
                                    for rep_d in st["dates_seen"][anc_idx + 1:]:
                                        rr = row_idx[(code, rep_d)]
                                        if rr["_is_split"] and float(rr["_a_t"]) > 0:
                                            ra = float(rr["_a_t"])
                                            H_rep *= ra
                                            L_rep *= ra
                                            U_rep *= ra
                                            rep_hot *= ra
                                        if spec.get("frenzy_guard"):
                                            rep_hot *= 0.95
                                        if (
                                            _is_finite(rr["_D_yi"])
                                            and _is_finite(rr["_S_prev_yi"])
                                            and float(rr["_S_prev_yi"]) > 0
                                            and _is_finite(rr["_S_yi"])
                                        ):
                                            rr_sp_adj = float(rr["_S_prev_yi"]) * float(rr["_a_t"]) if rr["_is_split"] else float(rr["_S_prev_yi"])
                                            rr_sn = float(rr["_S_yi"])
                                            rr_d = float(rr["_D_yi"])
                                            d_eff_r = rr_d
                                            if spec.get("frenzy_guard") and rr_d < 0.0 and rep_hot > 0.0:
                                                abs_r = min(rep_hot, abs(rr_d))
                                                rep_hot -= abs_r
                                                d_eff_r = rr_d + abs_r
                                            rq_c, rn_c, r_ctl_dw = ctl_cache.get((rep_d, code), (None, 0, 1.0))
                                            rbf = _get_etf_market_feat(code, rep_d)
                                            rz_r = rbf["ret"] / rbf["sigma20_prev"]
                                            dH_r = step_v4_dH(
                                                D=d_eff_r,
                                                S_prev=rr_sp_adj,
                                                S_now=rr_sn,
                                                H_prev=H_rep,
                                                w_prior=w_prior,
                                                q_ctl=rq_c,
                                                n_ctl=rn_c,
                                                eff_E=rr["eff_ratio"],
                                                amt_est=int(rr["_amt_est"]),
                                                pos_prev=rbf["pos_prev"],
                                                z_ret=rz_r,
                                                spec=spec,
                                                ctl_downweight=r_ctl_dw,
                                            )
                                            if spec.get("frenzy_guard") and rep_d in frenzy_dates and rr_d > 0.0:
                                                dH_r = 0.0
                                                rep_hot += rr_d
                                            H_rep = _clamp(H_rep + dH_r, 0.0, rr_sn)
                                            L_rep = max(0.0, L_rep + min(0.0, rr_d))
                                            U_rep = min(rr_sn, U_rep + max(0.0, rr_d))
                                        elif _is_finite(rr["_S_yi"]) and float(rr["_S_yi"]) > 0:
                                            rr_sn = float(rr["_S_yi"])
                                            H_rep = _clamp(H_rep, 0.0, rr_sn)
                                            L_rep = 0.0
                                            U_rep = rr_sn
                                    if is_sp and a_t > 0:
                                        H_rep *= a_t
                                        L_rep *= a_t
                                        U_rep *= a_t
                                        rep_hot *= a_t
                                    rev_yi = H_rep - st["H"]
                                    st["H"] = H_rep
                                    st["L"] = L_rep
                                    st["U"] = U_rep
                                    st["r_hot"] = rep_hot

                        if spec.get("frenzy_guard"):
                            st["r_hot"] = float(st.get("r_hot", 0.0)) * 0.95

                        if not _is_finite(D_raw) or not _is_finite(S_prev_raw) or float(S_prev_raw) <= 0:
                            p_prev_step = _clamp(st["H"] / st["S_last"], 0.0, 1.0) if st["S_last"] > 0 else 0.0
                            dH_step = 0.0
                            dF_step = 0.0
                            H_tent = _clamp(st["H"], 0.0, S_now)
                            L_tent = 0.0
                            U_tent = S_now
                        else:
                            has_valid_flow = True
                            D_f_val = float(D_raw)
                            D_eff = D_f_val
                            if spec.get("frenzy_guard") and D_f_val < 0.0 and float(st.get("r_hot", 0.0)) > 0.0:
                                absorbed = min(float(st["r_hot"]), abs(D_f_val))
                                st["r_hot"] = float(st["r_hot"]) - absorbed
                                D_eff = D_f_val + absorbed
                            S_prev_adj = float(S_prev_raw) * a_t if is_sp else float(S_prev_raw)
                            p_prev_step = _clamp(st["H"] / S_prev_adj, 0.0, 1.0) if S_prev_adj > 0 else 0.0
                            dH_step = step_v4_dH(
                                D=D_eff,
                                S_prev=S_prev_adj,
                                S_now=S_now,
                                H_prev=st["H"],
                                w_prior=w_prior,
                                q_ctl=q_c,
                                n_ctl=n_c,
                                eff_E=r["eff_ratio"],
                                amt_est=int(r["_amt_est"]),
                                pos_prev=bf["pos_prev"],
                                z_ret=z_r,
                                spec=spec,
                                ctl_downweight=ctl_dw,
                            )
                            H_tent = _clamp(st["H"] + dH_step, 0.0, S_now)
                            L_tent = max(0.0, st["L"] + min(0.0, D_f_val))
                            U_tent = min(S_now, st["U"] + max(0.0, D_f_val))
                            dF_step = dH_step * nav_eff

                        path_tentatives[pkey] = {
                            "is_cold": False,
                            "H_tent": H_tent,
                            "L_tent": L_tent,
                            "U_tent": U_tent,
                            "has_valid_flow": has_valid_flow,
                            "D_f": D_f_val,
                            "dH_step": dH_step,
                            "dF_step": dF_step,
                            "rev_yi": rev_yi,
                        }

                    if pkey == "M4":
                        m4_dF = dF_step
                    else:
                        scen_dF_map[pkey] = dF_step
                        if pkey == center_key:
                            center_p_prev = p_prev_step
                            center_rec = {
                                "H": path_tentatives[pkey]["H_tent"],
                                "L": path_tentatives[pkey]["L_tent"],
                                "U": path_tentatives[pkey]["U_tent"],
                                "rev_yi": rev_yi,
                                "dH": dH_step,
                                "dF": dF_step,
                            }

                ctl_res_pct: float | None = None
                if q_c is not None and _is_finite(D_raw) and _is_finite(S_prev_raw) and float(S_prev_raw) > 0:
                    sp_a = float(S_prev_raw) * a_t if is_sp else float(S_prev_raw)
                    if sp_a > 0:
                        ctl_res_pct = round((float(D_raw) / sp_a - q_c) * 100.0, 4)

                etf_df_lo = min(scen_dF_map.values())
                etf_df_hi = max(scen_dF_map.values())
                inv_entry = {
                    "trade_date": d,
                    "code": code,
                    "anchor_status": info["anchor_status"],
                    "anchor_report_date": info["anchor_report_date"],
                    "w_prior": round(w_prior, 6),
                    "h_est_yi": round(center_rec["H"], 4),
                    "h_low_yi": round(center_rec["L"], 4),
                    "h_high_yi": round(center_rec["U"], 4),
                    "inventory_revision_yi": round(center_rec["rev_yi"], 4),
                    "nt_dH_yi": round(center_rec["dH"], 4),
                    "nt_dF_yi": round(center_rec["dF"], 3),
                    "nt_dF_low_yi": round(etf_df_lo, 3),
                    "nt_dF_high_yi": round(etf_df_hi, 3),
                    "m4_dF_yi": round(m4_dF, 3),
                    "ctl_residual_pct": ctl_res_pct,
                    "_scen_dF": scen_dF_map,
                    "_center_dF_raw": center_rec["dF"],
                    "_m4_dF_raw": m4_dF,
                    "_rev_raw": center_rec["rev_yi"],
                    "_p_prev_for_ctl": center_p_prev,
                    "_has_match_ab": info["has_match_ab"],
                    "_named_rd": info["named_report_date"],
                    "_named_age": info["named_age_days"],
                    "_struct_rd": info["struct_report_date"],
                    "_struct_age": info["struct_age_days"],
                }
                day_etf_inv[d][code] = inv_entry
                pending_commits.append(
                    {
                        "code": code,
                        "S_now": S_now,
                        "inv_entry": inv_entry,
                        "path_tentatives": path_tentatives,
                    }
                )

            if len(day_rows) < 5:
                for pc in pending_commits:
                    c_code = pc["code"]
                    c_snow = pc["S_now"]
                    for pkey, tent in pc["path_tentatives"].items():
                        if not tent["is_cold"]:
                            st = path_states[pkey][c_code]
                            st["H"] = tent["H_tent"]
                            st["L"] = tent["L_tent"]
                            st["U"] = tent["U_tent"]
                            st["S_last"] = c_snow
                            st["H_hist"][d] = (st["H"], st["L"], st["U"])
                            st["dates_seen"].append(d)
                    inventory_rows_to_write.append(pc["inv_entry"])
                continue

            # 固定交易日历槽位对齐：若相邻两个处理日之间存在中间交易日缺数（且非稀疏跨月断档），补入 verified=False 占位槽，严禁借老日凑满 5/10 日；
            # 若间隔 > 25 天（稀疏测试库跨季/跨年断档），同步重置滚动槽位与连买/连卖计数，与 WaveRegimeTracker._reset_on_sparse_gap 对齐。
            if prev_processed_date is not None:
                if _days_between(prev_processed_date, d) <= 25:
                    p_idx = cal_date_to_idx.get(prev_processed_date)
                    c_idx = cal_date_to_idx.get(d)
                    if p_idx is not None and c_idx is not None and c_idx > p_idx + 1:
                        for miss_d in trading_calendar[p_idx + 1 : c_idx]:
                            rolling_F_slots.append(None)
                            rolling_core_F_slots.append(None)
                            rolling_r_ff_slots.append(None)
                            buy_streak = 0
                            sell_streak = 0
                            if enable_wave_regime:
                                wave_tracker.commit_day(
                                    trade_date=miss_d,
                                    data_stage="MISSING",
                                    F_center_raw=None,
                                    T_m=12.0,
                                    T_s=30.0,
                                    final_direction="MISSING",
                                    wave_regime={},
                                )
                else:
                    rolling_F_slots.clear()
                    rolling_core_F_slots.clear()
                    rolling_r_ff_slots.clear()
                    buy_streak = 0
                    sell_streak = 0
            prev_processed_date = d

            # 1. 严格逐代码完备性门控（零前视 PIT：结合官方 listed_date 避免尚未上市核心 ETF 触发前缀降级，优先精确停牌日期匹配）
            row_by_code = {r["code"]: r for r in day_rows}
            expected_codes: list[str] = []
            exempt_halt_codes: list[str] = []
            for code, emeta in self.etf_map.items():
                first_d = earliest_code_date.get(code)
                listed_d = str(emeta.get("listed_date") or "").strip()
                if first_d is None:
                    if full_universe_mode and code in self.huijin_core_codes and (not listed_d or d >= listed_d):
                        expected_codes.append(code)
                elif first_d <= d:
                    if code not in row_by_code:
                        if _is_pit_halted(code, d):
                            exempt_halt_codes.append(code)
                            continue
                    expected_codes.append(code)
            if not expected_codes:
                expected_codes = [r["code"] for r in day_rows]

            def _is_code_share_complete(c: str) -> bool:
                rr = row_by_code.get(c)
                if rr is None:
                    return False
                if rr.get("share_source") == "szse_snapshot":
                    return False
                st_f = rr.get("flow_status")
                if st_f in ("ok", "split_adjusted", "gap_halt_resume"):
                    return True
                if (
                    st_f == "missing_prev"
                    and earliest_code_date.get(c) == d
                    and d > global_first_date
                    and _is_finite(rr.get("total_shares"))
                    and float(rr["total_shares"]) > 0
                ):
                    return True
                return False

            exp_sh = [c for c in expected_codes if self.etf_map.get(c, {}).get("exchange") == "SH"]
            exp_sz = [c for c in expected_codes if self.etf_map.get(c, {}).get("exchange") == "SZ"]
            exp_core = [c for c in expected_codes if c in self.huijin_core_codes]

            sh_ok = [c for c in exp_sh if _is_code_share_complete(c)]
            sz_ok = [c for c in exp_sz if _is_code_share_complete(c)]
            missing_core_codes = sorted(c for c in exp_core if not _is_code_share_complete(c))
            missing_codes = sorted(c for c in expected_codes if not _is_code_share_complete(c))

            sh_ready = len(exp_sh) > 0 and (len(sh_ok) / len(exp_sh)) >= 0.90
            sz_ready = len(exp_sz) > 0 and (len(sz_ok) / len(exp_sz)) >= 0.90
            core_ready = len(exp_core) > 0 and len(missing_core_codes) == 0
            has_any_shares = (len(sh_ok) + len(sz_ok)) >= max(3, int(len(expected_codes) * 0.30))
            completeness_pct = round((len(sh_ok) + len(sz_ok)) / max(1, len(expected_codes)) * 100.0, 1)

            if sh_ready and sz_ready and core_ready:
                data_stage = "VERIFIED"
            elif sh_ready or sz_ready or has_any_shares:
                data_stage = "SHARES_PARTIAL"
            else:
                data_stage = "MARKET_PRELIM"

            # 2. 按完整预期池计算严格前日 t-1 总规模 A_prev（停牌/暂缺标的沿用近15日最后有效规模，防止分母骤缩）
            aum_prev_yi = 0.0
            full_pool_for_aum = set(expected_codes) | set(exempt_halt_codes) | set(row_by_code.keys())
            for code in full_pool_for_aum:
                rr_a = row_by_code.get(code)
                if rr_a is not None and _is_finite(rr_a.get("_aum_prev_yi")) and float(rr_a["_aum_prev_yi"]) > 0:
                    aum_prev_yi += float(rr_a["_aum_prev_yi"])
                elif code in last_valid_aum_by_code:
                    prev_d_a, prev_aum = last_valid_aum_by_code[code]
                    if 0 < _signed_days(prev_d_a, d) <= 15:
                        aum_prev_yi += prev_aum

            for r in day_rows:
                if _is_finite(r.get("_S_yi")) and float(r["_S_yi"]) > 0 and _is_finite(r.get("_nav_eff")) and float(r["_nav_eff"]) > 0:
                    last_valid_aum_by_code[r["code"]] = (d, float(r["_S_yi"]) * float(r["_nav_eff"]))
                elif _is_finite(r.get("_aum_prev_yi")) and float(r["_aum_prev_yi"]) > 0:
                    last_valid_aum_by_code[r["code"]] = (d, float(r["_aum_prev_yi"]))

            day_scale = _compute_adaptive_thresholds(
                auto_enabled=auto_calibrate,
                static_cfg=self.thresholds,
                aum_prev_yi=aum_prev_yi,
                hist_nt_ratios=hist_nt_ratios,
                b_s_pct=b_s_pct,
                manual_alert_flow_yi=manual_alert_flow,
            )
            self.latest_scale = day_scale

            # 3. 聚合 9 情景全池 & 双时钟
            inv_map_d = day_etf_inv.get(d, {})
            pit_map_d = day_pit_info.get(d, {})
            has_flow_rows = any(r.get("_F_yi") is not None for r in day_rows)
            tot_scen_sums = {k: 0.0 for k in grid_keys}
            m4_total_raw = 0.0
            rev_total_raw = 0.0
            direct_cap_active = False
            anchor_dates_used: set[str] = set()
            anchor_ages_used: list[int] = []
            named_anchor_dates_used: set[str] = set()
            named_anchor_ages_used: list[int] = []
            struct_anchor_dates_used: set[str] = set()
            struct_anchor_ages_used: list[int] = []

            for r in day_rows:
                pi_r = pit_map_d.get(r["code"])
                if not pi_r:
                    continue
                if pi_r["anchor_status"] == "STRUCT_ONLY":
                    direct_cap_active = True
                if pi_r.get("anchor_report_date"):
                    ard = pi_r["anchor_report_date"]
                    anchor_dates_used.add(ard)
                    anchor_ages_used.append(max(0, _signed_days(ard, d)))
                if pi_r.get("named_report_date"):
                    named_anchor_dates_used.add(pi_r["named_report_date"])
                    if pi_r.get("named_age_days") is not None:
                        named_anchor_ages_used.append(int(pi_r["named_age_days"]))
                if pi_r.get("struct_report_date"):
                    struct_anchor_dates_used.add(pi_r["struct_report_date"])
                    if pi_r.get("struct_age_days") is not None:
                        struct_anchor_ages_used.append(int(pi_r["struct_age_days"]))

            if has_flow_rows:
                for r in day_rows:
                    code = r["code"]
                    iv = inv_map_d.get(code)
                    if not iv:
                        continue
                    for gk in grid_keys:
                        tot_scen_sums[gk] += iv["_scen_dF"].get(gk, 0.0)
                    m4_total_raw += iv["_m4_dF_raw"]
                    rev_total_raw += iv["_rev_raw"]

                F_center_raw = tot_scen_sums[center_key]
                F_min_raw = min(tot_scen_sums.values())
                F_max_raw = max(tot_scen_sums.values())
                nt_mid = round(F_center_raw, 1)
                nt_low = round(F_min_raw, 1)
                nt_high = round(F_max_raw, 1)
            else:
                F_center_raw = F_min_raw = F_max_raw = None
                nt_mid = nt_low = nt_high = None

            T_m = float(day_scale["T_m"])
            T_s = float(day_scale["T_s"])

            # 计算严格因果 R_ff，并判定 F3 狂热/冲突流入日库存隔离门控
            r_ff_info = (
                compute_untruncated_control_residual(
                    day_rows=day_rows,
                    inv_map=inv_map_d,
                    q_by_idx=day_q_by_idx.get(d, {}),
                    style_base_by_style=day_style_base.get(d, {}),
                )
                if data_stage == "VERIFIED"
                else {
                    "available": False,
                    "r_ff_yi": None,
                    "r_ff_pct": None,
                    "n_indices": 0,
                    "used_style_fallback": False,
                    "whole_index_surge": False,
                }
            )

            is_frenzy_inflow_day = False
            if (
                use_frenzy_guard
                and data_stage == "VERIFIED"
                and F_center_raw is not None
                and F_center_raw >= T_m
                and r_ff_info.get("available")
            ):
                rff_pct_d = r_ff_info.get("r_ff_pct")
                rff_yi_d = r_ff_info.get("r_ff_yi")
                raw_ex_d = r_ff_info.get("raw_excess_pct")
                rff_sign_conf_d = False
                if rff_pct_d is not None:
                    if rff_yi_d is not None:
                        rff_sign_conf_d = float(rff_pct_d) <= -0.35 and float(rff_yi_d) <= -0.30 * T_m
                    else:
                        rff_sign_conf_d = float(rff_pct_d) <= -0.50
                high_frenzy_overtake_d = bool(
                    not rff_sign_conf_d
                    and F_center_raw >= T_s
                    and r_ff_info.get("whole_index_surge")
                    and raw_ex_d is not None
                    and float(raw_ex_d) <= -1.0
                    and (
                        hs300_pos60_d >= 85.0
                        or (
                            hs300_pct_d >= 3.0
                            and (hs300_pos60_d >= 75.0 or (rff_pct_d is not None and float(rff_pct_d) < 0.0))
                        )
                    )
                )
                is_frenzy_inflow_day = bool(rff_sign_conf_d or high_frenzy_overtake_d)
                if is_frenzy_inflow_day:
                    frenzy_dates.add(d)

            # 正式提交当日 10 条路径库存状态（狂热流入日保留当日 nt_est_mid_yi 供 Layer 2 判 CONFLICT，但库存不吸收 D_f>0 而转入 r_hot 缓冲）
            for pc in pending_commits:
                c_code = pc["code"]
                c_snow = pc["S_now"]
                inv_e = pc["inv_entry"]
                for pkey, tent in pc["path_tentatives"].items():
                    if tent["is_cold"]:
                        continue
                    spec_p = all_paths[pkey]
                    st = path_states[pkey][c_code]
                    if (
                        spec_p.get("frenzy_guard")
                        and is_frenzy_inflow_day
                        and tent["has_valid_flow"]
                        and tent["D_f"] > 0.0
                    ):
                        st["r_hot"] = float(st.get("r_hot", 0.0)) + tent["D_f"]
                        st["H"] = _clamp(st["H"], 0.0, c_snow)
                    else:
                        st["H"] = tent["H_tent"]
                    st["L"] = tent["L_tent"]
                    st["U"] = tent["U_tent"]
                    st["S_last"] = c_snow
                    st["H_hist"][d] = (st["H"], st["L"], st["U"])
                    st["dates_seen"].append(d)
                cst_c = path_states[center_key][c_code]
                inv_e["h_est_yi"] = round(cst_c["H"], 4)
                inv_e["h_low_yi"] = round(cst_c["L"], 4)
                inv_e["h_high_yi"] = round(cst_c["U"], 4)
                inventory_rows_to_write.append(inv_e)

            # 核心池当日估算净额与同步计数（供 Layer 2 新通道旁路分支与方向层使用）
            core_rows_d = [r for r in day_rows if self._is_huijin_core(r["code"])]
            core_F_today = sum(
                float(inv_map_d[r["code"]]["_center_dF_raw"])
                for r in core_rows_d
                if r["code"] in inv_map_d and r.get("_F_yi") is not None
            )
            core_sync_buy_today = sum(
                1
                for r in core_rows_d
                if r["code"] in inv_map_d
                and r.get("_F_yi") is not None
                and (float(inv_map_d[r["code"]]["_center_dF_raw"]) >= 1.0 or float(r["_F_yi"]) >= 2.0)
            )

            # 仅对已完备 VERIFIED 日推进历史标尺与连买/连卖；非 VERIFIED 日必须重置 streak 并按严格交易日槽位记 None！
            if data_stage == "VERIFIED" and F_center_raw is not None and F_min_raw is not None and F_max_raw is not None:
                if aum_prev_yi > 500.0:
                    hist_nt_ratios.append(abs(F_center_raw) / aum_prev_yi)
                rolling_F_slots.append(F_center_raw)
                rolling_core_F_slots.append(core_F_today)
                if F_center_raw >= 0.45 * T_m and F_min_raw > 0.0:
                    buy_streak += 1
                    sell_streak = 0
                elif F_center_raw <= -0.45 * T_m and F_max_raw < 0.0:
                    sell_streak += 1
                    buy_streak = 0
                else:
                    buy_streak = 0
                    sell_streak = 0
            else:
                buy_streak = 0
                sell_streak = 0
                rolling_F_slots.append(None)
                rolling_core_F_slots.append(None)

            cum5 = sum(x for x in rolling_F_slots[-5:] if x is not None)
            cum20 = sum(x for x in rolling_F_slots[-20:] if x is not None)
            core_cum5 = sum(x for x in rolling_core_F_slots[-5:] if x is not None)

            streak_info = {
                "buy_streak": buy_streak,
                "sell_streak": sell_streak,
                "nt_5d_yi": round(cum5, 1),
                "nt_20d_yi": round(cum20, 1),
            }

            # Layer 2 前置计算：严格 PIT 短窗官方已执行 ETF 事件、R_ff 槽位、以及 <5% 三阶段新通道候选
            active_official_events = pit_ev_today
            rolling_r_ff_slots.append(
                float(r_ff_info["r_ff_yi"])
                if data_stage == "VERIFIED" and r_ff_info.get("available") and r_ff_info.get("r_ff_yi") is not None
                else None
            )
            clean_q_map_d = {k: v[0] for k, v in day_q_by_idx.get(d, {}).items()}
            new_channel_candidates = (
                detect_new_channel_candidates(
                    day_rows=day_rows,
                    pit_info=day_pit_info.get(d, {}),
                    etf_map=self.etf_map,
                    active_official_events=active_official_events,
                    core_F_yi=core_F_today,
                    core_cum5_yi=core_cum5,
                    core_sync_buy=core_sync_buy_today,
                    T_s=T_s,
                    hs300_pos60_prev=round(hs300_pos60_d, 1),
                    clean_q_by_idx=clean_q_map_d,
                )
                if data_stage == "VERIFIED"
                else []
            )

            r_ff_val_today = (
                float(r_ff_info["r_ff_yi"])
                if data_stage == "VERIFIED" and r_ff_info.get("available") and r_ff_info.get("r_ff_yi") is not None
                else None
            )
            wave_context = (
                wave_tracker.snapshot_for_day(
                    d,
                    F_center_raw if data_stage == "VERIFIED" else None,
                    T_m,
                    T_s,
                    F_min_raw=F_min_raw if data_stage == "VERIFIED" else None,
                    F_max_raw=F_max_raw if data_stage == "VERIFIED" else None,
                    r_ff_yi=r_ff_val_today,
                    scen_sums=tot_scen_sums if (data_stage == "VERIFIED" and has_flow_rows) else None,
                )
                if enable_wave_regime
                else None
            )

            log_obj = self._build_daily_log(
                trade_date=d,
                rows=day_rows,
                inv_map=inv_map_d,
                e_hi_codes=day_hi_channel.get(d, set()),
                benchmarks=bm_by_date.get(d, {}),
                bm_feat=bm_feat,
                data_stage=data_stage,
                sh_ready=sh_ready,
                sz_ready=sz_ready,
                completeness_pct=completeness_pct,
                missing_codes=missing_codes,
                missing_core_codes=missing_core_codes,
                day_scale=day_scale,
                F_center_raw=F_center_raw,
                F_min_raw=F_min_raw,
                F_max_raw=F_max_raw,
                nt_low=nt_low,
                nt_mid=nt_mid,
                nt_high=nt_high,
                m4_total_yi=round(m4_total_raw, 1) if has_flow_rows else None,
                rev_total_yi=round(rev_total_raw, 2),
                direct_cap_active=direct_cap_active,
                cold_start_broken_anchor=cold_start_broken_anchor,
                pit_named_a_core_count=pit_named_a_core_count,
                anchor_dates_used=anchor_dates_used,
                anchor_ages_used=anchor_ages_used,
                named_anchor_dates_used=named_anchor_dates_used,
                named_anchor_ages_used=named_anchor_ages_used,
                struct_anchor_dates_used=struct_anchor_dates_used,
                struct_anchor_ages_used=struct_anchor_ages_used,
                streak_info=streak_info,
                rolling_F_slots=list(rolling_F_slots),
                rolling_r_ff_slots=list(rolling_r_ff_slots),
                active_official_events=active_official_events,
                r_ff_info=r_ff_info,
                new_channel_candidates=new_channel_candidates,
                grid_keys=grid_keys,
                center_key=center_key,
                wave_context=wave_context,
                scen_sums_raw=tot_scen_sums if has_flow_rows else None,
            )
            dl_meta = (log_obj.get("meta") or {}).get("direction_layer") or {}
            day_slot_to_commit = dl_meta.pop("day_slot", None) if isinstance(dl_meta, dict) else None
            if enable_wave_regime:
                wave_tracker.commit_day(
                    trade_date=d,
                    data_stage=data_stage,
                    F_center_raw=F_center_raw,
                    T_m=T_m,
                    T_s=T_s,
                    final_direction=log_obj["verdict_code"],
                    wave_regime=(log_obj.get("meta") or {}).get("wave_regime") or {},
                    F_min_raw=F_min_raw,
                    F_max_raw=F_max_raw,
                    r_ff_yi=r_ff_val_today,
                    scen_sums=tot_scen_sums if (data_stage == "VERIFIED" and has_flow_rows) else None,
                    has_conflict=bool(dl_meta.get("conflict_reasons")),
                    conflict_reasons=dl_meta.get("conflict_reasons") or [],
                    core_sync=dl_meta.get("core_sync") or {},
                    day_slot=day_slot_to_commit,
                )
            daily_logs_all[d] = log_obj

        tail_rev_pending = (target_dates is None) and self.db.needs_tail_rev_recompute()
        if target_dates:
            dates_to_write = [d for d in dates_sorted if d in target_dates and d in daily_logs_all]
        elif min_log_date:
            preserved_noted = set(self.db.get_noted_log_dates_before(min_log_date)) if tail_rev_pending else set()
            dates_to_write = [
                d for d in dates_sorted
                if (d >= min_log_date or d in preserved_noted) and d in daily_logs_all
            ]
        else:
            dates_to_write = [d for d in dates_sorted if d in daily_logs_all]

        # === B1 (V + rob + floorrob) + B2 只读独立交叉验证副核（在 Layer 1/2 全部完成后附挂 meta_json，严格零回灌）===
        sidecar_asof = datetime.now(BEIJING_TZ)
        cutover_date = self.db.get_provenance_cutover_date()
        has_baseline = self.db.get_pre_cutover_baseline() is not None
        common = dict(
            etf_daily_rows=raw_rows, etf_meta=self.etf_map, asof=sidecar_asof,
            provenance_cutover_date=cutover_date, pre_cutover_baseline_registered=has_baseline,
        )
        hs300_args = dict(common, benchmark_000300_rows=bm_000300_rows)
        hs300_sidecar = compute_hs300_sidecar_series(**hs300_args)
        hs300_rob_sidecar = compute_hs300_rob_sidecar_series(**hs300_args)
        hs300_floorrob_sidecar = compute_hs300_floorrob_sidecar_series(**hs300_args)
        reduction_sidecar = compute_reduction_lower_bound_series(holdings_raw_rows=all_holdings_raw_rows, **common)
        for d in dates_to_write:
            lg_meta = daily_logs_all[d].get("meta")
            if isinstance(lg_meta, dict):
                lg_meta["sidecar_evidence"] = {
                    "version": SIDECAR_VERSION,
                    "readonly": True,
                    "hs300_corroboration": hs300_sidecar.get(d),
                    "hs300_corroboration_rob": hs300_rob_sidecar.get(d),
                    "hs300_corroboration_floorrob": hs300_floorrob_sidecar.get(d),
                    "reduction_lower_bound": reduction_sidecar.get(d),
                }

        logs_to_write = [daily_logs_all[d] for d in dates_to_write]

        return self.db.publish_analysis_results(
            derived_rows=derived_updates,
            daily_logs=logs_to_write,
            min_log_date=min_log_date,
            inventory_rows=inventory_rows_to_write,
            lease_owner_id=lease_owner_id,
            clear_tail_rev_flag=(target_dates is None),
        )
