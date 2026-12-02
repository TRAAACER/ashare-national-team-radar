"""本地 FastAPI 服务端：强类型参数校验、防 CSV 公式注入、安全作业锁与静态资源托管."""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.autostart import get_autostart_info, normalize_schedule_time, set_autostart
from src.config import WEB_DIR, load_watchlist
from src.db import Database
from src.notifier import send_test_channel, validate_webhook_url
from src.sync_service import SyncService


def _csv_safe_text(val: Any) -> str:
    """对 CSV 文本列中和 Excel 公式注入起始符（不触碰真实数值列，避免破坏负数金额）."""
    if val is None:
        return ""
    s = str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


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
    user_note: str = ""
    user_tags: str = ""


class SettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    notify_win_toast: bool | None = None
    notify_daily_summary: bool | None = None
    notify_wave_daily_repeat: bool | None = None
    notify_announcements: bool | None = None
    notify_health_alerts: bool | None = None
    feishu_enabled: bool | None = None
    feishu_webhook: str | None = None
    feishu_secret: str | None = None
    wecom_enabled: bool | None = None
    wecom_webhook: str | None = None
    personal_wechat_enabled: bool | None = None
    personal_wechat_provider: Literal["serverchan", "pushplus"] | None = None
    personal_wechat_key: str | None = None
    custom_webhook_enabled: bool | None = None
    custom_webhook_url: str | None = None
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
        if not s:
            return ""
        ok, err = validate_webhook_url(s)
        if not ok:
            raise ValueError(err)
        return s


class TestNotifyRequest(BaseModel):
    channel: Literal["win_toast", "feishu", "wecom", "personal_wechat", "custom_webhook"]
    settings_override: SettingsUpdateRequest | None = None


