"""北向互联互通（沪股通/深股通）ETF 季度名义持有采集器（零 PDF、零新增第三方依赖）：
  - 上交所（SSE commonSoaQuery.do）：按 pageHelp.pageCount 全分页拉取并逐行强校验 tradeDate == YYYYMMDD；
  - 港交所（HKEXnews mutualmarket.aspx?t=sh|sz）：仅使用 requests + BeautifulSoup(html.parser)，
    GET 获取最新已发布季末，历史回补通过 WebForms POST 查询季末后候选披露日，严格拒绝 Shareholding Date != 目标季末的任何响应；
  - 沪市双源去重：SSE 与 HKEX SH 交叉核验精确整数份数一致，香港结算名义持有人仅计一次；不一致保守剔除；缺失保持未知（扣减 0）；
  - 严格 PIT published_at：使用沪深股通交易日历，缺年时仅作轮询下限，实际抓取以观察日兜底。
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from bs4 import BeautifulSoup
import requests

from src.fetchers.http_client import make_session, request_with_fallback, stopping
from src.trading_calendar import next_trading_day

logger = logging.getLogger(__name__)
_BEIJING_TZ = timezone(timedelta(hours=8))

SSE_NORTHBOUND_URL = "https://query.sse.com.cn/commonSoaQuery.do"
SSE_NORTHBOUND_SQL_ID = "FW_HGTZL_HGTSCSJ_HGTZQCYSL_L"
SSE_NORTHBOUND_REFERER = "https://www.sse.com.cn/"
HKEX_MUTUALMARKET_URL = "https://www3.hkexnews.hk/sdw/search/mutualmarket.aspx"

_MAX_SSE_PAGES = 50
_SSE_PAGE_SIZE = 500
_HKEX_DATE_RE = re.compile(r"Shareholding\s+Date:\s*(\d{4}/\d{2}/\d{2})")
_HKEX_CODE_RE = re.compile(r"#(\d{6})")


class NorthboundDateMismatchError(ValueError):
    """北向快照返回持仓日期与请求季末不一致时抛出（严格拒收，绝不静默错配）."""


class NorthboundAgreementError(ValueError):
    """同一标的在同一季末出现互相矛盾的北向份额数据时抛出."""


class NorthboundBatch(list):
    """保留列表调用约定，并将实际冲突独立于缺失行传给入库层。"""

    def __init__(self, events, conflicts, *, conflict_published_at: str | None = None):
        super().__init__(events)
        self.conflicts = {c["code"]: c for c in conflicts}
        self.conflict_published_at = conflict_published_at


# HKEX Stock Connect Trading Calendar，取各季度前五个北向开放日中的第五日。
# 与 A 股日历分离，避免更改日频输入。维护入口见 AGENT_MAINTENANCE_RUNBOOK.md。
_CONNECT_PUBLICATIONS = {
    "2026-03-31": "2026-04-10",
    "2026-06-30": "2026-07-08",
    "2026-09-30": "2026-10-14",
}


def _quarter(value: str) -> str:
    q = str(value).strip()
    if date.fromisoformat(q).isoformat() != q or q[5:] not in {"03-31", "06-30", "09-30", "12-31"}:
        raise ValueError(f"非自然季末日期 {value!r}")
    return q


def northbound_published_date(
    quarter_end: str,
    *,
    holidays: frozenset[str] | None = None,
) -> str:
    """已核验的沪深股通披露日。未覆盖季度返回最早轮询日，不证明已经披露。"""
    q_s = _quarter(quarter_end)
    if q_s in _CONNECT_PUBLICATIONS:
        return _CONNECT_PUBLICATIONS[q_s]
    cur = q_s
    for _ in range(5):
        cur = next_trading_day(cur, holidays=holidays)
    return cur


def expected_latest_northbound_quarter(
    now_bj: datetime | date,
    *,
    holidays: frozenset[str] | None = None,
) -> str:
    """返回截至 now_bj 应已公布（季末后第 5 个交易日 <= 今日）的最新自然季末日期 YYYY-MM-DD."""
    if isinstance(now_bj, datetime):
        if now_bj.tzinfo is not None:
            now_bj = now_bj.astimezone(_BEIJING_TZ)
        today = now_bj.date()
    else:
        today = now_bj
    today_s = today.isoformat()
    candidates: list[str] = []
    for yr in (today.year - 1, today.year):
        for mmdd in ("03-31", "06-30", "09-30", "12-31"):
            candidates.append(f"{yr}-{mmdd}")
    for q_end in sorted(candidates, reverse=True):
        if q_end < today_s and northbound_published_date(q_end, holidays=holidays) <= today_s:
            return q_end
    return f"{today.year - 1}-12-31"


def _parse_exact_nonneg_int(raw: Any, *, field_label: str) -> int:
    s = str(raw if raw is not None else "").strip()
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:[.]0+)?", s):
        raise ValueError(f"北向份额格式无效: {raw!r} ({field_label})")
    n = int(s.split(".", 1)[0].replace(",", ""))
    if n > 2**63 - 1:
        raise ValueError(f"北向整数字段越界: {field_label}")
    return n


def parse_sse_northbound_page(
    payload: dict[str, Any],
    expected_trade_date: str,
) -> tuple[dict[str, int], int]:
    """
    解析上交所 commonSoaQuery.do 单页 JSON 响应：
      - 强校验每行 tradeDate == expected_trade_date (YYYYMMDD)；
      - 返回 (本页 {secCode: shares}, page_count)。
    """
    if not isinstance(payload, dict):
        raise ValueError("SSE 北向响应非 JSON 对象")
    page_help = payload.get("pageHelp", {})
    if not isinstance(page_help, dict) or payload.get("actionErrors") or payload.get("fieldErrors"):
        raise ValueError("SSE 分页信息异常或接口返回错误")
    raw_rows = payload.get("result")
    if raw_rows is None or (raw_rows == [] and page_help.get("data")):
        raw_rows = page_help.get("data")
    if not isinstance(raw_rows, list):
        raise ValueError("SSE 北向列表缺失")
    rows = raw_rows

    raw_pc = page_help.get("pageCount") if isinstance(page_help, dict) else None
    try:
        page_count = _parse_exact_nonneg_int(raw_pc, field_label="pageCount") if raw_pc is not None else 1
    except (TypeError, ValueError) as exc:
        raise ValueError(f"SSE pageCount 无效: {raw_pc!r}") from exc
    if (rows and not page_count) or page_count > _MAX_SSE_PAGES:
        raise ValueError(f"SSE pageCount 超出安全范围: {page_count}")

    out: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("SSE 行格式错误")
        td = str(row.get("tradeDate") or "").strip().replace("-", "")
        if td != expected_trade_date:
            raise NorthboundDateMismatchError(
                f"SSE 北向日期不匹配: 返回 tradeDate={td!r}，预期 {expected_trade_date!r}"
            )
        code = str(row.get("secCode") or "").strip()
        if not (len(code) == 6 and code.isascii() and code.isdigit()):
            raise ValueError("SSE 证券代码无效")
        shares = _parse_exact_nonneg_int(row.get("totalHoldings"), field_label=f"SSE:{code}")
        if code in out:
            raise NorthboundAgreementError(
                f"SSE 单页内代码 {code} 出现冲突份数: {out[code]} vs {shares}"
            )
        out[code] = shares
    return out, max(1, page_count)


def fetch_sse_northbound_holdings(
    quarter_end: str,
    *,
    codes: set[str] | None = None,
    timeout: float = 20.0,
) -> dict[str, int]:
    """
    分页拉取上交所指定季末的全部沪股通北向持仓（遍历 pageNo=1..pageCount），
    强校验每页每行 tradeDate == YYYYMMDD，并返回 {code: shares}。
    """
    q_s = _quarter(quarter_end)
    date.fromisoformat(q_s)
    yyyymmdd = q_s.replace("-", "")

    all_holdings: dict[str, int] = {}
    page_no = 1
    page_count = 1
    total = None
    while page_no <= page_count:
        if stopping():
            raise RuntimeError("北向抓取已停止")
        resp = request_with_fallback(
            "GET",
            SSE_NORTHBOUND_URL,
            params={
                "sqlId": SSE_NORTHBOUND_SQL_ID,
                "secCodeName": "",
                "tradeDate": yyyymmdd,
                "isPagination": "true",
                "pageHelp.pageSize": str(_SSE_PAGE_SIZE),
                "pageHelp.pageNo": str(page_no),
            },
            headers={"Referer": SSE_NORTHBOUND_REFERER},
            timeout=timeout,
            retries=2,
        )
        data = resp.json()
        page_map, reported_count = parse_sse_northbound_page(data, yyyymmdd)
        meta = data.get("pageHelp", {})
        if "pageNo" in meta and _parse_exact_nonneg_int(meta["pageNo"], field_label="pageNo") != page_no:
            raise ValueError("SSE 分页页码不符")
        if "total" in meta:
            count = _parse_exact_nonneg_int(meta["total"], field_label="total")
            if total is not None and total != count:
                raise ValueError("SSE 分页总行数发生变化")
            total = count
        if page_no == 1:
            page_count = reported_count
        elif reported_count != page_count:
            raise ValueError("SSE 分页总页数发生变化")
        if page_count > 1 and not page_map:
            raise ValueError(
                f"SSE 北向第 {page_no}/{page_count} 页返回空数据（{q_s}），拒绝截断结果"
            )
        for code, sh in page_map.items():
            if code in all_holdings:
                raise NorthboundAgreementError(
                    f"SSE 跨分页代码 {code} 出现冲突份数: {all_holdings[code]} vs {sh}"
                )
            all_holdings[code] = sh
        page_no += 1

    if total is not None and len(all_holdings) != total:
        raise ValueError("SSE 全分页行数与声明不符")
    if codes is not None:
        return {c: all_holdings[c] for c in codes if c in all_holdings}
    return all_holdings


def parse_hkex_mutualmarket_html(
    html_text: str,
    *,
    expected_quarter_end: str | None = None,
    codes: set[str] | None = None,
) -> tuple[str, dict[str, int]]:
    """
    使用 BeautifulSoup(..., 'html.parser') 解析港交所 mutualmarket.aspx 页面（零 lxml）：
      - 强制解析并核验 Shareholding Date；
      - 若指定 expected_quarter_end 且返回日期不符，立即抛出 NorthboundDateMismatchError；
      - 返回 (actual_quarter_end_iso, {code: shares})。
    """
    soup = BeautifulSoup(html_text or "", "html.parser")
    page_text = soup.get_text(" ", strip=True)
    dates = set(_HKEX_DATE_RE.findall(page_text))
    if len(dates) != 1:
        raise NorthboundDateMismatchError("HKEX 页面缺少唯一 Shareholding Date，拒绝解析")
    actual_iso = dates.pop().replace("/", "-")
    date.fromisoformat(actual_iso)

    if expected_quarter_end is not None:
        exp_iso = _quarter(expected_quarter_end)
        if actual_iso != exp_iso:
            raise NorthboundDateMismatchError(
                f"HKEX Shareholding Date 不匹配: 返回 {actual_iso}，预期 {exp_iso}"
            )

    holdings: dict[str, int] = {}
    for tr in soup.find_all("tr"):
        cells = [div.get_text(strip=True) for div in tr.find_all("div", class_="mobile-list-body")]
        if len(cells) != 4:
            if any(_HKEX_CODE_RE.search(c) for c in cells):
                raise ValueError("HKEX 持仓行列数异常")
            continue
        m_code = _HKEX_CODE_RE.search(cells[1])
        if not m_code:
            continue
        code = m_code.group(1)
        if codes is not None and code not in codes:
            continue
        shares = _parse_exact_nonneg_int(cells[2], field_label=f"HKEX:{code}")
        if code in holdings and holdings[code] != shares:
            raise NorthboundAgreementError(
                f"HKEX 页面内代码 {code} 出现冲突份数: {holdings[code]} vs {shares}"
            )
        holdings[code] = shares

    return actual_iso, holdings


def _extract_hkex_form_fields(html_text: str) -> dict[str, str]:
    soup = BeautifulSoup(html_text or "", "html.parser")
    fields: dict[str, str] = {}
    for inp in soup.find_all("input"):
        name = inp.get("name")
        if name:
            fields[str(name)] = str(inp.get("value") or "")
    return fields


def _hkex_post_candidate_dates(
    quarter_end: str,
    *,
    today: date | None = None,
    holidays: frozenset[str] | None = None,
) -> list[str]:
    """
    生成港交所历史季度持仓 WebForms POST 候选查询日期（YYYY/MM/DD）：
    港交所季度持仓于季末后第 5 个交易日发布，查询次月中下旬（或 T+5 ~ 今日）日期会稳定返回该季末快照。
    """
    q_iso = _quarter(quarter_end)
    q_dt = date.fromisoformat(q_iso)
    nxt_first = (q_dt.replace(day=28) + timedelta(days=4)).replace(day=1)
    lim = today or datetime.now(_BEIJING_TZ).date()
    pub_dt = date.fromisoformat(northbound_published_date(q_iso, holidays=holidays))
    raw_cands = [
        nxt_first.replace(day=15),
        nxt_first.replace(day=20),
        nxt_first.replace(day=25),
        nxt_first.replace(day=10),
    ]
    if q_dt < lim < nxt_first.replace(day=15):
        raw_cands.append(lim)
    if q_dt < pub_dt <= lim:
        raw_cands.append(pub_dt)
    raw_cands.append(q_dt)
    out: list[str] = []
    seen: set[str] = set()
    for d_obj in raw_cands:
        if d_obj > lim:
            continue
        s = d_obj.strftime("%Y/%m/%d")
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _hkex_session_request(
    session: requests.Session,
    method: str,
    url: str,
    *,
    data: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> requests.Response:
    """在保持同一 WebForms 会话（Cookie/ViewState）的前提下提供直连优先 + 系统代理回退."""
    if stopping():
        raise RuntimeError("同步已请求停止，中止 HKEX 查询")
    try:
        resp = session.request(method, url, data=data, timeout=(min(timeout, 8.0), timeout))
        resp.raise_for_status()
        return resp
    except requests.exceptions.SSLError:
        raise
    except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
        if stopping() or session.proxies:
            raise
        proxies = requests.utils.get_environ_proxies(url)
        if not requests.utils.select_proxy(url, proxies):
            raise
        session.proxies.update(proxies)
        resp = session.request(method, url, data=data, timeout=(min(timeout, 8.0), timeout))
        resp.raise_for_status()
        return resp


def fetch_hkex_northbound_holdings(
    market: str,
    *,
    expected_quarter_end: str | None = None,
    codes: set[str] | None = None,
    allow_historical_post: bool = True,
    timeout: float = 20.0,
) -> tuple[str, dict[str, int]]:
    """
    拉取港交所北向季度持仓快照（market in {'sh', 'sz'}）：
      - 首次 GET 检查当前默认已发布季末；若匹配 expected_quarter_end（或未指定）直接返回；
      - 若未匹配且 allow_historical_post=True，提取 WebForms 隐藏字段并按季末后候选日期 POST 检索，
        严格要求解析出的 Shareholding Date == expected_quarter_end，否则抛出 NorthboundDateMismatchError。
    """
    mkt = str(market or "").strip().lower()
    if mkt not in ("sh", "sz"):
        raise ValueError(f"不支持的 HKEX 市场参数: {market!r}")
    url = f"{HKEX_MUTUALMARKET_URL}?t={mkt}"

    with make_session(trust_env=False) as session:
        session.headers.update({"Referer": url})
        resp = _hkex_session_request(session, "GET", url, timeout=timeout)
        get_html = resp.text
        actual_date, holdings = parse_hkex_mutualmarket_html(
            get_html, expected_quarter_end=None, codes=codes
        )
        if expected_quarter_end is None:
            return actual_date, holdings

        exp_iso = _quarter(expected_quarter_end)
        if actual_date == exp_iso:
            return actual_date, holdings

        if not allow_historical_post:
            raise NorthboundDateMismatchError(
                f"HKEX({mkt}) 默认快照为 {actual_date}，与预期季末 {exp_iso} 不符"
            )

        hidden = _extract_hkex_form_fields(get_html)
        if not hidden.get("__VIEWSTATE"):
            raise NorthboundDateMismatchError(
                f"HKEX({mkt}) 默认快照为 {actual_date}，且缺少 WebForms __VIEWSTATE 无法回查 {exp_iso}"
            )

        last_seen = actual_date
        for cand_str in _hkex_post_candidate_dates(exp_iso):
            form = dict(hidden)
            form["txtShareholdingDate"] = cand_str
            form["btnSearch"] = "Search"
            post_resp = _hkex_session_request(session, "POST", url, data=form, timeout=timeout)
            try:
                got_date, post_holdings = parse_hkex_mutualmarket_html(
                    post_resp.text, expected_quarter_end=exp_iso, codes=codes
                )
                return got_date, post_holdings
            except NorthboundDateMismatchError as exc:
                last_seen = str(exc)
                # 刷新 ViewState 供下一候选日期继续尝试
                next_hidden = _extract_hkex_form_fields(post_resp.text)
                if next_hidden.get("__VIEWSTATE"):
                    hidden = next_hidden
                continue

        raise NorthboundDateMismatchError(
            f"HKEX({mkt}) 历史回查未能命中 {exp_iso}（最近结果：{last_seen}），已严格拒绝"
        )


def reconcile_sh_northbound_sources(
    sse_map: dict[str, int] | None,
    hkex_sh_map: dict[str, int] | None,
) -> tuple[dict[str, tuple[int, list[str]]], list[dict[str, Any]]]:
    """
    沪市北向双源去重核验：
      - 双源均存在且精确整数份数完全一致 -> 计一次（sources=['hkex_sh', 'sse']）；
      - 双源存在但份数不一致 -> 保守剔除并记录冲突（绝不相加、绝不盲选）；
      - 仅单源存在 -> 保留单源记录；
      - 缺失代码保持未知（不输出，后续扣减 0）。
    """
    sse = sse_map or {}
    hk = hkex_sh_map or {}
    verified: dict[str, tuple[int, list[str]]] = {}
    conflicts: list[dict[str, Any]] = []
    for code in sorted(set(sse.keys()) | set(hk.keys())):
        in_sse = code in sse
        in_hk = code in hk
        if in_sse and in_hk:
            if sse[code] == hk[code]:
                verified[code] = (sse[code], ["hkex_sh", "sse"])
            else:
                conflicts.append(
                    {
                        "code": code,
                        "sse_shares": sse[code],
                        "hkex_sh_shares": hk[code],
                    }
                )
        elif in_sse:
            verified[code] = (sse[code], ["sse"])
        else:
            verified[code] = (hk[code], ["hkex_sh"])
    return verified, conflicts


def build_northbound_aux_events(
    quarter_end: str,
    verified_holdings: dict[str, tuple[int, list[str]]],
    *,
    holidays: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """
    将经核验去重的北向季末持仓构造为 etf_aux_events(event_type='NORTHBOUND_QUARTERLY') 记录。
    不写入伪造 first_seen_at（交由 Database.upsert_aux_events 按 provenance_cutover_date 自动门控）。
    """
    q_iso = _quarter(quarter_end)
    pub_date = northbound_published_date(q_iso, holidays=holidays)
    events: list[dict[str, Any]] = []
    for code in sorted(verified_holdings.keys()):
        shares, sources = verified_holdings[code]
        shares = _parse_exact_nonneg_int(shares, field_label=code)
        allowed = {"hkex_sh", "sse"} if re.fullmatch("5[0-9]{5}", code) else {"hkex_sz"} if re.fullmatch("1[0-9]{5}", code) else set()
        if not sources or not set(sources) <= allowed:
            raise ValueError(f"北向来源与代码不符: {code}")
        sh_yi = round(shares / 1e8, 6)
        src_list = sorted(set(sources))
        events.append(
            {
                "event_id": f"nb_qtr:{code}:{q_iso}",
                "event_type": "NORTHBOUND_QUARTERLY",
                "code": code,
                "event_date": q_iso,
                "published_at": pub_date,
                "title": f"{code} 北向季度名义持有 {shares / 1e8:.4f}亿份 ({'+'.join(src_list)})",
                "source": "sse_hkex_northbound",
                "payload": {
                    "shares": int(shares),
                    "shares_yi": sh_yi,
                    "quarter_end": q_iso,
                    "published_at_rule": "connect_day_5" if q_iso in _CONNECT_PUBLICATIONS else "poll_floor",
                    "sources": src_list,
                    "source_agreement": True,
                    "nominee": "HKSCC_NOMINEES",
                },
            }
        )
    return events


def fetch_northbound_quarterly_events(
    etfs: list[dict[str, Any]],
    quarter_end: str,
    *,
    allow_historical_post: bool = True,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """
    拉取监控池 ETF 在指定季末的北向季度名义持有事件（零 PDF、双源去重、日期强门控）。
    单个通道失败或无该季末历史数据时错误隔离，缺失标的保持未知（不扣减、不猜测为 0）。
    """
    q_iso = _quarter(quarter_end)
    date.fromisoformat(q_iso)
    sh_codes: set[str] = set()
    sz_codes: set[str] = set()
    for e in etfs:
        code = str(e.get("code") or "").strip()
        if not code:
            continue
        exch = str(e.get("exchange") or "").upper().strip()
        if exch == "SH" or (not exch and code.startswith("5")):
            sh_codes.add(code)
        elif exch == "SZ" or (not exch and code.startswith("1")):
            sz_codes.add(code)

    sse_map: dict[str, int] | None = None
    hk_sh_map: dict[str, int] | None = None
    hk_sz_map: dict[str, int] | None = None

    if sh_codes:
        try:
            sse_map = fetch_sse_northbound_holdings(q_iso, codes=sh_codes, timeout=timeout)
        except Exception as exc:
            logger.warning("SSE northbound fetch failed for %s: %s", q_iso, exc)
        try:
            _, hk_sh_map = fetch_hkex_northbound_holdings(
                "sh",
                expected_quarter_end=q_iso,
                codes=sh_codes,
                allow_historical_post=allow_historical_post,
                timeout=timeout,
            )
        except NorthboundDateMismatchError as exc:
            logger.info("HKEX SH skipped for %s (date mismatch): %s", q_iso, exc)
        except Exception as exc:
            logger.warning("HKEX SH fetch failed for %s: %s", q_iso, exc)

    if sz_codes:
        try:
            _, hk_sz_map = fetch_hkex_northbound_holdings(
                "sz",
                expected_quarter_end=q_iso,
                codes=sz_codes,
                allow_historical_post=allow_historical_post,
                timeout=timeout,
            )
        except NorthboundDateMismatchError as exc:
            logger.info("HKEX SZ skipped for %s (date mismatch): %s", q_iso, exc)
        except Exception as exc:
            logger.warning("HKEX SZ fetch failed for %s: %s", q_iso, exc)

    verified_sh, sh_conflicts = reconcile_sh_northbound_sources(sse_map, hk_sh_map)
    for cf in sh_conflicts:
        logger.warning(
            "Northbound SH dual-source disagreement for %s @ %s: SSE=%s vs HKEX=%s (excluded)",
            cf["code"], q_iso, cf["sse_shares"], cf["hkex_sh_shares"],
        )

    combined: dict[str, tuple[int, list[str]]] = dict(verified_sh)
    for code, sh in (hk_sz_map or {}).items():
        combined[code] = (sh, ["hkex_sz"])

    events = build_northbound_aux_events(q_iso, combined)
    conflict_pub = northbound_published_date(q_iso)
    if q_iso not in _CONNECT_PUBLICATIONS:
        observed = datetime.now(_BEIJING_TZ).date().isoformat()
        conflict_pub = max(conflict_pub, observed)
        for ev in events:
            ev["published_at"] = max(ev["published_at"], observed)
            ev["payload"]["published_at_rule"] = "observed_until_calendar_verified"
    return NorthboundBatch(events, sh_conflicts, conflict_published_at=conflict_pub)
