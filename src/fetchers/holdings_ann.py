"""双锚点底牌采集（东财前十大实名持有人保留 holder_rank + 东财 cyrjg 持有人结构上界）与巨潮官宣公告分类."""

from __future__ import annotations

import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Callable

from src.db import _statutory_published_at
from src.fetchers.http_client import request_with_fallback

logger = logging.getLogger(__name__)

# 严格过滤：标题必须包含核心主体词，且最好具备动作/投资相关语境，避免“中央商场”等无关误报
STRICT_ENTITIES = [
    ("中央汇金", ["中央汇金"]),
    ("国新投资", ["国新投资", "中国国新"]),
    ("中国诚通", ["中国诚通", "诚通金控"]),
    ("证金公司", ["中国证券金融股份有限公司", "证金公司"]),
]
RELEVANT_ACTION_HINTS = [
    "增持", "减持", "ETF", "交易型开放式指数", "权益变动", "持股", "要约",
    "平准", "市值管理", "回购", "入股", "股份变动", "无偿划转", "股东",
]
EXCLUDE_NOISE = ["债券", "付息", "兑付", "跟踪评级", "募集说明书", "售后回租", "信托", "租赁", "中票", "超短期融资券"]


def _parse_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in ("-", "--", "---", "nan", "NaN", "None", "null"):
        return None
    try:
        f = float(s)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except ValueError:
        return None


def _clean_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").replace("&nbsp;", " ").strip()


def classify_announcement_category(title: str) -> str:
    """
    区分减持/退出、ETF 增持、公开表态与上市公司豁免要约/股权划转事件。
    v4.0 修正：先判减持再判增持（含「减持」严禁归入 ETF/基金增持 或 公开增持/表态）。
    """
    t = title or ""
    if "减持" in t:
        return "减持/退出动态"
    if any(k in t for k in ("ETF", "交易型开放式指数", "基金份额", "宽基")):
        return "ETF/基金增持"
    if any(k in t for k in ("豁免", "要约", "法律意见书", "无偿划转", "详式权益变动", "简式权益变动")):
        return "主体股权/要约事件"
    if "增持" in t or "平准" in t:
        return "公开增持/表态"
    return "主体股权/权益动态"


def classify_entity(
    holder_name: str, entities_cfg: list[dict[str, Any]] | None = None
) -> tuple[str, str, str]:
    """
    返回 (entity_tier, entity_label, entity_category)：
      - A_HUIJIN    : 狭义汇金（计入主估算 A+B）
      - B_POLICY    : 政策性国家队（国新/诚通金控/证金/外管局系，计入主估算 A+B）
      - B_CANDIDATE : 观察候选层（北京诚旸投资，仅独立展示归档，绝不计入主估算 A+B）
      - C_LONGTERM  : 广义长线（社保/基本养老，独立展示不计入主估算 A+B）
      - ''          : 非国家队主体
    严禁使用裸词“丰利”“瑞利”“汇金”以杜绝商业银行理财与私募误匹配。
    """
    h = (holder_name or "").strip()
    if not h:
        return "", "", ""

    if entities_cfg:
        for ent in entities_cfg:
            pat = str(ent.get("pattern") or "")
            if pat and pat in h:
                tier = str(ent.get("tier") or "").strip()
                lbl = str(ent.get("label") or "")
                cat = str(ent.get("category") or "")
                if not tier:
                    tier, _, _ = classify_entity(h, None)
                return tier, lbl, cat
        return "", "", ""

    if "中央汇金投资" in h:
        return "A_HUIJIN", "中央汇金投资", "核心主力"
    if "中央汇金资产" in h or "汇金资管单一资产管理计划" in h or "汇金资管单" in h:
        return "A_HUIJIN", "中央汇金资产/单一资管", "核心主力"
    if "国新投资" in h or "国新央企新发展格局" in h or "国新新格局" in h:
        return "B_POLICY", "国新系", "央企主力"
    if "诚通金控" in h:
        return "B_POLICY", "诚通金控", "央企主力"
    if "中国证券金融" in h or "中证金融资产管理" in h:
        return "B_POLICY", "证金系", "传统国家队"
    if any(k in h for k in ("梧桐树投资", "北京凤山", "北京坤藤")):
        return "B_POLICY", "外管局系", "外管局系"
    if "北京诚旸投资" in h:
        return "B_CANDIDATE", "北京诚旸投资(观察)", "观察候选"
    if "全国社保基金" in h or "基本养老保险" in h:
        return "C_LONGTERM", "社保/基本养老", "广义长线"
    return "", "", ""


