"""Layer 2 独立方向与证据引擎（v4.4.0 三速架构 · 严格因果 PIT）：
保持 Layer 1 V4_LOCKED 守恒库存核为一级净申赎归因基准不变，Layer 2 统一输出唯一终判 `decision` 与三速独立字段：
  - 1日急报（FAST · daily_event）：单日极端异动 >= 2.0*T_s（情景同向且无冲突）或匹配已执行官方 ETF 事件，独立呈现与急报，不强翻 5 日波段也不被旧累计静默吞没；
  - 5日主判断（MAIN · window_5）：固定最近 5 个交易日槽位（缺数记 None 绝不向前借日凑窗）、9 情景同路径先累加再取包络、保留历史 CONFLICT 记忆与配对 R_ff 覆盖校验、防左端滑出假触发，默认主线 2.5*T_s；
  - 10日中期确认（CONFIRM · window_10）：与 5 日共享同一参数化窗口内核（默认确认线 3.5*T_s），结合前后两段不重叠 5 日对比识别「启动 / 中期持续 / 放缓降温 / 转向观察」，不覆盖 5 日转弱或转向；
  - 仍保留 17 对照池未截断自由流通残差 R_ff、12 核跨宽基组同步、E>=0.15 散户混战底线否决阀、<5% 三阶段新通道旁路与七态证据徽章。
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
from statistics import median
from typing import Any

EVIDENCE_TIERS: dict[str, dict[str, str]] = {
    "OFFICIAL_CONFIRMED": {
        "code": "OFFICIAL_CONFIRMED",
        "label": "已官宣确认",
        "tone": "official",
        "desc": "近 1~5 个交易日有方向及范围一致的已执行官方增持公告，证据确凿。",
    },
    "HIGH_EVIDENCE_CORE": {
        "code": "HIGH_EVIDENCE_CORE",
        "label": "高证据核心",
        "tone": "high",
        "desc": "持仓底牌有效，且核心宽基同步或对照资金超额方向一致，无冲突信号。",
    },
    "NEW_CHANNEL_CANDIDATE": {
        "code": "NEW_CHANNEL_CANDIDATE",
        "label": "新通道候选",
        "tone": "candidate",
        "desc": "低持仓宽基出现多家基金公司同步放量，并通过成交效率检验，列为新通道候选。",
    },
    "ANCHOR_AGED": {
        "code": "ANCHOR_AGED",
        "label": "锚老化降级",
        "tone": "aged",
        "desc": "实名持仓报告距今已超 200 天，目前结合机构持仓上限做保守估算。",
    },
    "CONFLICT": {
        "code": "CONFLICT",
        "label": "证据冲突",
        "tone": "conflict",
        "desc": "对照资金方向相反、情景估算分歧过大或散户零散换手偏多，主结论已暂缓单边判定。",
    },
    "INSUFFICIENT_EVIDENCE": {
        "code": "INSUFFICIENT_EVIDENCE",
        "label": "证据不足",
        "tone": "insufficient",
        "desc": "份额尚未核实、缺少持仓底牌印证或仅局部零散波动，暂不升级为高可信方向。",
    },
    "NO_SIGNAL": {
        "code": "NO_SIGNAL",
        "label": "平静无信号",
        "tone": "quiet",
        "desc": "当日宽基资金流与对照资金均处于常态区间，暂无明显国家队动向。",
    },
}

# 宽基风格映射（供无纯净同指数对照的 SZ50 / SZ180 / CYB 叠加普通宽基风格基线）
INDEX_STYLE_MAP: dict[str, str] = {
    "000300": "large",
    "000016": "large",
    "000010": "large",
    "000905": "mid",
    "000852": "small",
    "399006": "growth",
    "000688": "growth",
    "000510": "broad",
}

BROAD_A_INDICES: frozenset[str] = frozenset(
    {"000300", "000016", "000010", "000905", "000852", "399006", "000688", "000510"}
)
SOE_THEME_INDICES: frozenset[str] = frozenset({"932038", "932039"})

VERDICT_LABELS_MAP: dict[str, str] = {
    "STRONG_BUY": "疑似国家队大额买入",
    "MODERATE_BUY": "疑似国家队温和买入",
    "STRONG_SELL": "疑似国家队大额卖出",
    "MODERATE_SELL": "疑似国家队温和卖出",
    "ROTATION": "跨宽基资金调仓",
    "UNCERTAIN": "估算分歧较大 · 暂先观察",
    "CONFLICT": "证据冲突 · 暂缓单边判断",
    "ANOMALY_NEW_CHANNEL": "新通道异动候选",
    "WAVE_PULLBACK": "波段内小幅回吐（主方向未变）",
    "ISOLATED_FLOW": "单日零星申赎（未成波段）",
    "STEALTH_BUY_CLUE": "对照资金偏买线索",
    "STEALTH_SELL_CLUE": "对照资金偏卖线索",
    "QUIET": "暂无明显异动",
    "SHARES_PARTIAL": "份额部分已出 · 待补全",
    "PRELIM_RESCUE": "盘面疑似放量买入（待份额核实）",
    "PRELIM_SELL": "盘面疑似放量卖出（待份额核实）",
    "PRELIM_WATCH": "盘面放量异动（待份额核实）",
}

BUY_DIRECTION_CODES: frozenset[str] = frozenset({"STRONG_BUY", "MODERATE_BUY"})
SELL_DIRECTION_CODES: frozenset[str] = frozenset({"STRONG_SELL", "MODERATE_SELL"})
DIRECTIONAL_CORE_CODES: frozenset[str] = BUY_DIRECTION_CODES | SELL_DIRECTION_CODES


def _cal_days_between(d1: str, d2: str) -> int:
    try:
        return (datetime.strptime(d2[:10], "%Y-%m-%d") - datetime.strptime(d1[:10], "%Y-%m-%d")).days
    except Exception:
        return 9999


def _is_finite(val: Any) -> bool:
    if val is None:
        return False
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False
    return not (math.isnan(f) or math.isinf(f))


def evaluate_window_slots(
    slots: list[dict[str, Any]],
    *,
    n_days: int,
    thr_mult: float,
    cur_T_s: float,
    cur_T_m: float,
    label_prefix: str = "",
) -> dict[str, Any]:
    """
    v4.4.0 统一参数化滚动窗口内核（供 5 日主判断、10 日中期确认、前 5 日不重叠分段共用同一套语义）：
      1. 固定最近 n_days 个交易日槽位，缺数/非 VERIFIED 保留未知，绝不向前借老日期凑满窗口；
      2. 9 情景先沿同一 (m_buy, m_sell) 路径累加再取 [min, max]，同时另存逐日极值压力包络作诊断；
      3. 无量纲标准化得分 B_n = Σ(F(d)/T_s(d))，同时保留精确亿元累计展示；
      4. 保留窗口内历史 CONFLICT 记忆：若当日冲突或剔除冲突日后净窗口不足 80% / 未达 0.8*thr_mult，则拦截确认；
      5. 配对校验对照残差 R_ff 覆盖率（>=80% 即 5 日 >=4 天、10 日 >=8 天）与反向冲突。
    """
    expected_days = max(1, int(n_days))
    observed_days = len(slots)
    valid_slots = [s for s in slots if s.get("verified") and s.get("mid") is not None]
    valid_days = len(valid_slots)
    missing_dates = [
        str(s.get("trade_date") or "")
        for s in slots
        if not (s.get("verified") and s.get("mid") is not None)
    ]
    is_complete = observed_days == expected_days and valid_days == expected_days
    start_date = str(slots[0]["trade_date"]) if slots else None
    end_date = str(slots[-1]["trade_date"]) if slots else None

    cum_raw = sum(float(s["mid"]) for s in valid_slots)
    stress_low_raw = sum(float(s.get("low") if s.get("low") is not None else s["mid"]) for s in valid_slots)
    stress_high_raw = sum(float(s.get("high") if s.get("high") is not None else s["mid"]) for s in valid_slots)

    # 9 情景固定路径先累加再取包络（所有有效槽位具备完整 scen_sums 时启用，否则安全回退逐日极值）
    use_fixed_paths = bool(valid_slots) and all(
        isinstance(s.get("scen_sums"), dict) and len(s["scen_sums"]) > 0 for s in valid_slots
    )
    scen_keys: list[str] = []
    if use_fixed_paths:
        first_keys = set(valid_slots[0]["scen_sums"].keys())
        if all(set(s["scen_sums"].keys()) == first_keys for s in valid_slots[1:]):
            scen_keys = sorted(first_keys)
        else:
            use_fixed_paths = False

    if use_fixed_paths and scen_keys:
        path_raw_sums = {
            k: sum(float(s["scen_sums"][k]) for s in valid_slots) for k in scen_keys
        }
        path_std_sums = {
            k: sum(float(s["scen_sums"][k]) / max(float(s.get("T_s") or cur_T_s or 1.0), 1e-6) for s in valid_slots)
            for k in scen_keys
        }
        cum_low_raw = min(path_raw_sums.values())
        cum_high_raw = max(path_raw_sums.values())
        b_low = min(path_std_sums.values())
        b_high = max(path_std_sums.values())
        envelope_mode = "FIXED_9_PATHS"
    else:
        cum_low_raw = stress_low_raw
        cum_high_raw = stress_high_raw
        b_low = sum(
            float(s.get("low") if s.get("low") is not None else s["mid"])
            / max(float(s.get("T_s") or cur_T_s or 1.0), 1e-6)
            for s in valid_slots
        )
        b_high = sum(
            float(s.get("high") if s.get("high") is not None else s["mid"])
            / max(float(s.get("T_s") or cur_T_s or 1.0), 1e-6)
            for s in valid_slots
        )
        envelope_mode = "DAILY_EXTREMES_FALLBACK"

    b_score = sum(
        float(s["mid"]) / max(float(s.get("T_s") or cur_T_s or 1.0), 1e-6) for s in valid_slots
    )

    # 历史冲突记忆与窗口层复核
    conflict_slots = [s for s in valid_slots if s.get("has_conflict")]
    clean_slots = [s for s in valid_slots if not s.get("has_conflict")]
    conflict_days = len(conflict_slots)
    conflict_dates = [str(s["trade_date"]) for s in conflict_slots]
    today_conflict = bool(slots and slots[-1].get("has_conflict"))
    min_clean_days = max(3, int(math.ceil(0.8 * expected_days)))
    b_score_clean = sum(
        float(s["mid"]) / max(float(s.get("T_s") or cur_T_s or 1.0), 1e-6) for s in clean_slots
    )
    cum_clean_raw = sum(float(s["mid"]) for s in clean_slots)
    conflict_review_note = ""

    # 配对 R_ff 覆盖率与反号冲突校验
    rff_pairs: list[tuple[float, float, float]] = []
    for s in valid_slots:
        rv = s.get("r_ff_yi")
        if rv is not None and _is_finite(rv):
            ts_d = max(float(s.get("T_s") or cur_T_s or 1.0), 1e-6)
            rff_pairs.append((float(s["mid"]) / ts_d, float(rv) / ts_d, float(rv)))
    rff_valid_days = len(rff_pairs)
    min_rff_days = max(4, int(math.ceil(0.8 * expected_days)))
    rff_sufficient = rff_valid_days >= min_rff_days
    rff_cum_yi: float | None = round(sum(p[2] for p in rff_pairs), 1) if rff_pairs else None
    rff_sum_x = sum(p[1] for p in rff_pairs)
    x_pair_sum = sum(p[0] for p in rff_pairs)
    tm_ts_ratios = [
        float(s.get("T_m") or cur_T_m) / max(float(s.get("T_s") or cur_T_s or 1.0), 1e-6)
        for s in valid_slots
    ]
    med_tm_ts = float(median(tm_ts_ratios)) if tm_ts_ratios else (cur_T_m / max(cur_T_s, 1e-6))

    rff_conflict_buy = bool(
        rff_valid_days >= 1 and rff_sum_x <= -max(0.35 * abs(x_pair_sum), med_tm_ts)
    )
    rff_conflict_sell = bool(
        rff_valid_days >= 1 and rff_sum_x >= max(0.35 * abs(x_pair_sum), med_tm_ts)
    )

    # 窗口层正向身份佐证（允许跨日错峰，不要求单日全部同时触发）
    max_buy_grps = max((int(s.get("core_buy_groups") or 0) for s in clean_slots), default=0)
    max_sell_grps = max((int(s.get("core_sell_groups") or 0) for s in clean_slots), default=0)
    max_buy_sync = max((int(s.get("core_sync_buy") or 0) for s in clean_slots), default=0)
    max_sell_sync = max((int(s.get("core_sync_sell") or 0) for s in clean_slots), default=0)
    buy_support = bool(
        (rff_cum_yi is not None and rff_cum_yi > 0.0)
        or (not rff_sufficient and (max_buy_grps >= 2 or max_buy_sync >= 3))
    )
    sell_support = bool(
        (rff_cum_yi is not None and rff_cum_yi < 0.0)
        or (not rff_sufficient and (max_sell_grps >= 2 or max_sell_sync >= 3))
    )

    direction = "NEUTRAL"
    status = "NEUTRAL"
    rff_conflict = False
    conflict_blocked = False

    if not is_complete:
        status = "PARTIAL_WINDOW" if missing_dates else "WARMUP"
    elif today_conflict:
        status = "CONFLICT_BLOCKED"
        conflict_blocked = True
        conflict_review_note = f"当日({end_date})存在方向证据冲突，暂缓确立{expected_days}日窗口方向"
    elif b_score >= thr_mult and b_low > 0.0 and cum_low_raw > 0.0:
        if rff_conflict_buy:
            status = "RFF_CONFLICT"
            rff_conflict = True
        elif conflict_days > 0 and (len(clean_slots) < min_clean_days or b_score_clean < 0.8 * thr_mult):
            status = "CONFLICT_BLOCKED"
            conflict_blocked = True
            conflict_review_note = (
                f"窗口内含 {conflict_days} 个历史冲突日({','.join(conflict_dates)})，"
                f"剔除后其余 {len(clean_slots)} 日净额 {cum_clean_raw:+.1f}亿 未达确认线"
            )
        elif not buy_support:
            status = "INSUFFICIENT_SUPPORT"
        else:
            direction = "BUY"
            status = "CONFIRMED_BUY"
            if conflict_days > 0:
                conflict_review_note = (
                    f"窗口内含 {conflict_days} 个历史冲突日({','.join(conflict_dates)})，"
                    f"剔除后其余 {len(clean_slots)} 日净额仍达 {cum_clean_raw:+.1f}亿（复核通过）"
                )
    elif b_score <= -thr_mult and b_high < 0.0 and cum_high_raw < 0.0:
        if rff_conflict_sell:
            status = "RFF_CONFLICT"
            rff_conflict = True
        elif conflict_days > 0 and (len(clean_slots) < min_clean_days or b_score_clean > -0.8 * thr_mult):
            status = "CONFLICT_BLOCKED"
            conflict_blocked = True
            conflict_review_note = (
                f"窗口内含 {conflict_days} 个历史冲突日({','.join(conflict_dates)})，"
                f"剔除后其余 {len(clean_slots)} 日净额 {cum_clean_raw:+.1f}亿 未达确认线"
            )
        elif not sell_support:
            status = "INSUFFICIENT_SUPPORT"
        else:
            direction = "SELL"
            status = "CONFIRMED_SELL"
            if conflict_days > 0:
                conflict_review_note = (
                    f"窗口内含 {conflict_days} 个历史冲突日({','.join(conflict_dates)})，"
                    f"剔除后其余 {len(clean_slots)} 日净额仍达 {cum_clean_raw:+.1f}亿（复核通过）"
                )
    else:
        if b_score >= thr_mult and rff_conflict_buy:
            rff_conflict = True
        elif b_score <= -thr_mult and rff_conflict_sell:
            rff_conflict = True

    pref = label_prefix or f"近{expected_days}日"
    if status == "CONFIRMED_BUY":
        dir_label = f"{pref}偏买入"
    elif status == "CONFIRMED_SELL":
        dir_label = f"{pref}偏卖出"
    elif status == "PARTIAL_WINDOW":
        dir_label = f"{pref}数据待补全 ({valid_days}/{expected_days})"
    elif status == "WARMUP":
        dir_label = f"{pref}预热中 ({valid_days}/{expected_days})"
    elif status == "CONFLICT_BLOCKED":
        dir_label = f"{pref}信号冲突暂缓"
    elif status == "RFF_CONFLICT":
        dir_label = f"{pref}对照资金冲突"
    else:
        dir_label = f"{pref}走势平稳"

    return {
        "n_days": expected_days,
        "start_date": start_date,
        "end_date": end_date,
        "observed_days": observed_days,
        "valid_days": valid_days,
        "missing_dates": missing_dates,
        "is_complete": is_complete,
        "status": status,
        "direction": direction,
        "direction_label": dir_label,
        "cum_yi": round(cum_raw, 1),
        "cum_low_yi": round(cum_low_raw, 1),
        "cum_high_yi": round(cum_high_raw, 1),
        "stress_low_yi": round(stress_low_raw, 1),
        "stress_high_yi": round(stress_high_raw, 1),
        "envelope_mode": envelope_mode,
        "b_score": round(b_score, 2),
        "b_score_clean": round(b_score_clean, 2),
        "cum_clean_yi": round(cum_clean_raw, 1),
        "threshold_mult": round(thr_mult, 2),
        "threshold_yi": round(thr_mult * cur_T_s, 1),
        "rff_cum_yi": rff_cum_yi,
        "rff_valid_days": rff_valid_days,
        "rff_sufficient": rff_sufficient,
        "rff_conflict": rff_conflict,
        "rff_conflict_buy": rff_conflict_buy,
        "rff_conflict_sell": rff_conflict_sell,
        "conflict_days": conflict_days,
        "conflict_dates": conflict_dates,
        "conflict_blocked": conflict_blocked,
        "conflict_review_note": conflict_review_note,
        "evidence_support": buy_support if direction == "BUY" else (sell_support if direction == "SELL" else False),
    }


class WaveRegimeTracker:
    """
    严格因果（零前视 PIT）三速架构状态机（v4.4.0）：
      - 1日急报（FAST）：单日极端突击 >= 2.0*T_s 或已执行官宣事件独立触发，不强翻 5 日波段也不被旧累计吞没；
      - 5日主判断（MAIN）：固定 5 个交易日槽位（缺数记 None 绝不借老日凑窗）、默认 2.5*T_s、9 情景同路径先累加、保留历史 CONFLICT 记忆、新波段进入防左端滑出；
      - 10日中期确认（CONFIRM）：同一内核跑固定 10 个交易日（默认 3.5*T_s）+ 前后不重叠 5 日对比，区分启动/持续/降温/转向观察；
      - 仅依赖 <= trade_date 的历史槽位与已确认状态，严格满足 SQL 前缀截断零泄露；
      - 日历断档 > 25 天自动重置状态并清空槽位历史，杜绝跨月跨窗污染。
    """

    def __init__(
        self,
        cooldown_trading_days: int = 5,
        weekly_wave_mult: float = 2.5,
        confirm_10d_mult: float = 3.5,
        flash_mult: float = 2.0,
    ) -> None:
        self.cooldown_trading_days = max(2, int(cooldown_trading_days))
        self.weekly_wave_mult = float(weekly_wave_mult)
        self.confirm_10d_mult = float(confirm_10d_mult)
        self.flash_mult = float(flash_mult)
        self.day_idx: int = 0
        self.last_date: str | None = None
        self.last_confirmed_dir: int = 0          # +1 buy, -1 sell, 0 none
        self.last_confirmed_idx: int = -999
        self.last_confirmed_date: str | None = None
        self.active_wave_dir: int = 0             # 5日主波段持续状态 (+1 / -1 / 0)
        self.episode_id: str | None = None        # 当前波段唯一键，例如 BUY:2024-01-17
        self.confirmed10_in_ep: bool = False      # 当前波段是否已获 10 日中期确认
        self.cool_streak: int = 0                 # 5日主波段降温滞回计数（连续 2 日低于 0.5*thr5 退出）
        self.opp_streak: int = 0
        self.opp_cum_yi: float = 0.0
        self.opp_dir: int = 0
        self.regime_code: str = "NEUTRAL"         # BUY_WAVE / SELL_WAVE / NEUTRAL
        self.regime_days: int = 0
        # 严格按交易日历顺次记录全部槽位（含非 VERIFIED 缺数槽位、9 情景和、历史 CONFLICT 标记），上限 60 天
        self.slot_history: list[dict[str, Any]] = []

    @property
    def verified_history(self) -> list[tuple[str, float, float, float, float | None]]:
        """兼容只读视图：仅返回已核实槽位元组."""
        return [
            (
                str(s["trade_date"]),
                float(s["mid"]),
                float(s["low"] if s.get("low") is not None else s["mid"]),
                float(s["high"] if s.get("high") is not None else s["mid"]),
                s.get("r_ff_yi"),
            )
            for s in self.slot_history
            if s.get("verified") and s.get("mid") is not None
        ]

    def _reset_on_sparse_gap(self, trade_date: str) -> None:
        if self.last_date and _cal_days_between(self.last_date, trade_date) > 25:
            self.last_confirmed_dir = 0
            self.last_confirmed_idx = -999
            self.last_confirmed_date = None
            self.active_wave_dir = 0
            self.episode_id = None
            self.confirmed10_in_ep = False
            self.cool_streak = 0
            self.opp_streak = 0
            self.opp_cum_yi = 0.0
            self.opp_dir = 0
            self.regime_code = "NEUTRAL"
            self.regime_days = 0
            # 修复 T08：长断档必须同步清空槽位历史，严禁旧日期流入新 5/10 日窗口！
            self.slot_history.clear()

    def _recent_slots(self, trade_date: str, n_slots: int, max_cal_days: int) -> list[dict[str, Any]]:
        if n_slots <= 0 or not self.slot_history:
            return []
        tail = self.slot_history[-n_slots:]
        return [
            dict(s)
            for s in tail
            if 0 <= _cal_days_between(str(s["trade_date"]), trade_date) <= max_cal_days
        ]

    def snapshot_for_day(
        self,
        trade_date: str,
        F_center_raw: float | None,
        T_m: float,
        T_s: float,
        F_min_raw: float | None = None,
        F_max_raw: float | None = None,
        r_ff_yi: float | None = None,
        scen_sums: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """在当日评估前生成严格因果三速上下文快照（不修改内部状态，评估完后再 commit）."""
        self._reset_on_sparse_gap(trade_date)
        prior_slots_4 = self._recent_slots(trade_date, 4, 30)
        prior_slots_9 = self._recent_slots(trade_date, 9, 45)
        prior_slots_19 = self._recent_slots(trade_date, 19, 70)
        prior_slots_5 = self._recent_slots(trade_date, 5, 30)
        prior_slots_10 = self._recent_slots(trade_date, 10, 45)
        prior_slots_20 = self._recent_slots(trade_date, 20, 70)

        cum5_prev = float(sum(float(s["mid"]) for s in prior_slots_5 if s.get("verified") and s.get("mid") is not None))
        cum10_prev = float(sum(float(s["mid"]) for s in prior_slots_10 if s.get("verified") and s.get("mid") is not None))
        cum20_prev = float(sum(float(s["mid"]) for s in prior_slots_20 if s.get("verified") and s.get("mid") is not None))
        prev1_val = (
            float(self.slot_history[-1]["mid"])
            if (
                self.slot_history
                and self.slot_history[-1].get("verified")
                and self.slot_history[-1].get("mid") is not None
                and _cal_days_between(str(self.slot_history[-1]["trade_date"]), trade_date) <= 15
            )
            else 0.0
        )

        gap_from_last = self.day_idx - self.last_confirmed_idx
        cal_gap_last = (
            _cal_days_between(self.last_confirmed_date, trade_date)
            if self.last_confirmed_date
            else 9999
        )
        last_recent = (
            self.last_confirmed_dir != 0
            and gap_from_last <= self.cooldown_trading_days
            and cal_gap_last <= 20
        )

        return {
            "enabled": True,
            "day_idx": self.day_idx,
            "weekly_wave_mult": self.weekly_wave_mult,
            "confirm_10d_mult": self.confirm_10d_mult,
            "flash_mult": self.flash_mult,
            "prior_slots_4": prior_slots_4,
            "prior_slots_9": prior_slots_9,
            "prior_slots_19": prior_slots_19,
            "prior_slots_5": prior_slots_5,
            "prior_slots_10": prior_slots_10,
            "prior_slots_20": prior_slots_20,
            "today_scen_sums": dict(scen_sums) if isinstance(scen_sums, dict) and scen_sums else None,
            "prev1_yi": round(prev1_val, 1),
            "cum5_prev_yi": round(cum5_prev, 1),
            "cum10_prev_yi": round(cum10_prev, 1),
            "cum20_prev_yi": round(cum20_prev, 1),
            "active_wave_dir_prev": self.active_wave_dir,
            "episode_id_prev": self.episode_id,
            "confirmed10_in_ep_prev": self.confirmed10_in_ep,
            "cool_streak_prev": self.cool_streak,
            "wave_prev": self.active_wave_dir,
            "last_confirmed_dir": self.last_confirmed_dir if last_recent else 0,
            "days_since_last_confirmed": gap_from_last if last_recent else None,
            "opp_streak_prev": self.opp_streak,
            "opp_cum_prev_yi": round(self.opp_cum_yi, 1),
            "opp_dir_prev": self.opp_dir,
            "prev_regime_code": self.regime_code,
            "prev_regime_days": self.regime_days,
            "cooldown_trading_days": self.cooldown_trading_days,
        }

    def commit_day(
        self,
        *,
        trade_date: str,
        data_stage: str,
        F_center_raw: float | None,
        T_m: float,
        T_s: float,
        final_direction: str,
        wave_regime: dict[str, Any],
        F_min_raw: float | None = None,
        F_max_raw: float | None = None,
        r_ff_yi: float | None = None,
        scen_sums: dict[str, float] | None = None,
        has_conflict: bool | None = None,
        conflict_reasons: list[str] | None = None,
        core_sync: dict[str, Any] | None = None,
        day_slot: dict[str, Any] | None = None,
    ) -> None:
        """在当日终判完成后严格因果推进三速状态机与固定日历槽位（供 t+1 使用）."""
        self.day_idx += 1
        self.last_date = trade_date

        # 无论是否 VERIFIED 均写入固定交易日槽位（修复 T03：非 VERIFIED 记 verified=False 占位，绝不跳过！）
        if isinstance(day_slot, dict) and day_slot.get("trade_date") == trade_date:
            slot_rec = dict(day_slot)
        else:
            is_ver = data_stage == "VERIFIED" and F_center_raw is not None
            cur_f = float(F_center_raw) if is_ver else None
            cur_lo = (float(F_min_raw) if F_min_raw is not None else cur_f) if is_ver else None
            cur_hi = (float(F_max_raw) if F_max_raw is not None else cur_f) if is_ver else None
            cur_rff = (
                float(r_ff_yi)
                if (is_ver and r_ff_yi is not None and _is_finite(r_ff_yi))
                else None
            )
            inferred_conf = (
                bool(has_conflict)
                if has_conflict is not None
                else (final_direction in ("CONFLICT", "UNCERTAIN") or bool(conflict_reasons))
            )
            cs = core_sync or {}
            slot_rec = {
                "trade_date": trade_date,
                "verified": is_ver,
                "data_stage": data_stage,
                "mid": cur_f,
                "low": cur_lo,
                "high": cur_hi,
                "scen_sums": dict(scen_sums) if (is_ver and isinstance(scen_sums, dict) and scen_sums) else None,
                "T_m": float(T_m),
                "T_s": float(T_s),
                "r_ff_yi": cur_rff,
                "has_conflict": inferred_conf,
                "conflict_reasons": list(conflict_reasons or []),
                "core_buy_groups": int(cs.get("buy_group_count") or 0),
                "core_sell_groups": int(cs.get("sell_group_count") or 0),
                "core_sync_buy": int(cs.get("buy_count") or 0),
                "core_sync_sell": int(cs.get("sell_count") or 0),
            }

        self.slot_history.append(slot_rec)
        if len(self.slot_history) > 60:
            self.slot_history = self.slot_history[-60:]

        if not slot_rec.get("verified") or slot_rec.get("mid") is None:
            # 非 VERIFIED 缺数日：重置反向连续计数，保留波段历史但绝不推进为新确认
            self.opp_streak = 0
            self.opp_cum_yi = 0.0
            self.opp_dir = 0
            return

        cur_f_val = float(slot_rec["mid"])

        # 推进 5 日主波段持久状态
        wr = wave_regime or {}
        if "active_wave_dir" in wr:
            self.active_wave_dir = int(wr.get("active_wave_dir") or 0)
            self.episode_id = wr.get("episode_id")
            self.confirmed10_in_ep = bool(wr.get("confirmed10_in_ep", False))
            self.cool_streak = int(wr.get("cool_streak") or 0)
        else:
            reg_c = str(wr.get("regime_code") or "NEUTRAL")
            self.active_wave_dir = 1 if reg_c == "BUY_WAVE" else (-1 if reg_c == "SELL_WAVE" else 0)

        if final_direction in BUY_DIRECTION_CODES:
            self.last_confirmed_dir = 1
            self.last_confirmed_idx = self.day_idx - 1
            self.last_confirmed_date = trade_date
            self.opp_streak = 0
            self.opp_cum_yi = 0.0
            self.opp_dir = 0
        elif final_direction in SELL_DIRECTION_CODES:
            self.last_confirmed_dir = -1
            self.last_confirmed_idx = self.day_idx - 1
            self.last_confirmed_date = trade_date
            self.opp_streak = 0
            self.opp_cum_yi = 0.0
            self.opp_dir = 0
        elif final_direction == "WAVE_PULLBACK":
            p_dir = 1 if cur_f_val > 0 else (-1 if cur_f_val < 0 else 0)
            if p_dir != 0:
                if self.opp_dir == p_dir:
                    self.opp_streak += 1
                    self.opp_cum_yi += cur_f_val
                else:
                    self.opp_dir = p_dir
                    self.opp_streak = 1
                    self.opp_cum_yi = cur_f_val
        else:
            self.opp_streak = 0
            self.opp_cum_yi = 0.0
            self.opp_dir = 0

        new_reg = str(wr.get("regime_code") or "NEUTRAL")
        if new_reg == self.regime_code:
            self.regime_days = self.regime_days + 1 if new_reg != "NEUTRAL" else 0
        else:
            self.regime_code = new_reg
            self.regime_days = 1 if new_reg != "NEUTRAL" else 0


def infer_event_market_scope(ev: dict[str, Any]) -> str:
    """推断官方事件的市场/资产覆盖范围：A_BROAD / SOE_THEME / HK_THEME."""
    explicit = str(ev.get("market_scope") or "").strip().upper()
    if explicit in ("A_BROAD", "SOE_THEME", "HK_THEME"):
        return explicit
    title = str(ev.get("title") or "")
    t_set = {str(x) for x in (ev.get("target_indices") or []) if x}
    if "港股" in title:
        return "HK_THEME"
    if t_set and t_set <= SOE_THEME_INDICES:
        return "SOE_THEME"
    if (
        "央企" in title
        and not (t_set & BROAD_A_INDICES)
        and not any(k in title for k in ("沪深300", "中证500", "中证1000", "宽基", "科创", "创业板", "上证50", "科技"))
    ):
        return "SOE_THEME"
    return "A_BROAD"


def resolve_active_official_events(
    trade_date: str,
    dates_sorted: list[str],
    date_to_idx: dict[str, int],
    announcements: list[dict[str, Any]],
    window_trading_days: int = 5,
) -> list[dict[str, Any]]:
    """
    严格 PIT 短窗（1~5 交易日）激活查询：
      - 仅采纳 is_executed_etf == True 且 publish_date <= trade_date 的官方事件；
      - 交易日间隔 0 <= gap_td <= window_trading_days - 1（即披露当日及其后最多 4 个交易日），到期自动失效绝不永久固化。
    """
    cur_idx = date_to_idx.get(trade_date)
    if cur_idx is None or not announcements:
        return []
    win_start_idx = max(0, cur_idx - max(1, window_trading_days) + 1)
    win_start_date = dates_sorted[win_start_idx]
    # 兼容春节/国庆 7~10 天长假（5 个交易日跨春节最长 14~15 自然日），同时拦截稀疏夹具跨半月断档
    max_cal_days = max(15, max(1, window_trading_days) * 2 + 5)
    try:
        dt_trade = datetime.strptime(trade_date[:10], "%Y-%m-%d")
    except Exception:
        dt_trade = None

    active: list[dict[str, Any]] = []
    for ev in announcements:
        if not ev.get("is_executed_etf"):
            continue
        pub_d = str(ev.get("publish_date") or "")[:10]
        if len(pub_d) != 10:
            continue
        if win_start_date <= pub_d <= trade_date:
            if dt_trade is not None:
                try:
                    cal_gap = (dt_trade - datetime.strptime(pub_d, "%Y-%m-%d")).days
                    if cal_gap < 0 or cal_gap > max_cal_days:
                        continue
                except Exception:
                    pass
            active.append(
                {
                    "ann_id": ev.get("ann_id", ""),
                    "publish_date": pub_d,
                    "entity": ev.get("matched_keyword") or ev.get("org_name") or "",
                    "title": ev.get("title") or "",
                    "action": ev.get("action") or "增持",
                    "asset_scope": ev.get("asset_scope") or "ETF",
                    "stage": ev.get("stage") or "已执行",
                    "target_indices": list(ev.get("target_indices") or []),
                    "market_scope": infer_event_market_scope(ev),
                    "source": ev.get("source") or "",
                }
            )
    return active


def match_official_events_scope_and_direction(
    *,
    trade_date: str,
    verdict_code: str,
    F_center_raw: float | None,
    T_m: float,
    active_official_events: list[dict[str, Any]],
    index_flows: dict[str, dict[str, float]] | None = None,
    verified_new_channel_indices: set[str] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    对短窗内官方已执行 ETF 事件进行严格方向一致性 + 资产/市场范围匹配：
      - 返回 (official_scope_status, matched_events, scoped_events, background_events)
      - official_scope_status ∈ {"matched", "scoped_matched", "background", "unrelated", "none"}
      - 绝不允许：
          (1) 增持官宣事件背书 STRONG_SELL / MODERATE_SELL（或反向大流出）；
          (2) 港股主题事件 (HK_THEME) 进入 matched 背书 A 股宽基主池；
          (3) 央企主题事件 (SOE_THEME) 在央企主题同向估算占比 < 50% 时越界背书全池主判断
              （改为独立列示于 scoped_events，official_scope_status='scoped_matched'）。
    """
    if not active_official_events:
        return "none", [], [], []

    if verdict_code in ("STRONG_BUY", "MODERATE_BUY"):
        sig_dir = "buy"
    elif verdict_code in ("STRONG_SELL", "MODERATE_SELL"):
        sig_dir = "sell"
    elif verdict_code == "ROTATION":
        sig_dir = "rotation"
    else:
        sig_dir = "quiet"

    idx_flows = index_flows or {}
    nc_idxs = verified_new_channel_indices or set()
    matched: list[dict[str, Any]] = []
    scoped: list[dict[str, Any]] = []
    background: list[dict[str, Any]] = []
    saw_unrelated = False

    def _has_same_dir_flow(check_idxs: set[str], ev_dir: str, min_net: float, min_nt: float) -> bool:
        for ix in check_idxs:
            fl = idx_flows.get(ix)
            if not fl:
                continue
            nf = float(fl.get("net_flow_yi") or 0.0)
            nt = float(fl.get("nt_mid_yi") or 0.0)
            if ev_dir == "buy" and (nf >= min_net or nt >= min_nt):
                return True
            if ev_dir == "sell" and (nf <= -min_net or nt <= -min_nt):
                return True
        return False

    for ev in active_official_events:
        ev_dir = "sell" if str(ev.get("action") or "增持") == "减持" else "buy"
        scope = infer_event_market_scope(ev)
        ev_targets = {str(x) for x in (ev.get("target_indices") or []) if x}

        # 1. 严格方向一致性守卫：官宣增持绝不能背书净卖出，官宣减持绝不能背书净买入
        if ev_dir == "buy" and (sig_dir == "sell" or (F_center_raw is not None and F_center_raw <= -T_m)):
            saw_unrelated = True
            background.append(ev)
            continue
        if ev_dir == "sell" and (sig_dir == "buy" or (F_center_raw is not None and F_center_raw >= T_m)):
            saw_unrelated = True
            background.append(ev)
            continue

        # 2. 按事件市场/指数范围严格匹配
        if scope == "HK_THEME":
            # 港股主题 ETF 事件严禁进入 A 股宽基主池 matched
            saw_unrelated = True
            background.append(ev)
            continue

        if scope == "SOE_THEME":
            check_idxs = ev_targets or set(SOE_THEME_INDICES)
            same_sign_total = (
                F_center_raw is None
                or (ev_dir == "buy" and F_center_raw > 0.0)
                or (ev_dir == "sell" and F_center_raw < 0.0)
            )
            if idx_flows:
                has_theme_flow = _has_same_dir_flow(check_idxs, ev_dir, min_net=1.5, min_nt=1.0)
                soe_nt_same_dir = 0.0
                for ix in check_idxs:
                    fl = idx_flows.get(ix)
                    if not fl:
                        continue
                    nt = float(fl.get("nt_mid_yi") or 0.0)
                    if ev_dir == "buy" and nt > 0.0:
                        soe_nt_same_dir += nt
                    elif ev_dir == "sell" and nt < 0.0:
                        soe_nt_same_dir += -nt
                total_same_dir = (
                    (float(F_center_raw) if ev_dir == "buy" else -float(F_center_raw))
                    if F_center_raw is not None
                    else 0.0
                )
                soe_dominates_pool = bool(
                    total_same_dir > 1e-6 and (soe_nt_same_dir / total_same_dir) >= 0.50
                )
                theme_active = (sig_dir == ev_dir and has_theme_flow) or (
                    ev.get("publish_date") == trade_date and same_sign_total and has_theme_flow
                )
                if theme_active and soe_dominates_pool:
                    matched.append(ev)
                elif theme_active or (ev.get("publish_date") == trade_date and same_sign_total):
                    scoped.append(ev)
                else:
                    background.append(ev)
            else:
                if sig_dir == ev_dir:
                    scoped.append(ev)
                else:
                    background.append(ev)
            continue

        # scope == "A_BROAD"
        broad_targets = (ev_targets & BROAD_A_INDICES) or set(BROAD_A_INDICES)
        if sig_dir == ev_dir or sig_dir == "rotation":
            if not idx_flows or _has_same_dir_flow(broad_targets, ev_dir, min_net=2.0, min_nt=1.0):
                matched.append(ev)
            else:
                background.append(ev)
        elif ev_dir == "buy" and (nc_idxs & (ev_targets or BROAD_A_INDICES)):
            matched.append(ev)
        elif sig_dir == "quiet":
            # 静默日仅在「公告披露当日」且目标宽基指数确有显著同向机构净申赎且总体方向为正（如 2023-10-23 首日买入沪深300 +42.9亿）时才背书；
            # 后续静默尾日（如 2024-02-20 / 2025-04-11 负流入日）降为 background 背景，绝不误标 OFFICIAL_CONFIRMED！
            same_sign_total = F_center_raw is not None and (
                (ev_dir == "buy" and F_center_raw > 0.0) or (ev_dir == "sell" and F_center_raw < 0.0)
            )
            if (
                ev.get("publish_date") == trade_date
                and idx_flows
                and same_sign_total
                and _has_same_dir_flow(broad_targets, ev_dir, min_net=10.0, min_nt=5.0)
            ):
                matched.append(ev)
            else:
                background.append(ev)
        else:
            background.append(ev)

    if matched:
        return "matched", matched, scoped, background
    if scoped:
        return "scoped_matched", [], scoped, background
    if background and not saw_unrelated:
        return "background", [], [], background
    if background:
        return "unrelated", [], [], background
    return "none", [], [], []


