"""离线季报解析脚本（Phase 1 A3 + Phase 3 联接季频持仓）：
从东财 JJGG + np-cnotice（stock/fund 双端点容错 + page_size 精准跳页）解析 2021Q1–2025Q4 季报中：
  1. §8.1 / §9.1「报告期内单一投资者持有基金份额比例达到或超过20%的情况」大额持有人表；
  2. 目标 ETF（如 510310/510330/159919/510500/512500/560010/159915/588080）自身 2026Q1–Q3 季报中
     精确披露的联接基金持仓份额（强制守恒校验、置 is_feeder=1 且 validation_eligible=0），
     辅以核心联接基金 np-cnotice 单行「基金投资」金额 + security[].stock 多份额去重，
     同步写入生产库 etf_aux_events(FEEDER_QUARTERLY)。

硬纪律：
  - 兼容汉字年份（如「二0二六年」「二零二五年」「二〇二四年」）；
  - 强制「期初 + 申购 - 赎回 = 期末」精确守恒校验，不通过者明确标记 parse_status='PARSE_FAILED'（绝不静默写入脏数）；
  - 仅写入 data/backtest_work.db 独立辅表 etf_quarterly_large_holders，绝不修改原有 7 张核心表；
  - 严禁把 2026Q1+ 季报 >=20% 表或任何联接基金行当汇金正触发（2026Q1+ 及 is_feeder=1 一律置 validation_eligible=0）；
  - 生产主链路 src/ 保持零 PDF 依赖，本脚本仅离线/按需运行。
"""

from __future__ import annotations

import argparse
from contextlib import closing
import io
import json
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.offline_paths import require_work_db
from src.config import DATA_DIR, load_watchlist
from src.disclosure_checks import (
    check_conservation,
    official_quarter_split_factor as _lookup_official_quarter_split_factor,
    share_number as _share_number,
    valid_quarter as _valid_quarter,
)
from src.fetchers.holdings_ann import dedup_feeder_notices_by_security

BT_DB = DATA_DIR / "backtest_work.db"

_CN_DIGIT_MAP = {
    "〇": "0",
    "零": "0",
    "O": "0",
    "o": "0",
    "一": "1",
    "二": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
}

_QUARTER_END_MAP = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}

def get_default_feeder_target_etfs() -> list[str]:
    """从 config/watchlist.yaml 动态加载全池 31 只宽基 ETF 代码，供离线季报精确联接份额解析使用."""
    try:
        cfg = load_watchlist()
        codes = [str(e["code"]).strip() for e in cfg.get("etfs", []) if e.get("code")]
        if codes:
            return codes
    except Exception:
        pass
    return [
        "510300", "510310", "510330", "159919", "510360",
        "510050", "510180", "510100", "510850",
        "510500", "512500", "159922", "510510",
        "512100", "159845", "560010", "159629", "159633",
        "159915", "159977", "159952",
        "588000", "588080", "588050",
        "563360", "159352", "159361", "159338", "512050",
        "560070", "560170",
    ]


# 覆盖 config/watchlist.yaml 全池 31 只宽基 ETF（离线 pdfplumber 精确抽取自身季报联接份额）
DEFAULT_FEEDER_TARGET_ETFS: list[str] = get_default_feeder_target_etfs()

_REPORT_END_SHARES_RE = re.compile(r"报告期期末基金份额总额(?:\(份\)|（份）)?([\d,]+(?:\.\d{2})?)")

# 目标 ETF 自身季报未达到 20% 门槛时，辅以对应核心联接基金 np-cnotice 单行「基金投资」金额 + security[].stock 去重
CORE_FEEDER_SUPPLEMENT_MAP: dict[str, list[str]] = {
    "510300": ["460300", "006131"],  # 华泰柏瑞沪深300ETF联接 A/C（多份额共用同份季报）
    "510050": ["001051", "005733"],  # 华夏上证50ETF联接 A/C
    "512100": ["011860", "011861"],  # 南方中证1000ETF联接 A/C
}

_CNOTICE_ENDPOINTS = (
    ("https://np-cnotice-stock.eastmoney.com/api/content/ann", "https://data.eastmoney.com/"),
    ("https://np-cnotice-fund.eastmoney.com/api/content/ann", "https://fund.eastmoney.com/"),
)

_HEADER_ONLY_CHARS = set("投资者类别序号持有基金份额比例达到或者超过的时间区间期初申购赎回占比况（）()%20 \t")
_ENTITY_START_HINTS = (
    "中国建设银行",
    "中国工商银行",
    "中国农业银行",
    "中国银行",
    "交通银行",
    "招商银行",
    "联接基金",
    "联接基",
    "华夏",
    "华 夏",
    "广发中",
    "南方中",
    "易方达",
    "嘉实",
    "富国",
)


def normalize_chinese_years(text: str) -> str:
    """将汉字年份（如 二0二六年、二零二五年、二〇二四年）规范化为 4 位阿拉伯年份."""
    if not text:
        return ""

    def _repl(m: re.Match[str]) -> str:
        raw = m.group(1)
        digits = "".join(_CN_DIGIT_MAP.get(ch, ch) for ch in raw)
        return f"{digits}年"

    return re.sub(r"([二〇零0Oo一二三四五六七八九0-9]{4})\s*年", _repl, text)


def parse_quarter_report_date(title: str) -> str | None:
    """从季报标题中解析标准季度末日期 YYYY-MM-DD（兼容汉字年份与阿拉伯数字）."""
    norm = normalize_chinese_years(title or "")
    m = re.search(r"(20\d{2})\s*年\s*第?\s*([1-4一二三四])\s*季度报告", norm)
    if not m:
        return None
    yr = int(m.group(1))
    q_raw = m.group(2)
    q_map = {"1": 1, "2": 2, "3": 3, "4": 4, "一": 1, "二": 2, "三": 3, "四": 4}
    q = q_map.get(q_raw)
    if not q:
        return None
    return f"{yr}-{_QUARTER_END_MAP[q]}"


def _parse_num_token(tok: str) -> float | None:
    s = (tok or "").strip().replace(",", "").replace(" ", "")
    if s in ("-", "--", "—", "－", "无"):
        return 0.0
    # 空白是缺失，不能和明确的横杠零值混淆。拒收 NaN/Inf、指数及多余符号。
    s = s.removesuffix("%")
    return float(s) if re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]+)?", s) else None


def _disp_col_map(line: str) -> list[int]:
    """构建字符下标 -> 等宽显示列坐标映射（CJK/非ASCII占2列，ASCII占1列）."""
    col = 0
    out: list[int] = []
    for ch in line:
        out.append(col)
        col += 2 if ord(ch) > 127 else 1
    out.append(col)
    return out


def _find_disp_x(line: str, substr: str) -> int | None:
    idx = line.find(substr)
    if idx < 0:
        return None
    cmap = _disp_col_map(line)
    return cmap[idx]


def _is_plausible_row(
    op: float,
    pu: float,
    re_v: float,
    cl: float,
    pct: float | None,
    official_split_factor: float | None = None,
) -> bool:
    """过滤移位脏行（如把百分比 58.93 错当期末份额或把碎片 55.00 错当赎回）."""
    ok, _ = check_conservation(op, pu, re_v, cl, official_split_factor=official_split_factor)
    if not ok:
        return False
    if max(op, pu, re_v, cl) < 1000.0:
        return False
    if cl > 0 and cl < 100.0 and pct is None:
        return False
    if pct is not None and (not _share_number(pct) or pct > 100):
        return False
    return True


def _report_total_from_page(text: str) -> float | None:
    # 先隔开末行独立的页码，再去空白。否则 510330 的 2026Q1 季报
    # 会把 19,437,549,828 和页码 13 拼成 1,943,754,982,813。
    body = re.sub(r"(?<=\d)\s*\n[ \t]*[0-9]{1,4}\s*\Z", "", text)
    match = _REPORT_END_SHARES_RE.search(re.sub(r"\s+", "", body))
    if not match:
        return None
    token = match.group(1)
    if "," in token and not re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{2})?", token):
        return None
    total = _parse_num_token(token)
    return total if _share_number(total) and total else None