def match_national_team_entity(
    holder_name: str, entities_cfg: list[dict[str, Any]] | None = None
) -> tuple[str, str]:
    """兼容旧接口：返回 (entity_label, entity_category)，未匹配返回 ('', '')."""
    _, label, category = classify_entity(holder_name, entities_cfg)
    return label, category


def fetch_etf_top_holders_one(
    etf: dict[str, Any],
    entities_cfg: list[dict[str, Any]] | None = None,
    latest_close: float | None = None,
    max_periods: int = 12,
    min_rd: str = "2020-12-31",
    first_trade_date: str | None = None,
) -> list[dict[str, Any]]:
    """
    通过东财数据中心 RPT_F10_FUND_HOLDERTOP10 分页（pageSize=100, pageNumber=1..4）抓取单只 ETF
    近 max_periods 期（默认 12 期，覆盖至 2020-12-31）前十大实名持有人：
      - 完整保留 holder_rank 与 holder_type，杜绝同名持有人互相覆盖（如 588000 双中国人寿）；
      - 标准年报/半年报采用法定最晚可用日，非标准日（上市交易公告书）按 max(report_date, first_trade_date) 判定 PIT 可用日。
    """
    code = etf["code"]
    all_items: list[dict[str, Any]] = []
    seen_rds_in_pages: set[str] = set()

    for page in range(1, 6):
        try:
            resp = request_with_fallback(
                "GET",
                "https://datacenter-web.eastmoney.com/api/data/v1/get",
                params={
                    "reportName": "RPT_F10_FUND_HOLDERTOP10",
                    "columns": "ALL",
                    "filter": f'(SECURITY_CODE="{code}")',
                    "sortColumns": "REPORT_DATE,HOLDER_RANK",
                    "sortTypes": "-1,1",
                    "pageSize": "100",
                    "pageNumber": str(page),
                },
                timeout=12.0,
            )
            payload = resp.json()
            data = (payload.get("result") or {}).get("data") or []
        except Exception as e:
            logger.warning("Top10 holders fetch failed for %s page %d: %s", code, page, e)
            break

        if not data:
            break
        all_items.extend(data)
        for it in data:
            rd_p = str(it.get("REPORT_DATE", ""))[:10]
            if len(rd_p) == 10 and rd_p >= min_rd:
                seen_rds_in_pages.add(rd_p)
        oldest = min(str(x.get("REPORT_DATE", ""))[:10] for x in data)
        # 严格用 > max_periods：防止第 max_periods 个报告期跨页（如前5名在第1页、后5名在第2页）被提前截断
        if oldest < min_rd or len(data) < 100 or len(seen_rds_in_pages) > max_periods:
            break

    if not all_items:
        return []

    distinct_rds: list[str] = []
    for item in all_items:
        rd = str(item.get("REPORT_DATE", ""))[:10]
        if len(rd) == 10 and rd >= min_rd and rd not in distinct_rds:
            distinct_rds.append(rd)
            if len(distinct_rds) >= max_periods:
                break
    allowed_rds = set(distinct_rds)
    latest_rd = distinct_rds[0] if distinct_rds else ""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    rows: list[dict[str, Any]] = []
    rank_counter: dict[str, int] = {}
    used_ranks_by_rd: dict[str, set[int]] = {}
    for item in all_items:
        rd = str(item.get("REPORT_DATE", ""))[:10]
        if rd not in allowed_rds:
            continue
        holder_name = str(item.get("ORG_NAME") or "").strip()
        if not holder_name:
            continue

        used_set = used_ranks_by_rd.setdefault(rd, set())
        raw_rank = item.get("HOLDER_RANK")
        hrank: int | None = None
        if raw_rank is not None:
            try:
                f_rank = float(raw_rank)
                if f_rank.is_integer() and int(f_rank) > 0 and int(f_rank) not in used_set:
                    hrank = int(f_rank)
            except (TypeError, ValueError):
                hrank = None
        if hrank is None:
            rank_counter[rd] = rank_counter.get(rd, 0) + 1
            cand = 100 + rank_counter[rd]
            while cand in used_set:
                cand += 1
            hrank = cand
        used_set.add(hrank)

        entity_tier, entity_label, entity_category = classify_entity(holder_name, entities_cfg)
        shares_val = _parse_float(item.get("HOLD_SHARE"))
        ratio_val = _parse_float(item.get("HOLD_SHARE_RATIO"))
        est_value_yi = (
            round(shares_val * latest_close / 1e8, 2)
            if (rd == latest_rd and shares_val and latest_close and latest_close > 0)
            else None
        )
        is_std = rd[5:10] in ("06-30", "12-31")
        if is_std:
            pub_at = _statutory_published_at(rd)
        else:
            pub_at = max(rd, first_trade_date) if first_trade_date else rd

        rows.append(
            {
                "code": code,
                "etf_name": etf["name"],
                "report_date": rd,
                "published_at": pub_at,
                "holder_rank": hrank,
                "holder_name": holder_name,
                "holder_type": str(item.get("HOLDER_TYPE") or "").strip(),
                "entity_tier": entity_tier,
                "entity_label": entity_label,
                "entity_category": entity_category,
                "hold_shares": shares_val,
                "hold_ratio": round(ratio_val, 2) if ratio_val is not None else None,
                "est_value_yi": est_value_yi,
                "source": "eastmoney_top10",
                "fetched_at": now_str,
            }
        )
    return rows