def detect_new_channel_candidates(
    *,
    day_rows: list[dict[str, Any]],
    pit_info: dict[str, dict[str, Any]],
    etf_map: dict[str, dict[str, Any]],
    active_official_events: list[dict[str, Any]],
    core_F_yi: float,
    core_cum5_yi: float,
    core_sync_buy: int,
    T_s: float,
    hs300_pos60_prev: float,
    clean_q_by_idx: dict[str, float | None],
) -> list[dict[str, Any]]:
    """
    覆盖全部 w_prior < 5%（含 h0=0 与 0<r0<5%）的三阶段新通道旁路分支：
      - Stage 1（跨发行人同步冲击）：同精确指数中 >= 2 家不同基金公司发行人同步出现显著净申购（单只 F >= 1.5亿 且 份额跳升 >= 1.5%）；
      - Stage 2（散户混战底线否决阀）：真实成交额可得时要求子池效率 E >= 0.15；缺失真实成交额（eff_idx is None）时严禁绕过波段效率门槛；
      - Stage 3（官方事件或核心波段共振）：
          (a) 1~5 交易日短窗内存在针对该指数（或 A 股宽基全域，排除港股/央企主题）的已执行官方 ETF 增持事件；或
          (b) 12 核同步处于强护盘波段（核心单日 >= max(25, 0.8*T_s) 或 5日核心累计 >= max(60, 1.5*T_s)），
              且核心同步买 >= 4 只、前日 60 日位置 <= 50%、且真实子池效率 eff_idx is not None 且 >= 0.20。
    保留单 ETF Layer 1 weak_cap=2.5x 不动，仅并列输出候选估算。
    """
    official_etf_buy_events = [e for e in active_official_events if e.get("action", "增持") == "增持"]
    official_indices: set[str] = set()
    _broad_all = ("000300", "000016", "000905", "000852", "399006", "000688", "000510")
    for ev in official_etf_buy_events:
        scope = infer_event_market_scope(ev)
        if scope == "HK_THEME":
            continue
        t_list = ev.get("target_indices") or []
        if t_list:
            for idx_c in t_list:
                official_indices.add(str(idx_c))
        elif scope == "A_BROAD":
            official_indices.update(_broad_all)

    low_anchor_by_idx: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in day_rows:
        code = r["code"]
        if r.get("flow_status") not in ("ok", "split_adjusted"):
            continue
        D_yi = r.get("_D_yi")
        F_yi = r.get("_F_yi")
        S_prev = r.get("_S_prev_yi")
        if not (_is_finite(D_yi) and _is_finite(F_yi) and _is_finite(S_prev) and float(S_prev) > 0):
            continue
        pinfo = pit_info.get(code) or {}
        w_prior = float(pinfo.get("w_prior", 0.0))
        if w_prior >= 0.05:
            continue
        sp_adj = float(S_prev) * float(r.get("_a_t", 1.0)) if r.get("_is_split") else float(S_prev)
        if sp_adj <= 0:
            continue
        rel_d = float(D_yi) / sp_adj
        if float(F_yi) >= 1.5 and rel_d >= 0.015:
            meta = etf_map.get(code, {})
            low_anchor_by_idx[r["_exact_index"]].append(
                {
                    "code": code,
                    "name": meta.get("name", code),
                    "group_id": r.get("group_id") or meta.get("group", ""),
                    "issuer": meta.get("issuer") or code[:2],
                    "F_yi": float(F_yi),
                    "D_yi": float(D_yi),
                    "S_prev_adj": sp_adj,
                    "nav": float(r.get("_nav_eff") or r.get("nav") or r.get("close") or 1.0),
                    "rel_d": rel_d,
                    "amount": float(r.get("amount") or 0.0),
                    "amt_est": int(r.get("_amt_est") or 0),
                    "w_prior": w_prior,
                }
            )

    core_wave_active = (
        (core_F_yi >= max(25.0, 0.80 * T_s) or core_cum5_yi >= max(60.0, 1.50 * T_s))
        and core_sync_buy >= 4
        and hs300_pos60_prev <= 50.0
    )

    candidates: list[dict[str, Any]] = []
    for ex_idx, hits in low_anchor_by_idx.items():
        issuers = sorted({h["issuer"] for h in hits if h["issuer"]})
        # Stage 1: 同精确指数至少 2 家不同发行人同步冲击（绝不因单一 ETF 如 588000 误触发）
        if len(issuers) < 2:
            continue

        # Stage 2: 散户混战底线否决阀 E >= 0.15（仅真实成交额参与；无真实成交额不得绕过效率检验！）
        real_hits = [h for h in hits if h["amt_est"] == 0 and h["amount"] > 0]
        if real_hits:
            eff_idx: float | None = sum(abs(h["F_yi"]) * 1e8 for h in real_hits) / sum(h["amount"] for h in real_hits)
            if eff_idx < 0.15:
                continue
        else:
            eff_idx = None

        # Stage 3: 官方已执行 ETF 事件 OR 低位 12 核同步护盘波段共振（波段分支严格要求 eff_idx is not None and eff_idx >= 0.20！）
        has_off = bool(ex_idx in official_indices)
        has_wave = bool(core_wave_active and eff_idx is not None and eff_idx >= 0.20)
        if not (has_off or has_wave):
            continue

        efficiency_unverified = eff_idx is None
        q_peer = clean_q_by_idx.get(ex_idx)
        q_base = max(0.0, float(q_peer)) if q_peer is not None else 0.0
        tot_flow = sum(h["F_yi"] for h in hits)
        est_nc_yi: float | None
        if efficiency_unverified:
            est_nc_yi = None
        else:
            est_acc = 0.0
            for h in hits:
                excess_d = max(0.0, h["D_yi"] - q_base * h["S_prev_adj"])
                est_acc += excess_d * h["nav"] * 0.55
            est_nc_yi = round(est_acc, 1)
            # 扣除同指数对照流率后净超额不足 3.0 亿的微弱波动不升级为新通道候选（防止对照可解释的 +0.1~1.5 亿噪声）
            if est_nc_yi < 3.0:
                continue

        reason_parts = []
        if has_off:
            reason_parts.append("官方公告联动")
        if has_wave:
            reason_parts.append("核心宽基低位护盘联动")
        if efficiency_unverified:
            reason_parts.append("成交额为估算值，暂未验证")
        candidates.append(
            {
                "exact_index": ex_idx,
                "group_id": hits[0]["group_id"],
                "codes": sorted(h["code"] for h in hits),
                "issuers": issuers,
                "issuer_count": len(issuers),
                "raw_flow_yi": round(tot_flow, 1),
                "est_new_channel_yi": est_nc_yi,
                "eff_E": round(eff_idx, 3) if eff_idx is not None else None,
                "efficiency_unverified": efficiency_unverified,
                "verified": not efficiency_unverified,
                "trigger_reason": " + ".join(reason_parts),
            }
        )

    candidates.sort(key=lambda x: x["raw_flow_yi"], reverse=True)
    return candidates