def _extract_pdf_tables_and_end_shares(pdf_bytes: bytes) -> tuple[list[list[list[str]]], float | None]:
    """
    单次遍历官方季报 PDF，同时抽取：
      1. §8.1/§9.1「单一投资者>=20%」单元格表格（含跨页续表拼接）；
      2. §7/§8「报告期期末基金份额总额」精确总份额 S（供联接占比兼容核验 |100*closing_shares/S - pct| <= 0.01）。
    """
    try:
        import pdfplumber  # type: ignore
    except ImportError:
        return [], None
    merged_rows: list[list[str]] = []
    collecting = False
    done = False
    report_end_shares: float | None = None
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            n_pages = len(pdf.pages)
            target_indices: set[int] = set()
            page_texts: dict[int, str] = {}
            # §8.1/§9.1 位于报告后半部分，倒序去空白定位命中页及其前后邻页，同时抽取期末总份额 S
            for idx in range(n_pages - 1, -1, -1):
                raw_txt = pdf.pages[idx].extract_text() or ""
                compact = re.sub(r"\s+", "", raw_txt)
                page_texts[idx] = compact
                if report_end_shares is None and "报告期期末基金份额总额" in compact:
                    report_end_shares = _report_total_from_page(raw_txt)
                if (
                    "单一投资者" in compact
                    or "超过20%" in compact
                    or ("期初份额" in compact and "申购份额" in compact and "持有份额" in compact)
                ):
                    target_indices.add(idx)
                    if idx - 1 >= 0:
                        target_indices.add(idx - 1)
                    if idx + 1 < n_pages:
                        target_indices.add(idx + 1)
            for idx in sorted(target_indices):
                if done:
                    break
                page = pdf.pages[idx]
                for tb in page.extract_tables() or []:
                    cleaned = [
                        [re.sub(r"\s+", "", str(cell or "")) for cell in row]
                        for row in tb
                        if any(str(c or "").strip() for c in row)
                    ]
                    if not cleaned:
                        continue
                    max_cols = max(len(r) for r in cleaned)
                    if max_cols < 7:
                        continue
                    joined_tb = "".join("".join(r) for r in cleaned)
                    is_header_tb = (
                        (
                            "期初" in joined_tb
                            and "申购" in joined_tb
                            and "赎回" in joined_tb
                            and ("持有份额" in joined_tb or "时间区" in joined_tb or "投资者" in joined_tb)
                        )
                        or "报告期内持有基金份额变化情况" in joined_tb
                    )
                    if is_header_tb:
                        collecting = True
                        merged_rows.extend(cleaned)
                        if "产品特有风险" in joined_tb or "总计" in joined_tb or "合计" in joined_tb:
                            done = True
                            break
                    elif collecting:
                        merged_rows.extend(cleaned)
                        if "产品特有风险" in joined_tb or "总计" in joined_tb or "合计" in joined_tb:
                            done = True
                            break
                if collecting and not done:
                    compact_p = page_texts.get(idx) or re.sub(r"\s+", "", page.extract_text() or "")
                    if "产品特有风险" in compact_p or "备查文件目录" in compact_p:
                        done = True
    except Exception:
        return [], report_end_shares
    return ([merged_rows] if merged_rows else []), report_end_shares


def _extract_pdf_tables_from_bytes(pdf_bytes: bytes) -> list[list[list[str]]]:
    """兼容旧调用：返回官方季报 PDF 抽取出的 §8.1/§9.1 表格列表."""
    tables, _ = _extract_pdf_tables_and_end_shares(pdf_bytes)
    return tables


def _parse_rows_from_pdf_tables(
    tables: list[list[list[str]]],
    *,
    official_split_factor: float | None = None,
) -> list[dict[str, Any]]:
    """解析 pdfplumber 抽取出的 >=20% 单一投资者表（含跨页名称/数值续行拼接），跳过占位横杠行并强制守恒校验."""
    rows: list[dict[str, Any]] = []
    for tb in tables:
        header_idx = -1
        for i, r in enumerate(tb):
            joined = "".join(r)
            if ("期初" in joined and "申购" in joined and "赎回" in joined) or "报告期内持有基金份额变化情况" in joined:
                header_idx = i
                break
        if header_idx < 0:
            continue
        # 预合并跨页/跨行拆分的续行：
        #   - 显式跳过占位横杠行（如华泰柏瑞 ['个人', '-', '-', '-', '-', '-', '-', '-']），杜绝拼出 '1-' 崩溃；
        #   - 仅在序号列为空 '' 时逐列（跳过序号列）拼回上一数据行，完整修复名称跨页（510330/560010）与数值/日期跨页（510310/510050）。
        merged_data_rows: list[list[str]] = []
        for r in tb[header_idx + 1:]:
            if len(r) < 7:
                continue
            joined = "".join(r)
            if "总计" in joined or "合计" in joined or "产品特有风险" in joined:
                break
            if any(k in joined for k in ("期初", "申购", "赎回", "持有份额", "份额占比", "时间区", "超过20%")):
                continue
            if re.match(r"^\d+$", r[1]):
                merged_data_rows.append(list(r))
            elif r[1] in ("-", "--", "－", "—", "无"):
                continue
            elif r[1] == "" and merged_data_rows:
                if r[0] in ("机构", "个人") and all(c in ("", "-", "--", "－", "—", "无") for c in r[2:]):
                    continue
                prev = merged_data_rows[-1]
                for ci in range(min(len(prev), len(r))):
                    if ci == 1:
                        continue
                    if r[ci]:
                        prev[ci] = (prev[ci] or "") + r[ci]

        last_type = ""
        for r in merged_data_rows:
            seq_str = r[1]
            inv_type = r[0] or last_type
            if inv_type:
                last_type = inv_type
            period_str = r[2]
            # 跨页时 pdfplumber 会把表边框误分为空列。仅在余下恰为连续五列
            # 时移除两侧空列，不填补任何内部缺失，不猜测列顺序。
            if len(r) > 8:
                filled = [idx for idx in range(3, len(r)) if r[idx]]
                if len(filled) == 5 and filled[-1] - filled[0] == 4:
                    r = r[:3] + r[filled[0]:filled[-1] + 1]
            op = _parse_num_token(r[3])
            pu = _parse_num_token(r[4])
            re_v = _parse_num_token(r[5])
            cl = _parse_num_token(r[6])
            pct = _parse_num_token(r[7]) if len(r) >= 8 else None
            ok, diff = check_conservation(op, pu, re_v, cl, official_split_factor=official_split_factor)
            plausible = (
                ok
                and op is not None
                and pu is not None
                and re_v is not None
                and cl is not None
                and _is_plausible_row(op, pu, re_v, cl, pct, official_split_factor=official_split_factor)
            )
            rows.append(
                {
                    "investor_type": inv_type or "机构",
                    "seq": int(seq_str),
                    "period_span": period_str,
                    "opening_shares": op,
                    "purchase_shares": pu,
                    "redemption_shares": re_v,
                    "closing_shares": cl,
                    "closing_ratio_pct": pct,
                    "is_feeder": 1 if ("联接" in (inv_type or "") or "联结" in (inv_type or "")) else 0,
                    "parse_status": "OK" if plausible else "PARSE_FAILED",
                    "conservation_diff": round(diff, 4) if diff != float("inf") else None,
                    "parse_method": "pdfplumber",
                }
            )
    return rows


def _extract_tokens_for_block(block_lines: list[str]) -> list[str]:
    """
    针对单行/紧凑格式的 np-cnotice 文本块提取 5 个数值列：
      - 拆分粘连的日期与份额（YYYYMMDD~YYYYMMDD + 数字、YYYY-MM-DD + 数字、YYYYMMDD- + 数字）；
      - 拆分粘连的 2 位小数与下一个数字（如 26,984,328,144.0010,874,146,830.00）；
      - 拆分粘连的占位符 '-' 或 '0' 与紧邻千分位份额（如 '    -37,858,474,974.00'、'    032,603,316,059.00'）。
    """
    full_block = "\n".join(block_lines)
    # 若存在明显跨行折断的数字碎片（行尾逗号 / 单小数位 / 末尾小数点），说明为窄列折行表，不走单行拼接
    for ln in block_lines:
        if re.search(r"\d,\s*$|(?:\d,\d{1,2})\s+\d|\d\.\s*$", ln):
            return []

    cleaned = re.sub(r"(20\d{2}-\d{2}-\d{2})(?=\d)", r"\1 ", full_block)
    cleaned = re.sub(r"(20\d{6}\s*[~～\-]\s*20\d{6})(?=\d)", r"\1 ", cleaned)
    cleaned = re.sub(r"(20\d{6}[-;])(?=\d)", r"\1 ", cleaned)
    cleaned = re.sub(r"(\.\d{2})(?=\d)", r"\1 ", cleaned)
    cleaned = re.sub(r"(\s)-(?=\d{1,3}(?:,\d{3})+(?:\.\d+)?)", r"\1- ", cleaned)
    cleaned = re.sub(r"(\s)0(?=\d{1,3}(?:,\d{3})+\.\d{2})", r"\g<1>0 ", cleaned)

    # 去除日期区间字符串避免干扰数字提取
    no_dates = re.sub(
        r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s*[~～\-至到]+\s*20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日;?",
        " ",
        cleaned,
    )
    no_dates = re.sub(r"20\d{2}-\d{2}-\d{2}\s*(?:至|~|～|-)?\s*(?:20\d{2}-\d{2}-\d{2})?;?", " ", no_dates)
    no_dates = re.sub(r"20\d{6}\s*[-~～]\s*20\d{6};?", " ", no_dates)
    no_dates = re.sub(r"20\d{6}[-,;]*", " ", no_dates)

    toks = re.findall(
        r"(?:\d{1,3}(?:,\d{3})+\.\d+|\d+\.\d+%?|(?<=[\s])(?:0|[-－—])(?=[\s]|$))",
        " " + no_dates + " ",
    )
    return toks


