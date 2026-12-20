"""
GJDJK 定期维护提醒与 Agent 任务调度规则（离线确定性、零外部网络依赖）：
  1. 每年 12 月下旬（12-20 ~ 次年 01-31）：若次年/当年 A 股休市日历尚未移入 verified_years -> 提醒校对 config/a_share_holidays.yaml（并附带上年 Q4 季报 31 只 ETF 联接 PDF 离线解析指引）；
  2. 每年 4 月初（04-01 ~ 05-15）：上一年度年报披露季结束 -> 提醒做半年度体检、联接白名单复核、Q4/Q1 31 只 ETF 联接 PDF 离线解析与前瞻台账只读盲测对账；
  3. 每年 7 月底（07-25 ~ 08-15）：当年 Q2 季报披露季结束 -> 轻量提醒离线运行 31 只 ETF 联接 PDF 解析与北向季度持仓核对（每季最多弹窗 1 次）；
  4. 每年 9 月初（09-01 ~ 10-15）：当年中报披露季结束 -> 提醒做半年度体检、联接白名单复核与前瞻台账只读盲测对账；
  5. 每年 10 月底（10-30 ~ 11-20）：当年 Q3 季报披露季结束 -> 轻量提醒离线运行 31 只 ETF 联接 PDF 解析与北向季度持仓核对（每季最多弹窗 1 次）；
  6. 按需事件触发：近 30 日内若出现非整数折算/合份且未登记 official_split_factors -> 提醒补录精确公告比例。

设计原则：
  - 每个周期通过 SQLite Outbox（dedup_key = 'maint:{cycle_id}'）最多弹出 1 次大号置顶提醒卡片，绝不刷屏；
  - 一旦完成对应维护（如年份移入 verified_years、补录 official_split_factors 或标记 cycle_id 已完成），自动消警；
  - 绝不污染健康检查的 error/warning 红灯，绝不改动核心算法参数或不可变台账。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import math
from typing import Any

RUNBOOK_REL_PATH = "docs/AGENT_MAINTENANCE_RUNBOOK.md"

_STANDARD_SPLIT_RATIOS: tuple[float, ...] = (
    0.2,
    0.25,
    0.5,
    1.0,
    1.5,
    2.0,
    2.5,
    3.0,
    4.0,
    5.0,
)
_NON_INT_SPLIT_TOL = 0.0005


def _as_date(now_bj: datetime | date) -> date:
    if isinstance(now_bj, datetime):
        if now_bj.tzinfo is not None:
            now_bj = now_bj.astimezone(timezone(timedelta(hours=8)))
        return now_bj.date()
    return now_bj


def _to_int_year_set(vals: Any) -> set[int]:
    out: set[int] = set()
    if not isinstance(vals, (list, tuple, set)):
        return out
    for v in vals:
        try:
            out.add(int(str(v).strip()))
        except (TypeError, ValueError):
            continue
    return out


def _is_non_integer_split(factor: float) -> bool:
    if not math.isfinite(factor) or factor <= 0.0:
        return False
    return all(abs(factor - std) > _NON_INT_SPLIT_TOL for std in _STANDARD_SPLIT_RATIOS)


def _registered_split_pairs(watchlist_cfg: dict[str, Any] | None) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    items = (watchlist_cfg or {}).get("official_split_factors") or []
    if not isinstance(items, list):
        return out
    for it in items:
        if not isinstance(it, dict):
            continue
        code = str(it.get("code") or "").strip()
        td = str(it.get("trade_date") or "").strip()[:10]
        # 与库存核可使用的精确公告口径一致。空壳记录、无效比例或事后披露不得静默消警。
        try:
            factor = float(it.get("split_factor"))
            pub = date.fromisoformat(str(it.get("published_at") or "").strip())
            event_date = date.fromisoformat(td)
        except (TypeError, ValueError):
            continue
        if code and math.isfinite(factor) and factor > 0 and pub <= event_date:
            out.add((code, td))
    return out


def evaluate_maintenance_tasks(
    *,
    now_bj: datetime | date,
    holidays_meta: dict[str, Any] | None,
    completed_cycles: dict[str, Any] | None = None,
    watchlist_cfg: dict[str, Any] | None = None,
    recent_split_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    评估当前日期下到期且尚未完成的维护任务清单（纯确定性函数，无副作用）。
    """
    today = _as_date(now_bj)
    done_map = completed_cycles if isinstance(completed_cycles, dict) else {}
    hmeta = holidays_meta if isinstance(holidays_meta, dict) else {}
    verified_years = _to_int_year_set(hmeta.get("verified_years"))
    provisional_years = _to_int_year_set(hmeta.get("provisional_years"))

    tasks: list[dict[str, Any]] = []

    # 1. 每年 12 月 20 日 ~ 次年 1 月 31 日：次年/当年 A 股休市日历官方核对
    cal_target_year: int | None = None
    if today.month == 12 and today.day >= 20:
        cal_target_year = today.year + 1
    elif today.month == 1:
        cal_target_year = today.year

    if cal_target_year is not None and cal_target_year not in verified_years:
        cycle_id = f"holiday_calendar:{cal_target_year}"
        if cycle_id not in done_map:
            status_note = (
                f"当前 {cal_target_year} 年仍标记为预估暂定日历（provisional_years）"
                if cal_target_year in provisional_years
                else f"当前休市日历尚未收录 {cal_target_year} 年官方休市安排"
            )
            tasks.append(
                {
                    "cycle_id": cycle_id,
                    "task_type": "HOLIDAY_CALENDAR_ANNUAL",
                    "severity": "info",
                    "title": f"年度维护：请核对并更新 {cal_target_year} 年 A 股休市日历",
                    "window_desc": f"{cal_target_year - 1}-12-20 ~ {cal_target_year}-01-31",
                    "summary": (
                        f"{status_note}。沪深交易所官方休市安排通常于每年 12 月下旬发布，"
                        f"校对后可避免次年长假前后副核与前瞻台账定格时间偏移。"
                    ),
                    "checklist": [
                        f"核对国务院与沪深交易所 {cal_target_year} 年休市公告（仅工作日休市日）",
                        f"更新 config/a_share_holidays.yaml 并将 {cal_target_year} 移入 verified_years",
                        f"顺手补录 {cal_target_year + 1} 年暂定休市日并运行测试验证",
                        f"1 月下旬 {cal_target_year - 1}Q4 季报披露后，可离线执行 31 只 ETF 联接 PDF 解析（见手册任务 E）",
                    ],
                    "runbook_path": RUNBOOK_REL_PATH,
                    "runbook_section": "任务 A：holiday_calendar",
                    "agent_prompt": (
                        f"请按 {RUNBOOK_REL_PATH} 中的【任务 A】执行 {cal_target_year} 年 A 股休市日历年度校对与测试验证"
                        f"（cycle_id: {cycle_id}），暂不推送 GitHub。"
                    ),
                }
            )

    # 2. 每年 4 月 1 日 ~ 5 月 15 日：上一年度年报披露季后半年度体检与前瞻盲测对账
    if date(today.year, 4, 1) <= today <= date(today.year, 5, 15):
        report_year = today.year - 1
        cycle_id = f"semiannual_review:{today.year}-annual"
        if cycle_id not in done_map:
            tasks.append(
                {
                    "cycle_id": cycle_id,
                    "task_type": "SEMIANNUAL_ANNUAL_REPORT",
                    "severity": "info",
                    "title": f"半年度维护：{report_year} 年报披露季已结束，请做体检与盲测对账",
                    "window_desc": f"{today.year}-04-01 ~ {today.year}-05-15",
                    "summary": (
                        f"{report_year} 年年报（{report_year}-12-31）披露窗口已过，建议让 Agent 执行一次只读体检："
                        "核对实名前十披露制度、联接基金白名单、大宽基标的池变化，并对照前瞻台账打分（不重调阈值）。"
                    ),
                    "checklist": [
                        f"核查 {report_year}-12-31 年报是否恢复实名前十及 31 只 ETF feeder_verified / feeder_mode 口径",
                        f"离线执行 31 只 ETF {report_year}Q4 及 4 月下旬 {today.year}Q1 季报联接 PDF 解析并核对北向季度持仓",
                        "检查全市场是否新出现国家队大额买入的大型宽基 ETF",
                        "读取 shadow_evidence_ledger 与 input_revision_log，按 PROSPECTIVE_EVAL_PROTOCOL 做只读盲测对账（不调参）",
                        "检查新浪/交易所/东财数据源健康并标记本周期完成",
                    ],
                    "runbook_path": RUNBOOK_REL_PATH,
                    "runbook_section": "任务 B：semiannual_review（年报季）",
                    "agent_prompt": (
                        f"请按 {RUNBOOK_REL_PATH} 中的【任务 B】执行 {report_year} 年报后的半年度体检与前瞻盲测只读对账"
                        f"（cycle_id: {cycle_id}），严格遵守防过拟合红线不调阈值，完成后标记该周期已完成。"
                    ),
                }
            )

    # 2.5 每年 7 月 25 日 ~ 8 月 15 日：Q2 季报 31 只 ETF 联接 PDF 离线解析与北向核对（轻量周期提醒）
    if date(today.year, 7, 25) <= today <= date(today.year, 8, 15):
        cycle_id = f"quarterly_feeder_pdf:{today.year}-Q2"
        if cycle_id not in done_map:
            tasks.append(
                {
                    "cycle_id": cycle_id,
                    "task_type": "QUARTERLY_FEEDER_PDF_Q2",
                    "severity": "info",
                    "title": f"季度维护：{today.year} Q2 季报已披露，建议离线更新 31 只 ETF 联接份额",
                    "window_desc": f"{today.year}-07-25 ~ {today.year}-08-15",
                    "summary": (
                        f"{today.year} 年二季报（{today.year}-06-30）披露窗口已结束，因生产主链路保持零 PDF 依赖，"
                        "建议离线运行 31 只 ETF 联接 PDF 解析并核对北向季度持仓，以收紧披露后季末复核下界。"
                    ),
                    "checklist": [
                        f"离线运行 scripts/parse_quarterly_reports_pdf.py --sync-feeder-only --skip-work-db --feeder-year {today.year}",
                        f"核对 {today.year}-06-30 北向季度持仓（NORTHBOUND_QUARTERLY）与联接守恒/占比校验通过",
                        "核验 /api/holdings 联接+北向收紧下界，完成后标记本周期已完成",
                    ],
                    "runbook_path": RUNBOOK_REL_PATH,
                    "runbook_section": "任务 E：quarterly_feeder_pdf（Q2/Q3 季报联接离线解析）",
                    "agent_prompt": (
                        f"请按 {RUNBOOK_REL_PATH} 中的【任务 E】离线执行 {today.year} Q2 31 只 ETF 季报联接 PDF 解析与北向季度持仓核对"
                        f"（cycle_id: {cycle_id}），保持 src/ 零 PDF 依赖，完成后标记该周期已完成。"
                    ),
                }
            )

    # 3. 每年 9 月 1 日 ~ 10 月 15 日：当年中报披露季后半年度体检与前瞻盲测对账
    if date(today.year, 9, 1) <= today <= date(today.year, 10, 15):
        cycle_id = f"semiannual_review:{today.year}-interim"
        if cycle_id not in done_map:
            tasks.append(
                {
                    "cycle_id": cycle_id,
                    "task_type": "SEMIANNUAL_INTERIM_REPORT",
                    "severity": "info",
                    "title": f"半年度维护：{today.year} 中报披露季已结束，请做体检与盲测对账",
                    "window_desc": f"{today.year}-09-01 ~ {today.year}-10-15",
                    "summary": (
                        f"{today.year} 年中报（{today.year}-06-30）披露窗口已过，建议让 Agent 执行一次只读体检："
                        "核对披露制度与联接白名单、检查标的池变化，并对照前瞻台账打分（不重调阈值）。"
                    ),
                    "checklist": [
                        f"核查 {today.year}-06-30 中报披露制度及 31 只 ETF feeder_verified / feeder_mode 口径",
                        "检查全市场是否新出现国家队大额买入的大型宽基 ETF",
                        "读取 shadow_evidence_ledger 与 input_revision_log，按 PROSPECTIVE_EVAL_PROTOCOL 做只读盲测对账（不调参）",
                        "检查新浪/交易所/东财数据源健康并标记本周期完成",
                    ],
                    "runbook_path": RUNBOOK_REL_PATH,
                    "runbook_section": "任务 C：semiannual_review（中报季）",
                    "agent_prompt": (
                        f"请按 {RUNBOOK_REL_PATH} 中的【任务 C】执行 {today.year} 中报后的半年度体检与前瞻盲测只读对账"
                        f"（cycle_id: {cycle_id}），严格遵守防过拟合红线不调阈值，完成后标记该周期已完成。"
                    ),
                }
            )

    # 3.5 每年 10 月 30 日 ~ 11 月 20 日：Q3 季报 31 只 ETF 联接 PDF 离线解析与北向核对（轻量周期提醒）
    if date(today.year, 10, 30) <= today <= date(today.year, 11, 20):
        cycle_id = f"quarterly_feeder_pdf:{today.year}-Q3"
        if cycle_id not in done_map:
            tasks.append(
                {
                    "cycle_id": cycle_id,
                    "task_type": "QUARTERLY_FEEDER_PDF_Q3",
                    "severity": "info",
                    "title": f"季度维护：{today.year} Q3 季报已披露，建议离线更新 31 只 ETF 联接份额",
                    "window_desc": f"{today.year}-10-30 ~ {today.year}-11-20",
                    "summary": (
                        f"{today.year} 年三季报（{today.year}-09-30）披露窗口已结束，因生产主链路保持零 PDF 依赖，"
                        "建议离线运行 31 只 ETF 联接 PDF 解析并核对北向季度持仓，以收紧披露后季末复核下界。"
                    ),
                    "checklist": [
                        f"离线运行 scripts/parse_quarterly_reports_pdf.py --sync-feeder-only --skip-work-db --feeder-year {today.year}",
                        f"核对 {today.year}-09-30 北向季度持仓（NORTHBOUND_QUARTERLY）与联接守恒/占比校验通过",
                        "核验 /api/holdings 联接+北向收紧下界，完成后标记本周期已完成",
                    ],
                    "runbook_path": RUNBOOK_REL_PATH,
                    "runbook_section": "任务 E：quarterly_feeder_pdf（Q2/Q3 季报联接离线解析）",
                    "agent_prompt": (
                        f"请按 {RUNBOOK_REL_PATH} 中的【任务 E】离线执行 {today.year} Q3 31 只 ETF 季报联接 PDF 解析与北向季度持仓核对"
                        f"（cycle_id: {cycle_id}），保持 src/ 零 PDF 依赖，完成后标记该周期已完成。"
                    ),
                }
            )

    # 4. 按需事件触发：近 30 自然日内出现未登记官方精确系数的非整数折算/合份
    registered_splits = _registered_split_pairs(watchlist_cfg)
    cutoff_30d = (today - timedelta(days=29)).isoformat()
    for row in recent_split_rows or []:
        code = str(row.get("code") or "").strip()
        td = str(row.get("trade_date") or "").strip()[:10]
        if not (code.isascii() and code.isdigit() and len(code) == 6) or not cutoff_30d <= td <= today.isoformat():
            continue
        try:
            date.fromisoformat(td)
        except ValueError:
            continue
        if (code, td) in registered_splits:
            continue
        f_status = str(row.get("flow_status") or "").strip()
        if f_status not in ("split", "split_adjusted"):
            continue
        try:
            sf = float(row.get("split_factor"))
        except (TypeError, ValueError):
            continue
        if not _is_non_integer_split(sf):
            continue
        cycle_id = f"non_integer_split:{code}:{td}"
        if cycle_id in done_map:
            continue
        registered_splits.add((code, td))
        tasks.append(
            {
                "cycle_id": cycle_id,
                "task_type": "NON_INTEGER_SPLIT_CHECK",
                "severity": "info",
                "title": f"按需维护：{code} 在 {td} 出现非整数折算（估算比例 {sf:.6f}）",
                "window_desc": f"{td} 起 30 日内",
                "summary": (
                    f"检测到 {code} 于 {td} 发生非整数份额折算/合并（当前估算系数 {sf:.6f}），"
                    "尚未在 config/watchlist.yaml 的 official_split_factors 中录入官方公告精确比例。"
                ),
                "checklist": [
                    f"查阅 {code} 在 {td} 前后的基金份额折算/合并公告原件（精确到 8 位小数与发布日）",
                    "将精确比例与 published_at 补录到 config/watchlist.yaml 的 official_split_factors",
                    "临时库核验重算 diff 后更新主库并跑全量回归测试",
                ],
                "runbook_path": RUNBOOK_REL_PATH,
                "runbook_section": "任务 D：non_integer_split",
                "agent_prompt": (
                    f"请按 {RUNBOOK_REL_PATH} 中的【任务 D】核查 {code} 于 {td} 的非整数折算公告并补录精确系数"
                    f"（cycle_id: {cycle_id}），验证后更新本地主库。"
                ),
            }
        )

    return tasks


