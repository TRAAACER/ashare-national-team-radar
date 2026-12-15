"""日报导出。对用户可控文本转义，保留数值栏的原始符号与精度。"""

from __future__ import annotations

import csv
import html
import io
import re
from typing import Any

from fastapi.responses import Response


EVIDENCE_LABELS = {
    "OFFICIAL_CONFIRMED": "已官宣确认",
    "HIGH_EVIDENCE_CORE": "高证据核心",
    "NEW_CHANNEL_CANDIDATE": "新通道候选",
    "ANCHOR_AGED": "锚老化降级",
    "CONFLICT": "证据冲突",
    "INSUFFICIENT_EVIDENCE": "证据不足",
    "NO_SIGNAL": "平静无信号",
}


def _csv_safe_text(val: Any) -> str:
    """对 CSV 文本列中和 Excel 公式注入起始符（不触碰真实数值列，避免破坏负数金额）."""
    if val is None:
        return ""
    s = str(val)
    if re.match(r"^[\t\r\n]|^[\s\u0000-\u001f\ufeff]*[=+@-]", s):
        return "'" + s
    return s


def _markdown_text(value: Any) -> str:
    text = html.escape(str(value or ""), quote=False)
    return text.replace("[", "&#91;").replace("]", "&#93;")


def export_logs(fmt: str, items: list[dict[str, Any]]) -> Response:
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
        for it in items:
            it_meta = it.get("meta") if isinstance(it.get("meta"), dict) else {}
            raw_ev_tier = str(it_meta.get("evidence_tier") or "")
            ev_lbl = (it_meta.get("evidence_badge") or {}).get("label") or EVIDENCE_LABELS.get(raw_ev_tier, raw_ev_tier)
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
        "# A股国家队动向每日监控日志 (v4.6.1)",
        "",
        f"> 导出条数：{len(items)} 条",
        "",
    ]
    stage_label_map = {
        "VERIFIED": "份额已核实",
        "SHARES_PARTIAL": "部分份额待补全",
        "MARKET_PRELIM": "盘面初判",
    }
    for it in items:
        it_meta = it.get("meta") if isinstance(it.get("meta"), dict) else {}
        raw_ev_tier = str(it_meta.get("evidence_tier") or "")
        ev_lbl = (it_meta.get("evidence_badge") or {}).get("label") or EVIDENCE_LABELS.get(raw_ev_tier, raw_ev_tier)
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
        auto_sum = _markdown_text(it.get("auto_summary"))
        user_tags = _markdown_text(it.get("user_tags"))
        user_note = _markdown_text(it.get("user_note"))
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
