"""本地 FastAPI 服务端：强类型参数校验、防 CSV 公式注入、安全作业锁与静态资源托管."""

from __future__ import annotations

import os
import re
import threading
from copy import copy
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.api_dashboard import as_of_cutoff, build_dashboard, compact_log, visible_announcements
from src.api_holdings import build_holdings
from src.api_http import MASK, install_http_guards, public_settings, settings_patch
from src.api_export import _csv_safe_text, export_logs
from src.autostart import get_autostart_info, normalize_schedule_time, set_autostart
from src.config import WEB_DIR, get_etf_map, load_watchlist
from src.db import Database
from src.notifier import send_test_channel, validate_webhook_url
from src.api_queries import _normalize_optional_date, export_rows, log_filters, shadow_ledger_view
from src.sidecar_evidence import BEIJING_TZ
from src.sync_service import SyncService
from src.api_freeze import _apply_live_freeze_clock, _index_official_frozen_ledger, _parse_iso_bj, gate_logs, seen_by


def _resolve_as_of_bj(as_of: Any) -> datetime:
    """统一解析可选 as_of 北京时间参数（兼容直接函数调用与 FastAPI Query 注入）."""
    if isinstance(as_of, str) and as_of.strip():
        # datetime.fromisoformat 也接受任意单字符分隔符和无连字符日期；
        # 后者默认当日零点，与 YYYY-MM-DD 的收盘后语义冲突。
        value = as_of.strip()
        dt = _parse_iso_bj(value) if re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
            r"(?:[Tt ][0-9]{2}:[0-5][0-9](?::[0-5][0-9](?:[.,][0-9]+)?)?"
            r"(?:Z|[+-][0-9]{2}(?::?[0-5][0-9])?)?)?", value
        ) else None
        if dt is None:
            raise HTTPException(status_code=400, detail="as_of 时间格式无效，请使用 ISO 8601（如 2026-12-15T16:00:00+08:00）")
        return dt
    return datetime.now(BEIJING_TZ)


class SyncRequest(BaseModel):
    force: bool = False


class NoteUpdateRequest(BaseModel):
    user_note: str = Field(default="", max_length=65536)
    user_tags: str = Field(default="", max_length=4096)


class SettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    notify_win_toast: bool | None = None
    notify_daily_summary: bool | None = None
    notify_wave_daily_repeat: bool | None = None
    notify_announcements: bool | None = None
    notify_health_alerts: bool | None = None
    notify_maintenance_reminders: bool | None = None
    feishu_enabled: bool | None = None
    feishu_webhook: str | None = Field(default=None, max_length=8192)
    feishu_secret: str | None = Field(default=None, max_length=8192)
    wecom_enabled: bool | None = None
    wecom_webhook: str | None = Field(default=None, max_length=8192)
    personal_wechat_enabled: bool | None = None
    personal_wechat_provider: Literal["serverchan", "pushplus"] | None = None
    personal_wechat_key: str | None = Field(default=None, max_length=8192)
    custom_webhook_enabled: bool | None = None
    custom_webhook_url: str | None = Field(default=None, max_length=8192)
    auto_calibrate_thresholds: bool | None = None
    scale_bs_pct: float | None = Field(default=None, ge=0.40, le=1.00)
    alert_flow_yi: float | None = Field(default=None, ge=10.0, le=2000.0)
    auto_start_enabled: bool | None = None
    auto_schedule_time: str | None = None
    backfill_days: int | None = Field(default=None, ge=30, le=1300)
    server_port: int | None = Field(default=None, ge=1024, le=65535)

    @field_validator("auto_schedule_time")
    @classmethod
    def _check_sched_time(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", s):
            raise ValueError("定时巡检时间格式必须为 HH:MM（如 22:30）")
        return s

    @field_validator("feishu_webhook", "wecom_webhook", "custom_webhook_url")
    @classmethod
    def _check_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s or s == MASK:
            return s
        ok, err = validate_webhook_url(s)
        if not ok:
            raise ValueError(err)
        return s


class TestNotifyRequest(BaseModel):
    channel: Literal["win_toast", "feishu", "wecom", "personal_wechat", "custom_webhook"]
    settings_override: SettingsUpdateRequest | None = None


class MaintenanceCompleteRequest(BaseModel):
    cycle_id: str = Field(..., min_length=3, max_length=120)
    note: str = Field(default="", max_length=500)


def create_app(db: Database, sync_service: SyncService) -> FastAPI:
    app = FastAPI(title="国家队动向监控 (GJDJK)", version="5.0.1")

    install_http_guards(app)
    schedule_writer = threading.Lock()

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(str(WEB_DIR / "index.html"))

    @app.get("/api/status")
    def api_status(brief: bool = False) -> dict[str, Any]:
        st = dict(sync_service.get_status())
        st["app_id"] = "GJDJK"
        st["engine_revision"] = "v4.6.1"
        if brief:
            # 桌面进程识别和前端轮询不启动 schtasks，也不附加完整运行记录。
            st["server_pid"] = os.getpid()
            return st
        ai = get_autostart_info()
        st["provenance_cutover_date"] = db.get_provenance_cutover_date()
        st["autostart_info"] = ai
        st["auto_start_registry"] = ai["enabled"]
        st["recent_runs"] = db.get_recent_sync_runs(limit=8)
        return st

    @app.post("/api/sync")
    def api_sync(req: SyncRequest) -> dict[str, Any]:
        started = sync_service.run_in_background(trigger="manual", force=req.force)
        return {
            "started": started,
            "message": "已开始后台同步更新" if started else "当前已有同步任务正在运行",
        }

    @app.get("/api/dashboard")
    def api_dashboard(
        days: int = Query(default=60, ge=5, le=1300),
        trade_date: str | None = Query(default=None),
        benchmark: str = Query(default="000300", max_length=64),
        flow_scope: str = Query(default="ALL", max_length=64),
        as_of: str | None = Query(default=None),
    ) -> dict[str, Any]:
        td_norm, invalid = _normalize_optional_date(trade_date)
        now_bj = _resolve_as_of_bj(as_of)
        cfg = load_watchlist()
        with db.read_snapshot() as view:
            return build_dashboard(
                view, sync_service, cfg, days, benchmark, flow_scope, td_norm, invalid,
                now_bj, as_of_cutoff(as_of, now_bj),
            )

    @app.get("/api/logs")
    def api_logs(
        verdict: str = Query(default="ALL", max_length=128),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        keyword: str | None = Query(default=None, max_length=4096),
        only_with_note: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=1500),
        compact: bool = Query(default=False),
        offset: int = Query(default=0, ge=0, le=2**63 - 1),
        as_of: str | None = Query(default=None),
    ) -> dict[str, Any]:
        now_bj = _resolve_as_of_bj(as_of)
        filters = log_filters(verdict, start_date, end_date, keyword, only_with_note, as_of_cutoff(as_of, now_bj))
        if filters is None:
            return {"total": 0, "offset": offset, "limit": limit, "has_more": False, "items": []}
        with db.read_snapshot() as view:
            total = view.count_daily_logs(**filters)
            items = view.get_daily_logs(limit=limit, offset=offset, **filters) if offset < total else []
            if compact is True:
                items = [compact_log(row) for row in items]
            gated_items = gate_logs(view, items, now_bj, cards=compact is True)
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(gated_items)) < total,
            "items": gated_items,
        }

    @app.get("/api/logs/export")
    def api_export_logs(
        fmt: Literal["markdown", "md", "csv"] = Query(default="markdown"),
        verdict: str = Query(default="ALL", max_length=128),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        keyword: str | None = Query(default=None, max_length=4096),
        only_with_note: bool = Query(default=False),
        as_of: str | None = Query(default=None),
    ) -> Response:
        now_bj = _resolve_as_of_bj(as_of)
        filters = log_filters(verdict, start_date, end_date, keyword, only_with_note, as_of_cutoff(as_of, now_bj))
        with db.read_snapshot() as view:
            return export_logs(fmt, export_rows(view, filters))

    @app.get("/api/logs/{trade_date}")
    def api_log_detail(
        trade_date: str,
        as_of: str | None = Query(default=None),
    ) -> dict[str, Any]:
        td_norm, td_invalid = _normalize_optional_date(trade_date)
        if td_invalid or not td_norm:
            raise HTTPException(status_code=404, detail="Not found")
        now_bj = _resolve_as_of_bj(as_of)
        cutoff = as_of_cutoff(as_of, now_bj)
        with db.read_snapshot() as view:
            log = None if cutoff and td_norm > cutoff else view.get_daily_log(td_norm)
            if not log:
                raise HTTPException(status_code=404, detail=f"未找到 {td_norm} 的日志")
            log_copy = gate_logs(view, [log], now_bj)[0]
            etfs = view.get_etf_daily_by_date(td_norm)
            if cutoff:
                etfs = [r for r in etfs if seen_by(r, now_bj)]
            inv_by_code = view.get_inventory_by_date(td_norm)
        for r in etfs:
            iv = inv_by_code.get(r["code"])
            if iv:
                r["h_est_yi"] = iv.get("h_est_yi")
                r["h_low_yi"] = iv.get("h_low_yi")
                r["h_high_yi"] = iv.get("h_high_yi")
                r["nt_dF_yi"] = iv.get("nt_dF_yi")
                r["anchor_status"] = iv.get("anchor_status")
        return {"log": log_copy, "etf_details": etfs}

    @app.put("/api/logs/{trade_date}/note")
    def api_update_note(trade_date: str, req: NoteUpdateRequest) -> dict[str, Any]:
        td_norm, td_invalid = _normalize_optional_date(trade_date)
        if td_invalid or not td_norm:
            raise HTTPException(status_code=404, detail="Not found")
        updated = db.update_user_note(td_norm, req.user_note.strip(), req.user_tags.strip())
        if not updated:
            raise HTTPException(status_code=404, detail=f"未找到 {td_norm} 的日志")
        return {"status": "ok", "log": gate_logs(db, [updated], _resolve_as_of_bj(None))[0]}

    @app.get("/api/holdings")
    def api_holdings(as_of: str | None = Query(default=None)) -> dict[str, Any]:
        now_bj = _resolve_as_of_bj(as_of)
        cfg = load_watchlist()
        with db.read_snapshot() as view:
            return build_holdings(view, cfg, get_etf_map(cfg), now_bj, as_of_cutoff(as_of, now_bj))

    @app.get("/api/shadow-ledger")
    def api_shadow_ledger(
        module_name: str | None = Query(default=None),
        record_kind: str | None = Query(default=None),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=2000),
        as_of: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """只读审计接口：查询不可变影子台账（shadow_evidence_ledger）与上游输入修订日志摘要."""
        now = _resolve_as_of_bj(as_of) if as_of and as_of.strip() else None
        with db.read_snapshot() as view:
            return shadow_ledger_view(view, module_name, record_kind, start_date, end_date, limit, now)

    @app.get("/api/announcements")
    def api_announcements(
        limit: int = Query(default=80, ge=1, le=200),
        as_of: str | None = Query(default=None),
    ) -> dict[str, Any]:
        now = _resolve_as_of_bj(as_of) if as_of and as_of.strip() else None
        items = visible_announcements(db, limit, now.date().isoformat() if now else None, now)
        return {"total": len(items), "items": items}

    def settings_view(ai: dict[str, Any]) -> dict[str, Any]:
        # 系统查询放在快照外。读取设置和标尺共用已提交版本，隔离后台工作视图。
        with db.read_snapshot() as view:
            analyzer = copy(sync_service.analyzer)
            analyzer.db = view
            result = dict(view.get_settings(), autostart_info=ai, current_scale=analyzer.get_current_scale())
        if ai.get("mode") != "unavailable":
            result["auto_start_enabled"] = ai["enabled"]
            if ai["enabled"]:
                result["auto_schedule_time"] = ai["schedule_time"]
        result["auto_schedule_time"] = normalize_schedule_time(result.get("auto_schedule_time"), "22:30")
        return public_settings(result)

    @app.get("/api/settings")
    def api_get_settings() -> dict[str, Any]:
        return settings_view(get_autostart_info())

    @app.put("/api/settings")
    def api_put_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
        # 计划任务及失败回填只允许一个写者。普通通知偏好仍可在重算期间独立保存。
        if req.auto_start_enabled is None and req.auto_schedule_time is None:
            return save_settings(req)
        if not schedule_writer.acquire(blocking=False):
            raise HTTPException(409, detail="正在保存其他设置，请稍后重试")
        try:
            return save_settings(req)
        finally:
            schedule_writer.release()

    def save_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
        payload = settings_patch(req.model_dump(exclude_none=True))
        autostart_msg = ""
        # 必须按已提交快照判定标尺差异，绝不把另一并发请求尚未提交的 pending 标尺误当作现值返回 200。
        with db.read_snapshot() as view:
            cur_settings = view.get_settings()
        ai_cur = None
        if "auto_start_enabled" in payload or "auto_schedule_time" in payload:
            ai_cur = get_autostart_info()
            if ai_cur.get("mode") == "unavailable":
                # 查询失败不等于已禁用。仍允许用户保存其他设置。
                for key in ("auto_start_enabled", "auto_schedule_time"):
                    payload.pop(key, None)
                autostart_msg = "计划任务状态暂不可用，保留原自启设置"
        old_auto = bool(cur_settings.get("auto_calibrate_thresholds", True))
        old_bs = round(float(cur_settings.get("scale_bs_pct", 0.65)), 2)
        old_alert_flow = float(cur_settings.get("alert_flow_yi", 150.0))

        # 修复 B4：修改标尺类设置前先检测并发锁，若后台同步或重算正在占用则直接返回 HTTP 409 Conflict，不写入半截设置
        cand_auto = bool(payload["auto_calibrate_thresholds"]) if "auto_calibrate_thresholds" in payload else old_auto
        auto_changed = "auto_calibrate_thresholds" in payload and cand_auto != old_auto
        bs_changed = "scale_bs_pct" in payload and round(float(payload["scale_bs_pct"]), 2) != old_bs
        manual_flow_changed = (
            (not cand_auto)
            and "alert_flow_yi" in payload
            and abs(Decimal(str(payload["alert_flow_yi"])) - Decimal(str(old_alert_flow))) >= Decimal("0.1")
        )
        scale_mutated = auto_changed or bs_changed or manual_flow_changed
        if scale_mutated and sync_service.is_busy():
            raise HTTPException(
                status_code=409,
                detail="当前有同步或标尺重算任务正在运行，请稍后重试修改标尺设置",
            )

        recompute_msg = ""
        if scale_mutated:
            # 原子持锁保存标尺设置并执行历史重算，消除 is_busy() 与 recompute_with_lock() 之间的竞态窗口；
            # 若持锁失败返回 busy，本请求未写入任何配置，严禁用陈旧 cur_settings 回滚覆盖其他并发写入者！
            rec_res = sync_service.recompute_with_lock(settings_patch=payload)
            if rec_res.get("status") == "busy":
                raise HTTPException(
                    status_code=409,
                    detail=rec_res.get("message") or "当前有同步或标尺重算任务正在运行，请稍后重试修改标尺设置",
                )
            if rec_res.get("status") != "ok":
                raise HTTPException(
                    status_code=500,
                    detail="按新标尺重算历史日志失败，请检查运行日志并确认标尺设置",
                )
            recompute_msg = rec_res.get("message", "")
        else:
            # 非标尺修改仅写入未触碰标尺的变更项，避免并发整表单保存时用旧表单里的 scale_bs_pct 覆盖刚提交的新标尺
            non_scale_patch = {
                k: v
                for k, v in payload.items()
                if k not in ("auto_calibrate_thresholds", "scale_bs_pct")
                and (k != "alert_flow_yi" or cand_auto)
            }
            if non_scale_patch:
                db.update_settings(non_scale_patch)

        ai = ai_cur
        if ai_cur is not None and ai_cur.get("mode") != "unavailable":
            target_enabled = bool(
                payload["auto_start_enabled"] if "auto_start_enabled" in payload else ai_cur["enabled"]
            )
            target_time = normalize_schedule_time(
                payload.get("auto_schedule_time") or cur_settings.get("auto_schedule_time"),
                "22:30",
            )
            # 仅在开关状态、巡检时间实际变化或任务仍指向旧安装目录时才重注册计划任务
            need_sched_update = (
                (target_enabled != ai_cur["enabled"])
                or (target_enabled and target_time != ai_cur.get("schedule_time"))
                or (target_enabled and ai_cur.get("matches_current_dir") is False)
            )
            if need_sched_update:
                ok, msg = set_autostart(target_enabled, schedule_time=target_time)
                autostart_msg = msg
                ai = get_autostart_info()
                if not ok:
                    ai_real = ai
                    if ai_real.get("mode") == "unavailable":
                        ai_real = ai_cur
                    revert_sched: dict[str, Any] = {"auto_start_enabled": ai_real["enabled"]}
                    if ai_real.get("schedule_time"):
                        revert_sched["auto_schedule_time"] = ai_real["schedule_time"]
                    elif "auto_schedule_time" in cur_settings:
                        revert_sched["auto_schedule_time"] = cur_settings["auto_schedule_time"]
                    db.update_settings(revert_sched)

        return {
            "status": "ok",
            "settings": settings_view(ai if ai is not None else get_autostart_info()),
            "autostart_message": autostart_msg,
            "recompute_message": recompute_msg,
        }

    @app.post("/api/settings/test-notify")
    def api_test_notify(req: TestNotifyRequest) -> JSONResponse:
        settings = db.get_settings()
        if req.settings_override:
            settings.update(settings_patch(req.settings_override.model_dump(exclude_none=True)))
        ok, msg = send_test_channel(req.channel, settings, port=int(settings.get("server_port", 18688)))
        return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)

    @app.get("/api/notifications")
    def api_notifications() -> dict[str, Any]:
        return {"items": db.get_recent_notifications(limit=30)}

    @app.get("/api/maintenance")
    def api_maintenance(as_of: str | None = Query(default=None)) -> dict[str, Any]:
        now_bj = _resolve_as_of_bj(as_of) if as_of else None
        return sync_service.get_maintenance_status(now=now_bj)

    @app.post("/api/maintenance/complete")
    def api_maintenance_complete(req: MaintenanceCompleteRequest) -> dict[str, Any]:
        try:
            status = sync_service.mark_maintenance_completed(req.cycle_id, note=req.note)
        except ValueError as exc:
            raise HTTPException(400, detail="维护周期编号无效") from exc
        return {"status": "ok", "maintenance": status}

    return app
