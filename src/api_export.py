"""日报导出。对用户可控文本转义，保留数值栏的原始符号与精度。"""

from __future__ import annotations

import csv
import html
import io
import math
import re
from collections.abc import Iterable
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
    if re.match(r"^[\t\r\n]|^[\s\u0000-\u001f\ufeff\u200b-\u200f\u2060]*[=+@＝＋＠－-]", s):
        return "'" + s
    return s


def _markdown_text(value: Any) -> str:
    text = html.escape(str(value or ""), quote=False)
    text = re.sub(r"[\r\n\u2028\u2029]+", "<br>", text)
    text = text.replace("\\", "&#92;").replace("`", "&#96;")
    return text.replace("[", "&#91;").replace("]", "&#93;")


def _mapping(raw: Any) -> dict[str, Any]:
    return raw if isinstance(raw, dict) else {}


def _finite(raw: Any) -> float | None:
    """损坏的数值单元格显示为缺失，不能使整份 Markdown 中途失败。"""
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _wave_and_evidence(meta: dict[str, Any]) -> tuple[dict[str, Any], str]:
    tier = str(meta.get("evidence_tier") or "")
    badge = _mapping(meta.get("evidence_badge"))
    return _mapping(meta.get("wave_regime")), str(badge.get("label") or EVIDENCE_LABELS.get(tier, tier))


def _write_record(writer: Any, fields: list[Any]) -> None:
    # SQLite 数值列也可能含文本，按实际类型判断，保留真正的负数。
    writer.writerow(_csv_safe_text(x) if isinstance(x, str) else x for x in fields)


def export_logs(fmt: str, items: Iterable[dict[str, Any]]) -> Response:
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
            it_meta = _mapping(it.get("meta"))
            wr_obj, ev_lbl = _wave_and_evidence(it_meta)
            wr_lbl = wr_obj.get("regime_label") or ""
            tp_lbl = wr_obj.get("trend_phase_label") or it_meta.get("trend_phase_label") or ""
            de_obj = _mapping(it_meta.get("daily_event")) or _mapping(wr_obj.get("daily_event"))
            de_lbl = (de_obj.get("label") or "") if de_obj.get("active") else ""
            acc_v = it_meta.get("accounting_verdict") or it.get("verdict_code") or ""
            _write_record(
                writer,
                [
                    it["trade_date"],
                    it["data_stage"],
                    it.get("sh_index_pct", ""),
                    it.get("hs300_pct", ""),
                    it.get("verdict_label", ""),
                    wr_lbl,
                    wr_obj.get("cum5_yi", ""),
                    wr_obj.get("cum10_yi", ""),
                    tp_lbl,
                    de_lbl,
                    ev_lbl,
                    acc_v,
                    it.get("nt_confidence", ""),
                    it.get("total_net_flow_yi", ""),
                    it.get("nt_est_mid_yi", ""),
                    it.get("nt_est_low_yi", ""),
                    it.get("nt_est_high_yi", ""),
                    it.get("rotation_desc", ""),
                    it.get("auto_summary", ""),
                    it.get("user_tags", ""),
                    it.get("user_note", ""),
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
        "",  # 流式迭代完成后填入条数
        "",
    ]
    stage_label_map = {
        "VERIFIED": "份额已核实",
        "SHARES_PARTIAL": "部分份额待补全",
        "MARKET_PRELIM": "盘面初判",
    }
    count = 0
    for count, it in enumerate(items, 1):
        it_meta = _mapping(it.get("meta"))
        wr_obj, ev_lbl = _wave_and_evidence(it_meta)
        ev_tag = f" ｜ **证据等级**：{_markdown_text(ev_lbl)}" if ev_lbl else ""
        wr_lbl = wr_obj.get("regime_label") or ""
        wr_tag = f" ｜ **波段**：{_markdown_text(wr_lbl)}" if wr_lbl else ""
        tp_lbl = wr_obj.get("trend_phase_label") or it_meta.get("trend_phase_label") or ""
        c5_val = _finite(wr_obj.get("cum5_yi"))
        c10_val = _finite(wr_obj.get("cum10_yi"))
        tri_tag = (
            f" ｜ **5日/10日**：{c5_val:+.1f}亿 / {c10_val:+.1f}亿"
            + (f"（{_markdown_text(tp_lbl)}）" if tp_lbl else "")
            if (c5_val is not None and c10_val is not None)
            else ""
        )
        flow = _finite(it.get("total_net_flow_yi"))
        nf = f"{flow:+.1f} 亿" if flow is not None else "待披露"
        mid, low, high = (_finite(it.get(key)) for key in ("nt_est_mid_yi", "nt_est_low_yi", "nt_est_high_yi"))
        nt_rng = (
            f"{mid:+.1f} 亿（区间 {low:+.1f} ~ {high:+.1f}）"
            if mid is not None and low is not None and high is not None else "待披露"
        )
        pct = _finite(it.get("hs300_pct"))
        hs_pct = f"{pct:+.2f}%" if pct is not None else "-"
        stage_lbl = stage_label_map.get(str(it.get("data_stage") or ""), str(it.get("data_stage") or ""))
        verdict_lbl = it.get("verdict_label") or ""
        conf_val = _finite(it.get("nt_confidence")) or 0.0
        auto_sum = _markdown_text(it.get("auto_summary"))
        user_tags = _markdown_text(it.get("user_tags"))
        user_note = _markdown_text(it.get("user_note"))
        lines.append(f"## {_markdown_text(it['trade_date'])} · {_markdown_text(verdict_lbl)}（信号强度 {conf_val:.0f}）")
        lines.append(f"- **状态**：{_markdown_text(stage_lbl)}{wr_tag}{tri_tag}{ev_tag} ｜ **沪深300**：{hs_pct} ｜ **全池净申赎**：{nf} ｜ **国家队估算**：{nt_rng}")
        if it.get("rotation_desc"):
            lines.append(f"- **调仓路径**：{_markdown_text(it['rotation_desc'])}")
        lines.append(f"- **自动摘要**：{auto_sum}")
        if user_tags or user_note:
            lines.append(f"- **个人批注**：{('&#91;' + user_tags + '&#93; ') if user_tags else ''}{user_note}")
        lines.append("")
    lines[2] = f"> 导出条数：{count} 条"
    md_bytes = "\n".join(lines).encode("utf-8")
    return Response(
        content=md_bytes,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gjdjk_daily_logs.md"'},
    )