def _extract_column_wrapped_numbers(
    block_lines: list[str],
    *,
    min_num_x: int = 25,
) -> list[float]:
    """
    处理易方达/富国/广发/嘉实/华泰柏瑞窄列折行表格：按字符显示列区间重叠将垂直对齐的片段拼回完整数字：
      - 利用表头「期初」列坐标 min_num_x 精准屏蔽左侧时间区间列折行日期（如 '722-20260729,2' / '8-18;2026-09-21;2'）；
      - 忽略孤立的 '%' 符号行（易方达常将 '%' 折到占比下一行）；
      - 同一行的两个片段绝不合并；占位符 '-'/'－'/'—' 绝不与数字片段合并。
    """
    frags: list[tuple[int, int, int, str]] = []  # (line_idx, d_start, d_end, val)
    for line_idx, ln in enumerate(block_lines):
        # 严格保持等显示宽度掩码日期串（含跨行截断如 '20260729,2' / '20260820-2'），避免左侧宽日期溢入 min_num_x
        masked = re.sub(
            r"20\d{2}-\d{2}-\d{2}(?:\s*至)?|20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}(?:\s*日|(?![,.\d]))|20\d{2}\s*年\s*\d{1,2}\s*月|日\s*[~～\-至]\s*20\d{2}\s*年\s*\d{1,2}\s*月|\d{1,2}\s*日|[~～至]|20\d{6}[-,;](?:20?\d{0,4})?|20\d{6}",
            lambda m: "".join("  " if ord(ch) > 127 else " " for ch in m.group(0)),
            ln,
        )
        col_map = _disp_col_map(masked)
        for m in re.finditer(r"([0-9,.\-－—]+%?)", masked):
            val = m.group(1)
            if val in ("%", "."):
                continue
            d_start = col_map[m.start()]
            d_end = col_map[m.end()]
            if d_start < min_num_x:
                continue
            if val in ("-", "--", "－", "—") and d_start < min_num_x + 2:
                continue
            frags.append((line_idx, d_start, d_end, val))

    if not frags:
        return []

    _DASHES = {"-", "--", "－", "—"}
    clusters: list[list[Any]] = []  # [c_start, c_end, used_lines_set, parts, is_dash]
    for line_idx, d_start, d_end, val in frags:
        is_dash = val in _DASHES
        best_idx = -1
        best_dist = 1e9
        for idx, (cs, ce, used_lines, parts, c_is_dash) in enumerate(clusters):
            if line_idx in used_lines:
                continue
            if is_dash or c_is_dash:
                continue
            overlaps = (d_start < ce) and (d_end > cs)
            mid_dist = abs(((d_start + d_end) / 2.0) - ((cs + ce) / 2.0))
            if overlaps or mid_dist <= 3.5:
                if mid_dist < best_dist:
                    best_dist = mid_dist
                    best_idx = idx
        if best_idx >= 0:
            cs, ce, used_lines, parts, _ = clusters[best_idx]
            used_lines.add(line_idx)
            parts.append(val)
            clusters[best_idx][0] = min(cs, d_start)
            clusters[best_idx][1] = max(ce, d_end)
        else:
            clusters.append([d_start, d_end, {line_idx}, [val], is_dash])

    clusters.sort(key=lambda x: x[0])
    nums: list[float] = []
    for _, _, _, parts, _ in clusters:
        joined = "".join(parts)
        v = _parse_num_token(joined)
        if v is not None:
            nums.append(v)
    # 若重叠聚类得到多余列或仅少量列，尝试同行等列有序垂直拼接（如 510300 2022Q2 左右轻微错位）
    lines_frags: dict[int, list[str]] = {}
    for line_idx, _, _, val in frags:
        lines_frags.setdefault(line_idx, []).append(val)
    if len(nums) != 5 and lines_frags:
        counts = [len(v) for v in lines_frags.values()]
        if len(counts) >= 2 and all(c == counts[0] for c in counts) and counts[0] in (4, 5):
            ordered_cols = [
                "".join(lines_frags[li][ci] for li in sorted(lines_frags.keys()))
                for ci in range(counts[0])
            ]
            alt_nums = [_parse_num_token(tok) for tok in ordered_cols]
            if all(v is not None for v in alt_nums):
                return [float(v) for v in alt_nums if v is not None]
    return nums


def _line_has_numeric_zone_data(ln: str, min_num_x: int) -> bool:
    if not ln.strip():
        return False
    cmap = _disp_col_map(ln)
    for m in re.finditer(r"(\d[\d,.]+|(?<=[\s])[-－—](?=[\s]|$))", ln):
        if cmap[m.start()] >= min_num_x:
            return True
    return False


def _detect_seq_in_line(
    ln: str,
    *,
    seq_col_x: int | None,
    num_col_x: int | None,
) -> int | None:
    """利用表头「序号」列坐标在左侧区域识别独立记录序号（1~20），严防日期/代码数字误判."""
    if not ln.strip():
        return None
    cmap = _disp_col_map(ln)
    max_x = (seq_col_x + 9) if seq_col_x is not None else 24
    if num_col_x is not None:
        max_x = min(max_x, max(4, num_col_x - 3))

    best_seq: int | None = None
    best_dist = 1e9
    for m in re.finditer(r"\d{1,2}", ln):
        s_i, e_i = m.start(), m.end()
        d_start = cmap[s_i]
        if d_start > max_x:
            break
        if seq_col_x is not None and d_start < max(0, seq_col_x - 8):
            continue
        prev_ch = ln[s_i - 1] if s_i > 0 else " "
        next_ch = ln[e_i] if e_i < len(ln) else " "
        # 紧邻数字/标点/日期单位的绝非序号（允许 510300 2022Q2 的 '机1 ' 紧接中文）
        if prev_ch.isdigit() or prev_ch in "-/.~～,年月日":
            continue
        if next_ch.isdigit() or next_ch in "-/.~～,%E股亿万号年月日":
            continue
        # 严防 '30 日' / '07 日' / '09 月' / '01 年'，但允许易方达 '1  日~2026 年'（序号紧接折行 '日~'）
        if re.match(r"^\s*[年月日](?![~～\-至])", ln[e_i:]):
            continue
        # 若紧跟在 '年'/'月' 后（如 '2025 年 04 月 01' 中的 04/01），绝非序号
        if re.search(r"[年月]\s*$", ln[:s_i]):
            continue
        val = int(m.group(0))
        if not (1 <= val <= 20):
            continue
        dist = abs(d_start - (seq_col_x if seq_col_x is not None else 6))
        if dist < best_dist:
            best_dist = dist
            best_seq = val
    return best_seq


def _extract_left_text(block_lines: list[str], cutoff_x: int) -> str:
    parts: list[str] = []
    for ln in block_lines:
        cmap = _disp_col_map(ln)
        chars: list[str] = []
        for i, ch in enumerate(ln):
            if cmap[i] < cutoff_x:
                chars.append(ch)
            else:
                break
        seg = re.sub(r"\s+", "", "".join(chars))
        if seg:
            parts.append(seg)
    return "".join(parts)