def build_upcoming_maintenance_schedule(
    *,
    now_bj: datetime | date,
    holidays_meta: dict[str, Any] | None,
    completed_cycles: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """返回接下来 12 个月内的 5 个固定例行维护节点预告（年度休市日历、年报/中报半年度体检与 Q2/Q3 季报联接离线解析）."""
    today = _as_date(now_bj)
    done_map = completed_cycles if isinstance(completed_cycles, dict) else {}
    verified_years = _to_int_year_set((holidays_meta or {}).get("verified_years"))

    # 半开区间 [今日, 明年同日)，2 月 29 日的上界顺延到 3 月 1 日。
    try:
        until = today.replace(year=today.year + 1)
    except ValueError:
        until = date(today.year + 1, 3, 1)
    candidates: list[tuple[date, dict[str, str]]] = []
    for y in (today.year, today.year + 1):
        # 12-20 休市日历校对（针对 y+1）
        d_hol = date(y, 12, 20)
        cid_hol = f"holiday_calendar:{y + 1}"
        if today <= d_hol < until and (y + 1) not in verified_years and cid_hol not in done_map:
            candidates.append(
                (
                    d_hol,
                    {
                        "cycle_id": cid_hol,
                        "task_type": "HOLIDAY_CALENDAR_ANNUAL",
                        "next_date": d_hol.isoformat(),
                        "title": f"校对 {y + 1} 年 A 股官方休市日历",
                    },
                )
            )
        # 04-01 年报半年度体检
        d_ann = date(y, 4, 1)
        cid_ann = f"semiannual_review:{y}-annual"
        if today <= d_ann < until and cid_ann not in done_map:
            candidates.append(
                (
                    d_ann,
                    {
                        "cycle_id": cid_ann,
                        "task_type": "SEMIANNUAL_ANNUAL_REPORT",
                        "next_date": d_ann.isoformat(),
                        "title": f"{y - 1} 年报季后半年度体检与前瞻盲测对账",
                    },
                )
            )
        # 07-25 Q2 季报 31 只 ETF 联接 PDF 离线解析
        d_q2 = date(y, 7, 25)
        cid_q2 = f"quarterly_feeder_pdf:{y}-Q2"
        if today <= d_q2 < until and cid_q2 not in done_map:
            candidates.append(
                (
                    d_q2,
                    {
                        "cycle_id": cid_q2,
                        "task_type": "QUARTERLY_FEEDER_PDF_Q2",
                        "next_date": d_q2.isoformat(),
                        "title": f"{y} Q2 季报 31 只 ETF 联接份额离线解析与北向核对",
                    },
                )
            )
        # 09-01 中报半年度体检
        d_int = date(y, 9, 1)
        cid_int = f"semiannual_review:{y}-interim"
        if today <= d_int < until and cid_int not in done_map:
            candidates.append(
                (
                    d_int,
                    {
                        "cycle_id": cid_int,
                        "task_type": "SEMIANNUAL_INTERIM_REPORT",
                        "next_date": d_int.isoformat(),
                        "title": f"{y} 中报季后半年度体检与前瞻盲测对账",
                    },
                )
            )
        # 10-30 Q3 季报 31 只 ETF 联接 PDF 离线解析
        d_q3 = date(y, 10, 30)
        cid_q3 = f"quarterly_feeder_pdf:{y}-Q3"
        if today <= d_q3 < until and cid_q3 not in done_map:
            candidates.append(
                (
                    d_q3,
                    {
                        "cycle_id": cid_q3,
                        "task_type": "QUARTERLY_FEEDER_PDF_Q3",
                        "next_date": d_q3.isoformat(),
                        "title": f"{y} Q3 季报 31 只 ETF 联接份额离线解析与北向核对",
                    },
                )
            )

    candidates.sort(key=lambda x: x[0])
    return [item for _, item in candidates]


def format_maintenance_popup_message(tasks: list[dict[str, Any]]) -> tuple[str, str]:
    """将 1 条或多条到期维护任务格式化为桌面大卡片的标题与清晰正文（含可直接复制发给 Agent 的提示词）."""
    if len(tasks) == 1:
        t = tasks[0]
        title = f"【定期维护提醒】{t['title']}"
        lines = [
            t["summary"],
            "",
            "建议处理清单：",
            *[f"  {idx}. {step}" for idx, step in enumerate(t.get("checklist") or [], 1)],
            "",
            f"维护手册：{t.get('runbook_path', RUNBOOK_REL_PATH)}（{t.get('runbook_section', '')}）",
            "",
            "可直接复制下方指令发给 Agent：",
            f"「{t.get('agent_prompt', '')}」",
        ]
        return title, "\n".join(lines)

    title = f"【定期维护提醒】当前有 {len(tasks)} 项例行维护到期"
    lines = ["以下维护事项已进入建议窗口（每个周期仅提醒一次）：", ""]
    for idx, t in enumerate(tasks, 1):
        lines.append(f"{idx}. {t['title']}")
        lines.append(f"   说明：{t['summary']}")
        lines.append(f"   发给 Agent：「{t.get('agent_prompt', '')}」")
        lines.append("")
    lines.append(f"完整执行步骤与红线见：{RUNBOOK_REL_PATH}")
    return title, "\n".join(lines).strip()