def compute_untruncated_control_residual(
    *,
    day_rows: list[dict[str, Any]],
    inv_map: dict[str, dict[str, Any]],
    q_by_idx: dict[str, tuple[float | None, int, bool]],
    style_base_by_style: dict[str, float | None],
) -> dict[str, Any]:
    """
    计算未截断自由流通对照残差 R_ff（不截断到 [0, D]，允许反号以识别零售狂热日/套利日证据冲突 CONFLICT）：
      - 优先同精确指数纯净对照池 q_ctl（不采用 Layer 1 的 ±10% 截断）；
      - 对无纯净同指数对照（或仅 1 只单对照）的 SZ50 (000016) / SZ180 (000010) / CYB (399006)，叠加普通宽基风格基线 q_style；
      - 当全指数同步暴增（|q_ctl| >= 2.5% 且与高控盘标的同向暴冲）时降权对照（weight=0.5）并标注 whole_index_surge；
      - r_ff_pct 严格定义为规模加权自由流通残差率 R_ff_yi / AUM_eval * 100%，保证 r_ff_pct 与 r_ff_yi 数学符号恒一致；
        同时输出 raw_excess_pct = median(D/S - q_eff)*100% 供极高位暴涨日对照反超诊断。
    """
    r_ff_yi_total = 0.0
    aum_eval_total = 0.0
    raw_excess_buckets: dict[str, list[float]] = defaultdict(list)
    used_style_fallback = False
    whole_index_surge = False
    n_evaluated = 0

    for r in day_rows:
        code = r["code"]
        iv = inv_map.get(code)
        if not iv or r.get("flow_status") not in ("ok", "split_adjusted"):
            continue
        if (iv.get("w_prior") or 0.0) < 0.20 and (iv.get("_p_prev_for_ctl") or 0.0) < 0.20:
            continue
        D_yi = r.get("_D_yi")
        S_prev = r.get("_S_prev_yi")
        if not (_is_finite(D_yi) and _is_finite(S_prev) and float(S_prev) > 0):
            continue
        sp_adj = float(S_prev) * float(r.get("_a_t", 1.0)) if r.get("_is_split") else float(S_prev)
        if sp_adj <= 0:
            continue

        ex_idx = r["_exact_index"]
        q_c, n_c, idx_surge = q_by_idx.get(ex_idx, (None, 0, False))
        q_eff: float | None = q_c
        weight = 1.0
        if ex_idx in ("000016", "000010", "399006"):
            st_key = INDEX_STYLE_MAP.get(ex_idx)
            q_style = style_base_by_style.get(st_key) if st_key else None
            if q_eff is None and q_style is not None:
                q_eff = q_style
                weight = 0.60
                used_style_fallback = True
            elif q_eff is not None and n_c <= 1 and q_style is not None:
                q_eff = 0.5 * q_eff + 0.5 * q_style
                weight = 0.80
                used_style_fallback = True
        if q_eff is None:
            continue
        if idx_surge:
            whole_index_surge = True
            weight *= 0.50

        h_prev = max(0.0, float(iv.get("_p_prev_for_ctl") or 0.0) * sp_adj)
        nav = float(r.get("_nav_eff") or r.get("nav") or r.get("close") or 1.0)
        # 未截断自由流通超额流：R_ff = D - q_eff * (S_prev - H_prev)（允许反号！）
        r_ff_d = float(D_yi) - float(q_eff) * max(0.0, sp_adj - h_prev)
        r_ff_yi_total += r_ff_d * nav * weight
        aum_eval_total += sp_adj * nav * weight
        raw_ex_pct = (float(D_yi) / sp_adj - float(q_eff)) * 100.0
        raw_excess_buckets[ex_idx].append(raw_ex_pct)
        n_evaluated += 1

    if n_evaluated == 0 or aum_eval_total <= 0.0:
        return {
            "available": False,
            "r_ff_yi": None,
            "r_ff_pct": None,
            "raw_excess_pct": None,
            "n_indices": 0,
            "used_style_fallback": False,
            "whole_index_surge": False,
        }
    raw_idx_meds = [float(median(v)) for v in raw_excess_buckets.values() if v]
    r_ff_pct_val = round(r_ff_yi_total / aum_eval_total * 100.0, 3)
    return {
        "available": True,
        "r_ff_yi": round(r_ff_yi_total, 1),
        "r_ff_pct": r_ff_pct_val,
        "raw_excess_pct": round(float(median(raw_idx_meds)), 3) if raw_idx_meds else None,
        "n_indices": len(raw_idx_meds),
        "used_style_fallback": used_style_fallback,
        "whole_index_surge": whole_index_surge,
    }