def parse_large_holders_from_text(
    full_text: str,
    *,
    official_split_factor: float | None = None,
) -> list[dict[str, Any]]:
    """
    从季报全文（已规范化汉字年份）解析「单一投资者持有基金份额比例达到或超过 20%」表格，
    强制执行「期初 + 申购 - 赎回 = 期末」精确守恒校验，不通过者明确标记 PARSE_FAILED。
    """
    text = normalize_chinese_years(full_text or "")
    m_start = re.search(r"单一投资者持有基金份额比例达到或超过\s*20%", text)
    if not m_start:
        return []
    section = text[m_start.start(): m_start.start() + 7000]
    m_end = re.search(
        r"(产品特有风险|8\.2\s|9\.2\s|§\s*9|§\s*10|影响投资者决策的其他重要信息|注\s*[:：]\s*本基金本报告期内无)",
        section,
    )
    if m_end:
        section = section[:m_end.start()]
    if re.search(
        r"(不适用|无此情况|未出现单一投资者|不存在单一投资者|未有单一投资者|无需要披露的单一投资者|不存在达到或超过\s*20%)",
        section,
    ):
        return []

    raw_lines = [ln.rstrip() for ln in section.splitlines()]

    # 1. 定位表头范围与「序号」「期初」显示列坐标
    seq_col_x: int | None = None
    num_col_x: int | None = None
    body_start = 0
    seen_header_kw = False
    for i, ln in enumerate(raw_lines):
        st = ln.strip()
        if not st:
            continue
        if i == 0 and "单一投资者" in st:
            body_start = i + 1
            continue
        # 一旦碰到首条正文特征（年份/千分位大额份额/已知持有人开头），表头结束
        if seen_header_kw and (
            re.search(r"20\d{2}|\d,\d{3}", st)
            or any(st.startswith(h) for h in ("机构", "个人", "联接", "机1", "机 ", "中国建设银行", "中国工商银行", "华 夏", "华夏", "广发中"))
        ):
            break
        is_hdr_kw = any(
            k in st
            for k in ("报告期内", "投资者", "序号", "期初", "期 初", "申购", "赎回", "赎 回", "持有份", "份额占", "时间区", "超过 20%", "超过20%", "（%）", "份额", "区间")
        )
        is_hdr_frag = seen_header_kw and bool(st) and all(ch in _HEADER_ONLY_CHARS for ch in st)
        if is_hdr_kw or is_hdr_frag:
            seen_header_kw = True
            body_start = i + 1
            if seq_col_x is None:
                sx = _find_disp_x(ln, "序号")
                if sx is None:
                    sx = _find_disp_x(ln, "序")
                if sx is not None:
                    seq_col_x = sx
            if num_col_x is None:
                nx = _find_disp_x(ln, "期初")
                if nx is None:
                    nx = _find_disp_x(ln, "期 初")
                if nx is not None:
                    num_col_x = nx
        elif seen_header_kw:
            break

    # 截断总计/合计之后
    raw_body: list[str] = []
    for ln in raw_lines[body_start:]:
        if "总计" in ln or "合计" in ln:
            break
        raw_body.append(ln)
    if not any(ln.strip() for ln in raw_body):
        return []

    min_num_x = max(16, num_col_x - 3) if num_col_x is not None else 25

    # 2. 用表头「序号」坐标定位全部记录的 seq 行
    seq_hits: list[tuple[int, int]] = []  # (raw_body_idx, seq_num)
    for idx, ln in enumerate(raw_body):
        sq = _detect_seq_in_line(ln, seq_col_x=seq_col_x, num_col_x=num_col_x)
        if sq is not None:
            seq_hits.append((idx, sq))

    if not seq_hits:
        return []

    # 3. 按 seq_hits 精确切分每条记录对应的文本块（兼容上下折行与宽/窄列格式）
    split_points: list[int] = [0]
    for k in range(len(seq_hits) - 1):
        idx_a = seq_hits[k][0]
        idx_b = seq_hits[k + 1][0]
        chosen_split = idx_b
        # 在 (idx_a + 1 .. idx_b - 1) 中寻找新记录首行：
        # 优先匹配新持有人实体起始行（如 中国工商银行/中国建设银行/联接基金）；
        # 其次匹配空行后带起始日期或新行期初折行数字的顶部行
        seen_blank_after_a = False
        for j in range(idx_a + 1, idx_b):
            ln_j = raw_body[j]
            st_j = ln_j.strip()
            if not st_j:
                seen_blank_after_a = True
                continue
            if any(st_j.startswith(h) for h in _ENTITY_START_HINTS):
                chosen_split = j
                break
            has_start_date = bool(
                re.search(r"(?<!日[~～\-])20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}", ln_j)
                or re.search(r"20\d{2}-\d{2}-\d{2}\s*至|20\d{6}-", ln_j)
            )
            has_num_j = _line_has_numeric_zone_data(ln_j, min_num_x)
            if has_start_date and (has_num_j or seen_blank_after_a):
                chosen_split = j
                break
            if seen_blank_after_a and has_num_j:
                chosen_split = j
                break
        split_points.append(chosen_split)
    split_points.append(len(raw_body))

    parsed_rows: list[dict[str, Any]] = []
    last_inv_type = "机构"
    for k, (seq_idx, seq_num) in enumerate(seq_hits):
        b_start, b_end = split_points[k], split_points[k + 1]
        b_lines = [ln for ln in raw_body[b_start:b_end] if ln.strip()]
        if not b_lines:
            continue

        # 识别持有人类别与联接基金标记（严格截断在序号列之前，避免右侧日期数字插入拆字如 TF联+接）
        left_cutoff = seq_col_x if (seq_col_x is not None and seq_col_x >= 4) else 14
        left_compact = _extract_left_text(b_lines, left_cutoff)
        all_compact = re.sub(r"\s+", "", "".join(b_lines))
        is_feeder = 1 if ("联接" in left_compact or "联接" in all_compact) else 0
        if is_feeder:
            # 提取清晰可读的联接标签（去除孤立序号数字）
            clean_lbl = re.sub(r"\d+$", "", left_compact).strip()
            inv_type = clean_lbl if ("联接" in clean_lbl and len(clean_lbl) <= 48) else "联接基金"
            last_inv_type = inv_type
        elif "机构" in left_compact or "机构" in all_compact[:40] or ("机" in left_compact and "构" in left_compact):
            inv_type = "机构"
            last_inv_type = "机构"
        elif "个人" in left_compact:
            inv_type = "个人"
            last_inv_type = "个人"
        else:
            inv_type = last_inv_type

        # 方法 1：紧凑单行解析
        candidates: list[tuple[float, float, float, float, float | None, bool, float, str]] = []
        toks = _extract_tokens_for_block(b_lines)
        cand_nums = [x for x in (_parse_num_token(t) for t in toks) if x is not None]
        if len(cand_nums) >= 4:
            op, pu, re_v, cl = cand_nums[0], cand_nums[1], cand_nums[2], cand_nums[3]
            pct = cand_nums[4] if len(cand_nums) >= 5 else None
            ok, diff = check_conservation(op, pu, re_v, cl, official_split_factor=official_split_factor)
            valid = _is_plausible_row(op, pu, re_v, cl, pct, official_split_factor=official_split_factor)
            candidates.append((op, pu, re_v, cl, pct, valid, diff, "text_inline"))

        # 方法 2：表头列坐标引导的垂直折行重组解析
        col_nums = _extract_column_wrapped_numbers(b_lines, min_num_x=min_num_x)
        if len(col_nums) >= 4:
            op2, pu2, re2, cl2 = col_nums[0], col_nums[1], col_nums[2], col_nums[3]
            pct2 = col_nums[4] if len(col_nums) >= 5 else None
            ok2, diff2 = check_conservation(op2, pu2, re2, cl2, official_split_factor=official_split_factor)
            valid2 = _is_plausible_row(op2, pu2, re2, cl2, pct2, official_split_factor=official_split_factor)
            candidates.append((op2, pu2, re2, cl2, pct2, valid2, diff2, "text_col_wrap"))

        best: tuple[float, float, float, float, float | None, bool, float, str] | None = None
        valid_cands = [c for c in candidates if c[5]]
        if valid_cands:
            # 优先选择包含有效正比例且守恒误差最小的候选
            valid_cands.sort(key=lambda c: (0 if (c[4] is not None and c[4] > 0) else 1, c[6]))
            best = valid_cands[0]
        elif candidates:
            best = candidates[0]

        if best is None:
            parsed_rows.append(
                {
                    "investor_type": inv_type,
                    "seq": seq_num,
                    "period_span": " ".join(b_lines)[:120],
                    "opening_shares": None,
                    "purchase_shares": None,
                    "redemption_shares": None,
                    "closing_shares": None,
                    "closing_ratio_pct": None,
                    "is_feeder": is_feeder,
                    "parse_status": "PARSE_FAILED",
                    "conservation_diff": None,
                    "parse_method": "none",
                }
            )
            continue

        op, pu, re_v, cl, pct, valid, diff, method = best
        period_hits = re.findall(
            r"20\d{6}[-~]20\d{6}|20\d{2}-\d{2}-\d{2}|20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日",
            " ".join(b_lines),
        )
        parsed_rows.append(
            {
                "investor_type": inv_type,
                "seq": seq_num,
                "period_span": " ".join(period_hits)[:120],
                "opening_shares": op,
                "purchase_shares": pu,
                "redemption_shares": re_v,
                "closing_shares": cl,
                "closing_ratio_pct": pct,
                "is_feeder": is_feeder,
                "parse_status": "OK" if valid else "PARSE_FAILED",
                "conservation_diff": round(diff, 4) if diff != float("inf") else None,
                "parse_method": method,
            }
        )
    return parsed_rows


def parse_feeder_fund_investment_amount(notice_text: str) -> float | None:
    """从联接基金季报 np-cnotice 文本 §5.1 资产组合表提取单行「基金投资」公允价值金额（元）."""
    text = normalize_chinese_years(notice_text or "")
    # 优先匹配资产组合表标准编号行（如 '2    基金投资   1,343,246,637.97'），防正文误匹配
    m = re.search(r"(?:^|\n)\s*\d+\s+基金投资\s+([\d,]+(?:\.\d+)?)", text)
    if not m:
        m = re.search(r"基金投资\s+([\d,]+(?:\.\d+)?)", text)
    if not m:
        return None
    return _parse_num_token(m.group(1))


def _fetch_cnotice_page(
    session: requests.Session,
    art_code: str,
    page_index: int,
    *,
    pause_s: float = 0.12,
) -> dict[str, Any]:
    """
    双端点容错抓取东财公告分页（np-cnotice-stock 主用 + np-cnotice-fund 兜底）：
      - 显式处理 HTTP 429/503/514/567 与非 JSON WAF 响应，指数退避并切换端点。
    """
    for attempt in range(4):
        for url, ref in _CNOTICE_ENDPOINTS:
            try:
                r = session.get(
                    url,
                    params={"art_code": art_code, "client_source": "web", "page_index": page_index},
                    headers={"Referer": ref},
                    timeout=12,
                )
                if r.status_code in (429, 503, 514, 567) or not r.text.strip().startswith("{"):
                    continue
                data = (r.json() or {}).get("data") or {}
                if data:
                    if pause_s > 0:
                        time.sleep(pause_s)
                    return data
            except Exception:
                continue
        time.sleep(0.8 * (attempt + 1))
    return {}