def fetch_all_etf_top_holders(
    etfs: list[dict[str, Any]],
    entities_cfg: list[dict[str, Any]] | None,
    latest_closes: dict[str, float],
    progress_cb: Callable[[int, int, str], None] | None = None,
    max_periods: int = 12,
    first_trade_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    all_rows: list[dict[str, Any]] = []
    total = len(etfs)
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(
                fetch_etf_top_holders_one,
                etf,
                entities_cfg,
                latest_closes.get(etf["code"]),
                max_periods,
                "2020-12-31",
                (first_trade_map or {}).get(etf["code"]),
            ): etf
            for etf in etfs
        }
        for fut in as_completed(futures):
            etf = futures[fut]
            try:
                all_rows.extend(fut.result())
            except Exception as e:
                logger.warning("Holders error %s: %s", etf["code"], e)
            done += 1
            if progress_cb:
                progress_cb(done, total, f"定期报告前十大持有人 {etf['code']} ({done}/{total})")
    return all_rows


def classify_cyrjg_structure(
    inst_pct: float | None,
    indiv_pct: float | None,
    internal_pct: float | None,
    tot_yi: float | None,
) -> tuple[int, float | None, float | None]:
    """
    统一判定东财 cyrjg 机构比例是否包含内部/联接基金，并输出跨标的同口径宽/直持机构份额（单位：份）：
      - wide_inst_shares   : 含联接/内部在内的机构总份额上界（份）
      - direct_inst_shares : 剔除联接/内部后的直接机构份额上界（份）
      - inst_includes_internal:
          1 = |s2-100| <= 1.2 且严格小于 |s3-100| 且 internal > 0.2%，说明 inst 已含联接
          0 = |s3-100| <= 1.2 或 (|s2-100| <= 1.2 且 internal <= 0.2%)，说明 inst 不含联接
         -1 = 无法归类（保守将 wide 与 direct 均置为 inst_pct 对应份额）
    """
    if tot_yi is None or tot_yi <= 0 or inst_pct is None:
        return -1, None, None
    indiv = indiv_pct or 0.0
    intern = internal_pct or 0.0
    s2 = inst_pct + indiv
    s3 = s2 + intern
    d2 = abs(s2 - 100.0)
    d3 = abs(s3 - 100.0)

    if intern > 0.2 and d2 <= 1.2 and d2 < d3:
        wide_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
        direct_sh = round(tot_yi * 1e8 * max(0.0, inst_pct - intern) / 100.0, 2)
        return 1, wide_sh, direct_sh
    if d3 <= 1.2 or (d2 <= 1.2 and intern <= 0.2):
        direct_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
        wide_sh = round(tot_yi * 1e8 * min(100.0, inst_pct + intern) / 100.0, 2)
        return 0, wide_sh, direct_sh
    fallback_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
    return -1, fallback_sh, fallback_sh


