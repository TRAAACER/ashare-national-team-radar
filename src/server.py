"""本地 FastAPI 服务端：强类型参数校验、防 CSV 公式注入、安全作业锁与静态资源托管."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.api_dashboard import as_of_cutoff, build_dashboard, compact_log
from src.api_holdings import build_holdings
from src.api_http import MASK, install_http_guards, public_settings, settings_patch
from src.api_export import _csv_safe_text, export_logs
from src.autostart import get_autostart_info, normalize_schedule_time, set_autostart
from src.config import WEB_DIR, get_etf_map, load_watchlist
from src.db import Database
from src.notifier import send_test_channel, validate_webhook_url
from src.sidecar_evidence import (
    BEIJING_TZ,
    get_sidecar_code_hash,
    get_sidecar_code_manifest,
)
from src.sync_service import SyncService
from src.api_freeze import _apply_live_freeze_clock, _index_official_frozen_ledger, _parse_iso_bj, gate_logs, seen_by


def _resolve_as_of_bj(as_of: Any) -> datetime:
    """统一解析可选 as_of 北京时间参数（兼容直接函数调用与 FastAPI Query 注入）."""
    if isinstance(as_of, str) and as_of.strip():
        dt = _parse_iso_bj(as_of)
        if dt is None:
            raise HTTPException(status_code=400, detail="as_of 时间格式无效，请使用 ISO 8601（如 2026-12-15T16:00:00+08:00）")
        return dt
    return datetime.now(BEIJING_TZ)


def _normalize_optional_date(raw: str | None) -> tuple[str | None, bool]:
    """将可选日期入参规范化为 YYYY-MM-DD；空值或纯空白返回 (None, False)，非法格式返回 (None, True)."""
    s = (raw or "").strip()
    if not s:
        return None, False
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None, True
    return f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}", False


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
        if not re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", s):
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
    app = FastAPI(title="国家队动向监控 (GJDJK)", version="4.6.2")

    install_http_guards(app)

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(str(WEB_DIR / "index.html"))

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        st = sync_service.get_status()
        ai = get_autostart_info()
        st["app_id"] = "GJDJK"
        st["engine_revision"] = "v4.6.1"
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
        benchmark: str = Query(default="000300"),
        flow_scope: str = Query(default="ALL"),
        as_of: str | None = Query(default=None),
    ) -> dict[str, Any]:
        td_norm, invalid = _normalize_optional_date(trade_date)
        now_bj = _resolve_as_of_bj(as_of)
        return build_dashboard(
            db, sync_service, load_watchlist(), days, benchmark, flow_scope, td_norm, invalid,
            now_bj, as_of_cutoff(as_of, now_bj),
        )

    @app.get("/api/logs")
    def api_logs(
        verdict: str = Query(default="ALL"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        keyword: str | None = Query(default=None, max_length=4096),
        only_with_note: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=1500),
        compact: bool = Query(default=False),
        offset: int = Query(default=0, ge=0, le=2**63 - 1),
        as_of: str | None = Query(default=None),
    ) -> dict[str, Any]:
        start_norm, start_invalid = _normalize_optional_date(start_date)
        end_norm, end_invalid = _normalize_optional_date(end_date)
        now_bj = _resolve_as_of_bj(as_of)
        if isinstance(as_of, str) and as_of.strip():
            day = as_of_cutoff(as_of, now_bj)
            end_norm = min(end_norm or day, day)
        if start_invalid or end_invalid or (start_norm and end_norm and start_norm > end_norm):
            return {
                "total": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
                "items": [],
            }
        total = db.count_daily_logs(
            verdict_filter=verdict,
            start_date=start_norm,
            end_date=end_norm,
            keyword=keyword or None,
            only_with_note=only_with_note,
        )
        items = db.get_daily_logs(
            limit=limit,
            offset=offset,
            verdict_filter=verdict,
            start_date=start_norm,
            end_date=end_norm,
            keyword=keyword or None,
            only_with_note=only_with_note,
        )
        if compact is True:
            items = [compact_log(row) for row in items]
        gated_items = gate_logs(db, items, now_bj, cards=compact is True)
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(gated_items)) < total,
            "items": gated_items,
        }

    @app.get("/api/logs/export")
    def api_export_logs(
        fmt: str = Query(default="markdown"),
        verdict: str = Query(default="ALL"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        keyword: str | None = Query(default=None, max_length=4096),
        only_with_note: bool = Query(default=False),
        as_of: str | None = Query(default=None),
    ) -> Response:
        start_norm, start_invalid = _normalize_optional_date(start_date)
        end_norm, end_invalid = _normalize_optional_date(end_date)
        now_bj = _resolve_as_of_bj(as_of)
        if isinstance(as_of, str) and as_of.strip():
            day = as_of_cutoff(as_of, now_bj)
            end_norm = min(end_norm or day, day)
        if start_invalid or end_invalid or (start_norm and end_norm and start_norm > end_norm):
            items: list[dict[str, Any]] = []
        else:
            items = db.get_daily_logs(
                limit=2000,
                verdict_filter=verdict,
                start_date=start_norm,
                end_date=end_norm,
                keyword=keyword or None,
                only_with_note=only_with_note,
            )
        return export_logs(fmt, items)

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
        log = None if cutoff and td_norm > cutoff else db.get_daily_log(td_norm)
        if not log:
            raise HTTPException(status_code=404, detail=f"未找到 {td_norm} 的日志")
        log_copy = gate_logs(db, [log], now_bj)[0]
        etfs = db.get_etf_daily_by_date(td_norm)
        if cutoff:
            etfs = [r for r in etfs if seen_by(r, now_bj)]
        inv_by_code = db.get_inventory_by_date(td_norm)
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
        if not db.get_daily_log(td_norm):
            raise HTTPException(status_code=404, detail=f"未找到 {td_norm} 的日志")
        updated = db.update_user_note(td_norm, req.user_note.strip(), req.user_tags.strip())
        if not updated:
            raise HTTPException(status_code=404, detail=f"未找到 {td_norm} 的日志")
        return {"status": "ok", "log": gate_logs(db, [updated], _resolve_as_of_bj(None))[0]}

    @app.get("/api/holdings")
    def api_holdings(as_of: str | None = Query(default=None)) -> dict[str, Any]:
        now_bj = _resolve_as_of_bj(as_of)
        return build_holdings(db, load_watchlist(), get_etf_map(), now_bj, as_of_cutoff(as_of, now_bj))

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
        mod_val = module_name.strip() if isinstance(module_name, str) and module_name.strip() else None
        kind_val = record_kind.strip() if isinstance(record_kind, str) and record_kind.strip() else None
        start_norm, start_invalid = _normalize_optional_date(start_date if isinstance(start_date, str) else None)
        end_norm, end_invalid = _normalize_optional_date(end_date if isinstance(end_date, str) else None)
        invalid = start_invalid or end_invalid or (start_norm and end_norm and start_norm > end_norm)
        max_items = limit if isinstance(limit, int) else 200
        baseline = db.get_pre_cutover_baseline()
        if isinstance(as_of, str) and as_of.strip():
            # 先截断到实际入账时刻，再过滤和限量。计数与最近修订也必须使用同一时钟。
            now = _resolve_as_of_bj(as_of)

            def visible(value: Any) -> bool:
                stamp = _parse_iso_bj(value)
                return stamp is not None and stamp <= now

            entries = [r for r in db.get_shadow_ledger_entries(limit=None) if visible(r.get("recorded_at"))]
            summary = {
                "total": len(entries),
                "counts_by_kind": dict(Counter(r["record_kind"] for r in entries)),
                "counts_by_module": dict(Counter(r["module_name"] for r in entries)),
            }
            items = [] if invalid else [
                r for r in entries
                if (not mod_val or mod_val == r["module_name"])
                and (not kind_val or kind_val == r["record_kind"])
                and (not start_norm or start_norm <= r["trade_date"])
                and (not end_norm or r["trade_date"] <= end_norm)
            ][:max_items]
            revisions = [r for r in db.get_input_revision_logs(limit=-1) if visible(r.get("observed_at"))]
            revision_count = len(revisions)
            if baseline and not visible(baseline.get("registered_at")):
                baseline = None
        else:
            items = [] if invalid else db.get_shadow_ledger_entries(
                module_name=mod_val, record_kind=kind_val, start_date=start_norm,
                end_date=end_norm, limit=max_items,
            )
            summary = db.get_shadow_ledger_summary()
            revisions = db.get_input_revision_logs(limit=20)
            revision_count = db.count_input_revision_logs()
        return {
            "total": len(items),
            "ledger_total": summary["total"],
            "counts_by_kind": summary["counts_by_kind"],
            "counts_by_module": summary["counts_by_module"],
            "provenance_cutover_date": db.get_provenance_cutover_date(),
            "baseline_snapshot": baseline,
            "code_hash": get_sidecar_code_hash(),
            "code_manifest": get_sidecar_code_manifest(),
            "revision_log_count": revision_count,
            "recent_revisions": revisions[:20],
            "items": items,
        }

    @app.get("/api/announcements")
    def api_announcements(limit: int = Query(default=80, ge=1, le=200)) -> dict[str, Any]:
        items = db.get_announcements(limit=limit)
        return {"total": len(items), "items": items}

    @app.get("/api/settings")
    def api_get_settings() -> dict[str, Any]:
        s = db.get_settings()
        ai = get_autostart_info()
        s["auto_start_enabled"] = ai["enabled"]
        s["auto_schedule_time"] = ai["schedule_time"] if ai["enabled"] else normalize_schedule_time(s.get("auto_schedule_time"), "22:30")
        s["autostart_info"] = ai
        s["current_scale"] = sync_service.analyzer.get_current_scale()
        return public_settings(s)

    @app.put("/api/settings")
    def api_put_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
        payload = settings_patch(req.model_dump(exclude_none=True))
        autostart_msg = ""
        cur_settings = db.get_settings()
        old_auto = bool(cur_settings.get("auto_calibrate_thresholds", True))
        old_bs = round(float(cur_settings.get("scale_bs_pct", 0.65)), 2)
        old_alert_flow = float(cur_settings.get("alert_flow_yi", 150.0))

        # 修复 B4：修改标尺类设置前先检测并发锁，若后台同步或重算正在占用则直接返回 HTTP 409 Conflict，不写入半截设置
        cand_auto = bool(payload["auto_calibrate_thresholds"]) if "auto_calibrate_thresholds" in payload else old_auto
        auto_changed = "auto_calibrate_thresholds" in payload and cand_auto != old_auto
        bs_changed = "scale_bs_pct" in payload and abs(round(float(payload["scale_bs_pct"]), 2) - old_bs) >= 0.01
        manual_flow_changed = (
            (not cand_auto)
            and "alert_flow_yi" in payload
            and abs(float(payload["alert_flow_yi"]) - old_alert_flow) >= 0.1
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
                    detail=rec_res.get("message") or "按新标尺重算历史日志失败，标尺设置已回滚",
                )
            saved = rec_res.get("settings") or db.get_settings()
            recompute_msg = rec_res.get("message", "")
        else:
            # 非标尺修改仅写入未触碰标尺的变更项，避免并发整表单保存时用旧表单里的 scale_bs_pct 覆盖刚提交的新标尺
            non_scale_patch = {
                k: v
                for k, v in payload.items()
                if k not in ("auto_calibrate_thresholds", "scale_bs_pct")
                and (k != "alert_flow_yi" or cand_auto)
            }
            saved = db.update_settings(non_scale_patch) if non_scale_patch else db.get_settings()

        if "auto_start_enabled" in payload or "auto_schedule_time" in payload:
            ai_cur = get_autostart_info()
            target_enabled = bool(
                payload["auto_start_enabled"] if "auto_start_enabled" in payload else ai_cur["enabled"]
            )
            target_time = normalize_schedule_time(
                payload.get("auto_schedule_time") or cur_settings.get("auto_schedule_time"),
                "22:30",
            )
            # 仅在开关状态或巡检时间实际变化时才调用 schtasks，避免保存标尺/Webhook 时反复拉起系统计划任务命令
            need_sched_update = (target_enabled != ai_cur["enabled"]) or (
                target_enabled and target_time != ai_cur.get("schedule_time")
            )
            if need_sched_update:
                ok, msg = set_autostart(target_enabled, schedule_time=target_time)
                autostart_msg = msg
                if not ok:
                    ai_real = get_autostart_info()
                    revert_sched: dict[str, Any] = {"auto_start_enabled": ai_real["enabled"]}
                    if ai_real.get("schedule_time"):
                        revert_sched["auto_schedule_time"] = ai_real["schedule_time"]
                    elif "auto_schedule_time" in cur_settings:
                        revert_sched["auto_schedule_time"] = cur_settings["auto_schedule_time"]
                    saved = db.update_settings(revert_sched)

        ai = get_autostart_info()
        saved["auto_start_enabled"] = ai["enabled"]
        saved["auto_schedule_time"] = ai["schedule_time"] if ai["enabled"] else normalize_schedule_time(saved.get("auto_schedule_time"), "22:30")
        saved["autostart_info"] = ai
        saved["current_scale"] = sync_service.analyzer.get_current_scale()
        return {
            "status": "ok",
            "settings": public_settings(saved),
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
