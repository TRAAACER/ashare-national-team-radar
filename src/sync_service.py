"""核心同步调度器 v4.1：默认5年历史回填(1250日/上限1300) + 官方NAV与双锚点(Top10+cyrjg+gmbd+JJGG) + 精选对照池 & 池外雷达 + 跨进程租约校验 + 分通道 Outbox 重试."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from concurrent.futures import CancelledError
from datetime import date, datetime, timedelta, timezone
from typing import Any

try:
    from zoneinfo import ZoneInfo

    BEIJING_TZ: Any = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    BEIJING_TZ = timezone(timedelta(hours=8))

from src.analyzer import NationalTeamAnalyzer
from src.revision_evidence import build_revision_diff as _build_revision_diff
from src.config import get_control_etf_map, load_watchlist
from src.db import Database
from src.sync_runtime import SyncInterrupted, SyncLease, benchmark_windows
from src.fetchers.http_client import cancel_pending_on
from src.fetchers.holdings_ann import (
    extract_pub_dates_by_kind,
    fetch_all_etf_gross_flows,
    fetch_all_etf_holder_structure,
    fetch_all_etf_jjgg_metadata,
    fetch_all_etf_top_holders,
    fetch_cct_events,
    fetch_cninfo_announcements,
    fetch_crhc_events,
    fetch_csrc_events,
    load_policy_events_seed,
)
from src.fetchers.market import (
    fetch_all_etf_daily,
    fetch_all_etf_nav,
    fetch_all_tail_metrics,
    fetch_benchmark_daily,
)
from src.fetchers.shares import (
    extract_out_of_pool_broad_base_movers,
    fetch_sse_shares_for_dates,
    fetch_szse_latest_snapshot,
    fetch_szse_shares_range,
)
from src.notifier import dispatch_notification, get_enabled_channels
from src.maintenance import (
    RUNBOOK_REL_PATH,
    build_upcoming_maintenance_schedule,
    evaluate_maintenance_tasks,
    format_maintenance_popup_message,
)
from src.trading_calendar import load_holiday_calendar, on_or_before_trading_day, prev_trading_day
from src.sidecar_evidence import (
    build_frozen_shadow_ledger_entries,
    build_main_verdict_series,
    compute_hs300_floorrob_sidecar_series,
    compute_hs300_rob_sidecar_series,
    compute_hs300_sidecar_series,
    compute_reduction_lower_bound_series,
    get_sidecar_code_hash,
    get_sidecar_param_hash,
)

logger = logging.getLogger(__name__)


def _beijing_now(now: datetime | None = None) -> datetime:
    """统一转换为 Asia/Shanghai 北京时间（测试传入 naive datetime 视作北京时间）."""
    if now is None:
        return datetime.now(BEIJING_TZ)
    if now.tzinfo is not None:
        return now.astimezone(BEIJING_TZ)
    return now.replace(tzinfo=BEIJING_TZ)


def _count_weekdays_after(start_date_str: str, end_date: date) -> int:
    """计算严格晚于 start_date_str 且不晚于 end_date 的周一~周五工作日天数."""
    try:
        cur = datetime.strptime(start_date_str[:10], "%Y-%m-%d").date() + timedelta(days=1)
    except Exception:
        return 0
    cnt = 0
    while cur <= end_date:
        if cur.weekday() < 5:
            cnt += 1
        cur += timedelta(days=1)
    return cnt


def expected_latest_report_date(now: datetime | None = None) -> str:
    """
    按中国公募基金法定披露截止日推算当前应已公开的最新定期报告期：
      - 4月1日 ~ 8月31日：上年年报（YYYY-12-31，法定截止 3月31日）
      - 9月1日 ~ 次年3月31日：当年/上年半年报（YYYY-06-30，法定截止 8月31日）
    """
    dt = _beijing_now(now)
    if 4 <= dt.month <= 8:
        return f"{dt.year - 1}-12-31"
    if dt.month >= 9:
        return f"{dt.year}-06-30"
    return f"{dt.year - 1}-06-30"


class SyncService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.cfg = load_watchlist()
        self.analyzer = NationalTeamAnalyzer(db)
        self._lock = threading.Lock()
        self._bg_lock = threading.Lock()
        self._bg_thread: threading.Thread | None = None
        self._lease: SyncLease | None = None
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._stop_requested = threading.Event()
        self._owner_id = f"sync-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.state: dict[str, Any] = {
            "is_running": False,
            "trigger": "",
            "phase": "idle",
            "progress": 100,
            "message": "就绪",
            "last_run_at": None,
            "last_error": None,
        }

    def is_busy(self) -> bool:
        """检查本进程或跨进程同步/重算任务是否正在占用锁（供 PUT /api/settings B4 并发防护）."""
        if self.state.get("is_running") or self._bg_thread is not None or self._lock.locked():
            return True
        try:
            return self.db.is_sync_lease_held_by_other(self._owner_id)
        except Exception:
            logger.exception("无法核对跨进程同步租约")
            return True

    def request_stop(self) -> None:
        self._stop_requested.set()
        with self._bg_lock:
            lease = self._lease
        if lease is not None:
            lease.stop_heartbeat()

    def release_lease_on_shutdown_timeout(self) -> None:
        """关停等待超时兜底：停掉续约心跳并主动释放跨进程租约，防止卡死网络调用阻塞下次启动。"""
        with self._bg_lock:
            lease = self._lease
        if lease is not None:
            lease.stop_heartbeat(join_timeout=1.0)
        try:
            self.db.release_sync_lease(self._owner_id)
        except Exception:
            logger.exception("关停超时释放同步租约失败")

    def wait_idle(self, timeout: float = 3.0) -> bool:
        return self._idle_event.wait(timeout=timeout)

    def _set_progress(self, phase: str, progress: int, message: str) -> None:
        self.state["phase"] = phase
        self.state["progress"] = max(0, min(100, progress))
        self.state["message"] = message

    def get_status(self) -> dict[str, Any]:
        latest = self.db.get_latest_daily_log()
        stages = self.db.get_log_stages()
        verified_cnt = sum(1 for v in stages.values() if v == "VERIFIED")
        partial_cnt = sum(1 for v in stages.values() if v == "SHARES_PARTIAL")
        health = self.evaluate_system_health()
        return {
            **self.state,
            "total_logs": len(stages),
            "verified_logs": verified_cnt,
            "partial_logs": partial_cnt,
            "latest_trade_date": latest["trade_date"] if latest else None,
            "latest_stage": latest["data_stage"] if latest else None,
            "health": health,
        }

    def evaluate_system_health(self, now: datetime | None = None) -> dict[str, Any]:
        """
        自动健康巡检（统一按 Asia/Shanghai 北京时间）：
          1. 连续同步报错；
          2. 连续多日份额待补全/核心池缺数；
          3. 12 核定期报告双锚点滞后（要求 12 核全覆盖）；
          4. 北京时间 + 工作日陈旧预警（DATA_STALE_WARNING）。
        """
        dt = _beijing_now(now)
        today_str = dt.strftime("%Y-%m-%d")
        issues: list[dict[str, Any]] = []

        # 1. 检查最近 sync_runs 是否连续报错（跳过窗口关闭产生的 interrupted）
        runs = [r for r in self.db.get_recent_sync_runs(limit=8) if r.get("status") in ("ok", "error")]
        consec_errors = 0
        latest_err_msg = ""
        for r in runs:
            if r["status"] == "error":
                if consec_errors == 0:
                    latest_err_msg = str(r.get("message") or "")
                consec_errors += 1
            else:
                break
        if consec_errors >= 2:
            issues.append(
                {
                    "code": "SYNC_CONSECUTIVE_ERROR",
                    "severity": "error",
                    "title": f"数据同步已连续失败 {consec_errors} 次",
                    "detail": f"最近一次报错：{latest_err_msg or '未知错误'}",
                    "action_hint": "请检查本机网络/代理，或升级 akshare 与排查行情/交易所抓取接口。",
                }
            )

        # 2. 检查最近已完成交易日是否连续 >=2 天未核实（SHARES_PARTIAL / MARKET_PRELIM）
        recent_logs = self.db.get_daily_logs(limit=10)
        completed_logs = [
            lg for lg in recent_logs
            if (lg["trade_date"] < today_str) or (lg["trade_date"] == today_str and dt.hour >= 21)
        ]
        incomplete_streak: list[dict[str, Any]] = []
        for lg in completed_logs[:5]:
            if lg["data_stage"] != "VERIFIED":
                incomplete_streak.append(lg)
            else:
                break

        if len(incomplete_streak) >= 2:
            bad_dates = [lg["trade_date"] for lg in reversed(incomplete_streak)]
            sh_miss = sum(1 for lg in incomplete_streak if not lg.get("sh_shares_ready"))
            sz_miss = sum(1 for lg in incomplete_streak if not lg.get("sz_shares_ready"))
            ex_parts = []
            if sh_miss:
                ex_parts.append("上交所")
            if sz_miss:
                ex_parts.append("深交所")
            ex_txt = "、".join(ex_parts) if ex_parts else "部分核心宽基"
            latest_meta = incomplete_streak[0].get("meta") or {}
            miss_core = latest_meta.get("missing_core_codes") or []
            core_txt = f"（核心缺数代码：{', '.join(miss_core[:5])}）" if miss_core else ""
            issues.append(
                {
                    "code": "CONSECUTIVE_INCOMPLETE_SHARES",
                    "severity": "error",
                    "title": f"连续 {len(incomplete_streak)} 个交易日 ETF 份额未核实",
                    "detail": f"日期：{', '.join(bad_dates)} 持续处于待补全/未核实状态，主要缺口在 {ex_txt}{core_txt}。",
                    "action_hint": "很可能是交易所份额接口改版或 akshare 版本过期，建议点“强制全量重刷”确认，若仍异常请升级 akshare 或检修抓取脚本。",
                }
            )

        # 3. 检查 12 核双锚点定期报告底牌（实名 Top-10 与 cyrjg）是否全部覆盖当前法定报告期
        # A7: 2026H1 起公开定期报告未列示实名前十（仅披露机构持仓结构），当 12 核机构结构已全覆盖且实名为 0 时切为制度变更信息提示，不再误报抓取滞后
        exp_rd = expected_latest_report_date(dt)
        core_codes = {e["code"] for e in self.cfg.get("etfs", []) if e.get("huijin_core")}
        raw_sigs = self.db.get_holdings_raw_signatures()
        struct_sigs = self.db.get_holder_structure_signatures()
        core_raw_ok = sum(1 for cc in core_codes if any(rd >= exp_rd for (c, rd) in raw_sigs if c == cc))
        core_struct_ok = sum(1 for cc in core_codes if any(rd >= exp_rd for (c, rd) in struct_sigs if c == cc))
        top10_max_rd = max((rd for (_, rd) in raw_sigs), default="")
        struct_max_rd = max((rd for (_, rd) in struct_sigs), default="")
        db_max_rd = max(top10_max_rd, struct_max_rd)
        disclosure_regime_changed = bool(
            exp_rd >= "2026-06-30"
            and core_codes
            and core_struct_ok == len(core_codes)
            and core_raw_ok == 0
        )
        if disclosure_regime_changed:
            issues.append(
                {
                    "code": "NAMED_TOP10_DISCLOSURE_REGIME",
                    "severity": "info",
                    "title": f"{exp_rd} 期公开定期报告未披露实名前十大（已自动衔接双锚守恒口径）",
                    "detail": (
                        f"核心宽基 {core_struct_ok}/{len(core_codes)} 只已完整同步 {exp_rd} 机构持仓结构，"
                        f"实名持仓沿用 {top10_max_rd or '2025-12-31'} 实名锚，并叠加 {exp_rd} 机构结构上界与跨期减持下界共同约束，不将未披露前十解释为零持仓。"
                    ),
                    "action_hint": "属 2026 年中报起公开披露制度变化，非本机抓取滞后，无需重复强刷。",
                }
            )
        elif db_max_rd and (core_raw_ok < len(core_codes) or core_struct_ok < len(core_codes)):
            issues.append(
                {
                    "code": "HOLDINGS_SOURCE_LAG",
                    "severity": "info",
                    "title": f"最新定期报告（{exp_rd}）持仓底牌尚在同步中（实名 {core_raw_ok}/{len(core_codes)}，机构结构 {core_struct_ok}/{len(core_codes)}）",
                    "detail": f"当前库内最高报告期为 {db_max_rd}（核心宽基全部覆盖 {exp_rd} 前，系统每 3 天会自动重试拉取）。",
                    "action_hint": "数据中心同步齐备新报告后，程序将在下次巡检自动补齐并重算。",
                }
            )

        # 4. 北京时间 + 工作日陈旧预警（B1：防长期拉数静默失败误导用户以为“已是最新”）
        if recent_logs:
            latest_td = recent_logs[0]["trade_date"]
            check_end = dt.date() if dt.hour >= 16 else (dt.date() - timedelta(days=1))
            stale_wdays = _count_weekdays_after(latest_td, check_end)
            if stale_wdays >= 3:
                issues.append(
                    {
                        "code": "DATA_STALE_WARNING",
                        "severity": "warning",
                        "title": f"最新交易日志停留在 {latest_td}（已滞后 {stale_wdays} 个工作日）",
                        "detail": f"按北京时间推算已超过 {stale_wdays} 个工作日无新日志入库（若非长假，可能存在行情源异常）。",
                        "action_hint": "如非法定长假，请点击“立即同步检查”确认行情接口连通性。",
                    }
                )

        if any(i["severity"] == "error" for i in issues):
            status = "error"
        elif any(i["severity"] == "warning" for i in issues):
            status = "warning"
        else:
            status = "ok"

        err_titles = [i["title"] for i in issues if i["severity"] in ("error", "warning")]
        summary = "；".join(err_titles) if err_titles else "数据源与份额核实健康"
        maint = self.get_maintenance_status(now=dt)
        return {
            "status": status,
            "summary": summary,
            "issues": issues,
            "expected_report_date": exp_rd,
            "maintenance_due": maint["due_tasks"],
        }

    def get_maintenance_status(self, now: datetime | None = None) -> dict[str, Any]:
        """评估当前到期维护任务与未来 12 个月例行维护节点（离线确定性，不发外部请求）."""
        dt = _beijing_now(now)
        settings = self.db.get_settings()
        completed_raw = settings.get("maintenance_completed_cycles")
        completed_cycles = completed_raw if isinstance(completed_raw, dict) else {}
        _, holidays_meta = load_holiday_calendar()
        try:
            wl_cfg = load_watchlist()
        except Exception:
            wl_cfg = self.cfg
        since_30d = (dt.date() - timedelta(days=29)).isoformat()
        try:
            recent_splits = self.db.get_recent_split_events(since_30d)
        except Exception:
            logger.exception("无法读取拆合份维护事件")
            recent_splits = []
        due_tasks = evaluate_maintenance_tasks(
            now_bj=dt,
            holidays_meta=holidays_meta,
            completed_cycles=completed_cycles,
            watchlist_cfg=wl_cfg,
            recent_split_rows=recent_splits,
        )
        upcoming = build_upcoming_maintenance_schedule(
            now_bj=dt,
            holidays_meta=holidays_meta,
            completed_cycles=completed_cycles,
        )
        return {
            "as_of": dt.isoformat(timespec="seconds"),
            "runbook_path": RUNBOOK_REL_PATH,
            "notify_enabled": bool(settings.get("notify_maintenance_reminders", True)),
            "due_count": len(due_tasks),
            "due_tasks": due_tasks,
            "upcoming_schedule": upcoming,
            "completed_cycles": completed_cycles,
        }

    def mark_maintenance_completed(self, cycle_id: str, note: str = "", now: datetime | None = None) -> dict[str, Any]:
        """将指定维护周期标记为已完成（写入 app_settings.maintenance_completed_cycles，防止同周期重复提醒）."""
        cid = str(cycle_id or "").strip()
        if not cid:
            raise ValueError("cycle_id 不能为空")
        dt = _beijing_now(now)
        self.db.complete_maintenance_cycle(cid, {
            "completed_at": dt.isoformat(timespec="seconds"),
            "note": str(note or "").strip(),
        })
        return self.get_maintenance_status(now=dt)

    def _apply_jjgg_exact_pub_dates(self, exact_pub_by_code: dict[str, dict[str, str]]) -> int:
        """用 JJGG 年报/中期报告精确公告日替换 etf_holdings_raw / etf_holder_structure 的法定截止代理日（严格拒绝季报提前泄露）."""
        return self.db.apply_exact_pub_dates(exact_pub_by_code)

    def _sync_holdings_if_needed(
        self,
        *,
        now: datetime,
        latest_market_date: str,
        etfs: list[dict[str, Any]],
        entities_cfg: list[dict[str, Any]],
        settings: dict[str, Any],
        force: bool = False,
    ) -> tuple[bool, bool, str]:
        """
        v4.1 全自动双锚点定期报告更新器（修复 B2）：
          - 逐只 ETF 比对 (code, report_date) 覆盖与内容哈希签名，任一基金补齐或同期修订即触发全量重算；
          - 新报告期判定要求 12 只核心 ETF 全部覆盖 exp_rd（杜绝 1 只提前披露就漏检其余 11 只）；
          - 同步拉取 eastmoney_gmbd 季度总申赎与 JJGG 轻量公告元数据（精确披露日 + 停牌/拆合份公告）。
        返回 (did_fetch, changed_and_needs_recompute, latest_rd)
        """
        dt_bj = _beijing_now(now)
        old_raw_sigs = self.db.get_holdings_raw_signatures()
        old_struct_sigs = self.db.get_holder_structure_signatures()
        old_top10_rd = max((rd for (_, rd) in old_raw_sigs), default="")
        old_struct_rd = max((rd for (_, rd) in old_struct_sigs), default="")
        old_max_rd = max(old_top10_rd, old_struct_rd)
        exp_rd = expected_latest_report_date(dt_bj)

        core_codes = {e["code"] for e in etfs if e.get("huijin_core")}
        core_raw_ok_cnt = sum(
            1 for cc in core_codes if any(rd >= exp_rd for (c, rd) in old_raw_sigs if c == cc)
        )
        core_struct_ok_cnt = sum(
            1 for cc in core_codes if any(rd >= exp_rd for (c, rd) in old_struct_sigs if c == cc)
        )
        core_raw_covered = bool(core_codes) and core_raw_ok_cnt == len(core_codes)
        core_struct_covered = bool(core_codes) and core_struct_ok_cnt == len(core_codes)
        disclosure_regime_changed = bool(
            exp_rd >= "2026-06-30"
            and core_struct_covered
            and core_raw_ok_cnt == 0
        )
        need_new_report = not (core_struct_covered and (core_raw_covered or disclosure_regime_changed))

        last_check_str = str(settings.get("holdings_last_check_at") or "").strip()
        if not last_check_str and old_raw_sigs:
            existing_raw = self.db.get_latest_holdings_raw()
            if existing_raw:
                last_check_str = str(existing_raw[0].get("fetched_at") or "")
        days_since_check = 999
        if last_check_str:
            try:
                days_since_check = max(0, (dt_bj.date() - datetime.strptime(last_check_str[:10], "%Y-%m-%d").date()).days)
            except Exception:
                days_since_check = 999

        should_fetch = (
            force
            or not old_raw_sigs
            or not old_struct_sigs
            or (need_new_report and days_since_check >= 3)
            or (days_since_check >= 7)
        )
        if not should_fetch:
            return False, False, old_max_rd

        self._set_progress("holdings", 87, "正在自动检查宽基 ETF 定期报告（前十大实名 + 机构持仓结构 + 季度总申赎）...")
        latest_etf_rows = self.db.get_etf_daily_by_date(latest_market_date)
        latest_closes = {r["code"]: r["close"] for r in latest_etf_rows if r.get("close")}

        first_trade_map: dict[str, str] = {}
        ex_shares_map: dict[str, dict[str, float]] = {}
        try:
            with self.db.connect() as conn:
                first_trade_map = dict(
                    conn.execute("SELECT code, MIN(trade_date) FROM etf_daily GROUP BY code").fetchall()
                )
                for row_s in conn.execute(
                    "SELECT code, trade_date, total_shares FROM etf_daily WHERE total_shares IS NOT NULL"
                ).fetchall():
                    ex_shares_map.setdefault(row_s["code"], {})[row_s["trade_date"]] = float(row_s["total_shares"])
        except Exception:
            pass

        holders = fetch_all_etf_top_holders(
            etfs,
            entities_cfg,
            latest_closes,
            max_periods=12,
            first_trade_map=first_trade_map,
        )
        self._checkpoint()
        if holders:
            self.db.replace_holdings_raw_snapshots(holders)

        struct_rows = fetch_all_etf_holder_structure(
            etfs,
            min_rd="2020-12-31",
            exchange_shares_map=ex_shares_map,
        )
        self._checkpoint()
        if struct_rows:
            self.db.upsert_holder_structure(struct_rows)

        # 仅当主底牌抓取有返回（非测试空 mock）时再联网补抓 gmbd 季度总申赎与 JJGG 轻量元数据
        if holders or struct_rows:
            exact_pub_by_code: dict[str, dict[str, str]] = {}
            quarterly_pub_by_code: dict[str, dict[str, str]] = {}
            try:
                exact_pub_by_code, jjgg_events = fetch_all_etf_jjgg_metadata(etfs)
                self._checkpoint()
                if jjgg_events:
                    self.db.upsert_aux_events(jjgg_events)
                    _, quarterly_pub_by_code = extract_pub_dates_by_kind(jjgg_events)
                if exact_pub_by_code:
                    self._apply_jjgg_exact_pub_dates(exact_pub_by_code)
            except SyncInterrupted:
                raise
            except Exception as e:
                logger.warning("JJGG metadata sync skipped: %s", e)
            try:
                gf_rows = fetch_all_etf_gross_flows(
                    etfs,
                    exchange_shares_map=ex_shares_map,
                    exact_pub_dates_by_code=quarterly_pub_by_code or None,
                )
                self._checkpoint()
                if gf_rows:
                    self.db.upsert_gross_flows(gf_rows)
            except SyncInterrupted:
                raise
            except Exception as e:
                logger.warning("Gross flows sync skipped: %s", e)

        self._checkpoint()
        self.db.update_settings({"holdings_last_check_at": dt_bj.strftime("%Y-%m-%d %H:%M:%S")})
        new_raw_sigs = self.db.get_holdings_raw_signatures()
        new_struct_sigs = self.db.get_holder_structure_signatures()
        new_top10_rd = max((rd for (_, rd) in new_raw_sigs), default=old_top10_rd)
        new_struct_rd = max((rd for (_, rd) in new_struct_sigs), default=old_struct_rd)
        new_max_rd = max(new_top10_rd, new_struct_rd)
        changed = bool(
            (new_raw_sigs != old_raw_sigs)
            or (new_struct_sigs != old_struct_sigs)
        )
        return True, changed, new_max_rd

    def _record_frozen_shadow_ledger(self, now: datetime | None = None) -> int:
        """
        A8 (v4.6.1): 使用提交后新鲜北京时间将主核终判（main_verdict）、B1 (V/rob/floorrob) 与 B2
        并行只追加写入不可变 shadow_evidence_ledger，并检测输入修订追加 revision_audit；失败显式落错与入账。
        """
        asof_bj = _beijing_now(now)
        try:
            etf_rows = self.db.get_all_etf_daily()
            cutover_date = self.db.get_provenance_cutover_date()
            baseline = self.db.get_pre_cutover_baseline()
            if baseline is None and asof_bj.strftime("%Y-%m-%d") >= cutover_date:
                if any(str(r.get("trade_date") or "")[:10] < cutover_date for r in etf_rows):
                    baseline = self.db.register_pre_cutover_baseline(cutover_date)
            has_baseline = baseline is not None

            bm_300 = self.db.get_all_benchmarks("000300", limit=None)
            hr_rows = self.db.get_all_holdings_raw()
            daily_logs = self.db.get_daily_logs(limit=1500)
            active_settings = self.db.get_settings()
            etf_meta = self.analyzer.etf_map

            hs300_series = compute_hs300_sidecar_series(
                etf_daily_rows=etf_rows,
                benchmark_000300_rows=bm_300,
                etf_meta=etf_meta,
                asof=asof_bj,
                provenance_cutover_date=cutover_date,
                pre_cutover_baseline_registered=has_baseline,
            )
            hs300_rob_series = compute_hs300_rob_sidecar_series(
                etf_daily_rows=etf_rows,
                benchmark_000300_rows=bm_300,
                etf_meta=etf_meta,
                asof=asof_bj,
                provenance_cutover_date=cutover_date,
                pre_cutover_baseline_registered=has_baseline,
            )
            hs300_floorrob_series = compute_hs300_floorrob_sidecar_series(
                etf_daily_rows=etf_rows,
                benchmark_000300_rows=bm_300,
                etf_meta=etf_meta,
                asof=asof_bj,
                provenance_cutover_date=cutover_date,
                pre_cutover_baseline_registered=has_baseline,
            )
            rb_series = compute_reduction_lower_bound_series(
                etf_daily_rows=etf_rows,
                holdings_raw_rows=hr_rows,
                etf_meta=etf_meta,
                asof=asof_bj,
                provenance_cutover_date=cutover_date,
                pre_cutover_baseline_registered=has_baseline,
            )
            main_verdict_series = build_main_verdict_series(
                daily_logs=daily_logs,
                etf_daily_rows=etf_rows,
                active_settings=active_settings,
                etf_meta=etf_meta,
                asof=asof_bj,
                provenance_cutover_date=cutover_date,
                pre_cutover_baseline_registered=has_baseline,
            )
            entries = build_frozen_shadow_ledger_entries(
                hs300_series=hs300_series,
                hs300_rob_series=hs300_rob_series,
                hs300_floorrob_series=hs300_floorrob_series,
                reduction_series=rb_series,
                main_verdict_series=main_verdict_series,
                asof=asof_bj,
                recent_days=30,
                provenance_cutover_date=cutover_date,
            )

            # 检测已定格观察日：绝不对已存在权威定格记录（prospective_frozen / late_arrival / historical_replay）
            # 的 (trade_date, module_name) 追加伪造 late_arrival 或重复定格；仅在修订/升级导致结论分歧时追加 revision_audit
            existing_frozen = self.db.get_shadow_ledger_entries(limit=None)
            kind_prio = {"prospective_frozen": 3, "late_arrival": 2, "historical_replay": 1}
            frozen_by_dm: dict[tuple[str, str], dict[str, Any]] = {}
            for fe in existing_frozen:
                prio = kind_prio.get(str(fe.get("record_kind") or ""), 0)
                if prio <= 0:
                    continue
                k = (str(fe["trade_date"]), str(fe["module_name"]))
                prev_best = frozen_by_dm.get(k)
                if prev_best is None or prio > kind_prio.get(str(prev_best.get("record_kind") or ""), 0):
                    frozen_by_dm[k] = fe

            entries_to_insert: list[dict[str, Any]] = []
            revision_audits: list[dict[str, Any]] = []
            for ent in entries:
                payload = ent.get("payload") if isinstance(ent.get("payload"), dict) else {}
                k = (str(ent["trade_date"]), str(ent["module_name"]))
                prev_fe = frozen_by_dm.get(k)
                if prev_fe is not None:
                    # 已有权威定格记录：绝不重复写入 prospective_frozen / late_arrival / prospective_audit / historical_replay
                    diff = _build_revision_diff(prev_fe, {
                        **payload, "strict_replay_state": ent.get("state"), "side": ent.get("side"),
                    })
                    if diff and (
                        payload.get("has_input_revision") or prev_fe.get("code_hash") != ent.get("code_hash")
                        or prev_fe.get("param_hash") != ent.get("param_hash")
                    ):
                        # 仅审计记录使用带差异的参数指纹。重算时钟不进入去重键，
                        # 同一版本的不同修订可连续留证，重复巡检不会重复追加。
                        audit_key = json.dumps(
                            {"model_param_hash": ent.get("param_hash"), "diff": diff},
                            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                        ).encode("utf-8")
                        revision_audits.append(
                            {
                                **ent,
                                "record_kind": "revision_audit",
                                "param_hash": hashlib.sha256(audit_key).hexdigest()[:16],
                                "payload": {
                                    **payload,
                                    "model_param_hash": ent.get("param_hash"),
                                    "revision_diff": diff,
                                    "revision_audit_of": {
                                        "original_record_kind": prev_fe.get("record_kind"),
                                        "original_recorded_at": prev_fe.get("recorded_at"),
                                        "original_state": prev_fe.get("state"),
                                        "original_side": prev_fe.get("side"),
                                    },
                                },
                            }
                        )
                    continue
                entries_to_insert.append(ent)

            self._checkpoint()
            inserted = self.db.append_shadow_ledger_entries(
                entries_to_insert + revision_audits,
                lease_owner_id=self._owner_id if self._lease else None,
            )
            self.state["last_ledger_error"] = None
            return inserted
        except SyncInterrupted:
            raise
        except Exception as e:
            logger.exception("Shadow evidence ledger append failed: %s", e)
            self.state["last_ledger_error"] = str(e)
            self._audit_sync_error(asof_bj, e)
            return 0

    def _audit_sync_error(self, asof_bj: datetime, error: Exception) -> None:
        """异常按最近已到 T+1 截止时点的 T 登记，绝不在周末或未收盘日伪造观察日。"""
        try:
            close_date = on_or_before_trading_day(asof_bj.date())
            if close_date == asof_bj.date().isoformat() and asof_bj.hour < 15:
                close_date = prev_trading_day(close_date)
            trade_date = prev_trading_day(close_date)
            if trade_date < self.db.get_provenance_cutover_date():
                return
            recorded = asof_bj.isoformat(timespec="seconds")
            self.db.append_shadow_ledger_entries([{
                "trade_date": trade_date,
                "module_name": "ledger_sync",
                "code_hash": get_sidecar_code_hash(),
                "param_hash": get_sidecar_param_hash("ledger_sync"),
                "record_kind": "prospective_audit",
                "data_ready_at": None,
                "earliest_next_close": f"{close_date}T15:00:00+08:00",
                "computed_at": recorded,
                "recorded_at": recorded,
                "published_at": recorded,
                "timestamps_proven": False,
                "state": "ERROR",
                "side": None,
                "payload": {"error": str(error), "recorded_at": recorded},
            }], lease_owner_id=self._owner_id if self._lease else None)
        except Exception:
            logger.exception("Failed to persist ERROR audit record to shadow_evidence_ledger")

    def _dispatch_health_alert(self, settings: dict[str, Any], now: datetime) -> bool:
        """当自检发现连续同步报错或连续多日份额未核实时，通过 Outbox（每日最多 1 次）弹出醒目故障预警卡片."""
        if not settings.get("notify_health_alerts", True):
            return False
        dt_bj = _beijing_now(now)
        health = self.evaluate_system_health(now=dt_bj)
        err_issues = [i for i in health["issues"] if i["severity"] == "error"]
        if not err_issues:
            return False

        today_str = dt_bj.strftime("%Y-%m-%d")
        dedup_key = f"health:{today_str}"
        port = int(settings.get("server_port", 18688))
        title = f"【数据源异常预警】{err_issues[0]['title']}"
        body_lines = []
        for idx, it in enumerate(err_issues, 1):
            body_lines.append(f"{idx}. {it['title']}：{it['detail']}")
            body_lines.append(f"   处理建议：{it['action_hint']}")
        body = "\n".join(body_lines)
        ok_ch = self._deliver_via_outbox(
            dedup_keys=[(dedup_key, today_str, "HEALTH_ALERT")],
            title=title,
            body=body,
            settings=settings,
            launch_url=f"http://127.0.0.1:{port}",
            extra={
                "verdict_code": "HEALTH_ALERT",
                "verdict_label": "数据源异常预警",
                "trade_date": today_str,
            },
        )
        return bool(ok_ch)

    def _dispatch_maintenance_reminders(self, settings: dict[str, Any], now: datetime) -> list[str]:
        """
        检查是否进入年度/半年度/按需维护窗口：
        - 仅在 notify_maintenance_reminders=True 且存在到期未完成维护项时触发；
        - 按 maint:{cycle_id} 走 SQLite Outbox 去重，每个周期最多弹窗 1 次，绝不刷屏；
        - 弹窗正文内置可直接复制发给后续 Agent 的标准执行指令与手册路径。
        """
        if not settings.get("notify_maintenance_reminders", True):
            return []
        enabled_channels = get_enabled_channels(settings)
        if not enabled_channels:
            return []
        dt_bj = _beijing_now(now)
        maint = self.get_maintenance_status(now=dt_bj)
        due_tasks = maint.get("due_tasks") or []
        if not due_tasks:
            return []

        today_str = dt_bj.strftime("%Y-%m-%d")
        port = int(settings.get("server_port", 18688))
        sent: set[str] = set()
        # 各通道可能有不同的已送达周期。复用全通道并集会在某一通道重复展示已发任务。
        for channel in enabled_channels:
            pending = [t for t in due_tasks if not self.db.is_channel_sent(f"maint:{t['cycle_id']}", channel)]
            if not pending:
                continue
            title, body = format_maintenance_popup_message(pending)
            ids = [t["cycle_id"] for t in pending]
            ok = self._deliver_via_outbox(
                dedup_keys=[(f"maint:{cid}", today_str, "MAINTENANCE_REMINDER") for cid in ids],
                title=title,
                body=body,
                settings=settings,
                launch_url=f"http://127.0.0.1:{port}",
                channels=[channel],
                extra={
                    "verdict_code": "MAINTENANCE_REMINDER",
                    "verdict_label": "定期维护提醒",
                    "trade_date": today_str,
                    "maintenance_cycle_ids": ids,
                    "runbook_path": RUNBOOK_REL_PATH,
                },
            )
            if ok:
                sent.update(ids)
        return [t["cycle_id"] for t in due_tasks if t["cycle_id"] in sent]

    def _checkpoint(self) -> None:
        if self._stop_requested.is_set():
            raise SyncInterrupted("用户关闭窗口，已中止同步")
        if self._lease is not None:
            self._lease.check()

    def _reserve_job(self, trigger: str, worker: threading.Thread | None = None) -> bool:
        # 先预留本地名额。SQLite 获取租约可能等锁，不能占着 _bg_lock 等待。
        with self._bg_lock:
            if self._stop_requested.is_set():
                return False
            if self._bg_thread is threading.current_thread():
                return self._lock.acquire(blocking=False)
            if self._bg_thread is not None or self._lock.locked():
                return False
            if worker is None:
                if not self._lock.acquire(blocking=False):
                    return False
            self._bg_thread = worker
            self._idle_event.clear()
        try:
            lease = SyncLease(
                self.db,
                self._owner_id,
                ttl=600 if trigger == "recompute" else 900,
                stop_event=self._stop_requested,
            )
            if not lease.acquire():
                self._finish_job()
                return False
            with self._bg_lock:
                self._lease = lease
                stopped = self._stop_requested.is_set()
            if stopped:
                lease.stop_heartbeat()
                self._finish_job()
                return False
            self.state.update(is_running=True, trigger=trigger, last_error=None)
            return True
        except BaseException:
            self._finish_job()
            raise

    def _finish_job(self) -> None:
        # wait_idle 为真时，租约、心跳线程与本地名额必须都已释放。
        try:
            if self._lease is not None:
                self._lease.close()
        finally:
            with self._bg_lock:
                self._lease = None
                if self._bg_thread is None:
                    self._lock.release()
                self._bg_thread = None
                self.state["is_running"] = False
                self._idle_event.set()

    def _run_background_target(self, trigger: str = "manual", force: bool = False) -> None:
        try:
            self.run_smart_sync(trigger=trigger, force=force)
        finally:
            self._finish_job()

    def run_in_background(self, trigger: str = "manual", force: bool = False) -> bool:
        worker = threading.Thread(
            target=self._run_background_target,
            kwargs={"trigger": trigger, "force": force},
            name="gjdjk-sync",
            daemon=True,
        )
        # 在向 HTTP 调用方返回 started=True 之前真正取得租约，防两个进程都报告启动成功。
        if not self._reserve_job(trigger, worker):
            return False
        try:
            worker.start()
        except BaseException:
            self._finish_job()
            raise
        return True

    def recompute_with_lock(
        self,
        min_log_date: str | None = None,
        *,
        settings_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """在统一作业互斥锁（进程内 + SQLite 跨进程租约）保护下执行原地历史重算（可选原子保存标尺设置，失败自动回滚）."""
        if not self._reserve_job("recompute"):
            return {"status": "busy", "message": "正在退出或已有同步/重算任务占用租约"}
        prev_settings_snapshot: dict[str, Any] | None = None
        patched_applied = False
        try:
            saved_settings: dict[str, Any] | None = None
            changed_keys: list[str] = []
            if settings_patch:
                prev_settings_snapshot = self.db.get_settings()
                saved_settings = self.db.update_settings(settings_patch)
                changed_keys = [
                    k
                    for k in settings_patch
                    if k in prev_settings_snapshot and saved_settings.get(k) != prev_settings_snapshot.get(k)
                ]
                patched_applied = True
            eff_min_date = min_log_date
            if eff_min_date is None and settings_patch is not None:
                dates = sorted(self.db.get_log_stages().keys())
                eff_min_date = dates[0] if dates else None
            if settings_patch is None or eff_min_date is not None:
                self._set_progress("analyze", 60, "正在按新标尺重算历史日志...")
                n = self.analyzer.recompute_all(min_log_date=eff_min_date, lease_owner_id=self._owner_id)
                msg = f"标尺重算完成：更新 {n} 个交易日"
            else:
                n = 0
                msg = ""
            self._set_progress("done", 100, msg or "标尺设置已保存")
            self.state["last_run_at"] = _beijing_now().strftime("%Y-%m-%d %H:%M:%S")
            out: dict[str, Any] = {"status": "ok", "recomputed_days": n, "message": msg}
            if saved_settings is not None:
                out["settings"] = saved_settings
            return out
        except Exception as e:
            if patched_applied and prev_settings_snapshot is not None and changed_keys:
                rollback_payload = {k: prev_settings_snapshot[k] for k in changed_keys}
                if rollback_payload:
                    try:
                        self.db.update_settings(rollback_payload)
                    except Exception:
                        logger.exception("Failed to rollback settings after recompute error")
            logger.exception("Recompute failed: %s", e)
            self.state["last_error"] = str(e)
            self._set_progress("error", 100, f"重算失败：{e}")
            return {"status": "error", "message": str(e)}
        finally:
            self._finish_job()

    def run_smart_sync(self, trigger: str = "boot", force: bool = False) -> dict[str, Any]:
        """
        核心智能同步状态机：
        - 拿锁后全部逻辑严格位于 try/finally 之内，任何异常都确保释放进程锁与跨进程租约；
        - 基准指数按离线交易日历检查覆盖，缺失时扩窗，首装/强制时拉取全窗；
        - ETF 行情回补跨度依据最早缺失交易日自动延伸，避免只拉 45 天漏掉中段行情；
        - 按通道粒度的 SQLite Outbox 认领与失败重试，杜绝失败永久静默或跨进程双发。
        """
        if not self._reserve_job(trigger):
            return {"status": "busy", "message": "正在退出或已有同步/重算任务占用租约"}
        try:
            with cancel_pending_on(self._stop_requested):
                return self._sync_under_lease(trigger, force)
        finally:
            if self._bg_thread is threading.current_thread():
                self._lock.release()  # 外层 _run_background_target 负责释放预留的租约
            else:
                self._finish_job()

    def _sync_under_lease(self, trigger: str, force: bool) -> dict[str, Any]:
        run_id: int | None = None
        try:
            run_id = self.db.start_sync_run(trigger, f"trigger={trigger}, force={force}")

            settings = self.db.get_settings()
            raw_bf = settings.get("backfill_days", 1250)
            backfill_days = max(30, min(1300, int(raw_bf)))

            etfs = self.cfg.get("etfs", [])
            benchmarks = self.cfg.get("benchmarks", [])
            entities_cfg = self.cfg.get("national_team_entities", [])
            ctl_map = get_control_etf_map(self.cfg)
            sh_codes = {e["code"] for e in etfs if e["exchange"] == "SH"}
            sz_codes = {e["code"] for e in etfs if e["exchange"] == "SZ"}
            ctl_sh_codes = {c for c, e in ctl_map.items() if e.get("exchange") == "SH"}
            ctl_sz_codes = {c for c, e in ctl_map.items() if e.get("exchange") == "SZ"}

            existing_stages = self.db.get_log_stages()
            is_initial_backfill = len(existing_stages) < 20
            now = _beijing_now()
            today_str = now.strftime("%Y-%m-%d")

            # 同一轮使用开始时的已收盘上界，不能让跨越 15:15 的网络请求把盘中快照当收盘值。
            # 这是行情落库门槛；前瞻 T+1 15:00 定格门槛保持独立，T+1 上午照常处理 T 日。
            market_day = now.date() if (now.hour, now.minute) >= (15, 15) else now.date() - timedelta(days=1)
            market_cutoff = on_or_before_trading_day(market_day)

            def closed_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
                return [r for r in (rows or []) if "" < str(r.get("trade_date") or "") <= market_cutoff]

            # Step 1: 按覆盖情况拉取基准指数，含沪深 300 预热窗口。
            # 修复 B1：追踪成功条数，若全部基准失败则显式抛错入 sync_runs(error)，绝不沿用陈旧日历误报“已是最新”
            full_window_days = max(backfill_days + 70, 320)
            self._set_progress("benchmarks", 5, f"正在获取 {len(benchmarks)} 条宽基基准指数与完整交易日历...")
            windows = benchmark_windows(
                self.db, date.fromisoformat(market_cutoff), backfill_days=backfill_days, full_days=full_window_days,
                force=force or is_initial_backfill,
            )
            bm_succeeded = 0
            saw_open_session = False
            bm_errors: list[str] = []
            for bm in benchmarks:
                self._checkpoint()
                try:
                    bm_rows = fetch_benchmark_daily(bm["code"], bm["name"], bm["market"], days=windows.get(bm["code"], full_window_days))
                    self._checkpoint()
                    if bm["code"] == "000300" and market_cutoff < today_str:
                        saw_open_session = any(r.get("trade_date") == today_str for r in (bm_rows or []))
                    bm_rows = closed_rows(bm_rows)
                    if bm_rows:
                        self.db.upsert_benchmark_rows(bm_rows)
                        bm_succeeded += 1
                    else:
                        bm_errors.append(f"{bm['code']}:空数据")
                except SyncInterrupted:
                    raise
                except Exception as e:
                    logger.warning("Benchmark %s failed: %s", bm["code"], e)
                    bm_errors.append(f"{bm['code']}:{e}")

            self._checkpoint()
            if benchmarks and bm_succeeded == 0 and not saw_open_session:
                err_sample = "；".join(bm_errors[:3])
                raise RuntimeError(f"全部基准指数拉取失败（{err_sample}），请检查网络连接或行情源")

            hs300_dates = [
                r["trade_date"] for r in self.db.get_all_benchmarks("000300", limit=None)
                if r["trade_date"] <= market_cutoff
            ]
            if not hs300_dates and not saw_open_session:
                raise RuntimeError("未能获取沪深300基准交易日历，请检查网络连接")

            completed_dates = hs300_dates[-backfill_days:]
            if not completed_dates:
                self._record_frozen_shadow_ledger(now=_beijing_now())
                msg = "尚无已完成收盘的交易日"
                self._set_progress("done", 100, msg)
                self.db.finish_sync_run(run_id, "ok", msg)
                return {"status": "skipped", "message": msg, "updated_dates": []}

            latest_market_date = completed_dates[-1]
            check_dates = completed_dates[1:] if len(completed_dates) > 1 else completed_dates
            missing_or_incomplete = [
                d for d in check_dates if existing_stages.get(d) != "VERIFIED"
            ]

            if not force and not is_initial_backfill:
                past_incomplete = [d for d in missing_or_incomplete if d < today_str]
                today_stage = existing_stages.get(today_str)
                today_needed = False
                if today_str in completed_dates:
                    if now.hour >= 20:
                        today_needed = today_stage != "VERIFIED"
                    else:
                        today_needed = today_stage is None

                # v4.x -> v4.4.0 升级自动迁移检测：同时校验全库对照覆盖与近 10 个交易日对照完整性，以及引擎版本号
                recent_ctl_dates = check_dates[-10:] if check_dates else []
                ctl_stats = self.db.get_control_pool_coverage_stats(recent_dates=recent_ctl_dates)
                ctl_map_cfg = get_control_etf_map(self.cfg)
                needs_ctl_upgrade_backfill = bool(ctl_map_cfg) and len(check_dates) >= 10 and (
                    ctl_stats["control_days"] < min(20, max(5, len(check_dates) // 2))
                    or ctl_stats.get("recent_control_days", 0) < min(len(recent_ctl_dates), 8)
                )
                latest_persisted = self.db.get_latest_daily_log()
                latest_rev = str(((latest_persisted or {}).get("meta") or {}).get("engine_revision") or "")
                needs_tail_rev_recompute = self.db.needs_tail_rev_recompute()
                needs_engine_recompute = (bool(latest_persisted) and latest_rev != "v4.6.1") or needs_tail_rev_recompute

                if not past_incomplete and not today_needed and not needs_ctl_upgrade_backfill:
                    new_anns_skip = self._sync_announcements(settings, is_initial=False)
                    retried_anns = self._retry_failed_announcement_outbox(settings, now)
                    # 即使日线份额已是最新，也自动检查 4月初年报 / 9月初半年报 底牌是否该更新
                    did_h, new_rd_landed, new_rd = self._sync_holdings_if_needed(
                        now=now,
                        latest_market_date=latest_market_date,
                        etfs=etfs,
                        entities_cfg=entities_cfg,
                        settings=settings,
                        force=False,
                    )
                    if new_rd_landed or needs_engine_recompute or any(a.get("is_executed_etf") for a in new_anns_skip):
                        existing_dates = sorted(existing_stages.keys())
                        self.analyzer.recompute_all(
                            min_log_date=existing_dates[0] if existing_dates else None,
                            lease_owner_id=self._owner_id,
                        )
                    # v4.6.1: 必须在所有写入提交完成后取新鲜北京时间，彻底消除同步起始 now < 刚落库 first_seen_at 的自锁
                    self._checkpoint()
                    self._record_frozen_shadow_ledger(now=_beijing_now())
                    # 同时检查近 10 日是否有之前失败待重试的通知通道
                    recent_cutoff = (now - timedelta(days=10)).strftime("%Y-%m-%d")
                    retried = self._dispatch_daily_alerts(
                        [d for d in check_dates[-7:] if d >= recent_cutoff], settings
                    )
                    health_alerted = self._dispatch_health_alert(settings, now)
                    maint_reminded = self._dispatch_maintenance_reminders(settings, now)
                    msg = f"数据已是最新（核实至 {latest_market_date}），跳过重复抓取" + (
                        f"（自动更新至 {new_rd} 底牌并重算）" if new_rd_landed else (
                            "（已自动清理尾盘伪修订并重算）" if (needs_tail_rev_recompute and latest_rev == "v4.6.1") else (
                                "（已自动升级至 v4.6.1 重算）" if needs_engine_recompute else (
                                    "（已例行检查底牌）" if did_h else ""
                                )
                            )
                        )
                    ) + (
                        f"（重试补发 {len(retried)} 日提醒）" if retried else ""
                    ) + (
                        f"（补发 {retried_anns} 条公告提醒）" if retried_anns else ""
                    ) + (
                        f"（触发 {len(maint_reminded)} 项定期维护提醒）" if maint_reminded else ""
                    )
                    self._set_progress("done", 100, msg)
                    self.state["last_run_at"] = _beijing_now().strftime("%Y-%m-%d %H:%M:%S")
                    self.db.finish_sync_run(run_id, "ok", msg)
                    return {
                        "status": "skipped",
                        "message": msg,
                        "updated_dates": [],
                        "notified_days": retried,
                        "retried_announcements": retried_anns,
                        "health_alerted": health_alerted,
                        "maintenance_reminded": maint_reminded,
                    }
                if needs_ctl_upgrade_backfill and not missing_or_incomplete:
                    logger.info(
                        "Detected v4.1 upgrade migration need (control_days=%d < expected); triggering control pool backfill.",
                        ctl_stats["control_days"],
                    )
                    missing_or_incomplete = list(check_dates)

            # Step 2: 依据最早缺失交易日自动确定 ETF 日线回补跨度（彻底修复长期离线漏抓中段行情）
            if is_initial_backfill or force:
                market_days = full_window_days
            elif missing_or_incomplete:
                earliest_miss = missing_or_incomplete[0]
                try:
                    idx_first = hs300_dates.index(earliest_miss)
                    span_needed = len(hs300_dates) - idx_first + 35
                except ValueError:
                    span_needed = full_window_days
                market_days = min(full_window_days, max(45, span_needed))
            else:
                market_days = 45

            self._set_progress("market", 12, f"正在拉取 {len(etfs)} 只宽基 ETF 近 {market_days} 日行情...")

            def _mk_prog(done: int, total: int, text: str) -> None:
                pct = 12 + int(done / max(1, total) * 26)
                self._set_progress("market", pct, text)

            etf_daily_rows = fetch_all_etf_daily(etfs, days=market_days, progress_cb=_mk_prog)
            self._checkpoint()
            self.db.upsert_etf_daily_rows(closed_rows(etf_daily_rows))

            # Step 2.5: 同步官方日频净值 NAV 与复权日增长率（用于精确 NAV 估值与精确拆合份判定）
            self._set_progress("nav", 38, "正在同步 31 只宽基 ETF 官方每日单位净值...")
            nav_start = hs300_dates[0] if (is_initial_backfill or force) else (
                hs300_dates[max(0, len(hs300_dates) - market_days - 5)]
            )

            def _nav_prog(done: int, total: int, text: str) -> None:
                pct = 38 + int(done / max(1, total) * 4)
                self._set_progress("nav", pct, text)

            nav_rows = fetch_all_etf_nav(etfs, start_date=nav_start, progress_cb=_nav_prog)
            self._checkpoint()
            if nav_rows:
                # 仅 UPDATE 已存在的有效交易日 OHLCV 行，绝不为非交易周末（如 12-31/06-30）、上市前募集期或全天停牌日插入 close=NULL 幽灵行
                self.db.patch_etf_daily_rows(closed_rows(nav_rows))

            # Step 3: 拉取近期 5 分钟 K 线（严格完整日门槛 bars>=47 & 09:35~14:55）
            self._set_progress("tail", 42, "正在计算近期完整交易日尾盘 30 分钟脉冲特征...")

            def _tail_prog(done: int, total: int, text: str) -> None:
                pct = 42 + int(done / max(1, total) * 10)
                self._set_progress("tail", pct, text)

            tail_rows = fetch_all_tail_metrics(etfs, progress_cb=_tail_prog)
            self._checkpoint()
            self.db.patch_etf_daily_rows(closed_rows(tail_rows))

            # Step 4: 精准补齐上交所 + 深交所官方日频份额
            if is_initial_backfill or force:
                share_dates = list(completed_dates)
            else:
                idx_map = {d: i for i, d in enumerate(completed_dates)}
                need_set = set(missing_or_incomplete)
                for d in list(need_set):
                    idx = idx_map.get(d)
                    if idx and idx > 0:
                        need_set.add(completed_dates[idx - 1])
                share_dates = sorted(need_set)

            if share_dates:
                self._set_progress("sse_shares", 54, f"正在抓取上交所 {len(share_dates)} 个交易日 ETF 份额...")

                def _sse_prog(done: int, total: int, text: str) -> None:
                    pct = 54 + int(done / max(1, total) * 22)
                    self._set_progress("sse_shares", pct, text)

                all_tracked = sh_codes | sz_codes | ctl_sh_codes | ctl_sz_codes
                radar_sink: list[dict[str, Any]] = []
                sse_rows = fetch_sse_shares_for_dates(
                    share_dates,
                    sh_codes | ctl_sh_codes,
                    progress_cb=_sse_prog,
                    radar_sink=radar_sink,
                    radar_exclude_codes=all_tracked,
                )
                self._checkpoint()
                main_sse = [r for r in sse_rows if r["code"] in sh_codes]
                self.db.patch_etf_daily_rows(main_sse)

                self._set_progress("szse_shares", 78, f"正在抓取深交所 {share_dates[0]} ~ {share_dates[-1]} ETF 份额...")

                def _szse_prog(done: int, total: int, text: str) -> None:
                    pct = 78 + int(done / max(1, total) * 8)
                    self._set_progress("szse_shares", pct, text)

                szse_rows = fetch_szse_shares_range(
                    share_dates[0],
                    share_dates[-1],
                    sz_codes | ctl_sz_codes,
                    progress_cb=_szse_prog,
                    radar_sink=radar_sink,
                    radar_exclude_codes=all_tracked,
                )
                self._checkpoint()
                main_szse = [r for r in szse_rows if r["code"] in sz_codes]
                self.db.patch_etf_daily_rows(main_szse)

                # 安全兜底：仅当深交所快照自带明确有效日期且与 latest_market_date 一致时才采纳
                szse_dates_got = {r["trade_date"] for r in main_szse}
                if latest_market_date not in szse_dates_got and latest_market_date in share_dates and (
                    latest_market_date < today_str or now.hour >= 20
                ):
                    snap = fetch_szse_latest_snapshot(sz_codes, latest_market_date)
                    self._checkpoint()
                    if snap:
                        self.db.patch_etf_daily_rows(snap)

                # 零额外交易所请求：落库精选对照池份额 + 补抓 pingzhongdata NAV 防拆合份失真
                ctl_share_rows = [r for r in (sse_rows + szse_rows) if r["code"] in ctl_map]
                if ctl_share_rows:
                    ctl_codes_got = sorted({r["code"] for r in ctl_share_rows})
                    ctl_etf_cfgs = [ctl_map[c] for c in ctl_codes_got if c in ctl_map]
                    ctl_nav_map: dict[tuple[str, str], dict[str, Any]] = {}
                    try:
                        ctl_nav_rows = fetch_all_etf_nav(ctl_etf_cfgs, start_date=nav_start)
                        for nr in ctl_nav_rows:
                            ctl_nav_map[(nr["code"], nr["trade_date"])] = nr
                    except Exception as e:
                        logger.warning("Control ETF NAV fetch skipped: %s", e)
                    ctl_upserts = []
                    for r in ctl_share_rows:
                        c_info = ctl_map[r["code"]]
                        nr = ctl_nav_map.get((r["code"], r["trade_date"]), {})
                        ctl_upserts.append(
                            {
                                "trade_date": r["trade_date"],
                                "code": r["code"],
                                "name": c_info.get("name"),
                                "exchange": c_info.get("exchange"),
                                "group_id": c_info.get("group"),
                                "exact_index": c_info.get("exact_index", ""),
                                "total_shares": r.get("total_shares"),
                                "nav": nr.get("nav"),
                                "acc_nav": nr.get("acc_nav"),
                                "nav_pct_chg": nr.get("nav_pct_chg"),
                                "fhsp": nr.get("fhsp"),
                                "share_source": r.get("share_source", ""),
                            }
                        )
                    self._checkpoint()
                    self.db.upsert_control_etf_daily(ctl_upserts)

                # 零成本池外宽基异动雷达（绝不并入国家队估算金额，仅落轻观察表 etf_aux_events）
                if radar_sink:
                    try:
                        radar_events = extract_out_of_pool_broad_base_movers(
                            radar_sink, exclude_codes=all_tracked, top_n=12
                        )
                        if radar_events:
                            self.db.upsert_aux_events(radar_events)
                    except Exception as e:
                        logger.warning("Out-of-pool radar persist skipped: %s", e)

            # Step 5: 全自动多报告期定期报告实名底牌（首次、4月初/9月初新报告自动每3天重试、平时7天或强制刷新）
            self._sync_holdings_if_needed(
                now=now,
                latest_market_date=latest_market_date,
                etfs=etfs,
                entities_cfg=entities_cfg,
                settings=settings,
                force=force,
            )

            # Step 6: 同步免费官方主体事件（静态种子 + 证监会/国新/诚通 + 巨潮结构化解析）
            self._set_progress("announcements", 92, "正在检查证监会/中央汇金/国新/诚通官方事件...")
            new_anns = self._sync_announcements(settings, is_initial=is_initial_backfill)
            retried_anns = self._retry_failed_announcement_outbox(settings, now)

            # Step 7: 原子发布派生资金流与每日复盘日志（带 B5 跨进程租约归属校验）
            self._checkpoint()
            self._set_progress("analyze", 95, "正在执行分析引擎并原子发布每日日志...")
            min_log_date = completed_dates[1] if len(completed_dates) > 1 else completed_dates[0]
            recomputed = self.analyzer.recompute_all(
                min_log_date=min_log_date,
                lease_owner_id=self._owner_id,
            )
            # v4.6.1: 所有数据与日志提交完毕后取新鲜北京时间入账，杜绝 self-lock
            self._checkpoint()
            self._record_frozen_shadow_ledger(now=_beijing_now())

            # 统计真实核实 vs 待补全天数（绝不把未核实天数误报为“已核实”）
            post_stages = self.db.get_log_stages()
            win_set = set(check_dates)
            verified_count = sum(1 for d in win_set if post_stages.get(d) == "VERIFIED")
            partial_count = sum(1 for d in win_set if post_stages.get(d) == "SHARES_PARTIAL")
            prelim_count = sum(1 for d in win_set if post_stages.get(d) == "MARKET_PRELIM")

            # Step 8: 分通道 Outbox 去重提醒（仅对 VERIFIED 核实结论弹窗，首次全量初始化不刷屏）
            notified_days: list[str] = []
            health_alerted = False
            maint_reminded: list[str] = []
            if not is_initial_backfill:
                recent_cutoff = (now - timedelta(days=10)).strftime("%Y-%m-%d")
                candidate_dates = sorted(
                    d for d in set(missing_or_incomplete + [latest_market_date]) if d >= recent_cutoff
                )
                notified_days = self._dispatch_daily_alerts(candidate_dates, settings)
                health_alerted = self._dispatch_health_alert(settings, now)
                maint_reminded = self._dispatch_maintenance_reminders(settings, now)

            msg = (
                f"同步完成：重算 {recomputed} 日，已核实 {verified_count} 日"
                + (f"，待补全 {partial_count} 日" if partial_count else "")
                + (f"，发现 {len(new_anns)} 条新公告" if new_anns else "")
                + (f"，送达 {len(notified_days)} 日异动提醒" if notified_days else "")
                + (f"，补发 {retried_anns} 条公告提醒" if retried_anns else "")
                + ("，触发数据源异常预警" if health_alerted else "")
                + (f"，触发 {len(maint_reminded)} 项定期维护提醒" if maint_reminded else "")
            )
            self._set_progress("done", 100, msg)
            self.state["last_run_at"] = _beijing_now().strftime("%Y-%m-%d %H:%M:%S")
            self.db.finish_sync_run(run_id, "ok", msg)
            return {
                "status": "ok",
                "message": msg,
                "recomputed_days": recomputed,
                "verified_count": verified_count,
                "partial_count": partial_count,
                "prelim_count": prelim_count,
                "new_announcements": len(new_anns),
                "notified_days": notified_days,
                "retried_announcements": retried_anns,
                "health_alerted": health_alerted,
                "maintenance_reminded": maint_reminded,
            }
        except (SyncInterrupted, CancelledError) as exc:
            logger.info("同步中止：%s", exc)
            self._set_progress("interrupted", 100, str(exc))
            if run_id is not None:
                self.db.finish_sync_run(run_id, "interrupted", str(exc))
            return {"status": "interrupted", "message": str(exc)}
        except Exception as e:
            logger.exception("Sync failed: %s", e)
            self._audit_sync_error(_beijing_now(), e)
            self.state["last_error"] = str(e)
            self._set_progress("error", 100, f"同步失败：{e}")
            if run_id is not None:
                try:
                    self.db.finish_sync_run(run_id, "error", str(e))
                except Exception:
                    pass
            try:
                # 连续多次同步失败时自动触发数据源异常预警弹窗
                self._dispatch_health_alert(self.db.get_settings(), _beijing_now())
            except Exception:
                pass
            return {"status": "error", "message": str(e)}

    def _deliver_via_outbox(
        self,
        *,
        dedup_keys: list[tuple[str, str, str]],  # [(dedup_key, trade_date, stage), ...]
        title: str,
        body: str,
        settings: dict[str, Any],
        launch_url: str,
        extra: dict[str, Any] | None,
        channels: list[str] | None = None,
    ) -> list[str]:
        """
        基于 SQLite Outbox 的分通道原子认领、发送与状态落库：
        - 仅认领未送达（pending/failed）的通道，彻底消除并发双发；
        - 仅将成功送达的通道标记为 sent；失败通道保留 failed，下次巡检自动重试！
        返回本次至少成功送达的通道列表。
        """
        enabled = channels if channels is not None else get_enabled_channels(settings)
        if not enabled or not dedup_keys:
            return []

        self._checkpoint()
        claimed_by_channel: dict[str, list[tuple[str, str, str, int]]] = {}
        for ch in enabled:
            claimed_keys: list[tuple[str, str, str, int]] = []
            for dk, td, stg in dedup_keys:
                attempt = self.db.claim_notification_attempt(dk, ch, td, stg, title, body)
                if attempt is not None:
                    claimed_keys.append((dk, td, stg, attempt))
            if claimed_keys:
                claimed_by_channel[ch] = claimed_keys

        if not claimed_by_channel:
            return []

        channels_to_send = list(claimed_by_channel.keys())
        try:
            res = dispatch_notification(
                settings,
                title,
                body,
                launch_url=launch_url,
                extra=extra,
                channels=channels_to_send,
            )
        except Exception as exc:
            logger.exception("通知通道调用异常，将在下一次巡检重试")
            res = {ch: (False, str(exc)) for ch in channels_to_send}

        ok_channels: list[str] = []
        for ch in channels_to_send:
            ok, msg = res.get(ch, (False, "未返回通道发送结果"))
            if ok:
                ok_channels.append(ch)
            for dk, td, stg, attempt in claimed_by_channel[ch]:
                self.db.complete_notification_channel(
                    dk, ch, ok, "" if ok else msg, trade_date=td, stage=stg, title=title, body=body, attempt=attempt
                )
        return ok_channels

    def _fetch_official_site_events(self) -> list[dict[str, Any]]:
        """抓取免费官方源（证监会 c100028 + 中国国新 xwzx/tzggs + 中国诚通 jtdt），绝不爬汇金 WAF 官网."""
        out: list[dict[str, Any]] = []
        for fn in (fetch_csrc_events, fetch_crhc_events, fetch_cct_events):
            try:
                out.extend(fn())
            except Exception as e:
                logger.debug("Official feed %s skipped: %s", fn.__name__, e)
        return out

    def _sync_announcements(self, settings: dict[str, Any], is_initial: bool) -> list[dict[str, Any]]:
        try:
            merged: dict[str, dict[str, Any]] = {}
            for ev in load_policy_events_seed():
                merged[ev["ann_id"]] = ev
            cninfo_items = fetch_cninfo_announcements(lookback_days=1900 if is_initial else 730)
            for ev in cninfo_items:
                merged[ev["ann_id"]] = ev
            for ev in self._fetch_official_site_events():
                merged[ev["ann_id"]] = ev

            items = sorted(merged.values(), key=lambda x: x["publish_date"], reverse=True)
            self._checkpoint()
            newly_inserted = self.db.upsert_announcements(items)
            if newly_inserted:
                if is_initial:
                    self.db.mark_announcements_notified([a["ann_id"] for a in newly_inserted])
                elif settings.get("notify_announcements", True):
                    cutoff = (_beijing_now() - timedelta(days=14)).strftime("%Y-%m-%d")
                    fresh = [
                        a for a in newly_inserted
                        if a["publish_date"] >= cutoff and a.get("source") not in ("official_seed", "policy_seed")
                    ]
                    old_ids = [
                        a["ann_id"] for a in newly_inserted
                        if a["publish_date"] < cutoff or a.get("source") in ("official_seed", "policy_seed")
                    ]
                    if old_ids:
                        self.db.mark_announcements_notified(old_ids)
                    if fresh:
                        port = int(settings.get("server_port", 18688))
                        title = f"【官宣公告】监测到 {len(fresh)} 条国家队相关公告"
                        lines = [
                            f"- [{a['publish_date']}][{a.get('event_category', '主体动态')}] {a['matched_keyword']}：{a['title']}"
                            for a in fresh[:5]
                        ]
                        body = "\n".join(lines)
                        ok_ch = self._deliver_via_outbox(
                            dedup_keys=[(f"ann:{a['ann_id']}", a["publish_date"], "ANNOUNCEMENT") for a in fresh],
                            title=title,
                            body=body,
                            settings=settings,
                            launch_url=f"http://127.0.0.1:{port}",
                            extra={
                                "verdict_code": "ANNOUNCEMENT",
                                "verdict_label": "官方公告提醒",
                                "trade_date": fresh[0]["publish_date"],
                            },
                        )
                        if ok_ch:
                            self.db.mark_announcements_notified([a["ann_id"] for a in fresh])
            return newly_inserted
        except SyncInterrupted:
            raise
        except Exception as e:
            logger.warning("Announcement sync error: %s", e)
            return []

    def _retry_failed_announcement_outbox(self, settings: dict[str, Any], now: datetime) -> int:
        """
        修复 B3：巡检尾统一扫描近 14 日 notification_outbox 中 stage='ANNOUNCEMENT' 且 status='failed' 的记录，
        按通道幂等重试发送，杜绝公告首次推送失败后被永久遗忘。
        返回本次重试成功的 dedup_key 数量。
        """
        if not settings.get("notify_announcements", True):
            return 0
        enabled_channels = get_enabled_channels(settings)
        if not enabled_channels:
            return 0
        dt_bj = _beijing_now(now)
        since_date = (dt_bj - timedelta(days=14)).strftime("%Y-%m-%d")
        failed_rows = self.db.get_failed_outbox_entries(stage="ANNOUNCEMENT", since_date=since_date)
        if not failed_rows:
            return 0

        # 按 dedup_key 分组（保留原始 title/body/trade_date），交由 _deliver_via_outbox 按未送达通道幂等重发
        by_dk: dict[str, dict[str, Any]] = {}
        for row in failed_rows:
            if row["channel"] not in enabled_channels:
                continue
            dk = row["dedup_key"]
            if dk not in by_dk:
                by_dk[dk] = row
        if not by_dk:
            return 0

        port = int(settings.get("server_port", 18688))
        retried_ok = 0
        ann_ids_ok: list[str] = []
        for dk, row in by_dk.items():
            ok_ch = self._deliver_via_outbox(
                dedup_keys=[(dk, row["trade_date"], "ANNOUNCEMENT")],
                title=row.get("title") or "【官宣公告】国家队相关公告重试提醒",
                body=row.get("body") or "",
                settings=settings,
                launch_url=f"http://127.0.0.1:{port}",
                extra={
                    "verdict_code": "ANNOUNCEMENT",
                    "verdict_label": "官方公告提醒",
                    "trade_date": row["trade_date"],
                },
            )
            if ok_ch:
                retried_ok += 1
                if dk.startswith("ann:"):
                    ann_ids_ok.append(dk[4:])
        if ann_ids_ok:
            self.db.mark_announcements_notified(ann_ids_ok)
        return retried_ok

    def _dispatch_daily_alerts(self, candidate_dates: list[str], settings: dict[str, Any]) -> list[str]:
        """
        对新完成或升级为 VERIFIED 的近期交易日执行分通道 Outbox 提醒：
        - 历史日严格使用当日持久化 scale_json 的 alert_flow_yi，避免用今日标尺误判过去日期；
        - 仅在有通道实际送达成功时才算完成，失败通道下次自动重试。
        """
        enabled_channels = get_enabled_channels(settings)
        if not enabled_channels:
            return []

        auto_cal = bool(settings.get("auto_calibrate_thresholds", True))
        fallback_alert_yi = float(settings.get("alert_flow_yi", 150.0))
        daily_summary_on = bool(settings.get("notify_daily_summary", False))
        wave_daily_repeat = bool(settings.get("notify_wave_daily_repeat", False))
        port = int(settings.get("server_port", 18688))

        alerts_to_send: list[tuple[str, dict[str, Any], str, str, str]] = []
        for d in candidate_dates:
            log = self.db.get_daily_log(d)
            if not log:
                continue
            stage = log["data_stage"]
            # 只对交易所官方份额已核实（VERIFIED）的最终结论发弹窗，绝不用盘面未核实猜想打扰用户
            if stage != "VERIFIED":
                continue

            # 优先使用事件当日持久化标尺的 alert_flow_yi
            day_scale = log.get("scale") if isinstance(log.get("scale"), dict) else {}
            if auto_cal and day_scale.get("alert_flow_yi") is not None:
                alert_flow_yi = float(day_scale["alert_flow_yi"])
            elif auto_cal:
                alert_flow_yi = float(self.analyzer.get_current_scale().get("alert_flow_yi", fallback_alert_yi))
            else:
                alert_flow_yi = fallback_alert_yi

            nt_mid = log.get("nt_est_mid_yi")
            nt_low = log.get("nt_est_low_yi")
            nt_high = log.get("nt_est_high_yi")
            meta = log.get("meta") if isinstance(log.get("meta"), dict) else {}
            dl = meta.get("direction_layer") if isinstance(meta.get("direction_layer"), dict) else {}
            wr = meta.get("wave_regime") if isinstance(meta.get("wave_regime"), dict) else (
                dl.get("wave_regime") if isinstance(dl.get("wave_regime"), dict) else {}
            )
            decision = (
                meta.get("decision")
                if isinstance(meta.get("decision"), dict)
                else (dl.get("decision") if isinstance(dl.get("decision"), dict) else {})
            )

            final_dir = str(
                decision.get("final_direction")
                or dl.get("direction_code")
                or log.get("verdict_code")
                or "QUIET"
            )
            final_label = str(
                decision.get("final_direction_label")
                or dl.get("direction_label")
                or log.get("verdict_label")
                or "未见显著可识别信号"
            )
            ev_tier = str(
                decision.get("evidence_tier")
                or meta.get("evidence_tier")
                or dl.get("evidence_tier")
                or ""
            )
            ev_badge_lbl = str((decision.get("evidence_badge") or meta.get("evidence_badge") or {}).get("label") or "")
            alert_kind = str(decision.get("alert_kind") or dl.get("alert_kind") or "")
            episode_id = decision.get("episode_id") or meta.get("episode_id") or wr.get("episode_id")
            wave_transition = str(
                decision.get("wave_transition") or meta.get("wave_transition") or wr.get("wave_transition") or "NONE"
            )
            daily_ev = (
                decision.get("daily_event")
                or meta.get("daily_event")
                or wr.get("daily_event")
                or {}
            )
            has_trans_flag = (
                "alert_transition_eligible" in decision
                or "alert_transition_eligible" in meta
                or "alert_transition_eligible" in wr
            )
            trans_eligible = bool(
                decision.get(
                    "alert_transition_eligible",
                    meta.get("alert_transition_eligible", wr.get("alert_transition_eligible", True)),
                )
            )

            not_cross_zero = (
                nt_low is not None
                and nt_high is not None
                and not (float(nt_low) < 0.0 < float(nt_high))
            )

            # 统一终判告警路由（CONFLICT 绝不发单边买卖标题；独立 1 日极端/官宣急报不受静默拦截；波段默认按状态变化去重）
            if final_dir in ("CONFLICT", "UNCERTAIN") or ev_tier == "CONFLICT":
                dedup_key = f"{d}:CONFLICT"
                if all(self.db.is_channel_sent(dedup_key, ch) for ch in enabled_channels):
                    continue
                is_major_conflict = (
                    alert_kind == "conflict"
                    or (nt_mid is not None and abs(float(nt_mid)) >= alert_flow_yi)
                )
                if is_major_conflict or daily_summary_on:
                    alert_verdict = "UNCERTAIN" if final_dir == "UNCERTAIN" else "CONFLICT"
                    alert_title = f"证据冲突 · 暂缓单边判断（{d}）"
                    alerts_to_send.append((dedup_key, log, alert_verdict, final_label, alert_title))
                continue

            if final_dir == "ANOMALY_NEW_CHANNEL" or alert_kind == "candidate":
                dedup_key = f"{d}:NEW_CHANNEL"
                if all(self.db.is_channel_sent(dedup_key, ch) for ch in enabled_channels):
                    continue
                alert_title = f"新通道异动候选（{d}，待定期报告核实）"
                alerts_to_send.append((dedup_key, log, "ANOMALY_NEW_CHANNEL", final_label, alert_title))
                continue

            # 独立 1 日极端异动 / 官宣急报事件（含波段内反向极端异动，绝不被 WAVE_PULLBACK 静默吞没）
            if alert_kind == "flash_event" and isinstance(daily_ev, dict) and daily_ev.get("active"):
                dedup_key = f"{d}:FLASH"
                if all(self.db.is_channel_sent(dedup_key, ch) for ch in enabled_channels):
                    continue
                ev_lbl = str(daily_ev.get("label") or final_label)
                prefix = "波段内反向大额波动 · 转向观察" if daily_ev.get("is_counter_wave") else ev_lbl
                alert_title = f"{prefix}（{d}）"
                alerts_to_send.append((dedup_key, log, final_dir, ev_lbl, alert_title))
                continue

            if final_dir in ("WAVE_PULLBACK", "ISOLATED_FLOW", "STEALTH_BUY_CLUE", "STEALTH_SELL_CLUE", "QUIET"):
                dedup_key = f"{d}:DAILY_SUMMARY"
                if all(self.db.is_channel_sent(dedup_key, ch) for ch in enabled_channels):
                    continue
                if daily_summary_on:
                    alert_title = f"{final_label}（{d}）"
                    alerts_to_send.append((dedup_key, log, final_dir, final_label, alert_title))
                continue

            # 有效单边方向 / 调仓信号：默认仅波段状态变化弹窗（WAVE_ENTER / WAVE_REVERSAL / TREND_CONFIRMED_10D / FLASH）
            is_anomaly = (
                alert_kind == "directional"
                or final_dir in ("STRONG_BUY", "MODERATE_BUY", "STRONG_SELL", "MODERATE_SELL", "ROTATION")
                or (nt_mid is not None and abs(float(nt_mid)) >= alert_flow_yi and not_cross_zero)
            )
            should_fire_dir = is_anomaly and (wave_daily_repeat or (not has_trans_flag) or trans_eligible)

            if should_fire_dir:
                if (
                    not wave_daily_repeat
                    and episode_id
                    and wave_transition in ("WAVE_ENTER", "WAVE_REVERSAL", "TREND_CONFIRMED_10D")
                ):
                    dedup_key = f"ep:{episode_id}:{wave_transition}"
                else:
                    dedup_key = f"{d}:{stage}"
                if all(self.db.is_channel_sent(dedup_key, ch) for ch in enabled_channels):
                    continue
                tm_code = str(decision.get("trigger_mode") or wr.get("trigger_mode") or "")
                tm_short = {
                    "WEEKLY_WAVE": "近5日波段启动" if wave_transition == "WAVE_ENTER" else "近5日主线",
                    "TREND_CONFIRMED_10D": "趋势确认升级",
                    "FLASH_EXTREME": "单日大额突发",
                    "WEEKLY_WAVE_AND_FLASH": "波段与单日共振",
                    "FLASH_OFFICIAL": "官方公告突发",
                    "WAVE_REVERSAL": "波段方向切换",
                }.get(tm_code, "")
                suffix_parts = [p for p in (tm_short, ev_badge_lbl) if p]
                ev_suffix = f" · {' / '.join(suffix_parts)}" if suffix_parts else ""
                alert_title = f"{final_label}（{d}{ev_suffix}）"
                alerts_to_send.append((dedup_key, log, final_dir, final_label, alert_title))
            elif daily_summary_on:
                dedup_key = f"{d}:DAILY_SUMMARY"
                if all(self.db.is_channel_sent(dedup_key, ch) for ch in enabled_channels):
                    continue
                alert_title = f"每日小结 · {final_label}（{d}）"
                alerts_to_send.append((dedup_key, log, final_dir, final_label, alert_title))

        if not alerts_to_send:
            return []

        if len(alerts_to_send) == 1:
            dedup_key, log, alert_verdict, alert_label, title = alerts_to_send[0]
            body = log.get("auto_summary") or ""
            ok_ch = self._deliver_via_outbox(
                dedup_keys=[(dedup_key, log["trade_date"], log["data_stage"])],
                title=title,
                body=body,
                settings=settings,
                launch_url=f"http://127.0.0.1:{port}",
                extra={
                    "trade_date": log["trade_date"],
                    "verdict_code": alert_verdict,
                    "verdict_label": alert_label,
                    "verdict": alert_label,
                    "evidence_tier": (log.get("meta") or {}).get("evidence_tier", ""),
                    "total_net_flow_yi": log["total_net_flow_yi"],
                    "nt_est_low_yi": log["nt_est_low_yi"],
                    "nt_est_mid_yi": log["nt_est_mid_yi"],
                    "nt_est_high_yi": log["nt_est_high_yi"],
                    "confidence": log["nt_confidence"],
                    "group_blocks": log.get("group_flows") or [],
                },
            )
            return [log["trade_date"]] if ok_ch else []

        # 多日补录命中多条异动 -> 合并成 1 条精炼摘要推送，不连环弹窗轰炸
        _, latest_log, latest_verdict, _, _ = alerts_to_send[-1]
        title = f"开机补录汇总：近 {len(alerts_to_send)} 个交易日监测到国家队信号"
        lines = []
        for _, log, _, a_lbl, _ in alerts_to_send:
            nt_m = log.get("nt_est_mid_yi")
            nt_txt = f"{nt_m:+.1f}亿" if nt_m is not None else "待核实"
            raw_conf = log.get("nt_confidence")
            try:
                conf_val = float(raw_conf) if raw_conf is not None else 0.0
            except (TypeError, ValueError):
                conf_val = 0.0
            lbl_txt = a_lbl or ""
            lines.append(f"- {log['trade_date']} {lbl_txt}（国家队估算 {nt_txt}，信号强度 {conf_val:.0f}）")
        body = "\n".join(lines)
        ok_ch = self._deliver_via_outbox(
            dedup_keys=[(dk, lg["trade_date"], lg["data_stage"]) for dk, lg, _, _, _ in alerts_to_send],
            title=title,
            body=body,
            settings=settings,
            launch_url=f"http://127.0.0.1:{port}",
            extra={
                "trade_date": f"{alerts_to_send[0][1]['trade_date']} ~ {latest_log['trade_date']}",
                "verdict_code": latest_verdict,
                "verdict_label": f"近 {len(alerts_to_send)} 日异动汇总",
                "total_net_flow_yi": latest_log.get("total_net_flow_yi"),
                "nt_est_low_yi": latest_log.get("nt_est_low_yi"),
                "nt_est_mid_yi": latest_log.get("nt_est_mid_yi"),
                "nt_est_high_yi": latest_log.get("nt_est_high_yi"),
                "confidence": latest_log.get("nt_confidence"),
                "group_blocks": latest_log.get("group_flows") or [],
            },
        )
        return [log["trade_date"] for _, log, _, _, _ in alerts_to_send] if ok_ch else []