def fetch_etf_holder_structure_one(
    code: str,
    min_rd: str = "2020-12-31",
    exchange_shares_by_rd: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """抓取东财 FundArchivesDatas.aspx?type=cyrjg 持有人结构（2026H1+ 后实名时代官方第二锚点）."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        resp = request_with_fallback(
            "GET",
            "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
            params={"type": "cyrjg", "code": code},
            headers={"Referer": f"https://fundf10.eastmoney.com/cyrjg_{code}.html"},
            timeout=12.0,
        )
        trs = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.S)
    except Exception as e:
        logger.warning("cyrjg fetch failed for %s: %s", code, e)
        return []

    sorted_ex_dates = sorted(exchange_shares_by_rd.keys()) if exchange_shares_by_rd else []

    def _nearest_ex_share(target_rd: str) -> float | None:
        if not exchange_shares_by_rd:
            return None
        if target_rd in exchange_shares_by_rd:
            return exchange_shares_by_rd[target_rd]
        # 报告期落在周末/节假日（如 2024-06-30、2023-12-31）时，取 <= rd 最近 10 个自然日内的最后交易日官方份额
        cand_d: str | None = None
        for td in sorted_ex_dates:
            if td <= target_rd:
                cand_d = td
            else:
                break
        if not cand_d:
            return None
        try:
            gap = (datetime.strptime(target_rd, "%Y-%m-%d") - datetime.strptime(cand_d, "%Y-%m-%d")).days
        except ValueError:
            return None
        return exchange_shares_by_rd[cand_d] if 0 <= gap <= 10 else None

    rows: list[dict[str, Any]] = []
    for tr in trs:
        tds = [_clean_html(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) < 5:
            continue
        rd = tds[0][:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", rd) or rd < min_rd:
            continue
        inst_pct = _parse_float(tds[1])
        indiv_pct = _parse_float(tds[2])
        internal_pct = _parse_float(tds[3])
        tot_yi = _parse_float(tds[4])
        inst_inc, wide_sh, direct_sh = classify_cyrjg_structure(
            inst_pct, indiv_pct, internal_pct, tot_yi
        )
        reconciled_ok = 1
        ex_sh = _nearest_ex_share(rd)
        if ex_sh is not None and tot_yi is not None and tot_yi > 0:
            ex_yi = ex_sh / 1e8
            tol_yi = max(0.05, 0.005 * ex_yi)
            if abs(tot_yi - ex_yi) > tol_yi:
                reconciled_ok = 0

        rows.append(
            {
                "code": code,
                "report_date": rd,
                "inst_pct": inst_pct,
                "indiv_pct": indiv_pct,
                "internal_pct": internal_pct,
                "total_shares_yi": tot_yi,
                "inst_includes_internal": inst_inc,
                "wide_inst_shares": wide_sh,
                "direct_inst_shares": direct_sh,
                "reconciled_ok": reconciled_ok,
                "published_at": _statutory_published_at(rd),
                "source": "eastmoney_cyrjg",
                "fetched_at": now_str,
            }
        )
    return rows


def fetch_all_etf_holder_structure(
    etfs: list[dict[str, Any]],
    min_rd: str = "2020-12-31",
    exchange_shares_map: dict[str, dict[str, float]] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    """6 线程并发抓取全部监控池 ETF 的东财 cyrjg 持有人结构（含 2026H1+ 机构/联接上界）."""
    all_rows: list[dict[str, Any]] = []
    total = len(etfs)
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(
                fetch_etf_holder_structure_one,
                etf["code"],
                min_rd,
                (exchange_shares_map or {}).get(etf["code"]),
            ): etf
            for etf in etfs
        }
        for fut in as_completed(futures):
            etf = futures[fut]
            try:
                all_rows.extend(fut.result())
            except Exception as e:
                logger.warning("cyrjg error %s: %s", etf["code"], e)
            done += 1
            if progress_cb:
                progress_cb(done, total, f"持有人结构 cyrjg {etf['code']} ({done}/{total})")
    return all_rows


def fetch_cninfo_announcements(lookback_days: int = 365) -> list[dict[str, Any]]:
    """
    从巨潮资讯网检索中央汇金、国新投资、中国诚通、证金等与增持/股权/ETF相关的正式公告，
    严格关键词清洗并区分减持/退出、ETF 增持与主体股权/要约事件。
    """
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=lookback_days)
    sdate = start_dt.strftime("%Y-%m-%d")
    edate = end_dt.strftime("%Y-%m-%d")

    seen: dict[str, dict[str, Any]] = {}
    queries = [
        ("中央汇金", "中央汇金 增持"),
        ("中央汇金", "中央汇金"),
        ("国新投资", "国新投资 增持"),
        ("中国诚通", "中国诚通 增持"),
        ("诚通金控", "诚通金控"),
    ]
    for tag, q in queries:
        try:
            resp = request_with_fallback(
                "GET",
                "http://www.cninfo.com.cn/new/fulltextSearch/full",
                params={
                    "searchkey": q,
                    "sdate": sdate,
                    "edate": edate,
                    "isfulltext": "false",
                    "sortName": "pubdate",
                    "sortType": "desc",
                    "pageNum": 1,
                    "pageSize": 25,
                },
                headers={"Referer": "http://www.cninfo.com.cn/"},
                timeout=12.0,
            )
            payload = resp.json()
            anns = payload.get("announcements") or []
        except Exception as e:
            logger.warning("CNINFO search failed for %s: %s", q, e)
            continue

        for a in anns:
            ann_id = str(a.get("announcementId") or "").strip()
            if not ann_id or ann_id in seen:
                continue
            title = _clean_html(a.get("announcementTitle", ""))
            sec_name = _clean_html(a.get("secName", ""))
            if not title:
                continue
            if any(noise in title for noise in EXCLUDE_NOISE):
                continue
            matched_ent = ""
            for ent_label, patterns in STRICT_ENTITIES:
                if any(p in title for p in patterns):
                    matched_ent = ent_label
                    break
            if not matched_ent:
                continue
            if matched_ent != "中央汇金" and not any(h in title for h in RELEVANT_ACTION_HINTS):
                continue

            ts_ms = a.get("announcementTime")
            if isinstance(ts_ms, (int, float)) and ts_ms > 0:
                pub_date = datetime.fromtimestamp(ts_ms / 1000.0).strftime("%Y-%m-%d")
            else:
                pub_date = edate

            adj_url = str(a.get("adjunctUrl") or "").lstrip("/")
            full_url = f"http://static.cninfo.com.cn/{adj_url}" if adj_url else ""
            seen[ann_id] = {
                "ann_id": ann_id,
                "publish_date": pub_date,
                "title": title,
                "org_name": sec_name or matched_ent,
                "matched_keyword": matched_ent or tag,
                "event_category": classify_announcement_category(title),
                "url": full_url,
            }

    results = sorted(seen.values(), key=lambda x: x["publish_date"], reverse=True)
    return results
