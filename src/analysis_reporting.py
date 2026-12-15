"""读出库存状态，构建当日日志、信号灯、方向、规模及摘要。"""
from __future__ import annotations

from collections import defaultdict
from statistics import median
from typing import Any

from src.analysis_primitives import (
    _clamp, _compute_adaptive_thresholds, _describe_volume_ratio, _is_finite,
    compute_v4_nt_confidence, evaluate_v4_lamp5_counter_cyclical,
)
from src.direction_engine import evaluate_direction_layer


class AnalysisReporting:
    def _build_daily_log(
        self,
        *,
        trade_date: str,
        rows: list[dict[str, Any]],
        inv_map: dict[str, dict[str, Any]],
        e_hi_codes: set[str],
        benchmarks: dict[str, dict[str, Any]],
        bm_feat: dict[tuple[str, str], dict[str, float]],
        data_stage: str,
        sh_ready: bool,
        sz_ready: bool,
        completeness_pct: float,
        missing_codes: list[str],
        missing_core_codes: list[str],
        day_scale: dict[str, Any],
        F_center_raw: float | None,
        F_min_raw: float | None,
        F_max_raw: float | None,
        nt_low: float | None,
        nt_mid: float | None,
        nt_high: float | None,
        m4_total_yi: float | None,
        rev_total_yi: float,
        direct_cap_active: bool,
        cold_start_broken_anchor: bool,
        pit_named_a_core_count: int = 0,
        anchor_dates_used: set[str],
        anchor_ages_used: list[int],
        named_anchor_dates_used: set[str],
        named_anchor_ages_used: list[int],
        struct_anchor_dates_used: set[str],
        struct_anchor_ages_used: list[int],
        streak_info: dict[str, Any],
        rolling_F_slots: list[float | None],
        rolling_r_ff_slots: list[float | None],
        active_official_events: list[dict[str, Any]],
        r_ff_info: dict[str, Any],
        new_channel_candidates: list[dict[str, Any]],
        grid_keys: list[str],
        center_key: str,
        wave_context: dict[str, Any] | None = None,
        scen_sums_raw: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        # 基准与严格因果 60 日位置
        sh_bm = benchmarks.get("000001") or {}
        hs300_bm = benchmarks.get("000300") or {}
        zz1000_bm = benchmarks.get("000852") or {}
        cyb_bm = benchmarks.get("399006") or {}
        hs300_pct = hs300_bm.get("pct_chg")
        sh_pct = sh_bm.get("pct_chg")
        market_pct = float(hs300_pct) if _is_finite(hs300_pct) else (float(sh_pct) if _is_finite(sh_pct) else 0.0)
        hs300_bf = bm_feat.get(("000300", trade_date), {"pos_prev": 0.5, "ret": 0.0, "sigma20_prev": 0.012})
        hs300_pos60_prev = round(hs300_bf["pos_prev"] * 100.0, 1)

        # 量能热度（核心池相对近20日中位数）
        all_giants = [r for r in rows if self.etf_map.get(r["code"], {}).get("core_giant")]
        core_pool_rows = [r for r in rows if self._is_huijin_core(r["code"])]
        vol_strong = float(self.thresholds.get("volume_strong_ratio", 1.80))
        vol_med = float(self.thresholds.get("volume_medium_ratio", 1.35))

        tot_amt_now = sum((r.get("amount") or 0.0) for r in all_giants)
        tot_amt_base = sum((r.get("amount_ma20") or 0.0) for r in all_giants if r.get("amount_ma20"))
        weighted_vol_ratio = (tot_amt_now / tot_amt_base) if tot_amt_base > 0 else 1.0

        core_amt_now = sum((r.get("amount") or 0.0) for r in core_pool_rows)
        core_amt_base = sum((r.get("amount_ma20") or 0.0) for r in core_pool_rows if r.get("amount_ma20"))
        core_vol_ratio = (core_amt_now / core_amt_base) if core_amt_base > 0 else weighted_vol_ratio
        effective_vol_ratio = max(weighted_vol_ratio, core_vol_ratio)
        vol_desc = _describe_volume_ratio(weighted_vol_ratio)

        # 8 大宽基分组聚合（真实 9 情景未舍入路径求和后再取 min/center/max）
        group_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            meta = self.etf_map.get(r["code"], {})
            gid = r.get("group_id") or meta.get("group") or "OTHER"
            group_buckets[gid].append(r)

        group_flows: list[dict[str, Any]] = []
        g_nt_centers_raw: dict[str, float] = {}
        for g_cfg in self.cfg.get("groups", []):
            gid = g_cfg["id"]
            g_rows = group_buckets.get(gid, [])
            flow_rows = [r for r in g_rows if r.get("_F_yi") is not None]
            g_net = round(sum(float(r["_F_yi"]) for r in flow_rows), 2) if flow_rows else None
            g_amt_yi = round(sum((r.get("amount") or 0.0) for r in g_rows) / 1e8, 2)
            g_med_base = sum((r.get("amount_ma20") or 0.0) for r in g_rows if r.get("amount_ma20"))
            g_vol_ratio = round((sum((r.get("amount") or 0.0) for r in g_rows) / g_med_base), 2) if g_med_base > 0 else 1.0

            giants = [r for r in g_rows if self.etf_map.get(r["code"], {}).get("core_giant") and r.get("_F_yi") is not None]
            g_pos = sum(1 for r in giants if float(r["_F_yi"]) >= 0.8)
            g_neg = sum(1 for r in giants if float(r["_F_yi"]) <= -0.8)
            sync_ratio = round(max(g_pos, g_neg) / len(giants), 2) if len(giants) >= 2 else 0.0

            bm_code = g_cfg.get("benchmark", "000300")
            bm_row = benchmarks.get(bm_code) or {}
            idx_pct = bm_row.get("pct_chg")
            idx_pos60 = round(bm_feat.get((bm_code, trade_date), hs300_bf)["pos_prev"] * 100.0, 1)

            if flow_rows:
                g_scens = {k: 0.0 for k in grid_keys}
                for r in flow_rows:
                    iv = inv_map.get(r["code"])
                    if iv:
                        for gk in grid_keys:
                            g_scens[gk] += iv["_scen_dF"].get(gk, 0.0)
                g_c_raw = g_scens[center_key]
                g_nt_centers_raw[gid] = g_c_raw
                g_nt_mid: float | None = round(g_c_raw, 1)
                g_nt_low: float | None = round(min(g_scens.values()), 1)
                g_nt_high: float | None = round(max(g_scens.values()), 1)
            else:
                g_nt_low = g_nt_mid = g_nt_high = None

            group_flows.append(
                {
                    "group_id": gid,
                    "group_name": g_cfg["name"],
                    "benchmark_code": bm_code,
                    "purity": g_cfg.get("purity", ""),
                    "color": g_cfg.get("color", "#2563EB"),
                    "etf_count": len(g_rows),
                    "shares_ready": len(flow_rows),
                    "index_pct": idx_pct,
                    "index_pos60": idx_pos60,
                    "net_flow_yi": g_net,
                    "nt_est_low_yi": g_nt_low,
                    "nt_est_mid_yi": g_nt_mid,
                    "nt_est_high_yi": g_nt_high,
                    "amount_yi": g_amt_yi,
                    "avg_amount_ratio": g_vol_ratio,
                    "volume_desc": _describe_volume_ratio(g_vol_ratio),
                    "giant_sync_ratio": sync_ratio,
                }
            )

        valid_group_flows = [g for g in group_flows if g["net_flow_yi"] is not None]
        if valid_group_flows:
            total_net_flow_yi: float | None = round(sum(float(g["net_flow_yi"]) for g in valid_group_flows), 2)
            gross_inflow_yi: float | None = round(sum(max(0.0, float(g["net_flow_yi"])) for g in valid_group_flows), 2)
            gross_outflow_yi: float | None = round(sum(abs(min(0.0, float(g["net_flow_yi"]))) for g in valid_group_flows), 2)
        else:
            total_net_flow_yi = gross_inflow_yi = gross_outflow_yi = None

        core_flow_rows = [r for r in core_pool_rows if r.get("_F_yi") is not None]
        core_net_flow_yi = round(sum(float(r["_F_yi"]) for r in core_flow_rows), 2) if core_flow_rows else None

        # 国家队分组正负腿（用于 §3.4 统一调仓判定）
        G_in = sum(max(0.0, v) for v in g_nt_centers_raw.values())
        G_out = sum(max(0.0, -v) for v in g_nt_centers_raw.values())

        T_m = float(day_scale["T_m"])
        T_s = float(day_scale["T_s"])
        rot_side = max(12.0, 0.65 * T_m)
        b_st = streak_info.get("buy_streak", 0)
        s_st = streak_info.get("sell_streak", 0)
        cum5 = float(streak_info.get("nt_5d_yi", 0.0))

        # === §3.4 统一方向状态机 ===
        has_rotation = False
        is_pure_rotation = False
        rotation_matched_yi = 0.0
        rotation_desc = ""
        prelim_dir = "neutral"

        if data_stage == "VERIFIED" and F_center_raw is not None and F_min_raw is not None and F_max_raw is not None:
            if G_in >= rot_side and G_out >= rot_side and abs(F_center_raw) <= 0.55 * (G_in + G_out):
                has_rotation = True
                rotation_matched_yi = round(min(G_in, G_out), 1)
                out_groups = sorted(
                    [g for g in group_flows if (g.get("nt_est_mid_yi") or 0.0) <= -5.0],
                    key=lambda x: x["nt_est_mid_yi"],
                )[:2]
                in_groups = sorted(
                    [g for g in group_flows if (g.get("nt_est_mid_yi") or 0.0) >= 5.0],
                    key=lambda x: x["nt_est_mid_yi"],
                    reverse=True,
                )[:2]
                out_txt = "、".join(f"{g['group_name']}({g['nt_est_mid_yi']:+.1f}亿)" for g in out_groups) or "大盘宽基"
                in_txt = "、".join(f"{g['group_name']}({g['nt_est_mid_yi']:+.1f}亿)" for g in in_groups) or "中小/新宽基"
                rotation_desc = f"{out_txt} → {in_txt}（跨指数调仓约 {rotation_matched_yi:.0f}亿）"
                is_pure_rotation = abs(F_center_raw) <= 0.30 * (G_in + G_out) and abs(F_center_raw) < T_s

            if is_pure_rotation:
                verdict_code, verdict_label = "ROTATION", "跨宽基资金调仓"
            elif F_center_raw >= T_s and F_min_raw >= 0.65 * T_m:
                verdict_code, verdict_label = "STRONG_BUY", "疑似国家队大额买入"
            elif F_center_raw <= -T_s and F_max_raw <= -0.65 * T_m:
                verdict_code = "STRONG_SELL"
                verdict_label = "疑似国家队逢高减仓" if hs300_pos60_prev >= 55.0 else "疑似国家队大额卖出"
            elif (F_center_raw >= T_m and F_min_raw > 0.0) or (b_st >= 3 and cum5 >= 1.75 * T_s and F_min_raw > 0.0):
                verdict_code, verdict_label = "MODERATE_BUY", "疑似国家队温和买入"
            elif (F_center_raw <= -T_m and F_max_raw < 0.0) or (s_st >= 3 and cum5 <= -1.75 * T_s and F_max_raw < 0.0):
                verdict_code, verdict_label = "MODERATE_SELL", "疑似国家队温和卖出"
            elif (F_min_raw < 0.0 < F_max_raw) and abs(F_center_raw) >= T_m:
                verdict_code, verdict_label = "UNCERTAIN", "估算分歧较大 · 暂先观察"
            else:
                verdict_code, verdict_label = "QUIET", "暂无明显异动"
        else:
            # 未核实日（MARKET_PRELIM / SHARES_PARTIAL）严禁进入正式方向告警
            if (hs300_pos60_prev <= 40.0 or market_pct <= -0.50) and market_pct <= 0.50:
                prelim_dir = "buy"
            elif hs300_pos60_prev >= 75.0 and market_pct >= 0.0:
                prelim_dir = "sell"
            else:
                prelim_dir = "neutral"

        # === §3.5 固定权重五维透明信号灯（永不重归一化）===
        bs_tag = f"动态标尺({day_scale.get('b_s_pct', 0.65):.2f}%)" if day_scale.get("mode") == "auto" else "手动阈值"

        # --- 灯 1: nt_flow_signal (35%) ---
        if data_stage != "VERIFIED" or F_center_raw is None or F_min_raw is None or F_max_raw is None:
            lamp1 = {
                "id": "nt_flow_signal",
                "name": "国家队估算净买卖",
                "state": "na",
                "score": 0.0,
                "value_text": f"部分覆盖 {completeness_pct:.0f}%" if data_stage == "SHARES_PARTIAL" else "待交易所披露",
                "threshold_text": f"{bs_tag}：温和 ±{T_m:.0f}亿 / 强信号 ±{T_s:.0f}亿",
                "detail": "官方份额尚未全部披露，暂不评分。",
            }
        else:
            abs_f = abs(F_center_raw)
            if verdict_code == "ROTATION":
                l1_state = "neutral"
                l1_score = round(_clamp(58.0 + (G_in + G_out) / 4.0, 58.0, 88.0), 1)
                l1_detail = f"国家队估算净额 {nt_mid:+.1f}亿（情景区间 {nt_low:+.1f}~{nt_high:+.1f}亿），但不同宽基方向对冲约 {rotation_matched_yi:.0f}亿，整体呈调仓结构。"
            elif verdict_code == "UNCERTAIN":
                l1_state = "neutral"
                l1_score = 35.0
                l1_detail = f"国家队中心估算 {nt_mid:+.1f}亿，但各情景区间 [{nt_low:+.1f}, {nt_high:+.1f}]亿 一正一负分歧较大，暂不判定单边方向。"
            elif verdict_code in ("STRONG_BUY", "STRONG_SELL"):
                l1_state = "buy" if F_center_raw > 0 else "sell"
                l1_score = round(_clamp(84.0 + (abs_f - T_s) / max(5.0, T_s * 0.12), 84.0, 100.0), 1)
                l1_detail = f"国家队估算 {nt_mid:+.1f}亿（情景区间 {nt_low:+.1f}~{nt_high:+.1f}亿），突破{bs_tag}强信号线 ±{T_s:.0f}亿且各情景方向一致。"
            elif verdict_code in ("MODERATE_BUY", "MODERATE_SELL"):
                l1_state = "buy" if F_center_raw > 0 else "sell"
                l1_score = round(_clamp(62.0 + max(0.0, abs_f - T_m) / max(1.0, T_s - T_m) * 22.0, 62.0, 84.0), 1)
                l1_detail = f"国家队估算 {nt_mid:+.1f}亿（情景区间 {nt_low:+.1f}~{nt_high:+.1f}亿），达到{bs_tag}温和线 ±{T_m:.0f}亿且各情景方向一致。"
            else:
                l1_state = "neutral"
                l1_score = round(_clamp(abs_f / max(1.0, T_m) * 40.0, 5.0, 40.0), 1)
                l1_detail = f"国家队估算 {nt_mid:+.1f}亿（情景区间 {nt_low:+.1f}~{nt_high:+.1f}亿），处于常态观望区间。"

            if has_rotation and not is_pure_rotation:
                l1_detail += f"（伴随跨宽基对冲约 {rotation_matched_yi:.0f}亿）"
            if b_st >= 3 and cum5 >= 1.75 * T_s and F_min_raw > 0:
                l1_score = min(100.0, round(l1_score + 8.0, 1))
                l1_detail += f"（已连买 {b_st} 日，5日累计 {cum5:+.1f}亿）"
            elif s_st >= 3 and cum5 <= -1.75 * T_s and F_max_raw < 0:
                l1_score = min(100.0, round(l1_score + 8.0, 1))
                l1_detail += f"（已连卖 {s_st} 日，5日累计 {cum5:+.1f}亿）"

            lamp1 = {
                "id": "nt_flow_signal",
                "name": "国家队估算净买卖",
                "state": l1_state,
                "score": l1_score,
                "value_text": f"{nt_mid:+.1f}亿 [{nt_low:+.1f}~{nt_high:+.1f}]",
                "threshold_text": f"{bs_tag}：温和 ±{T_m:.0f}亿 / 强信号 ±{T_s:.0f}亿",
                "detail": l1_detail,
            }

        # --- 灯 2: inventory_evidence (20%)，独立按高证据通道 E_t^hi 与 300 四巨头自身净方向判定 ---
        hs300_giants = [r for r in rows if r["code"] in {"510300", "510310", "510330", "159919"}]
        hi_pool_codes = e_hi_codes if e_hi_codes else self.huijin_core_codes
        if data_stage == "VERIFIED" and F_center_raw is not None:
            F_hi = sum(
                inv_map[c]["_center_dF_raw"]
                for c in hi_pool_codes
                if c in inv_map
            )
            purity = abs(F_hi) / max(abs(F_center_raw), 1.0)
            g300_buy = sum(1 for r in hs300_giants if inv_map.get(r["code"], {}).get("_center_dF_raw", 0.0) >= 1.0)
            g300_sell = sum(1 for r in hs300_giants if inv_map.get(r["code"], {}).get("_center_dF_raw", 0.0) <= -1.0)
            hi_min_amt = max(8.0, 0.45 * T_m)
            hi_buy_sig = (F_hi >= hi_min_amt and (g300_buy >= 3 or purity >= 0.55)) or (g300_buy >= 3 and F_hi > 1.0)
            hi_sell_sig = (F_hi <= -hi_min_amt and (g300_sell >= 3 or purity >= 0.55)) or (g300_sell >= 3 and F_hi < -1.0)
            if hi_buy_sig and not hi_sell_sig:
                l2_state = "buy"
                l2_score = round(_clamp(58.0 + g300_buy * 8.0 + min(purity, 1.0) * 18.0, 60.0, 100.0), 1)
            elif hi_sell_sig and not hi_buy_sig:
                l2_state = "sell"
                l2_score = round(_clamp(58.0 + g300_sell * 8.0 + min(purity, 1.0) * 18.0, 60.0, 100.0), 1)
            else:
                l2_state = "neutral"
                l2_score = round(_clamp(min(purity, 1.0) * 30.0 + max(g300_buy, g300_sell) * 4.0, 10.0, 44.0), 1)
            dom_g300 = g300_buy if l2_state == "buy" else (g300_sell if l2_state == "sell" else max(g300_buy, g300_sell))
            lamp2 = {
                "id": "inventory_evidence",
                "name": "核心持仓验证",
                "state": l2_state,
                "score": l2_score,
                "value_text": f"核心池 {F_hi:+.1f}亿 ({min(100, round(purity * 100))}%) · 沪深300 {dom_g300}/4",
                "threshold_text": f"核心通道占比≥55% 或 沪深300四主力≥3只同步",
                "detail": f"核心重仓通道（{len(hi_pool_codes)}只）贡献 {F_hi:+.1f}亿（占比 {min(100, round(purity * 100))}%），沪深300四只主力 ETF 中 {g300_buy} 买 / {g300_sell} 卖。",
            }
        else:
            vol_spike_300 = sum(1 for r in hs300_giants if (r.get("amount_ratio") or 1.0) >= 1.45)
            hi_rows_p = [r for r in rows if r["code"] in hi_pool_codes]
            vol_spike_hi = sum(1 for r in hi_rows_p if (r.get("amount_ratio") or 1.0) >= 1.45)
            spike_ratio = vol_spike_hi / max(1, len(hi_rows_p))
            if (vol_spike_300 >= 3 or spike_ratio >= 0.45) and prelim_dir in ("buy", "sell"):
                l2_state = prelim_dir
                l2_score = round(_clamp(58.0 + vol_spike_300 * 9.0 + spike_ratio * 20.0, 60.0, 94.0), 1)
            else:
                l2_state = "neutral"
                l2_score = round(_clamp(spike_ratio * 42.0, 10.0, 42.0), 1)
            lamp2 = {
                "id": "inventory_evidence",
                "name": "核心持仓验证",
                "state": l2_state,
                "score": l2_score,
                "value_text": f"沪深300放量 {vol_spike_300}/4 · 核心 {vol_spike_hi}/{max(1, len(hi_rows_p))}",
                "threshold_text": "沪深300四主力 ≥3/4 放量同步",
                "detail": f"份额未全部披露，先看盘面放量：沪深300四主力 {vol_spike_300}/4 放量，核心通道 {vol_spike_hi}/{max(1, len(hi_rows_p))} 放量。",
            }

        # --- 灯 3: control_residual (15%)，跨可用精确指数独立按残差符号亮灯 ---
        if data_stage != "VERIFIED":
            lamp3 = {
                "id": "control_residual",
                "name": "同指数对照资金差",
                "state": "na",
                "score": 0.0,
                "value_text": "待份额核实",
                "threshold_text": "温和 ±0.8% / 强信号 ±1.5%",
                "detail": "官方份额尚未全部披露，暂不评分。",
            }
        else:
            idx_res_buckets: dict[str, list[float]] = defaultdict(list)
            for r in rows:
                code = r["code"]
                iv = inv_map.get(code)
                if not iv or iv.get("ctl_residual_pct") is None:
                    continue
                if (iv.get("w_prior") or 0.0) >= 0.20 or (iv.get("_p_prev_for_ctl") or 0.0) >= 0.20:
                    idx_res_buckets[r["_exact_index"]].append(float(iv["ctl_residual_pct"]))
            idx_medians = [float(median(vals)) for vals in idx_res_buckets.values() if vals]
            if not idx_medians:
                lamp3 = {
                    "id": "control_residual",
                    "name": "同指数对照资金差",
                    "state": "neutral",
                    "score": 30.0,
                    "value_text": "无可用对照池",
                    "threshold_text": "温和 ±0.8% / 强信号 ±1.5%",
                    "detail": "当日暂无可配对的同指数普通 ETF 对照，暂按中性 30 分处理。",
                }
            else:
                ctl_res_pct = float(median(idx_medians))
                if ctl_res_pct >= 1.5:
                    l3_state = "buy"
                    l3_score = round(_clamp(82.0 + (ctl_res_pct - 1.5) * 8.0, 82.0, 100.0), 1)
                elif ctl_res_pct >= 0.8:
                    l3_state = "buy"
                    l3_score = round(_clamp(62.0 + (ctl_res_pct - 0.8) / 0.7 * 20.0, 62.0, 82.0), 1)
                elif ctl_res_pct <= -1.5:
                    l3_state = "sell"
                    l3_score = round(_clamp(82.0 + (abs(ctl_res_pct) - 1.5) * 8.0, 82.0, 100.0), 1)
                elif ctl_res_pct <= -0.8:
                    l3_state = "sell"
                    l3_score = round(_clamp(62.0 + (abs(ctl_res_pct) - 0.8) / 0.7 * 20.0, 62.0, 82.0), 1)
                else:
                    l3_state = "neutral"
                    l3_score = round(_clamp(20.0 + abs(ctl_res_pct) / 0.8 * 22.0, 18.0, 42.0), 1)
                lamp3 = {
                    "id": "control_residual",
                    "name": "同指数对照资金差",
                    "state": l3_state,
                    "score": l3_score,
                    "value_text": f"超额 {ctl_res_pct:+.2f}% ({len(idx_medians)}指数)",
                    "threshold_text": "温和 ±0.8% / 强信号 ±1.5%",
                    "detail": f"核心宽基相对同指数普通 ETF 的超额申赎率中位数为 {ctl_res_pct:+.2f}%（覆盖 {len(idx_medians)} 个指数），用于剔除市场整体情绪干扰。",
                }

        # --- 灯 4: primary_efficiency (15%)，改口为「申赎集中度（散户过滤）」，仅真实成交额 ---
        E_core: float | None = None
        if data_stage != "VERIFIED" or F_center_raw is None:
            lamp4 = {
                "id": "primary_efficiency",
                "name": "申赎集中度（散户过滤）",
                "state": "na",
                "score": 0.0,
                "value_text": "待份额核实",
                "threshold_text": "散户杂波警戒 <15% / 大单集中 ≥38%",
                "detail": "官方份额尚未全部披露，暂不评分。",
            }
        else:
            eff_rows = [
                r for r in rows
                if r["code"] in e_hi_codes
                and int(r.get("_amt_est") or 0) == 0
                and (r.get("amount") or 0.0) > 0
                and r.get("_F_yi") is not None
            ]
            if not eff_rows:
                # 空集兜底回退静态 12 只 huijin_core 真实成交额
                eff_rows = [
                    r for r in core_pool_rows
                    if int(r.get("_amt_est") or 0) == 0
                    and (r.get("amount") or 0.0) > 0
                    and r.get("_F_yi") is not None
                ]
            if not eff_rows:
                lamp4 = {
                    "id": "primary_efficiency",
                    "name": "申赎集中度（散户过滤）",
                    "state": "na",
                    "score": 0.0,
                    "value_text": "成交额为估算值，暂不评分",
                    "threshold_text": "散户杂波警戒 <15% / 大单集中 ≥38%",
                    "detail": "核心池成交额为估算值，本项暂不评分。",
                }
            else:
                sum_flow_yuan = sum(abs(float(r["_F_yi"])) * 1e8 for r in eff_rows)
                sum_amt_yuan = sum(float(r["amount"]) for r in eff_rows)
                E_core = sum_flow_yuan / sum_amt_yuan if sum_amt_yuan > 0 else 0.0
                above_noise = abs(F_center_raw) >= 0.45 * T_m
                if above_noise and E_core >= 0.50:
                    l4_state = "buy" if F_center_raw > 0 else "sell"
                    l4_score = round(_clamp(84.0 + (E_core - 0.50) * 50.0, 84.0, 100.0), 1)
                    l4_detail = f"核心池（{len(eff_rows)}只）申赎集中度 {E_core*100:.1f}%，明显高于散户分散交易阈值（15%），资金集中特征明显。"
                elif above_noise and E_core >= 0.38:
                    l4_state = "buy" if F_center_raw > 0 else "sell"
                    l4_score = round(_clamp(62.0 + (E_core - 0.38) / 0.12 * 22.0, 62.0, 84.0), 1)
                    l4_detail = f"核心池（{len(eff_rows)}只）申赎集中度 {E_core*100:.1f}%，高于常态换手水平。"
                else:
                    l4_state = "neutral"
                    l4_score = round(_clamp((E_core / 0.38) * 38.0, 12.0, 42.0), 1)
                    if above_noise and E_core < 0.15:
                        l4_detail = f"核心池申赎集中度仅 {E_core*100:.1f}%（低于 15%），散户零散换手偏多，触发杂波过滤。"
                    elif not above_noise and E_core >= 0.38:
                        l4_detail = f"核心池申赎集中度 {E_core*100:.1f}%，但当日估算净额仅 {nt_mid:+.1f}亿，规模偏小暂按中性观察。"
                    else:
                        l4_detail = f"核心池（{len(eff_rows)}只）申赎集中度 {E_core*100:.1f}%，处于常态换手区间。"
                lamp4 = {
                    "id": "primary_efficiency",
                    "name": "申赎集中度（散户过滤）",
                    "state": l4_state,
                    "score": l4_score,
                    "value_text": f"集中度 {E_core*100:.1f}% ({len(eff_rows)}只)",
                    "threshold_text": "散户杂波警戒 <15% / 大单集中 ≥38%",
                    "detail": l4_detail,
                }

        # --- 灯 5: counter_cyclical_context (15%)，严格因果 pos60_prev + 彻底去自耦合 ---
        lamp5 = evaluate_v4_lamp5_counter_cyclical(
            pos60_prev_pct=hs300_pos60_prev,
            market_pct=market_pct,
            F_hat_yi=F_center_raw,
            T_m=T_m,
            vol_ratio=effective_vol_ratio,
            data_stage=data_stage,
        )

        lamps = [lamp1, lamp2, lamp3, lamp4, lamp5]

        # 未核实日结论补全（需借助 lamp2/lamp5 盘面初判结果）
        if data_stage != "VERIFIED":
            if data_stage == "SHARES_PARTIAL":
                verdict_code = "SHARES_PARTIAL"
                verdict_label = f"部分份额待补全（{completeness_pct:.0f}%）"
            else:
                buy_lamps_p = sum(1 for l in lamps if l["state"] == "buy")
                sell_lamps_p = sum(1 for l in lamps if l["state"] == "sell")
                if buy_lamps_p >= 2 and effective_vol_ratio >= vol_med:
                    verdict_code, verdict_label = "PRELIM_RESCUE", "盘面放量疑似买入（待份额核实）"
                elif sell_lamps_p >= 2 and effective_vol_ratio >= vol_strong and hs300_pos60_prev >= 75.0:
                    verdict_code, verdict_label = "PRELIM_SELL", "盘面放量疑似卖出（待份额核实）"
                elif effective_vol_ratio >= vol_med:
                    verdict_code, verdict_label = "PRELIM_WATCH", "盘面显著放量（待份额核实）"
                else:
                    verdict_code, verdict_label = "QUIET", "盘面平稳（待份额核实）"

        # 方向感知综合强度分（永不重归一化，反向亮灯扣分）
        rot_score_val: float | None = None
        if verdict_code == "ROTATION":
            rot_score_val = round(_clamp(48.0 + (rotation_matched_yi / max(1.0, T_m)) * 26.0, 48.0, 95.0), 1)
        nt_confidence = compute_v4_nt_confidence(
            lamps=lamps,
            F_hat_yi=F_center_raw,
            verdict_code=verdict_code,
            data_stage=data_stage,
            prelim_dir=prelim_dir if verdict_code in ("PRELIM_RESCUE", "PRELIM_SELL") else None,
            rotation_score=rot_score_val,
        )

        # === 独立扩展角标：12 只静态汇金核心池尾盘 30 分脉冲（0% 权重，绝不改主分）===
        tail_share_hi = float(self.thresholds.get("tail_share_high", 0.22))
        tail_ratio_hi = float(self.thresholds.get("tail_ratio_high", 1.80))
        core_tail_rows = [
            r for r in core_pool_rows
            if _is_finite(r.get("tail_share")) and _is_finite(r.get("tail_amount"))
        ]
        if len(core_tail_rows) >= 4:
            tot_tail = sum(float(r["tail_amount"]) for r in core_tail_rows)
            tot_day_t = sum((float(r["amount"]) if _is_finite(r.get("amount")) else 0.0) for r in core_tail_rows)
            avg_tail_share = (
                (tot_tail / tot_day_t)
                if tot_day_t > 0
                else (sum(float(r["tail_share"]) for r in core_tail_rows) / len(core_tail_rows))
            )
            base_rows = [r for r in core_tail_rows if _is_finite(r.get("tail_ma5")) and float(r["tail_ma5"]) > 0]
            if base_rows:
                sum_tail_b = sum(float(r["tail_amount"]) for r in base_rows)
                sum_ma5_b = sum(float(r["tail_ma5"]) for r in base_rows)
                avg_tail_ratio: float | None = (sum_tail_b / sum_ma5_b) if sum_ma5_b > 0 else None
            else:
                ratio_rows = [r for r in core_tail_rows if _is_finite(r.get("tail_ratio"))]
                w_tot = sum(float(r["tail_amount"]) for r in ratio_rows)
                avg_tail_ratio = (
                    sum(float(r["tail_ratio"]) * float(r["tail_amount"]) for r in ratio_rows) / w_tot
                    if w_tot > 0
                    else None
                )
            tail_active = (avg_tail_share >= tail_share_hi) or (
                avg_tail_ratio is not None and avg_tail_ratio >= tail_ratio_hi
            )
            ratio_str = f" · {avg_tail_ratio:.2f}倍" if avg_tail_ratio is not None else ""
            tail_badge: dict[str, Any] = {
                "available": True,
                "active": bool(tail_active),
                "tail_share_pct": round(avg_tail_share * 100.0, 1),
                "tail_ratio": round(avg_tail_ratio, 2) if avg_tail_ratio is not None else None,
                "core_count": len(core_tail_rows),
                "label": f"主力尾盘活跃 {avg_tail_share*100:.1f}%{ratio_str}" if tail_active else f"主力尾盘 {avg_tail_share*100:.1f}%{ratio_str}",
                "detail": (
                    f"12只主力核心 ETF 在 14:30~15:00 尾盘成交占比 {avg_tail_share*100:.1f}%"
                    + (f"（为近5日均值 {avg_tail_ratio:.2f} 倍）" if avg_tail_ratio is not None else "")
                    + ("，尾盘资金明显脉冲（仅作辅助参考）。" if tail_active else "，尾盘节奏平稳（仅作辅助参考）。")
                ),
            }
        else:
            tail_badge = {
                "available": False,
                "active": False,
                "tail_share_pct": None,
                "tail_ratio": None,
                "core_count": len(core_tail_rows),
                "label": "",
                "detail": "",
            }

        # Top Movers（按国家队估算绝对额或全池净申赎排序）
        sorted_etfs = sorted(
            rows,
            key=lambda x: (
                abs(inv_map.get(x["code"], {}).get("_center_dF_raw", 0.0))
                if x["code"] in inv_map and x.get("_F_yi") is not None
                else (abs(float(x["_F_yi"])) if x.get("_F_yi") is not None else (x.get("amount_ratio") or 0.0))
            ),
            reverse=True,
        )
        top_movers = [
            {
                "code": r["code"],
                "name": r.get("name") or self.etf_map.get(r["code"], {}).get("name", r["code"]),
                "group_id": r.get("group_id") or self.etf_map.get(r["code"], {}).get("group", ""),
                "pct_chg": r.get("pct_chg"),
                "amount_yi": round((r.get("amount") or 0.0) / 1e8, 2),
                "amount_ratio": r.get("amount_ratio"),
                "net_flow_yi": r.get("net_flow_yi"),
                "nt_dF_yi": inv_map.get(r["code"], {}).get("nt_dF_yi"),
                "eff_ratio": r.get("eff_ratio"),
                "tail_share": r.get("tail_share"),
            }
            for r in sorted_etfs[:6]
        ]

        named_anchor_rd = max(named_anchor_dates_used) if named_anchor_dates_used else None
        named_anchor_age = (
            round(sum(named_anchor_ages_used) / len(named_anchor_ages_used))
            if named_anchor_ages_used
            else None
        )
        struct_anchor_rd = max(struct_anchor_dates_used) if struct_anchor_dates_used else None
        struct_anchor_age = (
            round(sum(struct_anchor_ages_used) / len(struct_anchor_ages_used))
            if struct_anchor_ages_used
            else None
        )

        # 汇总各精确指数净申赎与国家队估算中值（供官方事件范围匹配）
        index_flows: dict[str, dict[str, float]] = {}
        for r in rows:
            ex_idx = str(r.get("_exact_index") or "")
            if not ex_idx or r.get("_F_yi") is None:
                continue
            slot = index_flows.setdefault(ex_idx, {"net_flow_yi": 0.0, "nt_mid_yi": 0.0})
            slot["net_flow_yi"] += float(r["_F_yi"])
            iv_r = inv_map.get(r["code"])
            if iv_r and iv_r.get("_center_dF_raw") is not None:
                slot["nt_mid_yi"] += float(iv_r["_center_dF_raw"])

        # === Layer 2 独立方向引擎与统一终判（不修改 Layer 1 保守估算金额，终判统一写回 verdict_code/verdict_label）===
        accounting_verdict_code = verdict_code
        accounting_verdict_label = verdict_label
        direction_layer = evaluate_direction_layer(
            trade_date=trade_date,
            data_stage=data_stage,
            verdict_code=accounting_verdict_code,
            accounting_verdict_label=accounting_verdict_label,
            F_center_raw=F_center_raw,
            F_min_raw=F_min_raw,
            F_max_raw=F_max_raw,
            T_m=T_m,
            T_s=T_s,
            core_rows=core_pool_rows,
            inv_map=inv_map,
            r_ff_info=r_ff_info,
            E_core=E_core,
            active_official_events=active_official_events,
            new_channel_candidates=new_channel_candidates,
            rolling_history=rolling_F_slots,
            rolling_r_ff_history=rolling_r_ff_slots,
            direct_cap_active=direct_cap_active,
            named_anchor_age_days=named_anchor_age,
            hs300_pos60_prev=hs300_pos60_prev,
            hs300_pct=market_pct,
            index_flows=index_flows,
            wave_context=wave_context,
            scen_sums_raw=scen_sums_raw,
        )
        decision = direction_layer["decision"]
        final_verdict_code = decision["final_direction"]
        final_verdict_label = decision["final_direction_label"]

        # 当 Layer 2 终判降级为冲突、波段内回吐或孤立单日脉冲时，同步收紧展示强度分上界，避免文案与分数矛盾
        if final_verdict_code == "CONFLICT" and nt_confidence > 49.0:
            nt_confidence = 49.0
        elif final_verdict_code == "WAVE_PULLBACK" and nt_confidence > 48.0:
            nt_confidence = 48.0
        elif final_verdict_code == "ISOLATED_FLOW" and nt_confidence > 45.0:
            nt_confidence = 45.0

        auto_summary = self._build_concise_summary(
            verdict_code=final_verdict_code,
            accounting_verdict=accounting_verdict_code,
            data_stage=data_stage,
            nt_mid=nt_mid,
            nt_low=nt_low,
            nt_high=nt_high,
            total_net=total_net_flow_yi,
            vol_desc=vol_desc,
            hs300_pos60=hs300_pos60_prev,
            rotation_desc=rotation_desc,
            streak_info=streak_info,
            missing_core_codes=missing_core_codes,
            tail_badge=tail_badge,
            rev_total_yi=rev_total_yi,
            direction_layer=direction_layer,
        )

        meta = {
            "estimator_version": "v4.6.1",
            "engine_revision": "v4.6.1",
            "core_pool_size": len(self.huijin_core_codes),
            "pit_named_a_core_count": int(pit_named_a_core_count),
            "hi_channel_codes": sorted(e_hi_codes),
            "core_net_flow_yi": core_net_flow_yi,
            "completeness_pct": completeness_pct,
            "missing_codes": missing_codes,
            "missing_core_codes": missing_core_codes,
            "anchor_report_date": max(anchor_dates_used) if anchor_dates_used else None,
            "anchor_age_days": round(sum(anchor_ages_used) / len(anchor_ages_used)) if anchor_ages_used else None,
            "named_anchor_report_date": named_anchor_rd,
            "named_anchor_age_days": named_anchor_age,
            "struct_anchor_report_date": struct_anchor_rd,
            "struct_anchor_age_days": struct_anchor_age,
            "has_rotation": has_rotation,
            "rotation_matched_yi": rotation_matched_yi,
            "feature_mask": [l["id"] for l in lamps if l["state"] != "na"],
            "tail_badge": tail_badge,
            "inventory_revision_total_yi": rev_total_yi,
            "m4_total_yi": m4_total_yi,
            "direct_inst_cap_active": direct_cap_active,
            "cold_start_broken_anchor": cold_start_broken_anchor,
            "aum_prev_yi": day_scale.get("aum_prev_yi"),
            "accounting_verdict": accounting_verdict_code,
            "accounting_verdict_label": accounting_verdict_label,
            "final_direction": final_verdict_code,
            "final_direction_label": final_verdict_label,
            "alert_kind": decision["alert_kind"],
            "alert_transition_eligible": decision.get("alert_transition_eligible", False),
            "episode_id": decision.get("episode_id"),
            "wave_transition": decision.get("wave_transition", "NONE"),
            "trend_phase": decision.get("trend_phase", "NEUTRAL"),
            "trend_phase_label": decision.get("trend_phase_label", ""),
            "official_scope_status": decision["official_scope_status"],
            "decision": decision,
            "wave_regime": direction_layer["wave_regime"],
            "window_5": direction_layer["window_5"],
            "window_10": direction_layer["window_10"],
            "daily_event": direction_layer["daily_event"],
            "evidence_tier": direction_layer["evidence_tier"],
            "evidence_badge": direction_layer["evidence_badge"],
            "direction_layer": direction_layer,
            "new_channel_candidates": new_channel_candidates,
            "official_events_active": active_official_events,
            "scoped_official_events": direction_layer.get("official_events_scoped", []),
            "r_ff_yi": r_ff_info.get("r_ff_yi"),
            "r_ff_pct": r_ff_info.get("r_ff_pct"),
            "E_core": round(E_core, 4) if E_core is not None else None,
        }

        return {
            "trade_date": trade_date,
            "data_stage": data_stage,
            "sh_shares_ready": sh_ready,
            "sz_shares_ready": sz_ready,
            "sh_index_close": sh_bm.get("close"),
            "sh_index_pct": sh_pct,
            "hs300_close": hs300_bm.get("close"),
            "hs300_pct": hs300_pct,
            "zz1000_pct": zz1000_bm.get("pct_chg"),
            "cyb_pct": cyb_bm.get("pct_chg"),
            "total_net_flow_yi": total_net_flow_yi,
            "gross_inflow_yi": gross_inflow_yi,
            "gross_outflow_yi": gross_outflow_yi,
            "nt_est_low_yi": nt_low,
            "nt_est_mid_yi": nt_mid,
            "nt_est_high_yi": nt_high,
            "nt_confidence": nt_confidence,
            "verdict_code": final_verdict_code,
            "verdict_label": final_verdict_label,
            "rotation_desc": rotation_desc,
            "lamps": lamps,
            "group_flows": group_flows,
            "top_movers": top_movers,
            "scale": day_scale,
            "meta": meta,
            "auto_summary": auto_summary,
        }

    def get_current_scale(self) -> dict[str, Any]:
        """读取最新已持久化 v4.0 标尺（与当前设置 mode 与 b_s_pct 一致时直接返回，否则按库内日志重算）."""
        settings = self.db.get_settings()
        auto_calibrate = bool(settings.get("auto_calibrate_thresholds", True))
        b_s_pct = round(float(settings.get("scale_bs_pct", 0.65)), 2)
        manual_alert_flow = float(settings.get("alert_flow_yi", 150.0))
        expected_mode = "auto" if auto_calibrate else "manual"

        latest = self.db.get_latest_daily_log()
        if (
            latest
            and isinstance(latest.get("scale"), dict)
            and latest["scale"].get("version") == "v4.0"
            and latest["scale"].get("mode") == expected_mode
            and (
                (
                    auto_calibrate
                    and abs(float(latest["scale"].get("b_s_pct", 0.65)) - b_s_pct) < 1e-4
                    and float(latest["scale"].get("aum_prev_yi") or 0.0) > 500.0
                )
                or (
                    not auto_calibrate
                    and abs(float(latest["scale"].get("alert_flow_yi", -1.0)) - manual_alert_flow) < 1e-4
                )
            )
        ):
            return latest["scale"]

        # 按库内已核实日志序列快速重算当前标尺
        logs_desc = self.db.get_daily_logs(limit=1500)
        if not logs_desc:
            return _compute_adaptive_thresholds(
                auto_enabled=auto_calibrate,
                static_cfg=self.thresholds,
                aum_prev_yi=0.0,
                hist_nt_ratios=[],
                b_s_pct=b_s_pct,
                manual_alert_flow_yi=manual_alert_flow,
            )
        logs_asc = list(reversed(logs_desc))
        hist_r: list[float] = []
        last_scale: dict[str, Any] = {}
        for lg in logs_asc:
            meta = lg.get("meta") or {}
            sc = lg.get("scale") or {}
            a_prev = meta.get("aum_prev_yi") or sc.get("aum_prev_yi") or sc.get("pool_aum_yi") or 0.0
            last_scale = _compute_adaptive_thresholds(
                auto_enabled=auto_calibrate,
                static_cfg=self.thresholds,
                aum_prev_yi=float(a_prev),
                hist_nt_ratios=hist_r,
                b_s_pct=b_s_pct,
                manual_alert_flow_yi=manual_alert_flow,
            )
            if lg.get("data_stage") == "VERIFIED" and lg.get("nt_est_mid_yi") is not None and float(a_prev) > 500.0:
                hist_r.append(abs(float(lg["nt_est_mid_yi"])) / float(a_prev))
        return last_scale

    @staticmethod
    def _build_concise_summary(
        *,
        verdict_code: str,
        accounting_verdict: str = "",
        data_stage: str,
        nt_mid: float | None,
        nt_low: float | None,
        nt_high: float | None,
        total_net: float | None,
        vol_desc: str,
        hs300_pos60: float,
        rotation_desc: str,
        streak_info: dict[str, Any],
        missing_core_codes: list[str],
        tail_badge: dict[str, Any],
        rev_total_yi: float,
        direction_layer: dict[str, Any] | None = None,
    ) -> str:
        if data_stage != "VERIFIED" or nt_mid is None or total_net is None:
            warn_txt = (
                f"核心池尚缺 {len(missing_core_codes)} 只官方份额，暂不进入正式方向判定；"
                if missing_core_codes and data_stage == "SHARES_PARTIAL"
                else ""
            )
            return f"{warn_txt}今日市场{vol_desc}，沪深300处于近60日 {hs300_pos60:.0f}% 分位；待沪深交易所盘后公布完整份额后正式核实。"

        tail_txt = f"；{tail_badge['label']}" if tail_badge.get("active") else ""
        rev_txt = f"（当日含定期报告底牌库存校准修订 {rev_total_yi:+.1f}亿份，不计入当日交易）" if abs(rev_total_yi) >= 0.5 else ""
        dl = direction_layer or {}
        l2_notes: list[str] = []
        off_status = dl.get("official_scope_status") or "none"
        if dl.get("official_events_matched"):
            ents = "、".join(sorted({str(e.get("entity") or "官方") for e in dl["official_events_matched"]}))
            l2_notes.append(f"近5日有{ents}官方增持公告印证")
        elif dl.get("official_events_scoped"):
            ents = "、".join(sorted({str(e.get("entity") or "官方") for e in dl["official_events_scoped"]}))
            l2_notes.append(f"近5日有{ents}主题ETF公告（仅覆盖央企主题，不背书全池主判断）")
        elif dl.get("official_events_active") and off_status in ("background", "unrelated"):
            ents = "、".join(sorted({str(e.get("entity") or "官方") for e in dl["official_events_active"]}))
            l2_notes.append(f"近5日有{ents}官方背景公告（范围与当日宽基未完全匹配）")
        if dl.get("has_new_channel_anomaly"):
            nc_est = dl.get("new_channel_est_yi", 0.0)
            l2_notes.append(f"关注低持仓宽基新通道异动（估算 +{nc_est:.1f}亿）")
        if dl.get("conflict_reasons"):
            l2_notes.append("冲突原因：" + "；".join(dl["conflict_reasons"]))
        l2_txt = f"；{'；'.join(l2_notes)}" if l2_notes else ""

        if verdict_code == "CONFLICT":
            return (
                f"当日估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿），全池净申赎 {total_net:+.1f}亿，"
                f"但各项信号存在冲突，暂不作单边方向判断{l2_txt}{tail_txt}。{rev_txt}"
            )
        if verdict_code == "ANOMALY_NEW_CHANNEL":
            nc_est = dl.get("new_channel_est_yi", 0.0)
            return (
                f"传统重仓 ETF 估算仅 {nt_mid:+.1f}亿（全池 {total_net:+.1f}亿），"
                f"但其他低持仓宽基出现多家基金公司同步放量（候选估算 +{nc_est:.1f}亿），疑似新动向通道，待定期报告核实{l2_txt}{tail_txt}。{rev_txt}"
            )
        if verdict_code == "WAVE_PULLBACK":
            wr = dl.get("wave_regime") or {}
            reg_lbl = wr.get("regime_label") or "波段期间"
            why = wr.get("anti_whipsaw_reason") or "单日出现反向资金波动，主方向暂未改变"
            if reg_lbl == "走势平稳":
                lead_txt = "近期走势平稳，今日出现单日反向资金波动"
            elif "放缓" in reg_lbl:
                lead_txt = f"{reg_lbl}，今日出现单日反向资金波动"
            elif reg_lbl == "波段期间":
                lead_txt = "波段期间出现单日反向资金波动"
            else:
                lead_txt = f"{reg_lbl}期间出现单日反向资金波动"
            return (
                f"{lead_txt}：今日估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿）；"
                f"{why}{l2_txt}{tail_txt}。{rev_txt}"
            )
        if verdict_code == "ISOLATED_FLOW":
            wr = dl.get("wave_regime") or {}
            if wr.get("anti_whipsaw_applied") and wr.get("anti_whipsaw_reason"):
                return (
                    f"今日估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿）；"
                    f"{wr['anti_whipsaw_reason']}{l2_txt}{tail_txt}。{rev_txt}"
                )
            return (
                f"今日估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿），"
                f"但核心主力未形成同步共振，暂按局部零散申赎处理{l2_txt}{tail_txt}。{rev_txt}"
            )
        if verdict_code in ("STEALTH_BUY_CLUE", "STEALTH_SELL_CLUE"):
            r_ff_d = dl.get("r_ff") or {}
            dir_w = "偏买" if verdict_code == "STEALTH_BUY_CLUE" else "偏卖"
            return (
                f"全池净申赎 {total_net:+.1f}亿，核心持仓变化不大（{nt_mid:+.1f}亿），"
                f"但相对普通宽基存在明显{dir_w}超额资金（差值 {r_ff_d.get('r_ff_pct', 0):+.2f}%，约 {r_ff_d.get('r_ff_yi', 0):+.1f}亿），"
                f"先作温和观察线索{tail_txt}。{rev_txt}"
            )
        if verdict_code == "ROTATION":
            return f"宽基之间明显分化调仓（{rotation_desc}），国家队口径净估算 {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿）{l2_txt}{tail_txt}。{rev_txt}"
        if verdict_code == "UNCERTAIN":
            return f"国家队中心估算 {nt_mid:+.1f}亿，但各情景区间 [{nt_low:+.1f}, {nt_high:+.1f}]亿 一正一负分歧较大，暂不判定单边方向（全池 {total_net:+.1f}亿）{l2_txt}{tail_txt}。{rev_txt}"

        wr_d = dl.get("wave_regime") or {}
        w5_d = wr_d.get("window_5") or {}
        w10_d = wr_d.get("window_10") or {}
        tm_code = str(wr_d.get("trigger_mode") or "")
        tm_map = {
            "WEEKLY_WAVE": f"近5日偏{'买' if (wr_d.get('cum5_yi') or 0) >= 0 else '卖'}波段中（5日累计 {wr_d.get('cum5_yi', 0):+.1f}亿），",
            "TREND_CONFIRMED_10D": f"近5日与近10日趋势共振（5日 {wr_d.get('cum5_yi', 0):+.1f}亿 / 10日 {wr_d.get('cum10_yi', 0):+.1f}亿），",
            "FLASH_EXTREME": "今日出现单日大额异动，",
            "WEEKLY_WAVE_AND_FLASH": f"波段期间叠加单日大额脉冲（5日累计 {wr_d.get('cum5_yi', 0):+.1f}亿），",
            "FLASH_OFFICIAL": "获官方公告印证，",
            "WAVE_REVERSAL": f"近5日波段出现方向切换（5日累计 {wr_d.get('cum5_yi', 0):+.1f}亿），",
        }
        tm_lead = tm_map.get(tm_code, "")
        tp_lbl = wr_d.get("trend_phase_label") or ""
        w10_note = (
            f"；10日累计 {wr_d.get('cum10_yi', 0):+.1f}亿（{tp_lbl}）"
            if w10_d.get("valid_days") and tp_lbl
            else ""
        )

        streak_txt = ""
        if streak_info.get("buy_streak", 0) >= 3:
            streak_txt = f"；已连续买入 {streak_info['buy_streak']} 天（5日累计 {streak_info['nt_5d_yi']:+.1f}亿）"
        elif streak_info.get("sell_streak", 0) >= 3:
            streak_txt = f"；已连续卖出 {streak_info['sell_streak']} 天（5日累计 {streak_info['nt_5d_yi']:+.1f}亿）"

        act_word = "买入" if nt_mid >= 0 else "卖出"
        return (
            f"{tm_lead}今日国家队估算净{act_word} {nt_mid:+.1f}亿（区间 {nt_low:+.1f}~{nt_high:+.1f}亿，全池 {total_net:+.1f}亿）；"
            f"市场{vol_desc}，沪深300处于近60日 {hs300_pos60:.0f}% 分位{w10_note}{streak_txt}{l2_txt}{tail_txt}。{rev_txt}"
        )