def _fetch_jjgg_quarter_notices(
    session: requests.Session,
    code: str,
    *,
    min_year: int,
    max_year: int,
) -> dict[str, dict[str, Any]]:
    """分页拉取 JJGG type=3 全部季度报告公告（自动遍历直至覆盖 min_year）."""
    all_items: list[dict[str, Any]] = []
    for page_idx in range(1, 8):
        items: list[dict[str, Any]] = []
        for attempt in range(3):
            try:
                r = session.get(
                    "https://api.fund.eastmoney.com/f10/JJGG",
                    params={"fundcode": code, "pageIndex": page_idx, "pageSize": 50, "type": 3},
                    headers={"Referer": f"https://fundf10.eastmoney.com/jjgg_{code}.html"},
                    timeout=12,
                )
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    items = (r.json() or {}).get("Data") or []
                    break
            except Exception:
                pass
            time.sleep(0.6 * (attempt + 1))
        if not items:
            break
        all_items.extend(items)
        oldest_pub = str(items[-1].get("PUBLISHDATEDesc") or items[-1].get("PUBLISHDATE") or "")[:10]
        if len(items) < 50 or (len(oldest_pub) == 10 and oldest_pub < f"{min_year}-01-01"):
            break

    q_notices: dict[str, dict[str, Any]] = {}
    for it in all_items:
        title = str(it.get("TITLE") or "").strip()
        if "季度报告" not in title or "摘要" in title:
            continue
        if any(k in title for k in ("更正", "提示性公告", "延期", "更新")):
            continue
        rd = parse_quarter_report_date(title)
        if not rd:
            continue
        yr = int(rd[:4])
        if yr < min_year or yr > max_year:
            continue
        if rd not in q_notices:
            q_notices[rd] = it
    return q_notices


def _fetch_csrc_eid_quarter_reports(
    session: requests.Session,
    code: str,
    *,
    min_year: int,
    max_year: int,
) -> dict[str, dict[str, Any]]:
    """
    从中国证监会基金电子披露官网（eid.csrc.gov.cn）查询指定 ETF 的全部官方季度报告列表：
      - 法定官方源，支持 2021Q1–2026Q3 全量稳定分页与官方 PDF 直下，彻底规避东财历史冷门公告 HTTP 567 限频。
    """
    q_reports: dict[str, dict[str, Any]] = {}
    headers = {"Referer": "http://eid.csrc.gov.cn/fund/disclose/advanced_search.html"}
    for start in range(0, 100, 20):
        ao = [
            {"name": "sEcho", "value": 1},
            {"name": "iDisplayStart", "value": start},
            {"name": "iDisplayLength", "value": 20},
            {"name": "reportType", "value": "FB030"},
            {"name": "fundCode", "value": code},
            {"name": "reportYear", "value": ""},
            {"name": "fundCompanyShortName", "value": ""},
            {"name": "fundShortName", "value": ""},
            {"name": "fundType", "value": ""},
            {"name": "startUploadDate", "value": ""},
            {"name": "endUploadDate", "value": ""},
        ]
        js: dict[str, Any] = {}
        for attempt in range(3):
            try:
                r = session.post(
                    "http://eid.csrc.gov.cn/fund/disclose/advanced_search_report.do",
                    data={"aoData": json.dumps(ao)},
                    headers=headers,
                    timeout=15,
                )
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    js = r.json() or {}
                    break
            except Exception:
                pass
            time.sleep(0.5 * (attempt + 1))
        aa = js.get("aaData") or []
        if not aa:
            break
        min_yr_seen = 9999
        for rec in aa:
            desp = str(rec.get("reportDesp") or "").strip()
            yr_str = str(rec.get("reportYear") or "").strip()
            if "摘要" in desp or "更正" in desp or "季度报告" not in desp:
                continue
            rd = parse_quarter_report_date(f"{yr_str}年{desp}")
            if not rd:
                continue
            yr = int(rd[:4])
            if yr < min_yr_seen:
                min_yr_seen = yr
            if yr < min_year or yr > max_year:
                continue
            iid = str(rec.get("uploadInfoId") or "").strip()
            if not iid:
                continue
            pub_d = str(rec.get("reportSendDate") or rec.get("uploadDate") or "")[:10]
            if rd not in q_reports:
                q_reports[rd] = {
                    "upload_id": iid,
                    "published_at": pub_d,
                    "title": f"{code} {yr_str}年{desp}",
                    "pdf_url": f"http://eid.csrc.gov.cn/fund/disclose/instance_show_pdf_id.do?instanceid={iid}",
                }
        total_rec = int(js.get("iTotalRecords") or 0)
        if len(aa) < 20 or start + 20 >= total_rec or min_yr_seen < min_year:
            break
    return q_reports