def create_app(db: Database, sync_service: SyncService) -> FastAPI:
    app = FastAPI(title="国家队动向监控 (GJDJK)", version="4.5.0")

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
        st["engine_revision"] = "v4.5.0"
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
    ) -> dict[str, Any]:
        cfg = load_watchlist()
        benchmarks_all = cfg.get("benchmarks", [])
        benchmarks_meta = [b for b in benchmarks_all if b.get("dashboard_visible", True)]
        bm_meta_map = {b["code"]: b for b in benchmarks_meta}
        if benchmark not in bm_meta_map:
            benchmark = "000300"
        bm_info = bm_meta_map[benchmark]
        etfs_cfg = cfg.get("etfs", [])
        core_pool_count = sum(1 for e in etfs_cfg if e.get("huijin_core"))

        sel_group_id = bm_info.get("group")
        effective_scope = "ALL" if (flow_scope != "GROUP" or not sel_group_id or sel_group_id == "SOE") else "GROUP"

        td_norm, trade_date_invalid = _normalize_optional_date(trade_date)
        if trade_date_invalid:
            latest = None
        elif td_norm:
            latest = db.get_daily_log(td_norm)
        else:
            latest = db.get_latest_daily_log()
        as_of_date = latest["trade_date"] if latest else None
        cutoff_date: str | None = as_of_date or td_norm

        all_logs = db.get_daily_logs(limit=1500)
        chronological_full = list(reversed(all_logs))
        # 修复 B8 / GAP-09：查询历史 trade_date 时，即使该日期无日志（非交易日或早于全库），仍严格截断至 cutoff_date（格式非法则返回空切片）
        if trade_date_invalid:
            chronological = []
        elif cutoff_date:
            chronological = [x for x in chronological_full if x["trade_date"] <= cutoff_date]
        else:
            chronological = chronological_full
        trend_slice = chronological[-days:] if len(chronological) > days else chronological

        sel_bm_rows = {r["trade_date"]: r for r in db.get_all_benchmarks(benchmark, limit=None)}

        cum_flow = 0.0
        cum_nt_mid = 0.0
        missing_flow_days = 0
        trend: list[dict[str, Any]] = []
        for lg in trend_slice:
            d = lg["trade_date"]
            if effective_scope == "GROUP":
                g_match = next((g for g in (lg.get("group_flows") or []) if g.get("group_id") == sel_group_id), None)
                bar_flow = g_match.get("net_flow_yi") if g_match else None
                bar_nt_low = g_match.get("nt_est_low_yi") if g_match else None
                bar_nt_mid = g_match.get("nt_est_mid_yi") if g_match else None
                bar_nt_high = g_match.get("nt_est_high_yi") if g_match else None
            else:
                bar_flow = lg.get("total_net_flow_yi")
                bar_nt_low = lg.get("nt_est_low_yi")
                bar_nt_mid = lg.get("nt_est_mid_yi")
                bar_nt_high = lg.get("nt_est_high_yi")

            if bar_flow is None:
                missing_flow_days += 1
            else:
                cum_flow = round(cum_flow + bar_flow, 2)
            if bar_nt_mid is not None:
                cum_nt_mid = round(cum_nt_mid + bar_nt_mid, 2)

            bm_r = sel_bm_rows.get(d) or {}
            lg_meta = lg.get("meta") or {}
            trend.append(
                {
                    "trade_date": d,
                    "data_stage": lg["data_stage"],
                    "total_net_flow_yi": bar_flow,
                    "nt_est_low_yi": bar_nt_low,
                    "nt_est_mid_yi": bar_nt_mid,
                    "nt_est_high_yi": bar_nt_high,
                    "cum_flow_yi": cum_flow,
                    "cum_nt_mid_yi": cum_nt_mid,
                    "benchmark_close": bm_r.get("close"),
                    "benchmark_pct": bm_r.get("pct_chg"),
                    "hs300_close": lg.get("hs300_close"),
                    "hs300_pct": lg.get("hs300_pct"),
                    "sh_index_close": lg.get("sh_index_close"),
                    "sh_index_pct": lg.get("sh_index_pct"),
                    "verdict_code": lg.get("verdict_code"),
                    "verdict_label": lg.get("verdict_label"),
                    "nt_confidence": lg.get("nt_confidence"),
                    "evidence_tier": lg_meta.get("evidence_tier"),
                    "wave_regime_code": (lg_meta.get("wave_regime") or {}).get("regime_code"),
                }
            )

        def _window_sum(n: int) -> dict[str, Any]:
            sub = [x for x in chronological[-n:] if x.get("total_net_flow_yi") is not None]
            return {
                "days": len(sub),
                "as_of_date": as_of_date,
                "net_flow_yi": round(sum(x["total_net_flow_yi"] for x in sub), 1),
                "nt_mid_yi": round(sum((x.get("nt_est_mid_yi") or 0.0) for x in sub), 1),
                "buy_days": sum(1 for x in sub if x.get("verdict_code") in ("STRONG_BUY", "MODERATE_BUY")),
                "sell_days": sum(1 for x in sub if x.get("verdict_code") in ("STRONG_SELL", "MODERATE_SELL")),
                "rotation_days": sum(
                    1 for x in sub if x.get("verdict_code") == "ROTATION" or bool((x.get("rotation_desc") or "").strip())
                ),
                "conflict_days": sum(1 for x in sub if x.get("verdict_code") in ("CONFLICT", "UNCERTAIN")),
                "pullback_days": sum(1 for x in sub if x.get("verdict_code") == "WAVE_PULLBACK"),
                "candidate_days": sum(1 for x in sub if x.get("verdict_code") == "ANOMALY_NEW_CHANNEL"),
            }

        etf_details = db.get_etf_daily_by_date(latest["trade_date"]) if latest else []
        if latest and etf_details:
            inv_by_code = db.get_inventory_by_date(latest["trade_date"])
            for r in etf_details:
                iv = inv_by_code.get(r["code"])
                if iv:
                    r["h_est_yi"] = iv.get("h_est_yi")
                    r["h_low_yi"] = iv.get("h_low_yi")
                    r["h_high_yi"] = iv.get("h_high_yi")
                    r["nt_dF_yi"] = iv.get("nt_dF_yi")
                    r["nt_dF_low_yi"] = iv.get("nt_dF_low_yi")
                    r["nt_dF_high_yi"] = iv.get("nt_dF_high_yi")
                    r["anchor_status"] = iv.get("anchor_status")
                    r["ctl_residual_pct"] = iv.get("ctl_residual_pct")

        available_dates = [x["trade_date"] for x in all_logs]
        latest_benchmarks = db.get_benchmarks_by_date(latest["trade_date"]) if latest else {}

        # 池外宽基异动雷达（仅观察，不计入国家队估算金额；严格截断至 cutoff_date）
        radar_raw = (
            []
            if trade_date_invalid
            else db.get_aux_events("OUT_OF_POOL_RADAR", until_date=cutoff_date, limit=30)
        )
        radar_items: list[dict[str, Any]] = []
        radar_date: str | None = None
        if radar_raw:
            radar_date = radar_raw[0].get("event_date") or radar_raw[0].get("published_at")
            for ev in radar_raw:
                ev_d = ev.get("event_date") or ev.get("published_at")
                if ev_d != radar_date:
                    continue
                p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                d_sh_yi = p.get("share_delta_yi") if p.get("share_delta_yi") is not None else p.get("delta_shares_yi")
                rel_p = p.get("rel_change_pct") if p.get("rel_change_pct") is not None else p.get("rel_pct")
                radar_items.append(
                    {
                        "trade_date": radar_date,
                        "code": ev.get("code"),
                        "name": p.get("name") or ev.get("code"),
                        "exchange": p.get("exchange") or ev.get("source") or "",
                        "delta_shares_yi": d_sh_yi,
                        "total_shares_yi": p.get("total_shares_yi"),
                        "rel_pct": rel_p,
                        "title": ev.get("title") or "",
                    }
                )
        active_official_events = ((latest or {}).get("meta") or {}).get("official_events_active") or []

        return {
            "latest": latest,
            "as_of_date": as_of_date,
            "latest_benchmarks": latest_benchmarks,
            "etf_details": etf_details,
            "trend": trend,
            "missing_flow_days": missing_flow_days,
            "benchmark_selected": bm_info,
            "benchmarks_meta": benchmarks_meta,
            "flow_scope": effective_scope,
            "available_dates": available_dates[:1500],
            "window_stats": {
                "d5": _window_sum(5),
                "d20": _window_sum(20),
                "d60": _window_sum(60),
                "d250": _window_sum(250),
                "d1250": _window_sum(1250),
            },
            "groups_meta": cfg.get("groups", []),
            "etf_total_count": len(etfs_cfg),
            "core_pool_count": core_pool_count,
            "out_of_pool_radar": {"trade_date": radar_date, "items": radar_items},
            "active_official_events": active_official_events,
            "recent_announcements": (
                []
                if trade_date_invalid
                else db.get_announcements(limit=5, until_date=cutoff_date)
            ),
            "sync_status": sync_service.get_status(),
        }

    @app.get("/api/logs")
    def api_logs(
        verdict: str = Query(default="ALL"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        keyword: str | None = Query(default=None),
        only_with_note: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=1500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        start_norm, start_invalid = _normalize_optional_date(start_date)
        end_norm, end_invalid = _normalize_optional_date(end_date)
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
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(items)) < total,
            "items": items,
        }

    @app.get("/api/logs/export")
    def api_export_logs(
        fmt: str = Query(default="markdown"),
        verdict: str = Query(default="ALL"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        keyword: str | None = Query(default=None),
        only_with_note: bool = Query(default=False),
    ) -> Response:
        start_norm, start_invalid = _normalize_optional_date(start_date)
        end_norm, end_invalid = _normalize_optional_date(end_date)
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
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                [
                    "交易日期",
                    "数据核实状态",
                    "上证涨跌(%)",
                    "沪深300涨跌(%)",
                    "最终方向定性",
                    "当前波段状态",
                    "近5日累计(亿)",
                    "近10日累计(亿)",
                    "中期趋势阶段",
                    "1日独立急报",
                    "证据等级",
                    "原始账面口径",
                    "信号强度",
                    "全池净申赎(亿元)",
                    "疑似国家队估算中心(亿)",
                    "疑似国家队估算下限(亿)",
                    "疑似国家队估算上限(亿)",
                    "跨宽基调仓路径",
                    "自动复盘摘要",
                    "个人复盘标签",
                    "个人复盘备注",
                ]
            )
            ev_tier_fallback = {
                "OFFICIAL_CONFIRMED": "已官宣确认",
                "HIGH_EVIDENCE_CORE": "高证据核心",
                "NEW_CHANNEL_CANDIDATE": "新通道候选",
                "ANCHOR_AGED": "锚老化降级",
                "CONFLICT": "证据冲突",
                "INSUFFICIENT_EVIDENCE": "证据不足",
                "NO_SIGNAL": "平静无信号",
            }
            for it in items:
                it_meta = it.get("meta") if isinstance(it.get("meta"), dict) else {}
                raw_ev_tier = str(it_meta.get("evidence_tier") or "")
                ev_lbl = (it_meta.get("evidence_badge") or {}).get("label") or ev_tier_fallback.get(raw_ev_tier, raw_ev_tier)
                wr_obj = it_meta.get("wave_regime") if isinstance(it_meta.get("wave_regime"), dict) else {}
                wr_lbl = wr_obj.get("regime_label") or ""
                tp_lbl = wr_obj.get("trend_phase_label") or it_meta.get("trend_phase_label") or ""
                de_obj = it_meta.get("daily_event") if isinstance(it_meta.get("daily_event"), dict) else (wr_obj.get("daily_event") or {})
                de_lbl = (de_obj.get("label") or "") if de_obj.get("active") else ""
                acc_v = it_meta.get("accounting_verdict") or it.get("verdict_code") or ""
                writer.writerow(
                    [
                        it["trade_date"],
                        it["data_stage"],
                        it.get("sh_index_pct", ""),
                        it.get("hs300_pct", ""),
                        _csv_safe_text(it.get("verdict_label", "")),
                        _csv_safe_text(wr_lbl),
                        wr_obj.get("cum5_yi", ""),
                        wr_obj.get("cum10_yi", ""),
                        _csv_safe_text(tp_lbl),
                        _csv_safe_text(de_lbl),
                        _csv_safe_text(ev_lbl),
                        _csv_safe_text(acc_v),
                        it.get("nt_confidence", ""),
                        it.get("total_net_flow_yi", ""),
                        it.get("nt_est_mid_yi", ""),
                        it.get("nt_est_low_yi", ""),
                        it.get("nt_est_high_yi", ""),
                        _csv_safe_text(it.get("rotation_desc", "")),
                        _csv_safe_text(it.get("auto_summary", "")),
                        _csv_safe_text(it.get("user_tags", "")),
                        _csv_safe_text(it.get("user_note", "")),
                    ]
                )
            content = ("\ufeff" + buf.getvalue()).encode("utf-8")
            return Response(
                content=content,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="gjdjk_daily_logs.csv"'},
            )

        # Markdown 复盘档案导出
        lines = [
            "# A股国家队动向每日监控日志 (v4.5.0)",
            "",
            f"> 导出条数：{len(items)} 条",
            "",
        ]
        stage_label_map = {
            "VERIFIED": "份额已核实",
            "SHARES_PARTIAL": "部分份额待补全",
            "MARKET_PRELIM": "盘面初判",
        }
        ev_tier_fallback_md = {
            "OFFICIAL_CONFIRMED": "已官宣确认",
            "HIGH_EVIDENCE_CORE": "高证据核心",
            "NEW_CHANNEL_CANDIDATE": "新通道候选",
            "ANCHOR_AGED": "锚老化降级",
            "CONFLICT": "证据冲突",
            "INSUFFICIENT_EVIDENCE": "证据不足",
            "NO_SIGNAL": "平静无信号",
        }
        for it in items:
            it_meta = it.get("meta") if isinstance(it.get("meta"), dict) else {}
            raw_ev_tier = str(it_meta.get("evidence_tier") or "")
            ev_lbl = (it_meta.get("evidence_badge") or {}).get("label") or ev_tier_fallback_md.get(raw_ev_tier, raw_ev_tier)
            ev_tag = f" ｜ **证据等级**：{ev_lbl}" if ev_lbl else ""
            wr_obj = it_meta.get("wave_regime") if isinstance(it_meta.get("wave_regime"), dict) else {}
            wr_lbl = wr_obj.get("regime_label") or ""
            wr_tag = f" ｜ **波段**：{wr_lbl}" if wr_lbl else ""
            tp_lbl = wr_obj.get("trend_phase_label") or it_meta.get("trend_phase_label") or ""
            c5_val = wr_obj.get("cum5_yi")
            c10_val = wr_obj.get("cum10_yi")
            tri_tag = (
                f" ｜ **5日/10日**：{c5_val:+.1f}亿 / {c10_val:+.1f}亿"
                + (f"（{tp_lbl}）" if tp_lbl else "")
                if (c5_val is not None and c10_val is not None)
                else ""
            )
            nf = f"{it['total_net_flow_yi']:+.1f} 亿" if it.get("total_net_flow_yi") is not None else "待披露"
            nt_rng = (
                f"{it['nt_est_mid_yi']:+.1f} 亿（区间 {it['nt_est_low_yi']:+.1f} ~ {it['nt_est_high_yi']:+.1f}）"
                if (
                    it.get("nt_est_mid_yi") is not None
                    and it.get("nt_est_low_yi") is not None
                    and it.get("nt_est_high_yi") is not None
                )
                else "待披露"
            )
            hs_pct = f"{it['hs300_pct']:+.2f}%" if it.get("hs300_pct") is not None else "-"
            stage_lbl = stage_label_map.get(str(it.get("data_stage") or ""), str(it.get("data_stage") or ""))
            verdict_lbl = it.get("verdict_label") or ""
            raw_conf = it.get("nt_confidence")
            try:
                conf_val = float(raw_conf) if raw_conf is not None else 0.0
            except (TypeError, ValueError):
                conf_val = 0.0
            auto_sum = it.get("auto_summary") or ""
            user_tags = it.get("user_tags") or ""
            user_note = it.get("user_note") or ""
            lines.append(f"## {it['trade_date']} · {verdict_lbl}（信号强度 {conf_val:.0f}）")
            lines.append(f"- **状态**：{stage_lbl}{wr_tag}{tri_tag}{ev_tag} ｜ **沪深300**：{hs_pct} ｜ **全池净申赎**：{nf} ｜ **国家队估算**：{nt_rng}")
            if it.get("rotation_desc"):
                lines.append(f"- **调仓路径**：{it['rotation_desc']}")
            lines.append(f"- **自动摘要**：{auto_sum}")
            if user_tags or user_note:
                lines.append(f"- **个人批注**：{('[' + user_tags + '] ') if user_tags else ''}{user_note}")
            lines.append("")
        md_bytes = "\n".join(lines).encode("utf-8")
        return Response(
            content=md_bytes,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="gjdjk_daily_logs.md"'},
        )

    @app.get("/api/logs/{trade_date}")
    def api_log_detail(trade_date: str) -> dict[str, Any]:
        td_norm, td_invalid = _normalize_optional_date(trade_date)
        if td_invalid or not td_norm:
            raise HTTPException(status_code=404, detail="Not found")
        log = db.get_daily_log(td_norm)
        if not log:
            raise HTTPException(status_code=404, detail=f"未找到 {td_norm} 的日志")
        etfs = db.get_etf_daily_by_date(td_norm)
        inv_by_code = db.get_inventory_by_date(td_norm)
        for r in etfs:
            iv = inv_by_code.get(r["code"])
            if iv:
                r["h_est_yi"] = iv.get("h_est_yi")
                r["h_low_yi"] = iv.get("h_low_yi")
                r["h_high_yi"] = iv.get("h_high_yi")
                r["nt_dF_yi"] = iv.get("nt_dF_yi")
                r["anchor_status"] = iv.get("anchor_status")
        return {"log": log, "etf_details": etfs}

    @app.put("/api/logs/{trade_date}/note")
    def api_update_note(trade_date: str, req: NoteUpdateRequest) -> dict[str, Any]:
        td_norm, td_invalid = _normalize_optional_date(trade_date)
        if td_invalid or not td_norm:
            raise HTTPException(status_code=404, detail="Not found")
        updated = db.update_user_note(td_norm, req.user_note.strip(), req.user_tags.strip())
        if not updated:
            raise HTTPException(status_code=404, detail=f"未找到 {td_norm} 的日志")
        return {"status": "ok", "log": updated}

    @app.get("/api/holdings")
    def api_holdings() -> dict[str, Any]:
        cfg = load_watchlist()
        etfs_cfg = cfg.get("etfs", [])
        etf_cfg_map = {e["code"]: e for e in etfs_cfg}

        latest_log = db.get_latest_daily_log()
        latest_etf_rows = db.get_etf_daily_by_date(latest_log["trade_date"]) if latest_log else []
        latest_px_map: dict[str, float] = {}
        latest_sh_map: dict[str, float] = {}
        for r in latest_etf_rows:
            px = r.get("nav") or r.get("close")
            if px and float(px) > 0:
                latest_px_map[r["code"]] = float(px)
            if r.get("total_shares") and float(r["total_shares"]) > 0:
                latest_sh_map[r["code"]] = float(r["total_shares"]) / 1e8

        raw_latest = db.get_latest_holdings_raw()
        raw_all = db.get_all_holdings_raw()
        struct_latest = db.get_latest_holder_structure()
        inv_latest = db.get_latest_inventory_by_code()

        # 兼容旧库未迁移时回退读取 etf_holdings
        if not raw_latest:
            legacy_latest = db.get_latest_holdings()
            raw_latest = [
                {
                    "code": r["code"],
                    "etf_name": r.get("etf_name", r["code"]),
                    "report_date": r["report_date"],
                    "holder_rank": idx + 1,
                    "holder_name": r["holder_name"],
                    "holder_type": "",
                    "hold_shares": r.get("hold_shares"),
                    "hold_ratio": r.get("hold_ratio"),
                    "entity_tier": "A_HUIJIN" if ("汇金" in (r.get("entity_label") or "")) else ("B_POLICY" if r.get("entity_label") else ""),
                    "entity_label": r.get("entity_label") or "",
                    "published_at": r.get("published_at") or "",
                    "fetched_at": r.get("updated_at") or "",
                }
                for idx, r in enumerate(legacy_latest)
            ]
            raw_all = raw_latest

        all_periods = sorted({r["report_date"] for r in raw_all}, reverse=True)
        report_dates = sorted({r["report_date"] for r in raw_latest}, reverse=True)
        fetched_dates = sorted({r.get("fetched_at") or "" for r in raw_latest if r.get("fetched_at")}, reverse=True)
        latest_rd = report_dates[0] if report_dates else None
        struct_rds = sorted({s["report_date"] for s in struct_latest.values()}, reverse=True)
        latest_struct_rd = struct_rds[0] if struct_rds else None

        # 双时钟：独立追踪实名 Top-10 锚龄与 cyrjg 结构锚龄（绝不混用单一时钟掩盖实名过期）
        def _calc_age_days(rd_str: str | None) -> int | None:
            if not rd_str:
                return None
            try:
                return max(0, (datetime.now() - datetime.strptime(rd_str, "%Y-%m-%d")).days)
            except Exception:
                return None

        named_anchor_age_days = _calc_age_days(latest_rd)
        struct_anchor_age_days = _calc_age_days(latest_struct_rd)
        anchor_age_days = named_anchor_age_days if named_anchor_age_days is not None else struct_anchor_age_days

        gross_flows_latest = db.get_latest_gross_flows_by_code()
        feeder_quarterly = db.get_aux_events("FEEDER_QUARTERLY", limit=500)
        cand_precise_label = "北京诚旸投资（诚通旗下平台·私募产品资金权属待核）"

        def _norm_cand_label(lbl: str | None) -> str:
            s = str(lbl or "").strip()
            if not s or s == "北京诚旸投资(观察)":
                return cand_precise_label
            return s

        tier_labels = {
            "A_HUIJIN": "汇金主力",
            "B_POLICY": "政策国家队",
            "B_CANDIDATE": "观察候选 · 北京诚旸",
            "C_LONGTERM": "社保/养老长线",
        }

        by_entity: dict[str, dict[str, Any]] = {}
        by_etf: dict[str, dict[str, Any]] = {}
        candidate_holders: list[dict[str, Any]] = []
        longterm_holders: list[dict[str, Any]] = []
        tier_val_sum: dict[str, float] = {"A_HUIJIN": 0.0, "B_POLICY": 0.0, "B_CANDIDATE": 0.0, "C_LONGTERM": 0.0}
        total_est_yi = 0.0

        # 按 ETF 整理最新一期全量前十大行
        raw_by_code: dict[str, list[dict[str, Any]]] = {}
        for r in raw_latest:
            raw_by_code.setdefault(r["code"], []).append(r)

        for r in raw_latest:
            tier = str(r.get("entity_tier") or "")
            if not tier:
                continue
            code = r["code"]
            sh = float(r["hold_shares"]) if r.get("hold_shares") is not None else 0.0
            px = latest_px_map.get(code, 0.0)
            est_val = round(sh * px / 1e8, 2) if (sh > 0 and px > 0) else 0.0
            item_out = {
                **r,
                "est_value_yi": est_val,
                "entity_category": tier_labels.get(tier, tier),
            }
            if tier in tier_val_sum:
                tier_val_sum[tier] = round(tier_val_sum[tier] + est_val, 2)

            if tier == "B_CANDIDATE":
                item_out["entity_label"] = _norm_cand_label(item_out.get("entity_label"))
                candidate_holders.append(item_out)
                continue
            if tier == "C_LONGTERM":
                longterm_holders.append(item_out)
                continue

            # 仅 Tier A + Tier B 计入主估算国家队实名汇总
            total_est_yi += est_val
            el = r.get("entity_label") or tier_labels.get(tier, tier)
            ent = by_entity.setdefault(
                el,
                {
                    "entity_label": el,
                    "entity_tier": tier,
                    "entity_category": tier_labels.get(tier, ""),
                    "etf_count": 0,
                    "est_value_yi": 0.0,
                },
            )
            ent["etf_count"] += 1
            ent["est_value_yi"] = round(ent["est_value_yi"] + est_val, 2)

            ef = by_etf.setdefault(
                code,
                {
                    "code": code,
                    "etf_name": r.get("etf_name") or etf_cfg_map.get(code, {}).get("name", code),
                    "report_date": r["report_date"],
                    "nt_ratio_sum": 0.0,
                    "nt_value_yi": 0.0,
                    "holders": [],
                },
            )
            ef["nt_ratio_sum"] = round(ef["nt_ratio_sum"] + float(r.get("hold_ratio") or 0.0), 2)
            ef["nt_value_yi"] = round(ef["nt_value_yi"] + est_val, 2)
            ef["holders"].append(item_out)

        # 构建 31 只宽基 ETF 完整双锚底牌 + 实时库存视图
        dual_anchor_etfs: list[dict[str, Any]] = []
        for e in etfs_cfg:
            code = e["code"]
            r_list = raw_by_code.get(code, [])
            named_rd = r_list[0]["report_date"] if r_list else None
            ab_rows = [x for x in r_list if x.get("entity_tier") in ("A_HUIJIN", "B_POLICY")]
            cand_rows = [x for x in r_list if x.get("entity_tier") == "B_CANDIDATE"]
            c_rows = [x for x in r_list if x.get("entity_tier") == "C_LONGTERM"]
            px = latest_px_map.get(code, 0.0)
            ab_ratio = round(sum(float(x.get("hold_ratio") or 0.0) for x in ab_rows), 2)
            ab_sh_yi = round(sum(float(x.get("hold_shares") or 0.0) for x in ab_rows) / 1e8, 2)
            ab_val_yi = round(ab_sh_yi * px, 2) if px > 0 else 0.0

            st = struct_latest.get(code)
            iv = inv_latest.get(code)
            gf = gross_flows_latest.get(code)
            dual_anchor_etfs.append(
                {
                    "code": code,
                    "etf_name": e["name"],
                    "group_id": e["group"],
                    "huijin_core": bool(e.get("huijin_core")),
                    "named_report_date": named_rd,
                    "nt_ab_ratio": ab_ratio,
                    "nt_ab_shares_yi": ab_sh_yi,
                    "nt_ab_value_yi": ab_val_yi,
                    "holders_ab": [
                        {
                            "entity_tier": x.get("entity_tier"),
                            "entity_label": x.get("entity_label"),
                            "holder_name": x.get("holder_name"),
                            "hold_ratio": x.get("hold_ratio"),
                            "hold_shares_yi": round(float(x["hold_shares"]) / 1e8, 2) if x.get("hold_shares") else None,
                        }
                        for x in ab_rows
                    ],
                    "holders_candidate": [
                        {
                            "entity_tier": "B_CANDIDATE",
                            "entity_label": _norm_cand_label(x.get("entity_label")),
                            "holder_name": x.get("holder_name"),
                            "hold_ratio": x.get("hold_ratio"),
                            "hold_shares_yi": round(float(x["hold_shares"]) / 1e8, 2) if x.get("hold_shares") else None,
                        }
                        for x in cand_rows
                    ],
                    "holders_longterm": [
                        {
                            "entity_tier": "C_LONGTERM",
                            "entity_label": x.get("entity_label") or "社保/基本养老",
                            "holder_name": x.get("holder_name"),
                            "hold_ratio": x.get("hold_ratio"),
                        }
                        for x in c_rows
                    ],
                    "struct_report_date": st["report_date"] if st else None,
                    "inst_pct": st.get("inst_pct") if st else None,
                    "indiv_pct": st.get("indiv_pct") if st else None,
                    "internal_pct": st.get("internal_pct") if st else None,
                    "inst_includes_internal": st.get("inst_includes_internal") if st else None,
                    "wide_inst_yi": round(float(st["wide_inst_shares"]) / 1e8, 2) if (st and st.get("wide_inst_shares") is not None) else None,
                    "direct_inst_yi": round(float(st["direct_inst_shares"]) / 1e8, 2) if (st and st.get("direct_inst_shares") is not None) else None,
                    "reconciled_ok": st.get("reconciled_ok") if st else None,
                    "inv_date": iv.get("trade_date") if iv else None,
                    "anchor_status": iv.get("anchor_status") if iv else None,
                    "w_prior": iv.get("w_prior") if iv else None,
                    "h_est_yi": round(float(iv["h_est_yi"]), 2) if (iv and iv.get("h_est_yi") is not None) else None,
                    "h_low_yi": round(float(iv["h_low_yi"]), 2) if (iv and iv.get("h_low_yi") is not None) else None,
                    "h_high_yi": round(float(iv["h_high_yi"]), 2) if (iv and iv.get("h_high_yi") is not None) else None,
                    "total_shares_yi": round(latest_sh_map[code], 2) if code in latest_sh_map else None,
                    "gross_flow_period": gf.get("report_date") if gf else None,
                    "gross_purchase_yi": gf.get("period_creation_yi") if gf else None,
                    "gross_redemption_yi": gf.get("period_redemption_yi") if gf else None,
                    "gross_offset_kc": gf.get("offset_ratio") if gf else None,
                    "gross_reconciled_ok": gf.get("reconciled_ok") if gf else None,
                }
            )
        dual_anchor_etfs.sort(
            key=lambda x: (
                -(x["h_est_yi"] or 0.0),
                -(x["nt_ab_value_yi"] or 0.0),
                x["code"],
            )
        )

        # 汇总最新同一季报期的总申赎、跨期抵消率 min(C,R)/max(C,R) 以及真实日频抵消率 K_c = C - Σmax(D_t, 0)
        gf_latest_period = max((g["report_date"] for g in gross_flows_latest.values()), default=None)
        gf_same_period = [
            g for g in gross_flows_latest.values() if gf_latest_period and g.get("report_date") == gf_latest_period
        ]
        gf_vals = [g for g in gf_same_period if g.get("offset_ratio") is not None]
        gf_tot_buy = round(sum(float(g.get("period_creation_yi") or 0.0) for g in gf_same_period), 1)
        gf_tot_red = round(sum(float(g.get("period_redemption_yi") or 0.0) for g in gf_same_period), 1)
        gf_tot_k = round(min(gf_tot_buy, gf_tot_red), 1)
        gf_tot_c = round(max(gf_tot_buy, gf_tot_red), 1)
        gf_agg_kc = round(gf_tot_k / gf_tot_c, 4) if gf_tot_c > 0 else None

        # 精确计算季内日频抵消率 K_c / C = (C - Σmax(D_t, 0)) / C（仅统计季内无折算且连续完备 ETF）
        daily_offset_by_code: dict[str, tuple[float, float]] = {}
        if gf_latest_period and len(gf_latest_period) == 10:
            yr_s, mm_s = gf_latest_period[:4], gf_latest_period[5:7]
            q_start_mm = {"03": "01", "06": "04", "09": "07", "12": "10"}.get(mm_s)
            if q_start_mm:
                q_start_d = f"{yr_s}-{q_start_mm}-01"
                q_rows = db.get_all_etf_daily(start_date=q_start_d, end_date=gf_latest_period)
                q_by_code: dict[str, list[dict[str, Any]]] = {}
                for qr in q_rows:
                    q_by_code.setdefault(qr["code"], []).append(qr)
                for g in gf_same_period:
                    c_code = g["code"]
                    c_yi = float(g.get("period_creation_yi") or 0.0)
                    c_rows = q_by_code.get(c_code) or []
                    if c_yi <= 0 or len(c_rows) < 40:
                        continue
                    if any(r.get("flow_status") != "ok" or r.get("share_delta") is None for r in c_rows):
                        continue
                    sum_pos_d_yi = sum(max(0.0, float(r["share_delta"]) / 1e8) for r in c_rows)
                    k_c_yi = max(0.0, min(c_yi, c_yi - sum_pos_d_yi))
                    daily_offset_by_code[c_code] = (round(k_c_yi, 2), round(k_c_yi / c_yi, 4))

        for item in dual_anchor_etfs:
            do_val = daily_offset_by_code.get(item["code"])
            item["daily_offset_k_yi"] = do_val[0] if do_val else None
            item["daily_offset_kc"] = do_val[1] if do_val else None

        if daily_offset_by_code:
            tot_k_daily = sum(v[0] for v in daily_offset_by_code.values())
            tot_c_daily = sum(
                float(g.get("period_creation_yi") or 0.0)
                for g in gf_same_period
                if g["code"] in daily_offset_by_code
            )
            agg_daily_kc = round(tot_k_daily / tot_c_daily, 4) if tot_c_daily > 0 else None
        else:
            agg_daily_kc = None

        return {
            "latest_report_date": latest_rd,
            "latest_struct_report_date": latest_struct_rd,
            "struct_covered_etfs": len(struct_latest),
            "last_fetched_at": fetched_dates[0] if fetched_dates else None,
            "anchor_age_days": anchor_age_days,
            "named_anchor_report_date": latest_rd,
            "named_anchor_age_days": named_anchor_age_days,
            "struct_anchor_report_date": latest_struct_rd,
            "struct_anchor_age_days": struct_anchor_age_days,
            "period_count": len(all_periods),
            "available_periods": all_periods,
            "total_nt_value_yi": round(total_est_yi, 2),
            "covered_etfs": len(by_etf),
            "by_tier_summary": tier_val_sum,
            "by_entity": sorted(by_entity.values(), key=lambda x: x["est_value_yi"], reverse=True),
            "by_etf": sorted(by_etf.values(), key=lambda x: x["nt_value_yi"], reverse=True),
            "candidate_holders": sorted(candidate_holders, key=lambda x: float(x.get("hold_ratio") or 0.0), reverse=True),
            "longterm_holders": sorted(longterm_holders, key=lambda x: float(x.get("hold_ratio") or 0.0), reverse=True),
            "dual_anchor_etfs": dual_anchor_etfs,
            "gross_flows_summary": {
                "latest_period": gf_latest_period,
                "covered_etfs": len(gf_same_period),
                "total_purchase_yi": gf_tot_buy,
                "total_redemption_yi": gf_tot_red,
                "aggregate_offset_kc": gf_agg_kc,
                "valid_kc_count": len(gf_vals),
                "aggregate_daily_offset_kc": agg_daily_kc,
                "daily_offset_valid_etfs": len(daily_offset_by_code),
            },
            "feeder_quarterly": feeder_quarterly,
            "weight_overrides": db.get_nt_weight_overrides(),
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
        return s

    @app.put("/api/settings")
    def api_put_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
        payload = req.model_dump(exclude_none=True)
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
            "settings": saved,
            "autostart_message": autostart_msg,
            "recompute_message": recompute_msg,
        }

    @app.post("/api/settings/test-notify")
    def api_test_notify(req: TestNotifyRequest) -> JSONResponse:
        settings = db.get_settings()
        if req.settings_override:
            settings.update(req.settings_override.model_dump(exclude_none=True))
        ok, msg = send_test_channel(req.channel, settings, port=int(settings.get("server_port", 18688)))
        return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)

    @app.get("/api/notifications")
    def api_notifications() -> dict[str, Any]:
        return {"items": db.get_recent_notifications(limit=30)}

    return app
