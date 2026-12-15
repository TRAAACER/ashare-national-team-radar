"""为逐日计算装配对照池、公告、复牌信息与指数序列。"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from src.analysis_primitives import (
    _clamp, _compute_causal_series_features, _days_between, _is_finite,
    detect_split_factor, resolve_pit_snap,
)
from src.direction_engine import INDEX_STYLE_MAP
from src.fetchers.holdings_ann import load_policy_events_seed


class AnalysisInputs:
    def _load_control_pool_daily_q(
        self, trading_calendar: list[str] | None = None
    ) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """
        读取精选对照池 control_etf_daily 并用官方 NAV 精确拆合份计算逐日同精确指数对照流率 q_j：
          - 严格校验相邻交易日连续性（prev_r['d'] == prev_td_map[d]），绝不在中间缺日时跨多日合并流率；
          - 严格要求前日 p_nav > 0，绝不回退默认 p_nav=1.0 扭曲 1.5 亿规模门槛；
          - 返回 {(trade_date, exact_index): [{code, q_j, q_j_unclamped, aum_prev_yi, insurer_risk, style}, ...]}。
        """
        raw = self.db.get_all_control_etf_daily()
        if not raw:
            return {}
        by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in raw:
            by_code[r["code"]].append(r)

        cal_sorted = sorted(set(trading_calendar or []))
        prev_td_map: dict[str, str] = {
            cal_sorted[i]: cal_sorted[i - 1] for i in range(1, len(cal_sorted))
        }

        out: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for code, series in by_code.items():
            series.sort(key=lambda x: x["trade_date"])
            meta = self.control_etf_map.get(code, {})
            ex_idx = str(meta.get("exact_index") or (series[0].get("exact_index") or ""))
            if not ex_idx:
                continue
            ins_risk = bool(meta.get("insurer_risk", False))
            style = INDEX_STYLE_MAP.get(ex_idx, "broad")
            prev_r: dict[str, Any] | None = None
            zero_flow_hist: list[int] = []
            for row in series:
                d = row["trade_date"]
                sh = float(row["total_shares"]) if _is_finite(row.get("total_shares")) and float(row["total_shares"]) > 0 else None
                nav = float(row["nav"]) if _is_finite(row.get("nav")) and float(row["nav"]) > 0 else None
                nav_pct = float(row["nav_pct_chg"]) / 100.0 if _is_finite(row.get("nav_pct_chg")) else None
                fhsp = str(row.get("fhsp") or "")
                if sh is not None and prev_r is not None:
                    if prev_td_map:
                        expected_prev = prev_td_map.get(d)
                        is_adjacent = expected_prev is not None and prev_r["d"] == expected_prev
                    else:
                        gap = _days_between(prev_r["d"], d)
                        is_adjacent = 0 < gap <= 5
                    p_sh = prev_r["sh"]
                    p_nav = prev_r["nav"]
                    if is_adjacent and p_nav is not None and p_nav > 0:
                        is_sp, a_t, sp_st = detect_split_factor(
                            p_nav=p_nav,
                            nav=nav,
                            nav_pct=nav_pct,
                            p_sh=p_sh,
                            sh=sh,
                            p_cl=p_nav,
                            cl=nav,
                            fhsp=fhsp,
                        )
                        if sp_st in ("ok", "split_adjusted"):
                            sp_adj = (p_sh * a_t if is_sp else p_sh) / 1e8
                            d_yi = (sh - (p_sh * a_t if is_sp else p_sh)) / 1e8
                            aum_prev = (p_sh / 1e8) * p_nav
                            z20 = (
                                sum(zero_flow_hist[-20:]) / len(zero_flow_hist[-20:])
                                if len(zero_flow_hist) >= 5
                                else 0.0
                            )
                            if sp_adj > 0 and aum_prev >= 1.5:
                                q_raw = d_yi / sp_adj
                                q_j = _clamp(q_raw, -0.10, 0.10)
                                q_j_unclamped = _clamp(q_raw, -0.50, 0.50)
                                out[(d, ex_idx)].append(
                                    {
                                        "code": code,
                                        "q_j": q_j,
                                        "q_j_unclamped": q_j_unclamped,
                                        "aum_prev_yi": aum_prev,
                                        "d_yi": d_yi,
                                        "zero_rate_20d": z20,
                                        "insurer_risk": ins_risk,
                                        "style": style,
                                    }
                                )
                            zero_flow_hist.append(1 if abs(d_yi) < 1e-4 else 0)
                if sh is not None:
                    prev_r = {"d": d, "sh": sh, "nav": nav}
        return out

    @staticmethod
    def _extract_explicit_halt_date(title: str) -> str | None:
        """从停牌公告标题解析显式停牌日期（如 '2023年7月18日停牌'），若无显式日期返回 None."""
        m = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日[^，。；]{0,12}(?:停牌|折算|合并|分拆)", title)
        if m:
            try:
                return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            except Exception:
                return None
        return None

    def _load_pit_halt_split_map(self) -> dict[str, list[tuple[str, str, str | None]]]:
        """
        加载 JJGG 官方本基金停牌/折算/合并公告，返回 code -> [(published_at, event_date, explicit_halt_date), ...]：
          - 剔除纯复牌/恢复交易/合并结果公告（不含停牌字样）与历史遗留估值调整噪声；
          - 严格按 published_at <= d 因果豁免。
        """
        events = self.db.get_aux_events("HALT_SPLIT", limit=5000)
        by_code: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
        _bad_val_kw = ("估值调整", "估值方法", "停牌证券", "停牌股票", "停牌个股", "调整估值")
        for ev in events:
            c = str(ev.get("code") or "")
            title = str(ev.get("title") or "")
            if any(bk in title for bk in _bad_val_kw):
                continue
            if any(rk in title for rk in ("复牌", "恢复交易", "合并结果")) and "停牌" not in title:
                continue
            pub_d = str(ev.get("published_at") or ev.get("event_date") or "")[:10]
            eff_d = str(ev.get("event_date") or pub_d)[:10]
            if c and len(pub_d) == 10 and len(eff_d) == 10:
                exp_d = self._extract_explicit_halt_date(title)
                by_code[c].append((pub_d, eff_d, exp_d))
        return by_code

    def _load_all_pit_announcements(self) -> list[dict[str, Any]]:
        """合并库内官方事件与静态可审计种子（严格 PIT 使用，绝不前视）.

        静态审计种子（config/policy_events_seed.yaml）优先于旧库缓存的同名 seed:* 记录，
        确保种子元数据修订（如 v4.6.0 清理 932039 指数碰撞）在未重新同步前也能立即生效。
        """
        merged: dict[str, dict[str, Any]] = {}
        for ev in self.db.get_all_announcements_chronological():
            merged[ev["ann_id"]] = ev
        for ev in load_policy_events_seed():
            merged[ev["ann_id"]] = ev
        return sorted(merged.values(), key=lambda x: (x["publish_date"], x["ann_id"]))

    def _is_huijin_core(self, code: str) -> bool:
        return code in self.huijin_core_codes

    @staticmethod
    def _resolve_point_in_time_anchor(
        code: str,
        trade_date: str,
        holdings_timeline: dict[str, list[dict[str, Any]]],
    ) -> dict[str, Any] | None:
        """严格时点一致（Point-in-Time）底牌查询（无 early break，防乱序修订漏报）."""
        return resolve_pit_snap(holdings_timeline.get(code, []), trade_date)

    def _compute_all_causal_benchmarks(
        self, by_code_etf: dict[str, list[dict[str, Any]]]
    ) -> tuple[
        dict[str, dict[str, dict[str, Any]]],
        dict[tuple[str, str], dict[str, float]],
        dict[tuple[str, str], dict[str, float]],
    ]:
        """
        构建全部基准指数（含 000010 上证180）的严格因果特征，以及每只 ETF 自身复权净值序列的严格因果回退特征。
        严禁跨指数错配替代（如 560070/560170 或 000010 缺失时统一回退 ETF 自身复权 NAV）。
        """
        bm_by_date: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        bm_feat: dict[tuple[str, str], dict[str, float]] = {}

        for bm in self.cfg.get("benchmarks", []):
            bm_code = bm["code"]
            series = self.db.get_all_benchmarks(bm_code, limit=None)
            pts: list[tuple[str, float, float | None]] = []
            for row in series:
                bm_by_date[row["trade_date"]][bm_code] = row
                c = row.get("close")
                if _is_finite(c) and float(c) > 0:
                    pts.append((row["trade_date"], float(c), row.get("pct_chg")))
            feats = _compute_causal_series_features(pts)
            for d, fv in feats.items():
                bm_feat[(bm_code, d)] = fv

        # 每只 ETF 自身复权净值序列回退特征（acc_nav 优先，否则 nav_pct_chg 连乘，否则复权 close）
        etf_self_feat: dict[tuple[str, str], dict[str, float]] = {}
        for code, series in by_code_etf.items():
            pts_self: list[tuple[str, float, float | None]] = []
            adj_px = 1.0
            for r in series:
                d = r["trade_date"]
                acc_nav = r.get("acc_nav")
                nav_pct = r.get("nav_pct_chg")
                pct_c = r.get("pct_chg")
                cl = r.get("close")
                if _is_finite(acc_nav) and float(acc_nav) > 0:
                    val_px = float(acc_nav)
                    val_pct = float(nav_pct) if _is_finite(nav_pct) else None
                elif _is_finite(nav_pct):
                    adj_px *= (1.0 + float(nav_pct) / 100.0)
                    val_px = adj_px
                    val_pct = float(nav_pct)
                elif _is_finite(pct_c):
                    adj_px *= (1.0 + float(pct_c) / 100.0)
                    val_px = adj_px
                    val_pct = float(pct_c)
                elif _is_finite(cl) and float(cl) > 0:
                    val_px = float(cl)
                    val_pct = None
                else:
                    continue
                pts_self.append((d, val_px, val_pct))
            feats_self = _compute_causal_series_features(pts_self)
            for d, fv in feats_self.items():
                etf_self_feat[(code, d)] = fv

        return bm_by_date, bm_feat, etf_self_feat
