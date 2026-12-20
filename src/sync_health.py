"""状态轮询只读取同一个 SQLite 快照，不重建整库报告内容指纹。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from src.config import load_watchlist
from src.db import Database
from src.maintenance import RUNBOOK_REL_PATH, build_upcoming_maintenance_schedule, evaluate_maintenance_tasks
from src.trading_calendar import load_holiday_calendar

logger = logging.getLogger(__name__)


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


@dataclass(frozen=True)
class HealthSnapshot:
    db: Database
    cfg: dict[str, Any]
    now: datetime

    def status(self, exp_rd: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            counts = dict(conn.execute("SELECT data_stage, COUNT(*) FROM daily_logs GROUP BY data_stage"))
            latest = conn.execute(
                "SELECT trade_date, data_stage FROM daily_logs ORDER BY trade_date DESC LIMIT 1"
            ).fetchone()
        return {
            "total_logs": sum(counts.values()),
            "verified_logs": counts.get("VERIFIED", 0),
            "partial_logs": counts.get("SHARES_PARTIAL", 0),
            "latest_trade_date": latest["trade_date"] if latest else None,
            "latest_stage": latest["data_stage"] if latest else None,
            "health": self.evaluate(exp_rd),
        }

    def evaluate(self, exp_rd: str) -> dict[str, Any]:
        """
        自动健康巡检（统一按 Asia/Shanghai 北京时间）：
          1. 连续同步报错；
          2. 连续多日份额待补全/核心池缺数；
          3. 12 核定期报告双锚点滞后（要求 12 核全覆盖）；
          4. 北京时间 + 工作日陈旧预警（DATA_STALE_WARNING）。
        """
        dt = self.now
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
        core_codes = {e["code"] for e in self.cfg.get("etfs", []) if e.get("huijin_core")}
        with self.db.connect() as conn:
            raw = dict(conn.execute("SELECT code, MAX(report_date) FROM etf_holdings_raw GROUP BY code"))
            struct = dict(conn.execute("SELECT code, MAX(report_date) FROM etf_holder_structure GROUP BY code"))
        core_raw_ok = sum(raw.get(cc, "") >= exp_rd for cc in core_codes)
        core_struct_ok = sum(struct.get(cc, "") >= exp_rd for cc in core_codes)
        top10_max_rd = max(raw.values(), default="")
        struct_max_rd = max(struct.values(), default="")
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
        maint = self.maintenance()
        return {
            "status": status,
            "summary": summary,
            "issues": issues,
            "expected_report_date": exp_rd,
            "maintenance_due": maint["due_tasks"],
        }

    def maintenance(self) -> dict[str, Any]:
        """评估当前到期维护任务与未来 12 个月例行维护节点（离线确定性，不发外部请求）."""
        dt = self.now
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