def fetch_and_parse_quarterly_for_code(
    code: str,
    *,
    session: requests.Session,
    min_year: int = 2021,
    max_year: int = 2025,
    try_pdf: bool = True,
    reviewed: dict[tuple[str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """
    拉取并解析单只 ETF 在 [min_year, max_year] 间的季报 >=20% 大额持有人表：
      - 若离线环境安装了 pdfplumber 且 try_pdf=True，优先走中国证监会基金电子披露官网（eid.csrc.gov.cn）
        下载官方季报 PDF 抽取单元格结构化表格（零 567 限频、完整覆盖 2021Q1–2026Q3）；
      - 缺口季度或无 pdfplumber 环境自动回落至东财 JJGG + np-cnotice 双端点列感知纯文本解析；
      - 严格红线：2026Q1+、联接基金行（is_feeder=1）及任何 PARSE_FAILED 行永远 validation_eligible=0。
    """
    has_pdfplumber = False
    if try_pdf:
        try:
            import pdfplumber  # noqa: F401

            has_pdfplumber = True
        except ImportError:
            has_pdfplumber = False

    out_rows: list[dict[str, Any]] = []
    covered_rds: set[str] = set()

    def mark_reviewed(rd: str, pub: str, rows: list[dict[str, Any]], *, explicit_empty: bool = False) -> None:
        # 清理旧序号必须有明确的 PDF 依据。网络空包、解析不完整或纯文本回退不代表持有消失。
        if reviewed is None or not _valid_quarter(rd, pub):
            return
        if explicit_empty or (rows and all(
            row.get("parse_method") == "pdfplumber" and row.get("parse_status") == "OK"
            and _share_number(row.get("report_end_shares")) and row["report_end_shares"] > 0 for row in rows
        )):
            reviewed[code, rd] = pub

    # 通道 1：中国证监会基金电子披露官网官方 PDF（零限频、精准单元格提取）
    if has_pdfplumber:
        csrc_reports = _fetch_csrc_eid_quarter_reports(session, code, min_year=min_year, max_year=max_year)
        for rd, info in sorted(csrc_reports.items()):
            pdf_bytes = b""
            for attempt in range(3):
                try:
                    rp = session.get(
                        info["pdf_url"],
                        headers={"Referer": "http://eid.csrc.gov.cn/fund/disclose/advanced_search.html"},
                        timeout=20,
                    )
                    if rp.status_code == 200 and rp.content[:4] == b"%PDF":
                        pdf_bytes = rp.content
                        break
                except Exception:
                    pass
                time.sleep(0.5 * (attempt + 1))
            if not pdf_bytes:
                continue
            tbs, report_end_shares = _extract_pdf_tables_and_end_shares(pdf_bytes)
            off_sf = _lookup_official_quarter_split_factor(code, rd)
            parsed = _parse_rows_from_pdf_tables(tbs, official_split_factor=off_sf) if tbs else []
            if report_end_shares is not None:
                for row in parsed:
                    row["report_end_shares"] = report_end_shares
            has_ok = any(row.get("parse_status") == "OK" for row in parsed)
            explicit_no_disclosure = False
            if not has_ok and not parsed:
                # 仅当 PDF 正文明确声明“无单一投资者达到或超过20%/不适用”时才视为已覆盖，否则允许回落通道 2 东财补齐！
                try:
                    import pdfplumber as _pdfp
                    with _pdfp.open(io.BytesIO(pdf_bytes)) as _pdf:
                        tail_pdf_txt = "\n".join((p.extract_text() or "") for p in _pdf.pages[-4:])
                    explicit_no_disclosure = bool(re.search(
                        r"(?:不存在|未出现|无)单一投资者持有(?:本基金|基金)?份额[^。]{0,28}20[%％]"
                        r"|单一投资者持有(?:本基金|基金)?份额[^。]{0,28}20[%％]的情况(?:无[。.]|不适用)",
                        re.sub(r"\s+", "", tail_pdf_txt),
                    ))
                except Exception:
                    pass
            mark_reviewed(rd, info["published_at"], parsed, explicit_empty=explicit_no_disclosure)
            if has_ok or explicit_no_disclosure:
                covered_rds.add(rd)
            if not has_ok:
                # 通道 1 未解析出任何 OK 行时，不写入残缺失败行以等待通道 2 东财回退尝试
                continue
            for row in parsed:
                is_fdr = int(row.get("is_feeder") or 0)
                is_inst = str(row.get("investor_type") or "").strip() == "机构"
                validation_eligible = (
                    1 if (rd <= "2025-12-31" and row.get("parse_status") == "OK" and is_fdr == 0 and is_inst) else 0
                )
                out_rows.append(
                    {
                        "code": code,
                        "report_date": rd,
                        "published_at": info["published_at"],
                        "art_code": f"csrc:{info['upload_id']}",
                        "title": info["title"],
                        "attach_url": info["pdf_url"],
                        "validation_eligible": validation_eligible,
                        **row,
                    }
                )

    # 通道 2：东财 JJGG + np-cnotice 补齐未覆盖季度（或无 pdfplumber 环境主通道）
    q_notices = _fetch_jjgg_quarter_notices(session, code, min_year=min_year, max_year=max_year)
    for rd, it in sorted(q_notices.items()):
        if rd in covered_rds:
            continue
        art_code = str(it.get("ID") or "").strip()
        pub_d = str(it.get("PUBLISHDATEDesc") or it.get("PUBLISHDATE") or "")[:10]
        title = str(it.get("TITLE") or "").strip()

        d1 = _fetch_cnotice_page(session, art_code, 1)
        if not d1:
            continue
        nd = str(d1.get("notice_date") or "")[:10]
        if len(nd) == 10:
            pub_d = nd
        attach_url = str(d1.get("attach_url") or "")
        try:
            page_size = int(d1.get("page_size") or 1)
        except (ValueError, TypeError, OverflowError):
            continue
        if not 1 <= page_size <= 200:
            continue
        page_cache: dict[int, str] = {1: str(d1.get("notice_content") or "")}

        tail_pages = list(range(max(1, page_size - 1), page_size + 1))
        for pi in tail_pages:
            if pi not in page_cache:
                dp = _fetch_cnotice_page(session, art_code, pi)
                page_cache[pi] = str(dp.get("notice_content") or "")
        tail_txt = "".join(page_cache.get(pi, "") for pi in sorted(tail_pages))
        if "单一投资者" not in tail_txt and page_size > 2:
            for pi in range(page_size - 2, 1, -1):
                if pi not in page_cache:
                    dp = _fetch_cnotice_page(session, art_code, pi)
                    page_cache[pi] = str(dp.get("notice_content") or "")
                tail_txt = "".join(page_cache.get(p, "") for p in sorted(page_cache.keys()))
                if "单一投资者" in page_cache.get(pi, ""):
                    break

        parsed = []
        off_sf_2 = _lookup_official_quarter_split_factor(code, rd)
        # 从公告编号构造固定来源，避免跟随响应里的任意下载地址。
        pdf_url_fallback = f"https://pdf.dfcfw.com/pdf/H2_{art_code}_1.pdf" if re.fullmatch(r"AN[0-9]+", art_code) else ""
        if has_pdfplumber and pdf_url_fallback:
            try:
                rp = session.get(pdf_url_fallback, headers={"Referer": "https://fund.eastmoney.com/"}, timeout=20)
                if rp.status_code == 200 and rp.content[:4] == b"%PDF":
                    tbs, report_end_shares_2 = _extract_pdf_tables_and_end_shares(rp.content)
                    if tbs:
                        parsed = _parse_rows_from_pdf_tables(tbs, official_split_factor=off_sf_2)
                        if report_end_shares_2 is not None:
                            for row in parsed:
                                row["report_end_shares"] = report_end_shares_2
            except Exception:
                pass
        mark_reviewed(rd, pub_d, parsed)
        if not parsed and tail_txt:
            parsed = parse_large_holders_from_text(tail_txt, official_split_factor=off_sf_2)

        for row in parsed:
            is_fdr = int(row.get("is_feeder") or 0)
            is_inst = str(row.get("investor_type") or "").strip() == "机构"
            validation_eligible = (
                1 if (rd <= "2025-12-31" and row.get("parse_status") == "OK" and is_fdr == 0 and is_inst) else 0
            )
            out_rows.append(
                {
                    "code": code,
                    "report_date": rd,
                    "published_at": pub_d,
                    "art_code": art_code,
                    "title": title,
                    "attach_url": attach_url,
                    "validation_eligible": validation_eligible,
                    **row,
                }
            )
    return out_rows


def fetch_feeder_supplement_events(
    session: requests.Session,
    feeder_map: dict[str, list[str]] | None = None,
    *,
    min_year: int = 2026,
    max_year: int = 2026,
) -> list[dict[str, Any]]:
    """
    针对自身季报中联接份额 <20% 的核心宽基 ETF（如 510300/510050/512100），
    从对应联接基金季报 np-cnotice 提取单行「基金投资」公允价值金额并按 security[].stock 去重多份额（A/C/I）。
    """
    fmap = feeder_map or CORE_FEEDER_SUPPLEMENT_MAP
    events: list[dict[str, Any]] = []
    for target_etf, feeder_codes in fmap.items():
        raw_notices: list[dict[str, Any]] = []
        for fc in feeder_codes:
            q_notices = _fetch_jjgg_quarter_notices(session, fc, min_year=min_year, max_year=max_year)
            for rd, it in sorted(q_notices.items()):
                art = str(it.get("ID") or "").strip()
                pub_d = str(it.get("PUBLISHDATEDesc") or it.get("PUBLISHDATE") or "")[:10]
                d1 = _fetch_cnotice_page(session, art, 1)
                if not d1:
                    continue
                nd = str(d1.get("notice_date") or "")[:10]
                if len(nd) == 10:
                    pub_d = nd
                stocks = sorted(
                    {
                        str(sec.get("stock") or "").strip()
                        for sec in (d1.get("security") or [])
                        if isinstance(sec, dict) and str(sec.get("stock") or "").strip()
                    }
                )
                if not _valid_quarter(rd, pub_d):
                    continue
                try:
                    ps = int(d1.get("page_size") or 1)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not 1 <= ps <= 200:
                    continue
                full_txt = str(d1.get("notice_content") or "")
                inv_yuan = parse_feeder_fund_investment_amount(full_txt)
                for pi in range(2, min(ps + 1, 8)):
                    if inv_yuan is not None:
                        break
                    dp = _fetch_cnotice_page(session, art, pi)
                    nc = str(dp.get("notice_content") or "")
                    full_txt += "\n" + nc
                    inv_yuan = parse_feeder_fund_investment_amount(nc)
                raw_notices.append(
                    {
                        "art_code": art,
                        "report_date": rd,
                        "published_at": pub_d,
                        "feeder_code": fc,
                        "title": str(it.get("TITLE") or "").strip(),
                        "stocks": stocks,
                        "notice_content": full_txt,
                        "parsed_inv_yuan": inv_yuan,
                    }
                )
        deduped = dedup_feeder_notices_by_security(raw_notices)
        for dn in deduped:
            inv_y = dn.get("parsed_inv_yuan")
            if inv_y is None:
                inv_y = dn.get("fund_investment_yuan")
            if inv_y is None or inv_y <= 0:
                continue
            inv_yi = round(float(inv_y) / 1e8, 2)
            rd = str(dn["report_date"])
            if not _valid_quarter(rd, dn.get("published_at")):
                continue
            art = str(dn["art_code"])
            stocks = list(dn.get("stocks") or [])
            events.append(
                {
                    "event_id": f"feeder_cnotice:{target_etf}:{rd}:{art}",
                    "event_type": "FEEDER_QUARTERLY",
                    "code": target_etf,
                    "event_date": rd,
                    "published_at": dn["published_at"],
                    "title": f"{target_etf} 联接基金季报「基金投资」{inv_yi:.2f}亿元（已去重 {len(stocks) or 1} 类份额）",
                    "source": "feeder_cnotice_dedup",
                    "payload": {
                        "investor_type": f"联接基金({dn.get('feeder_code')})",
                        "feeder_code": dn.get("feeder_code"),
                        "dedup_share_classes": stocks,
                        "fund_investment_yi": inv_yi,
                        "art_code": art,
                        "validation_eligible": 0,
                    },
                }
            )
    return events


def _to_exact_share_number(val: Any) -> int | float | None:
    if val is None:
        return None
    f = float(val)
    if abs(f - round(f)) < 1e-4:
        return int(round(f))
    return round(f, 2)


def build_feeder_events_from_rows(
    rows: list[dict[str, Any]],
    *,
    quarter_end_shares: dict[tuple[str, str], float] | None = None,
) -> list[dict[str, Any]]:
    """
    从守恒校验通过的 ETF 自身季报联接行构建生产库 FEEDER_QUARTERLY 辅助事件：
      - 强制校验「期初 + 申购 - 赎回 = 期末」守恒（conservation_ok=True）；
      - 在 payload_json 中写入精确整数 closing_shares（保留 closing_shares_yi 兼容展示）；
      - 若具备当期精确总份额 S（优先来自同份季报 PDF 的 report_end_shares，其次 quarter_end_shares）与 closing_ratio_pct，
        强制校验 |100 * closing_shares / S - closing_ratio_pct| <= 0.01，不通过者拒绝写入；
      - 严格保持 source='target_etf_quarterly' 且 validation_eligible=0。
    """
    events: list[dict[str, Any]] = []
    seen_base_ids: dict[str, int] = {}
    seen_rows: set[tuple[Any, ...]] = set()
    for r in rows:
        name = str(r.get("investor_type") or "")
        if (r.get("parse_status") != "OK" or r.get("is_feeder") != 1 or not r.get("seq")
                or not any(label in name for label in ("联接", "联结"))
                or not re.fullmatch(r"[0-9]{6}", str(r.get("code") or ""))
                or not _valid_quarter(r.get("report_date"), r.get("published_at"))
                or r.get("parse_method", "pdfplumber") != "pdfplumber"):
            continue
        if not _share_number(r.get("closing_shares")):
            continue
        op = r.get("opening_shares")
        pu = r.get("purchase_shares")
        re_v = r.get("redemption_shares")
        cl = float(r["closing_shares"])
        if cl <= 0:
            continue
        if op is None or pu is None or re_v is None:
            continue
        off_sf = _lookup_official_quarter_split_factor(str(r["code"]), str(r["report_date"]))
        ok_cons, _ = check_conservation(op, pu, re_v, cl, official_split_factor=off_sf)
        if not ok_cons:
            continue

        pct = r.get("closing_ratio_pct")
        s_total = r.get("report_end_shares")
        if s_total is None and quarter_end_shares is not None:
            s_total = quarter_end_shares.get((str(r["code"]), str(r["report_date"])))
        # 文本回退仅供工作库研究。来自 PDF 的直读必须有同季总份额和有效占比。
        if not _share_number(pct) or pct > 100 or ("parse_method" in r and s_total is None):
            continue
        if s_total is not None and (not _share_number(s_total) or s_total < cl):
            continue
        ratio_check_ok: bool | None = None
        ratio_diff_pct: float | None = None
        if s_total is not None:
            ratio_diff = abs(100.0 * cl / float(s_total) - float(pct))
            if ratio_diff > 0.01 + 1e-12:
                print(
                    f"  [SKIP ratio mismatch] {r['code']} {r['report_date']}: "
                    f"closing={cl:.0f}, S={float(s_total):.0f}, calc={100.0 * cl / float(s_total):.4f}% vs pct={pct:.2f}% (diff={ratio_diff:.4f}%)"
                )
                continue
            ratio_check_ok = True
            ratio_diff_pct = round(ratio_diff, 6)

        pct_s = f"{pct:.2f}%" if isinstance(pct, (int, float)) else "--%"
        payload: dict[str, Any] = {
            "investor_type": r["investor_type"],
            "opening_shares": _to_exact_share_number(op),
            "purchase_shares": _to_exact_share_number(pu),
            "redemption_shares": _to_exact_share_number(re_v),
            "closing_shares": _to_exact_share_number(cl),
            "opening_shares_yi": round(float(op) / 1e8, 4) if op is not None else None,
            "purchase_shares_yi": round(float(pu) / 1e8, 4) if pu is not None else None,
            "redemption_shares_yi": round(float(re_v) / 1e8, 4) if re_v is not None else None,
            "closing_shares_yi": round(cl / 1e8, 4),
            "closing_ratio_pct": pct,
            "conservation_ok": True,
            "validation_eligible": 0,
        }
        if s_total is not None and float(s_total) > 0:
            payload["report_end_shares"] = _to_exact_share_number(s_total)
        if ratio_check_ok is not None:
            payload["ratio_check_ok"] = ratio_check_ok
            payload["ratio_diff_pct"] = ratio_diff_pct

        identity = (r["code"], r["report_date"], name, op, pu, re_v, cl, pct, s_total)
        if identity in seen_rows:
            continue
        seen_rows.add(identity)
        base_eid = f"feeder_qtr:{r['code']}:{r['report_date']}:{r['seq']}"
        dup_cnt = seen_base_ids.get(base_eid, 0) + 1
        seen_base_ids[base_eid] = dup_cnt
        eid = base_eid if dup_cnt == 1 else f"{base_eid}:{dup_cnt}"
        events.append(
            {
                "event_id": eid,
                "event_type": "FEEDER_QUARTERLY",
                "code": r["code"],
                "event_date": r["report_date"],
                "published_at": r["published_at"],
                "title": f"{r['code']} 季报精确联接份额 {cl/1e8:.2f}亿份 ({pct_s})",
                "source": "target_etf_quarterly",
                "payload": payload,
            }
        )
    return events


def init_aux_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS etf_quarterly_large_holders (
            code TEXT NOT NULL,
            report_date TEXT NOT NULL,
            seq INTEGER NOT NULL,
            investor_type TEXT DEFAULT '',
            published_at TEXT DEFAULT '',
            art_code TEXT DEFAULT '',
            title TEXT DEFAULT '',
            attach_url TEXT DEFAULT '',
            period_span TEXT DEFAULT '',
            opening_shares REAL,
            purchase_shares REAL,
            redemption_shares REAL,
            closing_shares REAL,
            closing_ratio_pct REAL,
            is_feeder INTEGER DEFAULT 0,
            parse_status TEXT NOT NULL,
            conservation_diff REAL,
            parse_method TEXT DEFAULT '',
            validation_eligible INTEGER DEFAULT 1,
            fetched_at TEXT DEFAULT '',
            PRIMARY KEY (code, report_date, seq, investor_type)
        )
        """
    )


def save_rows_to_db(
    db_path: str | Path,
    target_codes: list[str],
    all_rows: list[dict[str, Any]],
    min_year: int,
    max_year: int,
) -> None:
    """
    按 (code, report_date) 原子增量替换：
      - 仅清理本次实际获取到有效解析结果（至少含 1 条 OK 行，或目标季全为新结果）的 (code, report_date) 分片，
      - 严禁在拉取部分失败或返回空列表时整段 DELETE 清空历史有效季报数据！
    """
    if not all_rows:
        return
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    by_period: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in all_rows:
        c = str(r.get("code") or "")
        rd = str(r.get("report_date") or "")
        if not c or len(rd) < 4:
            continue
        if target_codes and c not in target_codes:
            continue
        if not (str(min_year) <= rd[:4] <= str(max_year)):
            continue
        by_period.setdefault((c, rd), []).append(r)

    with closing(sqlite3.connect(str(require_work_db(db_path)))) as conn, conn:
        init_aux_table(conn)
        for (c, rd), p_rows in by_period.items():
            has_ok = any(x.get("parse_status") == "OK" for x in p_rows)
            existing_ok = conn.execute(
                "SELECT COUNT(*) FROM etf_quarterly_large_holders WHERE code = ? AND report_date = ? AND parse_status = 'OK'",
                (c, rd),
            ).fetchone()[0]
            # 保护既有 OK 历史：本次若未产 OK 行且库内已有 OK 行，绝不覆盖清空！
            if not has_ok and existing_ok > 0:
                continue
            conn.execute(
                "DELETE FROM etf_quarterly_large_holders WHERE code = ? AND report_date = ?",
                (c, rd),
            )
            for r in p_rows:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO etf_quarterly_large_holders
                    (code, report_date, seq, investor_type, published_at, art_code, title, attach_url,
                     period_span, opening_shares, purchase_shares, redemption_shares, closing_shares,
                     closing_ratio_pct, is_feeder, parse_status, conservation_diff, parse_method,
                     validation_eligible, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["code"], r["report_date"], r["seq"], r["investor_type"], r["published_at"],
                        r["art_code"], r["title"], r["attach_url"], r["period_span"],
                        r["opening_shares"], r["purchase_shares"], r["redemption_shares"],
                        r["closing_shares"], r["closing_ratio_pct"], r["is_feeder"],
                        r["parse_status"], r["conservation_diff"], r["parse_method"],
                        r["validation_eligible"], now_str,
                    ),
                )


def _stored_payload(event: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(event["payload_json"])
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _is_exact_enrichment(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """仅允许原有金额、占比和所有既有字段一致的历史精度补足。"""
    raw = new.get("closing_shares")
    if not (_share_number(raw) and raw and _share_number(old.get("closing_shares_yi"))
            and old["closing_shares_yi"] == round(raw / 1e8, 4)
            and _share_number(old.get("closing_ratio_pct")) and new.get("conservation_ok") is True
            and new.get("ratio_check_ok") is True):
        return False
    allowed = {
        "opening_shares", "purchase_shares", "redemption_shares", "closing_shares",
        "conservation_ok", "report_end_shares", "ratio_check_ok", "ratio_diff_pct",
    }
    added = {k for k, v in new.items() if old.get(k) is None and v is not None}
    return bool(added) and added <= allowed and all(
        k in new and (v is None or (v == new[k] and isinstance(v, bool) == isinstance(new[k], bool)))
        for k, v in old.items()
    )


def _sync_feeder_events_to_prod_db(
    prod_db: Any,
    feeder_events: list[dict[str, Any]],
    *,
    reviewed: dict[tuple[str, str], str] | None = None,
) -> tuple[int, int]:
    """同一写事务读取快照、补精度、撤销失效旧序号、记录内容修订。返回（常规写入数，历史补精度数）。"""
    if not feeder_events and not reviewed:
        return 0, 0
    # 按份额行 ID 消除重复抓取。不能让重叠年份的不同版本取决于遍历顺序。
    events: dict[str, dict[str, Any]] = {}
    for event in feeder_events:
        eid = str(event["event_id"])
        if events.setdefault(eid, event) != event:
            raise ValueError(f"同批次联接事件冲突：{eid}")
    with prod_db.connect(immediate=True) as conn:
        cutover = prod_db._get_provenance_cutover_in_conn(conn)
        existing = {row["event_id"]: dict(row) for row in conn.execute(
            "SELECT * FROM etf_aux_events WHERE source='target_etf_quarterly' AND event_type='FEEDER_QUARTERLY'"
        )}
        for eid, old in existing.items():
            pub = (reviewed or {}).get((old["code"], old["event_date"]))
            if not pub or not _valid_quarter(old["event_date"], pub):
                continue
            if pub < old["published_at"]:
                raise ValueError(f"拒绝用旧版公告覆盖更新披露：{eid}")
            if eid in events:
                continue
            payload = _stored_payload(old)
            if payload.get("invalidated") is True:
                continue
            # 不删除旧记录。以标准修订留下撤销依据，保留旧份额便于复核。
            events[eid] = {
                **{k: old[k] for k in ("event_id", "event_type", "code", "event_date", "source", "title")},
                "published_at": pub,
                "payload": {**payload, "invalidated": True, "conservation_ok": False, "validation_eligible": 0},
            }

        writes = []
        enrich = []
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for eid, ev in events.items():
            ex = existing.get(eid)
            pub = str(ev.get("published_at") or "")
            if (ex and pub < cutover and _valid_quarter(ex["event_date"], pub)
                    and ex["first_seen_at"] is None and ex["last_revised_at"] is None
                    and all(ex[k] == ev.get(k) for k in ("code", "source", "event_type", "event_date", "published_at"))):
                new = ev["payload"]
                encoded = json.dumps(new, ensure_ascii=False, allow_nan=False)
                if encoded == ex["payload_json"]:
                    continue
                if _is_exact_enrichment(_stored_payload(ex), new):
                    enrich.append((encoded, now, eid))
                    continue
            writes.append(ev)
        if enrich:
            conn.executemany(
                "UPDATE etf_aux_events SET payload_json=?, updated_at=? WHERE event_id=? "
                "AND first_seen_at IS NULL AND last_revised_at IS NULL", enrich,
            )
        if writes:
            prod_db.upsert_aux_events(writes, connection=conn)
    return len(writes), len(enrich)


def main() -> None:
    parser = argparse.ArgumentParser(description="离线解析 2021Q1–2025Q4 ETF 季报 >=20% 大额持有人表与全池 31 只 ETF 联接季频持仓")
    parser.add_argument("--db", type=str, default=str(BT_DB), help="目标离线回测库路径")
    parser.add_argument("--codes", type=str, default="", help="逗号分隔 ETF 代码（默认 12 只汇金核心池）")
    parser.add_argument("--min-year", type=int, default=2021)
    parser.add_argument("--max-year", type=int, default=2025, help="严格默认 <=2025（严禁把2026Q1+当汇金正触发）")
    parser.add_argument("--feeder-year", type=int, default=2026, help="--sync-feeder-2026 / --sync-feeder-only 解析年份（默认 2026）")
    parser.add_argument("--sync-feeder-to-prod", action="store_true", help="将守恒校验通过的精确联接季频持仓同步至生产库 etf_aux_events(FEEDER_QUARTERLY)")
    parser.add_argument("--sync-feeder-2026", action="store_true", help="额外解析全池 31 只目标 ETF 对应年份季报联接持仓（严格 validation_eligible=0）并辅以联接基金 np-cnotice 去重金额同步至生产库")
    parser.add_argument("--sync-feeder-only", action="store_true", help="仅执行全池 31 只 ETF 联接季报解析并同步至生产库（跳过 2021–2025 大额持有人回溯）")
    parser.add_argument("--skip-work-db", action="store_true", help="跳过写入 data/backtest_work.db（仅同步生产库 etf_aux_events）")
    args = parser.parse_args()
    if not args.skip_work_db:
        args.db = require_work_db(args.db)

    cfg = load_watchlist()
    if args.codes.strip():
        target_codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    else:
        target_codes = [e["code"] for e in cfg["etfs"] if e.get("huijin_core")]

    with requests.Session() as s:
        _parse_and_save(args, target_codes, s)


def _parse_and_save(args: argparse.Namespace, target_codes: list[str], s: requests.Session) -> None:
    s.trust_env = False
    s.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
        }
    )

    all_rows: list[dict[str, Any]] = []
    reviewed: dict[tuple[str, str], str] = {}
    if not args.sync_feeder_only:
        for idx, code in enumerate(target_codes, 1):
            print(f"[{idx}/{len(target_codes)}] Parsing quarterly >=20% tables for {code} ({args.min_year}~{args.max_year})...")
            rows = fetch_and_parse_quarterly_for_code(
                code, session=s, min_year=args.min_year, max_year=args.max_year, try_pdf=True,
                reviewed=reviewed if args.sync_feeder_to_prod else None,
            )
            ok_n = sum(1 for r in rows if r["parse_status"] == "OK")
            fail_n = sum(1 for r in rows if r["parse_status"] != "OK")
            fdr_n = sum(1 for r in rows if int(r.get("is_feeder") or 0) == 1)
            print(f"    -> {len(rows)} rows (OK={ok_n}, PARSE_FAILED={fail_n}, feeder={fdr_n})")
            all_rows.extend(rows)

        if not args.skip_work_db:
            save_rows_to_db(args.db, target_codes, all_rows, args.min_year, args.max_year)
        tot_ok = sum(1 for r in all_rows if r["parse_status"] == "OK")
        tot_fail = sum(1 for r in all_rows if r["parse_status"] != "OK")
        print(f"DONE: Parsed {len(all_rows)} quarterly large-holder rows (OK={tot_ok}, PARSE_FAILED={tot_fail})")

    feeder_events: list[dict[str, Any]] = []
    if args.sync_feeder_to_prod and all_rows:
        feeder_events.extend(build_feeder_events_from_rows(all_rows))

    if args.sync_feeder_2026 or args.sync_feeder_only:
        f_year = int(getattr(args, "feeder_year", 2026))
        feeder_pool = (
            [c.strip() for c in args.codes.split(",") if c.strip()]
            if (args.sync_feeder_only and args.codes.strip())
            else get_default_feeder_target_etfs()
        )
        print(f"\n[Feeder {f_year}] Parsing exact feeder rows from {len(feeder_pool)} target ETFs (pdfplumber primary, strict validation_eligible=0)...")
        fdr_rows_yr: list[dict[str, Any]] = []
        for idx, code in enumerate(feeder_pool, 1):
            rows_yr = fetch_and_parse_quarterly_for_code(code, session=s, min_year=f_year, max_year=f_year, try_pdf=True, reviewed=reviewed)
            # 强制校验：2026Q1+ 全部行 validation_eligible 必须为 0
            for r in rows_yr:
                if str(r.get("report_date") or "") >= "2026-01-01":
                    r["validation_eligible"] = 0
            ok_f = sum(1 for r in rows_yr if r["parse_status"] == "OK" and int(r.get("is_feeder") or 0) == 1)
            print(f"  [{idx}/{len(feeder_pool)}] {code} {f_year}: total={len(rows_yr)}, verified_feeder={ok_f}")
            fdr_rows_yr.extend(rows_yr)
        if not args.skip_work_db:
            save_rows_to_db(args.db, feeder_pool, fdr_rows_yr, f_year, f_year)
        feeder_events.extend(build_feeder_events_from_rows(fdr_rows_yr))

        supp_map = (
            {k: v for k, v in CORE_FEEDER_SUPPLEMENT_MAP.items() if k in set(feeder_pool)}
            if (args.sync_feeder_only and args.codes.strip())
            else CORE_FEEDER_SUPPLEMENT_MAP
        )
        if supp_map:
            print(f"[Feeder {f_year}] Fetching core feeder np-cnotice single-line fund investment (security[].stock dedup)...")
            supp_events = fetch_feeder_supplement_events(s, supp_map, min_year=f_year, max_year=f_year)
            print(f"  -> Extracted {len(supp_events)} deduplicated feeder supplement events.")
            feeder_events.extend(supp_events)

    if (args.sync_feeder_to_prod or args.sync_feeder_2026 or args.sync_feeder_only) and (feeder_events or reviewed):
        from src.config import DB_PATH
        from src.db import Database

        prod_db = Database(DB_PATH)
        n_up, n_enr = _sync_feeder_events_to_prod_db(prod_db, feeder_events, reviewed=reviewed)
        print(f"Synced verified FEEDER_QUARTERLY events to {DB_PATH}: upserted={n_up}, pre_cutover_enriched={n_enr}.")


if __name__ == "__main__":
    main()