def evaluate_direction_layer(
    *,
    trade_date: str,
    data_stage: str,
    verdict_code: str,
    F_center_raw: float | None,
    F_min_raw: float | None,
    F_max_raw: float | None,
    T_m: float,
    T_s: float,
    core_rows: list[dict[str, Any]],
    inv_map: dict[str, dict[str, Any]],
    r_ff_info: dict[str, Any],
    E_core: float | None,
    active_official_events: list[dict[str, Any]],
    new_channel_candidates: list[dict[str, Any]],
    rolling_history: list[float | None],
    direct_cap_active: bool,
    named_anchor_age_days: int | None,
    hs300_pos60_prev: float = 50.0,
    hs300_pct: float = 0.0,
    accounting_verdict_label: str = "",
    index_flows: dict[str, dict[str, float]] | None = None,
    rolling_r_ff_history: list[float | None] | None = None,
    wave_context: dict[str, Any] | None = None,
    scen_sums_raw: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    Layer 2 独立方向定性与统一终判契约 `decision`：
      - 绝不修改 Layer 1 保守估算金额；
      - 绝不把原始 E 或 Δlog E 作为正向身份加分，仅使用 E < 0.15 散户混战底线否决阀；
      - 严格统一 evidence_tier、direction_code (final_direction) 与 alert_kind 优先级，杜绝自相矛盾：
          1) 非 VERIFIED -> INSUFFICIENT_EVIDENCE；
          2) 存在 conflict_reasons -> CONFLICT 严格优先（官宣短窗仅保留作背景，绝不盖过冲突；新通道候选仅保留作旁路观察）；
          3) 已核实新通道候选（verified=True）且账面为 QUIET/MODERATE_BUY -> ANOMALY_NEW_CHANNEL；
          4) 12 核同步不足且非官宣匹配 -> ISOLATED_FLOW（不升级为高证据核心，不触发方向告警）；
          5) 账面 QUIET 下的极端独立 R_ff 双向线索 -> STEALTH_BUY_CLUE / STEALTH_SELL_CLUE（仅轻线索不弹单边告警）；
          6) 账面 QUIET -> ANCHOR_AGED（若后实名锚老化）或 OFFICIAL_CONFIRMED（仅当范围+方向命中）或 NO_SIGNAL（绝不标 HIGH_EVIDENCE_CORE！）；
          7) 有效单边/调仓信号 -> OFFICIAL_CONFIRMED（须范围+方向匹配）> ANCHOR_AGED > HIGH_EVIDENCE_CORE（须有实名锚+正向证据支撑）> INSUFFICIENT_EVIDENCE。
    """
    # 1. 12 核跨标的 & 跨宽基组去重同步脉冲
    core_sync_buy = 0
    core_sync_sell = 0
    buy_groups: set[str] = set()
    sell_groups: set[str] = set()
    core_F_yi = 0.0
    for r in core_rows:
        iv = inv_map.get(r["code"])
        if not iv or r.get("_F_yi") is None:
            continue
        df_v = float(iv.get("_center_dF_raw", 0.0))
        core_F_yi += df_v
        grp = str(r.get("group_id") or r.get("_exact_index") or r["code"])
        if df_v >= 1.0 or float(r["_F_yi"]) >= 2.0:
            core_sync_buy += 1
            buy_groups.add(grp)
        elif df_v <= -1.0 or float(r["_F_yi"]) <= -2.0:
            core_sync_sell += 1
            sell_groups.add(grp)

    # 2. 5/20 交易日多尺度持续性（严格按最近 5 / 20 个交易日槽位，含 R_ff 5 日滚动）
    win5 = [x for x in rolling_history[-5:] if x is not None]
    win20 = [x for x in rolling_history[-20:] if x is not None]
    cum5 = round(sum(win5), 1)
    cum20 = round(sum(win20), 1)
    buy_days_5 = sum(1 for x in win5 if x >= 0.45 * T_m)
    sell_days_5 = sum(1 for x in win5 if x <= -0.45 * T_m)
    buy_days_20 = sum(1 for x in win20 if x >= 0.45 * T_m)
    sell_days_20 = sum(1 for x in win20 if x <= -0.45 * T_m)

    r_ff_slots = [x for x in (rolling_r_ff_history or [])[-5:] if x is not None]
    r_ff_cum5 = round(sum(r_ff_slots), 1) if r_ff_slots else None
    r_ff_pos_5 = sum(1 for x in r_ff_slots if x > 0.0)
    r_ff_neg_5 = sum(1 for x in r_ff_slots if x < 0.0)

    # 3. 冲突检测（未截断自由流通 R_ff 反号 / 极高位暴涨狂热对照反超 / 9 情景大额跨零 / E < 0.15 散户混战底线否决阀）
    conflict_reasons: list[str] = []
    reason_codes: list[str] = []
    r_ff_pct = r_ff_info.get("r_ff_pct")
    r_ff_yi = r_ff_info.get("r_ff_yi")
    raw_excess_pct = r_ff_info.get("raw_excess_pct")
    retail_churn_veto = False
    r_ff_sign_conflict = False
    weak_core_sync = False

    if data_stage == "VERIFIED" and F_center_raw is not None:
        if verdict_code == "UNCERTAIN":
            conflict_reasons.append("各情景估算一正一负分歧较大")
            reason_codes.append("SCENARIO_CROSS_ZERO")
        if abs(F_center_raw) >= T_m:
            # 散户混战底线否决阀（仅否决，绝不加分！）
            if E_core is not None and E_core < 0.15:
                retail_churn_veto = True
                conflict_reasons.append(f"申赎集中度过低（仅 {E_core*100:.1f}%），疑似散户零散交易")
                reason_codes.append("RETAIL_CHURN_VETO_E")
            # 规则 1：严格同口径自由流通残差 R_ff 反号检测
            if r_ff_pct is not None:
                if r_ff_yi is not None:
                    if F_center_raw >= T_m and r_ff_pct <= -0.35 and r_ff_yi <= -0.30 * T_m:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(
                            f"普通对照 ETF 资金反向（差值 {r_ff_pct:+.2f}%，约 {r_ff_yi:+.1f}亿）"
                        )
                        reason_codes.append("RFF_SIGN_CONFLICT")
                    elif F_center_raw <= -T_m and r_ff_pct >= 0.35 and r_ff_yi >= 0.30 * T_m:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(
                            f"普通对照 ETF 资金反向（差值 {r_ff_pct:+.2f}%，约 {r_ff_yi:+.1f}亿）"
                        )
                        reason_codes.append("RFF_SIGN_CONFLICT")
                else:
                    if F_center_raw >= T_m and r_ff_pct <= -0.50:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(f"普通对照 ETF 资金反向（差值 {r_ff_pct:+.2f}%）")
                        reason_codes.append("RFF_SIGN_CONFLICT")
                    elif F_center_raw <= -T_m and r_ff_pct >= 0.50:
                        r_ff_sign_conflict = True
                        conflict_reasons.append(f"普通对照 ETF 资金反向（差值 {r_ff_pct:+.2f}%）")
                        reason_codes.append("RFF_SIGN_CONFLICT")
            # 规则 2：极高位暴涨日全市场申购狂热且对照组增幅显著反超核心高控盘池（如 2024-09-30），绝不误伤低位护盘
            if (
                not r_ff_sign_conflict
                and F_center_raw >= T_s
                and r_ff_info.get("whole_index_surge")
                and raw_excess_pct is not None
                and raw_excess_pct <= -1.0
                and (hs300_pos60_prev >= 85.0 or hs300_pct >= 3.0)
            ):
                r_ff_sign_conflict = True
                conflict_reasons.append(
                    f"高位普涨狂热，普通 ETF 申购增速反超核心池（差值 {raw_excess_pct:+.2f}%）"
                )
                reason_codes.append("EXTREME_HIGH_FRENZY_OVERTAKE")

            # 12 核跨标的 & 跨宽基组去重同步脉冲不足（如仅 1~2 只孤立套利，或温和日仅单一宽基组 <=3 只）
            dom_sync = core_sync_buy if F_center_raw > 0 else core_sync_sell
            dom_groups = len(buy_groups) if F_center_raw > 0 else len(sell_groups)
            if abs(F_center_raw) < 2.0 * T_s:
                if dom_sync <= 2 or (
                    verdict_code in ("MODERATE_BUY", "MODERATE_SELL") and dom_groups <= 1 and dom_sync <= 3
                ):
                    weak_core_sync = True
                    reason_codes.append("WEAK_CORE_SYNC")

    # 4. 新通道候选核实分离（缺失真实成交额仅留观察，不升格为核实候选）
    verified_nc = [c for c in new_channel_candidates if not c.get("efficiency_unverified", False)]
    has_verified_new_channel = len(verified_nc) > 0
    verified_nc_indices = {str(c.get("exact_index") or "") for c in verified_nc if c.get("exact_index")}

    # 5. 官方已执行 ETF 事件范围 & 方向一致性校验
    official_scope_status, matched_official_events, scoped_official_events, background_official_events = match_official_events_scope_and_direction(
        trade_date=trade_date,
        verdict_code=verdict_code,
        F_center_raw=F_center_raw,
        T_m=T_m,
        active_official_events=active_official_events,
        index_flows=index_flows,
        verified_new_channel_indices=verified_nc_indices,
    )
    has_matched_official = official_scope_status == "matched"
    if has_matched_official:
        reason_codes.append("OFFICIAL_EVENT_MATCHED")
    elif official_scope_status == "scoped_matched":
        reason_codes.append("OFFICIAL_EVENT_SCOPED_THEME")
    elif official_scope_status == "unrelated":
        reason_codes.append("OFFICIAL_EVENT_SCOPE_OR_DIR_MISMATCH")
    elif official_scope_status == "background":
        reason_codes.append("OFFICIAL_EVENT_BACKGROUND")

    anchor_aged = bool(direct_cap_active or (named_anchor_age_days is not None and named_anchor_age_days > 200))
    if anchor_aged:
        reason_codes.append("ANCHOR_AGED")

    # 6. 账面 QUIET 下的高门槛独立双向 R_ff 线索（仅作温和线索，绝不宣称确认买卖）
    stealth_clue: str | None = None
    if (
        data_stage == "VERIFIED"
        and verdict_code == "QUIET"
        and not conflict_reasons
        and not has_verified_new_channel
        and r_ff_info.get("available")
        and int(r_ff_info.get("n_indices") or 0) >= 2
        and not r_ff_info.get("whole_index_surge")
        and r_ff_pct is not None
        and r_ff_yi is not None
    ):
        if float(r_ff_pct) >= 1.5 and float(r_ff_yi) >= T_s:
            stealth_clue = "STEALTH_BUY_CLUE"
            reason_codes.append("STEALTH_RFF_BUY_CLUE")
        elif float(r_ff_pct) <= -1.5 and float(r_ff_yi) <= -T_s:
            stealth_clue = "STEALTH_SELL_CLUE"
            reason_codes.append("STEALTH_RFF_SELL_CLUE")

    # 正向核心支撑判定（防止无支撑/缺锚默认落入 HIGH_EVIDENCE_CORE）
    dom_sync_val = core_sync_buy if (F_center_raw or 0.0) >= 0 else core_sync_sell
    dom_groups_val = len(buy_groups) if (F_center_raw or 0.0) >= 0 else len(sell_groups)
    r_ff_aligned = False
    if r_ff_info.get("available") and r_ff_pct is not None and F_center_raw is not None:
        if F_center_raw >= T_m and float(r_ff_pct) > 0.0:
            r_ff_aligned = True
        elif F_center_raw <= -T_m and float(r_ff_pct) < 0.0:
            r_ff_aligned = True
        elif verdict_code == "ROTATION" and abs(float(r_ff_pct)) >= 0.15:
            r_ff_aligned = True
    r_ff_opposed = bool(
        verdict_code != "ROTATION"
        and r_ff_info.get("available")
        and r_ff_yi is not None
        and F_center_raw is not None
        and (float(F_center_raw) * float(r_ff_yi) <= 0.0)
    )
    has_positive_core_support = bool(
        named_anchor_age_days is not None
        and (
            r_ff_aligned
            or (not r_ff_opposed and (dom_groups_val >= 2 or dom_sync_val >= 3))
            or (verdict_code == "ROTATION" and core_sync_buy >= 1 and core_sync_sell >= 1)
        )
    )

    # 7. 统一终判优先级（evidence_tier、final_direction、alert_kind 单一真源，零矛盾！）
    nc_total_est_yi = round(sum(float(c["est_new_channel_yi"]) for c in verified_nc if c.get("est_new_channel_yi") is not None), 1)
    nc_total_raw_yi = round(sum(float(c["raw_flow_yi"]) for c in new_channel_candidates), 1)

    if data_stage != "VERIFIED":
        dir_code = verdict_code
        dir_label = accounting_verdict_label or VERDICT_LABELS_MAP.get(verdict_code, "待沪深官方份额核实")
        ev_code = "INSUFFICIENT_EVIDENCE"
        alert_kind = "prelim" if verdict_code in ("PRELIM_RESCUE", "PRELIM_SELL") else "none"
        reason_codes.append(f"STAGE_{data_stage}")
    elif conflict_reasons:
        # CONFLICT 永远优先于官宣短窗与新通道候选！
        ev_code = "CONFLICT"
        dir_code = "UNCERTAIN" if verdict_code == "UNCERTAIN" else "CONFLICT"
        dir_label = VERDICT_LABELS_MAP[dir_code]
        alert_kind = (
            "conflict"
            if (
                verdict_code in ("STRONG_BUY", "STRONG_SELL", "ROTATION")
                or (F_center_raw is not None and abs(F_center_raw) >= T_s)
            )
            else "none"
        )
    elif has_verified_new_channel and verdict_code == "QUIET":
        # 仅当 Layer 1 因低实名锚漏检（账面 QUIET）时，由 Layer 2 升格主方向为 ANOMALY_NEW_CHANNEL；
        # 若 Layer 1 已检出 STRONG_BUY / MODERATE_BUY，则保留买盘主方向并并列呈现新通道候选提示（防止覆盖真救市买盘如 2024-02-06！）
        dir_code = "ANOMALY_NEW_CHANNEL"
        dir_label = VERDICT_LABELS_MAP[dir_code]
        ev_code = "OFFICIAL_CONFIRMED" if has_matched_official else "NEW_CHANNEL_CANDIDATE"
        alert_kind = "candidate"
        reason_codes.append("NEW_CHANNEL_CANDIDATE_VERIFIED")
    elif weak_core_sync and verdict_code in ("MODERATE_BUY", "MODERATE_SELL") and not has_matched_official:
        dir_code = "ISOLATED_FLOW"
        dir_label = VERDICT_LABELS_MAP[dir_code]
        ev_code = "ANCHOR_AGED" if anchor_aged else "INSUFFICIENT_EVIDENCE"
        alert_kind = "none"
    elif stealth_clue is not None:
        dir_code = stealth_clue
        dir_label = VERDICT_LABELS_MAP[dir_code]
        ev_code = "ANCHOR_AGED" if anchor_aged else "INSUFFICIENT_EVIDENCE"
        alert_kind = "none"
    elif verdict_code == "QUIET":
        dir_code = "QUIET"
        dir_label = VERDICT_LABELS_MAP["QUIET"]
        if has_matched_official:
            ev_code = "OFFICIAL_CONFIRMED"
        elif anchor_aged:
            ev_code = "ANCHOR_AGED"
        else:
            ev_code = "NO_SIGNAL"
        alert_kind = "none"
    else:
        dir_code = verdict_code
        if has_matched_official:
            ev_code = "OFFICIAL_CONFIRMED"
        elif anchor_aged:
            ev_code = "ANCHOR_AGED"
        elif has_positive_core_support:
            ev_code = "HIGH_EVIDENCE_CORE"
        else:
            ev_code = "INSUFFICIENT_EVIDENCE"
            reason_codes.append("LACK_POSITIVE_SUPPORT")
        label_map = {
            "STRONG_BUY": "官方公告印证 · 强力买入" if has_matched_official else VERDICT_LABELS_MAP["STRONG_BUY"],
            "MODERATE_BUY": "官方公告印证 · 温和买入" if has_matched_official else VERDICT_LABELS_MAP["MODERATE_BUY"],
            "STRONG_SELL": "官方公告印证 · 显著卖出" if has_matched_official else VERDICT_LABELS_MAP["STRONG_SELL"],
            "MODERATE_SELL": "官方公告印证 · 温和卖出" if has_matched_official else VERDICT_LABELS_MAP["MODERATE_SELL"],
            "ROTATION": VERDICT_LABELS_MAP["ROTATION"],
        }
        dir_label = label_map.get(verdict_code, accounting_verdict_label or VERDICT_LABELS_MAP.get(verdict_code, "暂无明显异动"))
        alert_kind = "directional" if verdict_code in ("STRONG_BUY", "STRONG_SELL", "ROTATION") else "none"

    # 8. 严格因果三速架构（v4.5.0：1日极端急报 + 5日主判断 + 10日中期趋势确认）：
    #    - 1日急报（FAST）：单日极端异动 >= 2.0*T_s（且情景同向、无冲突）或匹配已执行官宣事件，独立呈现且不被旧累计静默吞没；
    #    - 5日主判断（MAIN）：固定 5 个交易日槽位、9 情景同路径先累加、保留历史 CONFLICT 记忆、默认主线 2.5*T_s，
    #      真正与“当日必须达日度门槛”解耦（新波段进入加当日同向防左端滑出守卫）；
    #    - 10日中期确认（CONFIRM）：同一内核跑固定 10 个交易日（默认 3.5*T_s）+ 前后不重叠 5 日对比，
    #      独立展示趋势阶段（启动 / 中期持续 / 放缓降温 / 转向观察），绝不覆盖 5 日转弱或转向；
    #    - 波段提醒默认按状态变化去重（WAVE_ENTER / WAVE_REVERSAL / TREND_CONFIRMED_10D / FLASH_EVENT）。
    wctx = wave_context if (wave_context and wave_context.get("enabled")) else None
    anti_whipsaw_applied = False
    anti_whipsaw_reason = ""
    pending_reversal_dir: str | None = None
    pending_reversal_days = 0
    trigger_mode = "NONE"
    wave_transition = "NONE"
    alert_transition_eligible = False
    episode_id: str | None = None
    active_wave_dir = 0
    confirmed10_in_ep = False
    cool_streak = 0
    trend_phase = "NEUTRAL"
    trend_phase_label = "走势平稳"

    eff_scen_sums = (
        dict(scen_sums_raw)
        if isinstance(scen_sums_raw, dict) and scen_sums_raw
        else (
            dict(wctx["today_scen_sums"])
            if (wctx and isinstance(wctx.get("today_scen_sums"), dict) and wctx.get("today_scen_sums"))
            else None
        )
    )
    r_ff_today_num = (
        float(r_ff_yi)
        if (data_stage == "VERIFIED" and r_ff_info.get("available") and r_ff_yi is not None and _is_finite(r_ff_yi))
        else None
    )
    today_slot: dict[str, Any] = {
        "trade_date": trade_date,
        "verified": bool(data_stage == "VERIFIED" and F_center_raw is not None),
        "data_stage": data_stage,
        "mid": float(F_center_raw) if (data_stage == "VERIFIED" and F_center_raw is not None) else None,
        "low": (
            float(F_min_raw) if F_min_raw is not None else float(F_center_raw)
        ) if (data_stage == "VERIFIED" and F_center_raw is not None) else None,
        "high": (
            float(F_max_raw) if F_max_raw is not None else float(F_center_raw)
        ) if (data_stage == "VERIFIED" and F_center_raw is not None) else None,
        "scen_sums": eff_scen_sums if (data_stage == "VERIFIED" and F_center_raw is not None) else None,
        "T_m": float(T_m),
        "T_s": float(T_s),
        "r_ff_yi": r_ff_today_num,
        "has_conflict": bool(conflict_reasons),
        "conflict_reasons": list(conflict_reasons),
        "core_buy_groups": len(buy_groups),
        "core_sell_groups": len(sell_groups),
        "core_sync_buy": core_sync_buy,
        "core_sync_sell": core_sync_sell,
    }

    daily_event: dict[str, Any] = {
        "active": False,
        "kind": "NONE",
        "direction": "NEUTRAL",
        "label": "今日无单日突发异动",
        "amount_yi": round(float(F_center_raw), 1) if (data_stage == "VERIFIED" and F_center_raw is not None) else None,
        "multiple_ts": round(float(F_center_raw) / max(T_s, 1e-6), 2) if (data_stage == "VERIFIED" and F_center_raw is not None) else None,
        "is_counter_wave": False,
        "summary": "",
    }
    window_5: dict[str, Any]
    window_10: dict[str, Any]
    prev_window_5: dict[str, Any] | None = None

    if wctx is not None:
        w_mult = float(wctx.get("weekly_wave_mult") or 2.5)
        c10_mult = float(wctx.get("confirm_10d_mult") or 3.5)
        fl_mult = float(wctx.get("flash_mult") or 2.0)
        weekly_thr = w_mult * T_s
        confirm10_thr = c10_mult * T_s
        flash_thr = fl_mult * T_s

        slots_5 = list(wctx.get("prior_slots_4") or []) + [today_slot]
        slots_10 = list(wctx.get("prior_slots_9") or []) + [today_slot]
        slots_20 = list(wctx.get("prior_slots_19") or []) + [today_slot]

        window_5 = evaluate_window_slots(
            slots_5, n_days=5, thr_mult=w_mult, cur_T_s=T_s, cur_T_m=T_m, label_prefix="近5日"
        )
        window_10 = evaluate_window_slots(
            slots_10, n_days=10, thr_mult=c10_mult, cur_T_s=T_s, cur_T_m=T_m, label_prefix="近10日"
        )
        if len(slots_10) == 10:
            prev_window_5 = evaluate_window_slots(
                slots_10[:5], n_days=5, thr_mult=w_mult, cur_T_s=T_s, cur_T_m=T_m, label_prefix="前5日"
            )
        cum20_now = round(
            sum(float(s["mid"]) for s in slots_20 if s.get("verified") and s.get("mid") is not None), 1
        )

        prev_wave_dir = int(wctx.get("active_wave_dir_prev") or 0)
        prev_ep_id = wctx.get("episode_id_prev")
        prev_conf10 = bool(wctx.get("confirmed10_in_ep_prev", False))
        prev_cool = int(wctx.get("cool_streak_prev") or 0)
        last_conf_dir = int(wctx.get("last_confirmed_dir") or 0)
        opp_streak_prev = int(wctx.get("opp_streak_prev") or 0)
        opp_dir_prev = int(wctx.get("opp_dir_prev") or 0)

        win5_dir = 1 if window_5["direction"] == "BUY" else (-1 if window_5["direction"] == "SELL" else 0)
        win10_dir = 1 if window_10["direction"] == "BUY" else (-1 if window_10["direction"] == "SELL" else 0)
        prev5_dir = (
            (1 if prev_window_5["direction"] == "BUY" else (-1 if prev_window_5["direction"] == "SELL" else 0))
            if prev_window_5
            else 0
        )

        if data_stage == "VERIFIED" and F_center_raw is not None:
            cur_f = float(F_center_raw)
            cur_lo = float(F_min_raw) if F_min_raw is not None else cur_f
            cur_hi = float(F_max_raw) if F_max_raw is not None else cur_f

            # Speed 1（FAST）：独立 1 日极端异动 / 已执行官宣事件（绝不被旧累计或波段冷却静默吞没）
            off_buy_matched = has_matched_official and any(
                str(e.get("action") or "增持") != "减持" for e in matched_official_events
            )
            off_sell_matched = has_matched_official and any(
                str(e.get("action") or "") == "减持" for e in matched_official_events
            )
            extreme_buy = bool(
                not conflict_reasons and cur_f >= flash_thr and cur_lo >= 0.65 * T_m
            )
            extreme_sell = bool(
                not conflict_reasons and cur_f <= -flash_thr and cur_hi <= -0.65 * T_m
            )
            daily_event_dir = 0
            if not conflict_reasons and (off_buy_matched or extreme_buy):
                daily_event_dir = 1
                daily_event["active"] = True
                daily_event["direction"] = "BUY"
                daily_event["kind"] = "OFFICIAL_BUY" if off_buy_matched else "EXTREME_BUY"
                daily_event["label"] = (
                    f"官方增持突发（当日 {cur_f:+.1f}亿）"
                    if off_buy_matched
                    else f"单日大额急买（{cur_f:+.1f}亿，达常态线 {cur_f / max(T_s, 1e-6):.1f} 倍）"
                )
            elif not conflict_reasons and (off_sell_matched or extreme_sell):
                daily_event_dir = -1
                daily_event["active"] = True
                daily_event["direction"] = "SELL"
                daily_event["kind"] = "OFFICIAL_SELL" if off_sell_matched else "EXTREME_SELL"
                daily_event["label"] = (
                    f"官方减持突发（当日 {cur_f:+.1f}亿）"
                    if off_sell_matched
                    else f"单日大额急卖（{cur_f:+.1f}亿，达常态线 {abs(cur_f) / max(T_s, 1e-6):.1f} 倍）"
                )

            # Speed 2（MAIN）：独立 5 日主波段状态机（防左端滑出假启动 + 防末日弱尾部入场 + 2日降温滞回退出）
            post_roll_4 = slots_5[1:]
            b4_valid = (
                len(slots_5) == 5
                and len(post_roll_4) == 4
                and all(s.get("verified") and s.get("mid") is not None for s in post_roll_4)
            )
            b4_no_slot0 = (
                sum(
                    float(s["mid"]) / max(float(s.get("T_s") or T_s or 1.0), 1e-6)
                    for s in post_roll_4
                )
                if b4_valid
                else 0.0
            )

            def _same_active_5d(d_sign: int) -> int:
                return sum(
                    1
                    for s in slots_5
                    if s.get("verified")
                    and s.get("mid") is not None
                    and d_sign * float(s["mid"]) >= 0.45 * float(s.get("T_m") or T_m)
                )

            can_enter_buy = bool(
                win5_dir == 1
                and cur_f > 0.0
                and (
                    daily_event_dir == 1
                    or (cur_f >= 0.45 * T_m and _same_active_5d(1) >= 2 and b4_no_slot0 >= 0.5 * w_mult)
                )
            )
            can_enter_sell = bool(
                win5_dir == -1
                and cur_f < 0.0
                and (
                    daily_event_dir == -1
                    or (cur_f <= -0.45 * T_m and _same_active_5d(-1) >= 2 and b4_no_slot0 <= -0.5 * w_mult)
                )
            )
            off_rev_buy = bool(off_buy_matched and not conflict_reasons and cur_f >= 0.0)
            off_rev_sell = bool(off_sell_matched and not conflict_reasons and cur_f <= 0.0)

            if prev_wave_dir == 0:
                if can_enter_buy:
                    active_wave_dir = 1
                    wave_transition = "WAVE_ENTER"
                    episode_id = f"BUY:{trade_date}"
                    cool_streak = 0
                    confirmed10_in_ep = win10_dir == 1
                elif can_enter_sell:
                    active_wave_dir = -1
                    wave_transition = "WAVE_ENTER"
                    episode_id = f"SELL:{trade_date}"
                    cool_streak = 0
                    confirmed10_in_ep = win10_dir == -1
                else:
                    active_wave_dir = 0
                    wave_transition = "NONE"
                    episode_id = None
                    cool_streak = 0
                    confirmed10_in_ep = False
            else:
                # 已有 5 日波段：检查独立反向 5 日确认 / 官宣反转 / 降温退出 / 10 日升级确认
                if (prev_wave_dir == -1 and (can_enter_buy or off_rev_buy)) or (
                    prev_wave_dir == 1 and (can_enter_sell or off_rev_sell)
                ):
                    active_wave_dir = -prev_wave_dir
                    wave_transition = "WAVE_REVERSAL"
                    episode_id = f"{'BUY' if active_wave_dir == 1 else 'SELL'}:{trade_date}"
                    cool_streak = 0
                    confirmed10_in_ep = win10_dir == active_wave_dir
                elif (
                    not window_5["is_complete"]
                    or bool(conflict_reasons)
                    or window_5["conflict_blocked"]
                    or (prev_wave_dir == 1 and window_5["rff_conflict_buy"])
                    or (prev_wave_dir == -1 and window_5["rff_conflict_sell"])
                    or (prev_wave_dir * float(window_5["b_score"]) < 0.5 * w_mult)
                ):
                    cool_streak = prev_cool + 1
                    if cool_streak >= 2 or not window_5["is_complete"]:
                        active_wave_dir = 0
                        wave_transition = "WAVE_EXIT_COOLING"
                        episode_id = None
                        confirmed10_in_ep = False
                    else:
                        active_wave_dir = prev_wave_dir
                        wave_transition = "WAVE_COOLING_WATCH"
                        episode_id = prev_ep_id
                        confirmed10_in_ep = prev_conf10
                else:
                    active_wave_dir = prev_wave_dir
                    cool_streak = 0
                    episode_id = prev_ep_id or f"{'BUY' if active_wave_dir == 1 else 'SELL'}:{trade_date}"
                    if win10_dir == active_wave_dir and not prev_conf10:
                        wave_transition = "TREND_CONFIRMED_10D"
                        confirmed10_in_ep = True
                    else:
                        wave_transition = "WAVE_CONTINUE"
                        confirmed10_in_ep = prev_conf10 or (win10_dir == active_wave_dir)

            # 标注 1 日急报是否与当前 5 日主波段反向
            daily_event["is_counter_wave"] = bool(
                daily_event_dir != 0 and active_wave_dir != 0 and daily_event_dir == -active_wave_dir
            )
            if daily_event["active"]:
                if daily_event["is_counter_wave"]:
                    daily_event["summary"] = (
                        f"近5日仍偏{'买入' if active_wave_dir == 1 else '卖出'}（{window_5['cum_yi']:+.1f}亿），"
                        f"今日出现反向大额波动（{cur_f:+.1f}亿），暂保持转向观察"
                    )
                else:
                    daily_event["summary"] = daily_event["label"]

            # Speed 3（CONFIRM）：10 日中期趋势阶段与前后不重叠 5 日四态分类
            if conflict_reasons:
                trend_phase, trend_phase_label = "CONFLICT", "证据冲突 · 暂缓确认"
            elif not window_5["is_complete"]:
                trend_phase = "PARTIAL"
                trend_phase_label = f"5日窗口覆盖 {window_5['valid_days']}/5 · 暂缓确认"
            elif daily_event["is_counter_wave"]:
                trend_phase, trend_phase_label = "REVERSAL_WATCH", "波段内反向突发波动 · 转向观察"
            elif active_wave_dir == 1:
                if win10_dir == 1:
                    if prev5_dir == 1:
                        trend_phase, trend_phase_label = "SUSTAINED_BUY", "中期持续增持"
                    else:
                        trend_phase, trend_phase_label = "CONFIRMED_BUY", "增持趋势确认"
                elif win10_dir == -1:
                    trend_phase, trend_phase_label = "REVERSAL_WATCH", "近5日转强增持（10日仍偏弱）"
                else:
                    trend_phase, trend_phase_label = "EMERGING_BUY", "近5日开始增持"
            elif active_wave_dir == -1:
                if win10_dir == -1:
                    if prev5_dir == -1:
                        trend_phase, trend_phase_label = "SUSTAINED_SELL", "中期持续减持"
                    else:
                        trend_phase, trend_phase_label = "CONFIRMED_SELL", "减持趋势确认"
                elif win10_dir == 1:
                    trend_phase, trend_phase_label = "REVERSAL_WATCH", "近5日转弱流出（10日仍偏正）"
                else:
                    trend_phase, trend_phase_label = "EMERGING_SELL", "近5日开始减持"
            elif win10_dir == 1:
                trend_phase, trend_phase_label = "COOLING_BUY", "10日偏买，近5日放缓"
            elif win10_dir == -1:
                trend_phase, trend_phase_label = "COOLING_SELL", "10日偏卖，近5日放缓"
            else:
                trend_phase, trend_phase_label = "NEUTRAL", "走势平稳"

            # 统一终判路由（CONFLICT 永远最高优先级，绝不被 5 日波段或官宣覆盖）
            if conflict_reasons:
                # 保留 step 7 已判定的 CONFLICT / UNCERTAIN
                alert_transition_eligible = alert_kind == "conflict"
            elif active_wave_dir != 0:
                # 5日主波段已确立（真正与当日日度门槛解耦！）
                is_opp_day = (active_wave_dir * cur_f) <= -T_m
                if is_opp_day:
                    anti_whipsaw_applied = True
                    opp_streak_now = (opp_streak_prev + 1) if opp_dir_prev == -active_wave_dir else 1
                    pending_reversal_dir = "sell" if active_wave_dir == 1 else "buy"
                    pending_reversal_days = opp_streak_now
                    dir_code = "WAVE_PULLBACK"
                    if daily_event["is_counter_wave"]:
                        dir_label = "波段内反向大额波动 · 转向观察"
                        anti_whipsaw_reason = daily_event["summary"]
                        trigger_mode = "FLASH_COUNTER_WAVE"
                        alert_kind = "flash_event"
                        alert_transition_eligible = True
                        reason_codes.append("COUNTER_WAVE_FLASH_EVENT")
                    else:
                        dir_label = (
                            "偏买波段内反向小幅脉冲（主方向未变）"
                            if active_wave_dir == 1
                            else "偏卖波段内反向小幅脉冲（主方向未变）"
                        )
                        anti_whipsaw_reason = (
                            f"近5日累计 {window_5['cum_yi']:+.1f}亿（核实 {window_5['valid_days']}/5日）"
                            f"仍处{'偏买' if active_wave_dir == 1 else '偏卖'}波段，"
                            f"今日反向 {cur_f:+.1f}亿 暂作波段内波动观察"
                        )
                        alert_kind = "none"
                        alert_transition_eligible = False
                        reason_codes.append("ANTI_WHIPSAW_WAVE_PULLBACK")
                    ev_code = "ANCHOR_AGED" if anchor_aged else "INSUFFICIENT_EVIDENCE"
                elif verdict_code == "ROTATION" and not daily_event["active"] and (active_wave_dir * cur_f > -T_m):
                    # 波段持续期或放缓观察期内的跨宽基调仓日：保留 ROTATION 日度提示，波段状态仍展示 5 日主波段
                    trigger_mode = "WEEKLY_WAVE"
                    alert_kind = "directional"
                    alert_transition_eligible = False
                elif active_wave_dir * cur_f <= 0.0:
                    if (-active_wave_dir * cur_f) >= 0.45 * T_m:
                        anti_whipsaw_applied = True
                        opp_streak_now = (opp_streak_prev + 1) if opp_dir_prev == -active_wave_dir else 1
                        pending_reversal_dir = "sell" if active_wave_dir == 1 else "buy"
                        pending_reversal_days = opp_streak_now
                        dir_code = "WAVE_PULLBACK"
                        dir_label = (
                            "偏买波段内反向小幅脉冲（主方向未变）"
                            if active_wave_dir == 1
                            else "偏卖波段内反向小幅脉冲（主方向未变）"
                        )
                        anti_whipsaw_reason = (
                            f"近5日累计 {window_5['cum_yi']:+.1f}亿（核实 {window_5['valid_days']}/5日）"
                            f"仍处{'偏买' if active_wave_dir == 1 else '偏卖'}波段，"
                            f"今日反向 {cur_f:+.1f}亿 暂作波段内波动观察"
                        )
                        ev_code = "ANCHOR_AGED" if anchor_aged else "INSUFFICIENT_EVIDENCE"
                        reason_codes.append("ANTI_WHIPSAW_WAVE_PULLBACK")
                    else:
                        dir_code = "QUIET"
                        dir_label = VERDICT_LABELS_MAP["QUIET"]
                        ev_code = (
                            "OFFICIAL_CONFIRMED"
                            if has_matched_official
                            else ("ANCHOR_AGED" if anchor_aged else "NO_SIGNAL")
                        )
                        reason_codes.append("WAVE_OPPOSITE_QUIET_DAY")
                    alert_kind = "none"
                    alert_transition_eligible = False
                else:
                    # 当日严格同向（active_wave_dir * cur_f > 0.0）
                    is_strong_wave = bool(
                        daily_event_dir == active_wave_dir
                        or abs(cur_f) >= T_s
                        or (
                            win10_dir == active_wave_dir
                            and abs(float(window_5["b_score"])) >= 4.0
                            and abs(cur_f) >= 0.45 * T_m
                        )
                    )
                    if active_wave_dir == 1:
                        dir_code = "STRONG_BUY" if is_strong_wave else "MODERATE_BUY"
                    else:
                        dir_code = "STRONG_SELL" if is_strong_wave else "MODERATE_SELL"

                    rff_5d_aligned = bool(
                        window_5.get("rff_cum_yi") is not None
                        and active_wave_dir * float(window_5["rff_cum_yi"]) > 0.0
                    )
                    if (active_wave_dir == 1 and off_buy_matched) or (active_wave_dir == -1 and off_sell_matched):
                        ev_code = "OFFICIAL_CONFIRMED"
                    elif anchor_aged:
                        ev_code = "ANCHOR_AGED"
                    elif not window_5["rff_sufficient"]:
                        ev_code = "INSUFFICIENT_EVIDENCE"
                        reason_codes.append("RFF_COVERAGE_INSUFFICIENT")
                    elif not rff_5d_aligned and not (daily_event_dir == active_wave_dir and r_ff_aligned):
                        ev_code = "INSUFFICIENT_EVIDENCE"
                        reason_codes.append("RFF_SIGN_NOT_ALIGNED")
                    elif named_anchor_age_days is not None and (
                        window_5["evidence_support"]
                        or has_positive_core_support
                        or rff_5d_aligned
                    ):
                        ev_code = "HIGH_EVIDENCE_CORE"
                    else:
                        ev_code = "INSUFFICIENT_EVIDENCE"
                        reason_codes.append("LACK_POSITIVE_SUPPORT")

                    if (active_wave_dir == 1 and off_buy_matched) or (active_wave_dir == -1 and off_sell_matched):
                        trigger_mode = "FLASH_OFFICIAL"
                        reason_codes.append("TRI_SPEED_FLASH_OFFICIAL")
                    elif wave_transition == "WAVE_REVERSAL":
                        trigger_mode = "WAVE_REVERSAL"
                        reason_codes.append("WAVE_REVERSAL_CONFIRMED")
                    elif daily_event_dir == active_wave_dir:
                        trigger_mode = "WEEKLY_WAVE_AND_FLASH"
                        reason_codes.append("TRI_SPEED_WEEKLY_AND_FLASH")
                    elif wave_transition == "TREND_CONFIRMED_10D":
                        trigger_mode = "TREND_CONFIRMED_10D"
                        reason_codes.append("TRI_SPEED_10D_CONFIRMED")
                    else:
                        trigger_mode = "WEEKLY_WAVE"
                        reason_codes.append("TRI_SPEED_5D_MAIN")

                    if verdict_code == "QUIET":
                        reason_codes.append("WINDOW_5D_INDEPENDENT_CONFIRM")

                    lbl_pref = "官方公告印证 · " if ev_code == "OFFICIAL_CONFIRMED" else (
                        "趋势延续 · " if win10_dir == active_wave_dir else "近5日波段 · "
                    )
                    base_lbl = {
                        "STRONG_BUY": "疑似国家队强力买入",
                        "MODERATE_BUY": "疑似国家队持续买入",
                        "STRONG_SELL": "疑似国家队显著卖出",
                        "MODERATE_SELL": "疑似国家队持续卖出",
                    }[dir_code]
                    dir_label = f"{lbl_pref}{base_lbl}"
                    alert_kind = "directional"
                    alert_transition_eligible = bool(
                        wave_transition in ("WAVE_ENTER", "WAVE_REVERSAL", "TREND_CONFIRMED_10D")
                        or off_buy_matched
                        or off_sell_matched
                    )
            elif daily_event["active"]:
                # 5日波段尚未确立，但触发独立 1 日极端急报或已执行官宣事件（零延迟响应！）
                if daily_event["kind"] in ("EXTREME_BUY", "EXTREME_SELL"):
                    dir_code = "STRONG_BUY" if daily_event_dir == 1 else "STRONG_SELL"
                    dir_label = (
                        "单日大额买入 · 疑似国家队入场"
                        if daily_event_dir == 1
                        else "单日大额卖出 · 疑似国家队流出"
                    )
                    if has_matched_official:
                        ev_code = "OFFICIAL_CONFIRMED"
                    elif anchor_aged:
                        ev_code = "ANCHOR_AGED"
                    elif has_positive_core_support:
                        ev_code = "HIGH_EVIDENCE_CORE"
                    else:
                        ev_code = "INSUFFICIENT_EVIDENCE"
                    trigger_mode = "FLASH_EXTREME"
                    alert_kind = "directional"
                    alert_transition_eligible = True
                    reason_codes.append("TRI_SPEED_FLASH_EXTREME")
                else:
                    # OFFICIAL_BUY / OFFICIAL_SELL
                    trigger_mode = "FLASH_OFFICIAL"
                    ev_code = "OFFICIAL_CONFIRMED"
                    reason_codes.append("TRI_SPEED_FLASH_OFFICIAL")
                    if dir_code in DIRECTIONAL_CORE_CODES:
                        alert_kind = "directional"
                        alert_transition_eligible = True
                    else:
                        # 账面 QUIET 的官宣首日（如 2023-10-23 +7.4亿）：保持 QUIET 与 OFFICIAL_CONFIRMED，同时保留独立事件急报
                        alert_kind = "flash_event"
                        alert_transition_eligible = True
            elif dir_code in DIRECTIONAL_CORE_CODES:
                # 既未达 5 日独立主判断、也未达 1 日极端急报 -> 降级静默观察
                cur_dir = 1 if dir_code in BUY_DIRECTION_CODES else -1
                anti_whipsaw_applied = True
                if last_conf_dir == -cur_dir:
                    opp_streak_now = (opp_streak_prev + 1) if opp_dir_prev == cur_dir else 1
                    dir_code = "WAVE_PULLBACK"
                    pending_reversal_dir = "buy" if cur_dir == 1 else "sell"
                    pending_reversal_days = opp_streak_now
                    dir_label = (
                        "反向买入波动待观察"
                        if cur_dir == 1
                        else "反向卖出波动待观察"
                    )
                    anti_whipsaw_reason = (
                        f"近 {wctx.get('cooldown_trading_days', 5)} 日内刚出现反向波段，"
                        f"单日估算 {cur_f:+.1f}亿 未达单日突发门槛（±{flash_thr:.0f}亿），暂先观察"
                    )
                    reason_codes.append("ANTI_WHIPSAW_WAVE_PULLBACK")
                else:
                    dir_code = "ISOLATED_FLOW"
                    dir_label = "单日零星申赎（未成波段）"
                    if not window_5["is_complete"]:
                        w5_note = f"（近5日有效覆盖仅 {window_5['valid_days']}/5，暂缓波段确认）"
                    elif window_5["conflict_blocked"]:
                        w5_note = f"（{window_5['conflict_review_note']}）"
                    elif window_5["rff_conflict"]:
                        w5_note = f"（近5日对照资金差 {window_5['rff_cum_yi']:+.1f}亿 与当前方向相反）"
                    else:
                        w5_note = ""
                    anti_whipsaw_reason = (
                        f"单日估算 {cur_f:+.1f}亿 未达单日突发门槛（±{flash_thr:.0f}亿），"
                        f"且近5日累计 {window_5['cum_yi']:+.1f}亿 未达5日确认线（约 ±{weekly_thr:.0f}亿）{w5_note}，暂先观察不弹窗"
                    )
                    reason_codes.append("NO_WEEKLY_WAVE_SUPPORT")
                ev_code = "ANCHOR_AGED" if anchor_aged else "INSUFFICIENT_EVIDENCE"
                alert_kind = "none"
                alert_transition_eligible = False
            elif dir_code == "ANOMALY_NEW_CHANNEL":
                alert_transition_eligible = True
            elif dir_code == "ROTATION":
                alert_transition_eligible = True
        else:
            # 非 VERIFIED 日（MARKET_PRELIM / SHARES_PARTIAL）：保留窗口覆盖缺数信息，绝不触发新确认
            active_wave_dir = 0
            trend_phase = "PARTIAL"
            trend_phase_label = f"当日份额未核实 · 近5日覆盖 {window_5['valid_days']}/5"
            alert_transition_eligible = False

        # 波段主胶囊标签（清晰区分 5 日主波段与 10 日降温背景，避免 10 日正累计冒充“当前还在买”）
        if conflict_reasons:
            reg_code, reg_label, reg_tone = "NEUTRAL", "证据冲突 · 暂缓波段确认", "neutral"
        elif active_wave_dir == 1:
            reg_code = "BUY_WAVE"
            reg_tone = "buy"
            reg_label = (
                "偏买波段 · 趋势延续"
                if win10_dir == 1
                else "偏买波段 · 初步形成"
            )
        elif active_wave_dir == -1:
            reg_code = "SELL_WAVE"
            reg_tone = "sell"
            reg_label = (
                "偏卖波段 · 趋势延续"
                if win10_dir == -1
                else "偏卖波段 · 初步形成"
            )
        elif win10_dir == 1:
            reg_code, reg_label, reg_tone = "NEUTRAL", "10日偏买 · 近5日放缓", "neutral"
        elif win10_dir == -1:
            reg_code, reg_label, reg_tone = "NEUTRAL", "10日偏卖 · 近5日放缓", "neutral"
        else:
            reg_code, reg_label, reg_tone = "NEUTRAL", "走势平稳", "neutral"

        prev_reg = str(wctx.get("prev_regime_code") or "NEUTRAL")
        prev_reg_days = int(wctx.get("prev_regime_days") or 0)
        reg_days = (prev_reg_days + 1 if reg_code == prev_reg else 1) if reg_code != "NEUTRAL" else 0

        wave_regime: dict[str, Any] = {
            "regime_code": reg_code,
            "regime_label": reg_label,
            "regime_tone": reg_tone,
            "regime_days": reg_days,
            "active_wave_dir": active_wave_dir,
            "episode_id": episode_id,
            "confirmed10_in_ep": confirmed10_in_ep,
            "cool_streak": cool_streak,
            "wave_transition": wave_transition,
            "trend_phase": trend_phase,
            "trend_phase_label": trend_phase_label,
            "trigger_mode": trigger_mode,
            "weekly_wave_mult": w_mult,
            "confirm_10d_mult": c10_mult,
            "flash_mult": fl_mult,
            "weekly_threshold_yi": round(weekly_thr, 1),
            "confirm_10d_threshold_yi": round(confirm10_thr, 1),
            "flash_threshold_yi": round(flash_thr, 1),
            "cum5_yi": window_5["cum_yi"],
            "cum5_low_yi": window_5["cum_low_yi"],
            "cum5_high_yi": window_5["cum_high_yi"],
            "cum5_b_score": window_5["b_score"],
            "cum5_valid_days": window_5["valid_days"],
            "cum5_rff_yi": window_5["rff_cum_yi"],
            "cum5_rff_valid": window_5["rff_valid_days"],
            "cum5_rff_sufficient": window_5["rff_sufficient"],
            "cum5_rff_conflict": window_5["rff_conflict"],
            "cum10_yi": window_10["cum_yi"],
            "cum10_low_yi": window_10["cum_low_yi"],
            "cum10_high_yi": window_10["cum_high_yi"],
            "cum10_b_score": window_10["b_score"],
            "cum10_valid_days": window_10["valid_days"],
            "cum10_rff_yi": window_10["rff_cum_yi"],
            "cum10_rff_valid": window_10["rff_valid_days"],
            "cum10_rff_sufficient": window_10["rff_sufficient"],
            "cum10_rff_conflict": window_10["rff_conflict"],
            "cum20_yi": cum20_now,
            "window_5": window_5,
            "window_10": window_10,
            "prev_window_5": prev_window_5,
            "daily_event": daily_event,
            "anti_whipsaw_applied": anti_whipsaw_applied,
            "anti_whipsaw_reason": anti_whipsaw_reason,
            "pending_reversal_dir": pending_reversal_dir,
            "pending_reversal_days": pending_reversal_days,
            "alert_transition_eligible": alert_transition_eligible,
        }
    else:
        # 无波段上下文（独立单元测试或未启用状态机）回退轻量展示态
        window_5 = evaluate_window_slots(
            [today_slot], n_days=5, thr_mult=2.5, cur_T_s=T_s, cur_T_m=T_m, label_prefix="近5日"
        )
        window_10 = evaluate_window_slots(
            [today_slot], n_days=10, thr_mult=3.5, cur_T_s=T_s, cur_T_m=T_m, label_prefix="近10日"
        )
        if data_stage == "VERIFIED" and not conflict_reasons and cum5 >= 2.5 * T_s:
            r_c, r_l, r_t = "BUY_WAVE", "偏买波段 · 初步形成", "buy"
        elif data_stage == "VERIFIED" and not conflict_reasons and cum5 <= -2.5 * T_s:
            r_c, r_l, r_t = "SELL_WAVE", "偏卖波段 · 初步形成", "sell"
        else:
            r_c, r_l, r_t = "NEUTRAL", "走势平稳", "neutral"
        alert_transition_eligible = alert_kind in ("directional", "conflict", "candidate", "flash_event")
        wave_regime = {
            "regime_code": r_c,
            "regime_label": r_l,
            "regime_tone": r_t,
            "regime_days": 0,
            "active_wave_dir": 0,
            "episode_id": None,
            "confirmed10_in_ep": False,
            "cool_streak": 0,
            "wave_transition": "NONE",
            "trend_phase": "NEUTRAL",
            "trend_phase_label": r_l,
            "trigger_mode": trigger_mode,
            "weekly_wave_mult": 2.5,
            "confirm_10d_mult": 3.5,
            "flash_mult": 2.0,
            "weekly_threshold_yi": round(2.5 * T_s, 1),
            "confirm_10d_threshold_yi": round(3.5 * T_s, 1),
            "flash_threshold_yi": round(2.0 * T_s, 1),
            "cum5_yi": cum5,
            "cum5_low_yi": cum5,
            "cum5_high_yi": cum5,
            "cum5_b_score": round(cum5 / max(T_s, 1e-6), 2),
            "cum5_valid_days": len(win5),
            "cum5_rff_yi": r_ff_cum5,
            "cum5_rff_valid": len(r_ff_slots),
            "cum5_rff_sufficient": len(r_ff_slots) >= 4,
            "cum5_rff_conflict": False,
            "cum10_yi": cum5,
            "cum10_low_yi": cum5,
            "cum10_high_yi": cum5,
            "cum10_b_score": round(cum5 / max(T_s, 1e-6), 2),
            "cum10_valid_days": len(win5),
            "cum10_rff_yi": r_ff_cum5,
            "cum10_rff_valid": len(r_ff_slots),
            "cum10_rff_sufficient": False,
            "cum10_rff_conflict": False,
            "cum20_yi": cum20,
            "window_5": window_5,
            "window_10": window_10,
            "prev_window_5": None,
            "daily_event": daily_event,
            "anti_whipsaw_applied": False,
            "anti_whipsaw_reason": "",
            "pending_reversal_dir": None,
            "pending_reversal_days": 0,
            "alert_transition_eligible": alert_transition_eligible,
        }

    ev_badge = dict(EVIDENCE_TIERS[ev_code])
    evidence_ids = [str(e.get("ann_id")) for e in matched_official_events if e.get("ann_id")]
    if not evidence_ids:
        evidence_ids = [str(e.get("ann_id")) for e in active_official_events if e.get("ann_id")]

    decision = {
        "accounting_verdict": verdict_code,
        "accounting_verdict_label": accounting_verdict_label or VERDICT_LABELS_MAP.get(verdict_code, verdict_code),
        "final_direction": dir_code,
        "final_direction_label": dir_label,
        "evidence_tier": ev_code,
        "evidence_badge": ev_badge,
        "alert_kind": alert_kind,
        "alert_transition_eligible": alert_transition_eligible,
        "episode_id": episode_id,
        "wave_transition": wave_transition,
        "trend_phase": trend_phase,
        "trend_phase_label": trend_phase_label,
        "official_scope_status": official_scope_status,
        "wave_regime_code": wave_regime["regime_code"],
        "wave_regime_label": wave_regime["regime_label"],
        "trigger_mode": trigger_mode,
        "anti_whipsaw_applied": anti_whipsaw_applied,
        "overridden_by_layer2": bool(dir_code != verdict_code),
        "reason_codes": reason_codes,
        "evidence_ids": evidence_ids,
        "daily_event": daily_event,
    }

    return {
        "decision": decision,
        "wave_regime": wave_regime,
        "window_5": window_5,
        "window_10": window_10,
        "prev_window_5": prev_window_5,
        "daily_event": daily_event,
        "day_slot": today_slot,
        "evidence_tier": ev_code,
        "evidence_badge": ev_badge,
        "direction_code": dir_code,
        "direction_label": dir_label,
        "alert_kind": alert_kind,
        "alert_transition_eligible": alert_transition_eligible,
        "official_scope_status": official_scope_status,
        "reason_codes": reason_codes,
        "conflict_reasons": conflict_reasons,
        "retail_churn_veto": retail_churn_veto,
        "r_ff_sign_conflict": r_ff_sign_conflict,
        "weak_core_sync": weak_core_sync,
        "r_ff": r_ff_info,
        "core_sync": {
            "buy_count": core_sync_buy,
            "sell_count": core_sync_sell,
            "buy_group_count": len(buy_groups),
            "sell_group_count": len(sell_groups),
            "buy_groups": sorted(buy_groups),
            "sell_groups": sorted(sell_groups),
            "core_F_yi": round(core_F_yi, 1),
        },
        "multiscale": {
            "cum5_yi": wave_regime["cum5_yi"],
            "cum10_yi": wave_regime["cum10_yi"],
            "cum20_yi": wave_regime["cum20_yi"],
            "buy_days_5": buy_days_5,
            "sell_days_5": sell_days_5,
            "buy_days_20": buy_days_20,
            "sell_days_20": sell_days_20,
            "r_ff_cum5_yi": window_5["rff_cum_yi"] if wctx is not None else r_ff_cum5,
            "r_ff_pos_days_5": r_ff_pos_5,
            "r_ff_neg_days_5": r_ff_neg_5,
            "r_ff_valid_5": window_5["rff_valid_days"] if wctx is not None else len(r_ff_slots),
            "r_ff_cum10_yi": window_10["rff_cum_yi"],
            "r_ff_valid_10": window_10["rff_valid_days"],
        },
        "official_events_active": active_official_events,
        "official_events_matched": matched_official_events,
        "official_events_scoped": scoped_official_events,
        "scoped_official_events": scoped_official_events,
        "official_events_background": background_official_events,
        "new_channel_candidates": new_channel_candidates,
        "new_channel_verified_count": len(verified_nc),
        "new_channel_est_yi": nc_total_est_yi,
        "new_channel_raw_yi": nc_total_raw_yi,
        "has_new_channel_anomaly": has_verified_new_channel,
    }
